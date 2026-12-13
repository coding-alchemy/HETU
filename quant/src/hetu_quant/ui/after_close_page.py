"""Streamlit views for generation and read-only reopening of after-close research."""

import os
from dataclasses import replace
from datetime import date
from pathlib import Path

import pandas as pd
import streamlit as st
from hetu_data.daily_read import pin_daily
from hetu_data.daily_store import daily_state
from hetu_data.library import list_libraries
from hetu_data.models import DailyRef, LibraryRef

from hetu_quant.after_close import (
    _OBSERVATION_USE,
    UNPROVED_NATURE,
    _public_result_docs,
    generate_after_close,
    input_nature,
    list_after_close_evidence,
    read_after_close,
    read_after_close_evidence,
)
from hetu_quant.backtest_data import _SIGNAL_USE
from hetu_quant.data import TABLE_SCHEMAS, DataQualityError, DataStore, SnapshotTamperedError
from hetu_quant.experiments import ExperimentStore
from hetu_quant.models import ResultRef, SnapshotRef
from hetu_quant.ui.submission import bind_click, take_click

DAILY_KEY = "按日数据"
_BOUND_KEYS = "after_close_bound_click_keys"
_EVALUATE_KEY = "after_close_evaluate"
_DAILY_REF_STATE = "after_close_daily_ref"
_DAILY_DECLINED = "after_close_daily_declined"
_IMPACT_ENTRY_CAP = 10


def _bind_click(key, displayed):
    """Register the key and keep the value the button was rendered with; the callback never computes."""
    keys = set(st.session_state.get(_BOUND_KEYS) or ())
    keys.add(key)
    st.session_state[_BOUND_KEYS] = keys
    bind_click(key, displayed)


def _take_bound_clicks():
    """Consume every bound click once at the page boundary, including buttons that no longer render."""
    return {key: take_click(key) for key in tuple(st.session_state.get(_BOUND_KEYS) or ())}


def _daily_root_label(ref):
    return f"根 {ref.root_id[:8]}"


def _daily_choice(store):
    """The displayed daily version is a draft: a newer committed sequence never replaces it silently."""
    if not daily_state(store):
        return None
    pinned = pin_daily(store)
    chosen = st.session_state.get(_DAILY_REF_STATE)
    if (chosen is None or chosen.root.resolve() != pinned.root.resolve()
            or chosen.root_id != pinned.root_id or chosen.sequence > pinned.sequence):
        chosen = pinned
        st.session_state[_DAILY_REF_STATE] = pinned
    return chosen, pinned


def _source_choices(store):
    """Every render resolves the current fixed input; a click keeps the version it was displayed with."""
    daily = _daily_choice(store)
    unreadable = []
    snapshot_ids = store.list_snapshot_ids(on_unreadable=lambda sid, err: unreadable.append((sid, err)))
    libraries = list_libraries(
        store,
        on_unreadable=lambda lid, err: unreadable.append((lid, err)),
        labels_only=True,
    )
    for item_id, error in unreadable:
        st.warning(f"本地来源 {item_id} 清单损坏或不可读（{error}），已跳过；其余有效版本仍可选择。")
    return {
        **({DAILY_KEY: daily[0]} if daily else {}),
        **{sid: SnapshotRef(sid, store.root) for sid in snapshot_ids},
        **{row["library_id"]: LibraryRef(row["library_id"], store.root) for row in libraries},
    }


def _confirm_daily_switch(pinned):
    """Confirming only changes the draft; a new displayed-input click is still required."""
    st.session_state[_DAILY_REF_STATE] = pinned
    st.session_state.pop(_DAILY_DECLINED, None)


def _decline_daily_switch(sequence):
    st.session_state[_DAILY_DECLINED] = sequence


def _reopen_daily_switch():
    """Keeping the original version stays reversible: the comparison can be reopened."""
    st.session_state.pop(_DAILY_DECLINED, None)


def _daily_version_impact(store, chosen, pinned):
    """Per-input affected securities, dates, fields and coverage state, permission-filtered.

    A row the current grants do not cover contributes only a non-identifying count; its code,
    date, field names and coordinates never reach the page.
    """
    from hetu_data.daily_read import _business_date_field, permitted_fields
    from hetu_data.daily_store import pending_disclosures, scan_rows

    owner = store.current_daily_permissions()
    purposes = (_OBSERVATION_USE, _SIGNAL_USE)
    codes, dates, fields, entries, restricted, pending = set(), set(), set(), [], 0, 0

    def granted_fields(row):
        granted = set()
        for purpose in purposes:
            granted |= set(permitted_fields(owner, row, purpose, "read"))
        return granted

    def describe(table, row, date_field, *, state):
        """Only fields the current grants actually return may be named; coordinates need a grant too."""
        values = row.get("values") or {}
        granted = granted_fields(row)
        needs_code = "code" in TABLE_SCHEMAS.get(table, {}).get("columns", ())
        if not granted or date_field not in granted or (needs_code and "code" not in granted):
            return None
        names = sorted(str(key) for key in values
                       if key in granted and key not in {"code", date_field, "product_id", "source_ref",
                                                        "available_at"})
        if values.get("code"):
            codes.add(str(values["code"]))
        if values.get(date_field):
            dates.add(str(values[date_field]))
        fields.update(names)
        subject = "、".join(str(values[key]) for key in ("code", date_field) if values.get(key))
        return f"{table} {subject or '无坐标'}（{'、'.join(names) or '无字段'}）· {state}"

    for table in ("calendar", "daily_bars", "security_status", "historical_securities",
                  "corporate_actions", "market_cap", "knowledge_evidence"):
        date_field = _business_date_field(table)
        try:
            rows = scan_rows(owner, pinned.sequence, table)
        except (OSError, ValueError, KeyError, TypeError):
            continue
        for row in rows:
            if row["sequence"] <= chosen.sequence:
                continue
            entry = describe(table, row, date_field, state="覆盖已提交")
            if entry is None:
                restricted += 1
            else:
                entries.append(entry)
        try:
            waiting = pending_disclosures(owner, pinned.sequence, table)
        except (OSError, ValueError, KeyError, TypeError):
            waiting = ()
        for row in waiting:
            entry = describe(table, row, date_field, state=f"待处理 · {row.get('pending_reason') or '待证'}")
            if entry is None:
                restricted += 1
            else:
                pending += 1
                entries.append(entry)
    shown = entries[:_IMPACT_ENTRY_CAP]
    return dict(codes=sorted(codes), dates=sorted(dates), fields=sorted(fields), pending=pending,
                entries=shown, overflow=len(entries) - len(shown), restricted=restricted)


def _daily_version_offer(store, shown, *, prefix=""):
    """View, cancel and confirm only change configuration; none of them publishes anything."""
    daily = _daily_choice(store)
    if not daily or daily[0].sequence == daily[1].sequence:
        return
    chosen, pinned = daily
    if st.session_state.get(_DAILY_DECLINED) == pinned.sequence:
        st.button("重新查看版本对比", key=f"{prefix}daily_reopen", on_click=_reopen_daily_switch)
        return
    impact = _daily_version_impact(store, chosen, pinned)
    st.warning(
        f"按日数据版本对比 · 原序号 {chosen.sequence}（{_daily_root_label(chosen)}）"
        f" · 新序号 {pinned.sequence}（{_daily_root_label(pinned)}）"
        f" · 受影响输入 {shown['key']} · 请求日 {shown['date']}"
        f" · 受影响证券 {'、'.join(impact['codes']) or '无'}"
        f" · 受影响日期 {'、'.join(impact['dates']) or '无'}"
        f" · 必要字段 {'、'.join(impact['fields']) or '无'}"
        f" · 覆盖与待处理 {impact['pending']} 项待处理"
        f" · 受影响输入明细 {'；'.join(impact['entries']) or '无'}"
        + (f" · 另有 {impact['overflow']} 项" if impact["overflow"] else "")
        + f" · 受限输入存在 {impact['restricted']} 项"
    )
    left, right = st.columns(2)
    left.button(f"改用序号 {pinned.sequence}", key=f"{prefix}daily_switch",
                on_click=_confirm_daily_switch, args=(pinned,))
    right.button("保持原序号", key=f"{prefix}daily_keep",
                 on_click=_decline_daily_switch, args=(pinned.sequence,))


def _reselect(key, choices, label):
    """A previously selected source that disappeared becomes a named re-selection state, not a failure."""
    chosen = st.session_state.get(key)
    if chosen is None or chosen in choices:
        return True
    st.warning(f"原先选择的输入 {chosen} 已不可用，请重新选择{label}。")
    if choices:
        st.session_state[key] = next(iter(choices))
    return False


def _input_identity(ref):
    if isinstance(ref, DailyRef):
        return f"日库序号 {ref.sequence}"
    if isinstance(ref, LibraryRef):
        return f"库号 {ref.library_id}"
    return f"快照号 {ref.snapshot_id}"


def _displayed_input(store, key, ref, day):
    """The fixed input this render shows: root, snapshot or daily sequence, nature and requested day."""
    try:
        nature = input_nature(store, ref, day)
    except (OSError, ValueError, KeyError, TypeError):
        nature = UNPROVED_NATURE
    return dict(key=key, date=str(day), root=str(Path(ref.root).resolve()), identity=_input_identity(ref),
                nature=nature, ref=ref)


def _input_line(shown):
    return (f"本次输入 · 来源 {shown['key']} · {shown['identity']} · 来源根 {shown['root']}"
            f" · 性质 {shown['nature']} · 请求日 {shown['date']}")


def _publish_clicked(store, clicked, shown, output_root):
    revision_of = shown.get("revision_of")
    changes = [
        f"{label} {clicked.get(key)} → {shown.get(key)}"
        for key, label in (("root", "来源根"), ("key", "来源"), ("identity", "固定输入"),
                           ("date", "请求日"), ("revision_of", "修订原号"), ("nature", "来源性质"))
        if clicked.get(key) != shown.get(key)
    ]
    if not changes and clicked["ref"] != shown["ref"]:
        changes.append("固定来源身份已变化")
    if changes:
        st.error("点击前展示的输入已变化，本次未发布。"
                 + "；".join(changes) + "。请重新核对并点击。")
        return None
    try:
        return generate_after_close(store, clicked["ref"], trade_date=date.fromisoformat(clicked["date"]),
                                    output_root=output_root, revision_of=revision_of,
                                    expected_nature=clicked["nature"])
    except (OSError, DataQualityError, SnapshotTamperedError, ValueError) as error:
        st.error(f"本次未发布。{error}")
        return None


def _open_result(result_id):
    st.session_state["suggested_result"] = result_id
    st.session_state["next_page"] = "结果与导出"
    st.rerun()


def render_after_close_form(store: DataStore, output_root: Path) -> None:
    bound = _take_bound_clicks()
    choices = _source_choices(store)
    if not _reselect("after_close_source", choices, "本地已发布输入"):
        return
    if not choices:
        st.info("尚无可选择的本地已发布输入。")
        return
    st.subheader("盘后研究")
    source = st.selectbox("已发布本地输入", list(choices), key="after_close_source")
    day = st.date_input("请求交易日", value=date.today(), key="after_close_trade_date")
    shown = _displayed_input(store, source, choices[source], day)
    st.markdown(_input_line(shown))
    _daily_version_offer(store, shown, prefix="after_close_")
    st.button("生成并保存盘后结果", key="after_close_generate", type="primary",
              disabled=shown["nature"] == UNPROVED_NATURE, on_click=_bind_click,
              args=("after_close_generate", shown))
    clicked = bound.get("after_close_generate")
    if clicked is not None and (ref := _publish_clicked(store, clicked, shown, output_root)):
        st.session_state["after_close_result"] = ref.result_id
    if current := st.session_state.get("after_close_result"):
        try:
            ref = ExperimentStore(output_root).get_result(current)
            shown_result = render_after_close_result(ref, show_follow_up=False)
        except (OSError, KeyError, TypeError, ValueError) as error:
            st.warning(f"盘后结果 {current} 无法重开。{error}。请重新加载或核对原发布。")
        else:
            original = shown_result.get("revision_of")
            st.success(f"已保存的盘后结果 {current}" + (f" · 原发布 {original}" if original else ""))
            if st.button("打开已保存结果", key="after_close_view_saved"):
                _open_result(current)


def _table(rows, *, key, columns=None, show_restrictions=False):
    if rows:
        frame = pd.DataFrame(rows)
        if columns:
            frame = frame.reindex(columns=columns)
        if show_restrictions:
            restricted = [set(row.get("restricted_fields", ())) for row in rows]
            for field in set().union(*restricted).intersection(frame.columns):
                frame[field] = frame[field].astype("string").mask([field in fields for fields in restricted], "受限")
        percentages = {
            name: st.column_config.NumberColumn(label, format="percent")
            for name, label in {"target_weight": "目标权重", "prior_weight": "上期权重",
                                "weight": "本期权重", "label_return": "到期总收益"}.items()
            if name in frame
        }
        st.dataframe(frame, key=key, hide_index=True, column_config=percentages)


def _render_rankings(rankings):
    for kind, title in (("industry", "行业榜"), ("theme", "主题榜")):
        st.subheader(title)
        st.markdown(f"排行榜日期 {rankings['trade_date']} · 信息截止 {rankings['as_of']} · {rankings['purpose']}")
        if rankings.get("benchmark"):
            benchmark = rankings["benchmark"]
            st.markdown(f"共同基准 {benchmark['code']} · {benchmark['return_basis']} 口径")
        boards = [row for row in rankings["boards"] if row["board_kind"] == kind]
        _table(boards, key=f"close_{kind}_boards",
               columns=["board_id", "name", "rank", "score", "eligible_members", "total_members", "selected"])
        ids = {row["board_id"] for row in boards}
        _table([row for row in rankings["cards"] if row["entity_id"] in ids or row.get("group_id") in ids],
               key=f"close_{kind}_evidence", columns=["entity_id", "group_id", "rationale", "limitations"])
        if not boards:
            st.markdown("没有具备证据的板块名次。")
        for reason in rankings["limitations"]:
            st.markdown(f"榜单缺口 · {reason}")
    if rankings["exclusions"]:
        _table(rankings["exclusions"], key="close_ranking_exclusions")


def render_after_close_result(ref: ResultRef, *, show_follow_up=True) -> dict:
    bound = _take_bound_clicks()
    value = read_after_close(ref)
    target = value["target"]
    coverage = value["coverage"]
    st.subheader("盘后日线研究")
    st.markdown(f"发布 {ref.result_id} · {value['data_nature']}")
    review = value.get("data_nature_review") or {}
    if review.get("current") != review.get("original"):
        st.markdown(f"原标签 {review.get('original')} · 当前复核 {review.get('current')}")
    st.markdown(f"请求交易日 {value['trade_date']} · 行情实际截止 {value['actual_cutoff'] or '未知'}")
    st.markdown(f"低波信息截止 {value['cutoff']} · 生成时间 {value['generated_at']}")
    sources = value["source"]
    st.markdown(f"输入 {sources['kind']} {sources['id']} · {sources['root']}")
    if products := sorted({row["product_id"] for row in sources["assets"]}):
        st.markdown(f"来源产品 {'、'.join(products)}")
    pool = coverage["pool_size"] if coverage["pool_size"] is not None else "未知"
    count = "待证" if coverage["count"] is None else f"{coverage['count']} 只"
    st.markdown(f"请求日实到 {count} · 独立原池分母 {pool}")
    if coverage["codes"]:
        st.markdown(f"实到名单 {'、'.join(coverage['codes'])}")
    if coverage["suspended"]:
        st.markdown(f"有证暂停 {'、'.join(coverage['suspended'])}")
    if coverage["unresolved"]:
        st.markdown(f"行情或状态待证 {'、'.join(coverage['unresolved'])}")
    if coverage.get("status_limited"):
        st.markdown("部分证券的行情或状态许可待证。")

    st.subheader("原价与成交观察")
    st.markdown("原价口径 · 连续日变化 · 20 日成交额中位数 · 60 日原价波动率（年化）")
    if limit := value.get("observation_source_limit"):
        st.warning(limit)
    _table(value["observations"], key="after_close_observations", columns=[
        "code", "date", "open_raw", "high_raw", "low_raw", "close_raw", "volume_shares", "amount_cny",
        "raw_change", "amount_median_20d", "raw_volatility_60d", "revised_published_at", "version_note",
    ], show_restrictions=True)
    for row in value["observations"]:
        if restricted := row.get("restricted_fields"):
            st.caption(f"{row.get('code') or '证券受限'} · {row.get('date') or '日期受限'} · "
                       f"当前许可受限字段 {'、'.join(restricted)}")
            if note := row.get("observation_limit"):
                st.caption(note)
    _table(value["observation_gaps"], key="after_close_observation_gaps")
    if value["actual_cutoff"] != value["trade_date"]:
        st.markdown(f"请求日行情未到，当前观察保留原截止日 {value['actual_cutoff'] or '未知'}。")
        earlier = sorted((doc for doc in _public_result_docs(ref.root) if doc["trade_date"] < value["trade_date"]),
                         key=lambda doc: (doc["trade_date"], doc["generated_at"]), reverse=True)
        if earlier and st.button(f"打开早期结果 {earlier[0]['trade_date']}", key="after_close_open_earlier"):
            _open_result(earlier[0]["result_id"])

    _render_rankings(value["rankings"])
    st.subheader("低波信号")
    st.markdown(value["rule"])
    previous = value.get("previous")
    if previous and previous.get("non_comparable_reason"):
        st.warning(previous["non_comparable_reason"])
    state = {
        "ready": f"新调仓信号 {value['signal_date']}",
        "ordinary": "今日无新调仓信号",
        "calendar_unknown": "交易日或月末待证，保留已有观察",
        "blocked": "正式目标待证，保留有证排名与观察",
    }[target["status"]]
    st.markdown(state)
    if reason := target.get("restricted_reason"):
        st.warning(f"信号明细受限 · {reason}")
    elif target["status"] == "ready":
        st.markdown(f"最早适用日 {target['executable_from']}" if target["executable_from"] else "最早适用日待定")
        _table(target["targets"], key="after_close_targets")
        if previous and previous.get("historical"):
            st.caption("历史原变化 · 仅保留原记录分类，不作为同类比较")
        _table(value["changes"], key="after_close_changes")
    elif target["candidates"]:
        _table(target["candidates"], key="after_close_candidates")
    _table(target["gaps"], key="after_close_signal_gaps")
    if previous:
        origin = "已保存的原发布" if previous["origin"] == "saved" else "本次按当时事实回算"
        result_id = previous["result_id"] or ""
        source_id = previous.get("source_id")
        st.markdown(f"上次有效信号 {previous['signal_date']} · {origin} {result_id}"
                    f" · 形成时间 {previous['computed_at']}")
        st.markdown(f"上期性质 {previous.get('data_nature') or '待证'}"
                    f" · 上期固定输入 {(previous.get('input') or {}).get('id') or source_id or '待证'}")
        if previous.get("historical"):
            st.caption("历史原记录 · 以下上期明细仅用于核对原发布，不能作为同类结论")
        if reason := previous.get("restricted_reason"):
            st.markdown(f"上期明细受限 · {reason}")
        else:
            _table(previous["targets"], key="after_close_previous")
    else:
        prefix = "首次可证信号" if target["status"] == "ready" else "尚无合格历史信号"
        st.markdown(f"{prefix} · {value['previous_gap']}")

    if show_follow_up:
        _render_follow_up(ref, value, bound)
    return value


def _render_follow_up(ref, value, bound):
    st.subheader("修订与后续证据")
    if original := value["revision_of"]:
        st.markdown(f"本发布为修订 · 原发布 {original}")
        if limit := value.get("revision_source_limit"):
            st.warning(limit)
        if limit := value.get("revision_signal_limit"):
            st.warning(f"修订信号受限 · {limit}")
        _table([{**row, "before": str(row["before"]) if row["before"] is not None else None,
                 "after": str(row["after"]) if row["after"] is not None else None}
                for row in value.get("revision_changes", [])], key="after_close_revision_fields")
        if st.button("打开原发布", key="after_close_open_original"):
            _open_result(original)
    else:
        revisions = [doc["result_id"] for doc in _public_result_docs(ref.root) if doc["revision_of"] == ref.result_id]
        if revisions:
            rev = st.selectbox("已发布修订", revisions, key="after_close_revisions")
            if st.button("查看所选修订", key="after_close_open_revision"):
                _open_result(rev)
    previous = value["previous"] or {}
    signal_id = ref.result_id if value["signal_date"] else (
        previous.get("result_id") if not previous.get("restricted_reason") else None
    )
    links = (
        list_after_close_evidence(ref.root, signal_id, publication=value if signal_id == ref.result_id else None)
        if signal_id else []
    )
    if not links:
        st.markdown("该信号版本暂无已发布的后续证据。")
    for link in links:
        name = "到期评价" if link["kind"] == "evaluation" else "历史模拟"
        source = link["source_id"]
        st.markdown(f"{name} {source} · 信号 {link['signal_date']} · 发布 {link['publication_id']}")
        try:
            data = read_after_close_evidence(ref.root, link)
        except (OSError, ValueError) as error:
            st.markdown(f"后续证据待核对 · {error}")
            continue
        if link["kind"] == "evaluation":
            st.markdown(f"评价截止 {data['through']}")
            _table(data["horizons"], key=f"evaluation_{source}")
        else:
            for table, label in (("orders", "订单"), ("trades", "成交"), ("costs", "费用"),
                                 ("unassigned_costs", "未归属费用"), ("labels", "模拟的因子评价"),
                                 ("excluded", "模拟因子评价缺口")):
                if data[table]:
                    st.markdown(label)
                    _table(data[table], key=f"followup_{source}_{table}")
    store = DataStore(Path(os.environ.get("HETU_DATA_ROOT") or ref.root).expanduser())
    choices = _source_choices(store)
    if not choices or not _reselect("after_close_followup_source", choices, "修订或到期评价的本地输入"):
        if take_click(_EVALUATE_KEY) is not None:
            st.error("评价未发布。请重新选择可用的本地输入并点击。")
        return
    choice = st.selectbox("修订或到期评价的本地输入", list(choices), key="after_close_followup_source")
    if not value["revision_of"]:
        day = date.fromisoformat(value["trade_date"])
        shown = dict(_displayed_input(store, choice, choices[choice], day), revision_of=ref.result_id)
        st.markdown(_input_line(shown) + f" · 修订原号 {ref.result_id} · 原日 {value['trade_date']}")
        _daily_version_offer(store, shown, prefix="after_close_followup_")
        st.button("另存修订", key="after_close_revise", disabled=shown["nature"] == UNPROVED_NATURE,
                  on_click=_bind_click, args=("after_close_revise", shown))
        clicked = bound.get("after_close_revise")
        if clicked is not None and (new := _publish_clicked(store, clicked, shown, ref.root)):
            _open_result(new.result_id)

    clicked = take_click(_EVALUATE_KEY)
    if not value["signal_date"] or value["target"].get("restricted_reason"):
        if clicked is not None:
            st.error("评价未发布。请打开具有可用信号的盘后发布并重新点击。")
        return
    source = choices[choice]
    if value["revision_of"]:
        st.caption(f"评价输入 · {_input_identity(source)} · 来源根 {source.root.resolve()}")
    _render_evaluation(store, source, ref, clicked)


def _render_evaluation(store, source, publication, clicked):
    through = st.date_input("评价截止交易日", value=date.today(), key="after_close_evaluation_through")
    shown = (
        replace(publication, root=publication.root.resolve()),
        replace(source, root=source.root.resolve()),
        through,
    )
    st.button("发布到期评价", key=_EVALUATE_KEY, disabled=through is None,
              on_click=bind_click, args=(_EVALUATE_KEY, shown))
    if clicked is None:
        return
    if through is None:
        st.error("评价未发布。请选择评价截止交易日并重新点击。")
        return
    if clicked != shown:
        st.error("评价未发布。点击前展示的发布、固定来源或截止日已变化。请重新核对并点击。")
        return

    from hetu_quant.backtest_evaluation import publish_after_close_evaluation

    publication, source, through = clicked
    try:
        identifier = publish_after_close_evaluation(store, source, publication, through=through)
    except (OSError, DataQualityError, SnapshotTamperedError, ValueError) as error:
        st.error(f"评价未发布。{error}")
    else:
        st.session_state["last_after_close_evaluation"] = identifier
        st.rerun()
