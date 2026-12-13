"""Navigation between a fixed source, a factor draft and a submitted result."""

import json
from collections import defaultdict
from datetime import date, datetime
from types import SimpleNamespace

import pandas as pd
import streamlit as st
from hetu_data.archive import _BAR_FIELDS, _query_boolean
from hetu_data.browse import calendar_product_applies, separate_grant_day
from hetu_data.daily_store import period_day
from hetu_data.library import (
    library_metadata,
    revision_replacements,
    selected_snapshot_assets,
)
from hetu_data.models import DailyRef, LibraryRef
from hetu_data.store import TABLE_SCHEMAS, SnapshotTamperedError, _resolved_directory
from hetu_data.ui.data_page import InputBrowserLocation, render_input_browser

from hetu_quant.data import DataStore
from hetu_quant.factors.catalog import get_factor
from hetu_quant.factors.core import CN, TeachingSource, _unit_currency
from hetu_quant.factors.sources import (
    _attested,
    _daily_records,
    _join_daily,
    _known,
    _native_records,
    _proof_fields,
    _resolve_group,
    _table_products,
    calendar_market,
    calendar_records,
    calendar_witnesses,
    paid_registration_scope,
    product_scope,
    read_calendar_product,
    select_versions,
)
from hetu_quant.factors.workbench_inputs import visible_evidence
from hetu_quant.factors.workbench_selection import input_field_label

_ARCHIVE_FIELDS = {
    "calendar": ("date", "is_trading_day"),
    "daily_bars": ("date", "code"),
    "security_status": ("date", "code", "is_suspended"),
    "adjustment_factors": ("date", "code", "adj_factor"),
}


def _during(scope, start, end):
    """Clip one current grant separately for the page, history and full product."""
    left, right = max(start, scope["start"]), min(end, scope["end"])
    if scope["allowed"] and left <= right:
        return dict(scope, start=left, end=right)
    return dict(scope, allowed=False, start=start, end=end, subjects=(),
                reason="产品未获准用于本次用途、对象或期间")


def _scopes(store, selection):
    # Archive reads produce scopes from the actual indexed members. Do not open unrelated snapshots.
    if selection.cutoff and selection.archive_replay and selection.table in _ARCHIVE_FIELDS:
        return
    tables = (selection.table,)
    if selection.table == "daily_bars" and selection.cutoff is None:
        tables += ("calendar", "security_status", "securities", "security_events")
    for table in tables:
        window = (selection.start, selection.end) if selection.table == "calendar" else None
        for owner, ref, manifest in selected_snapshot_assets(
            store, selection.source, table, calendar_window=window, for_scope=True,
        ):
            for product in sorted(_table_products(manifest, table)):
                if table == "calendar" and not calendar_product_applies(owner.product(product), selection.market):
                    continue
                business_axis = table == "knowledge_evidence" or separate_grant_day(table, selection.axis)
                permission = product_scope(
                    owner,
                    ref,
                    manifest,
                    table=table,
                    product_id=product,
                    purpose=selection.purpose,
                    subjects=selection.subjects,
                    start=date.min,
                    end=date.max,
                    fields=TABLE_SCHEMAS[table]["columns"],
                )
                scope = dict(permission) if business_axis else _during(permission, selection.start, selection.end)
                if selection.table in ("daily_bars", "index_bars") and selection.cutoff is None:
                    scope["history"] = _during(permission, date.min, selection.end)
                if selection.product_id and (table != selection.table or product == selection.product_id):
                    scope["product_range"] = permission
                yield dict(
                    scope, root=str(_resolved_directory(owner.root)), snapshot_id=ref.snapshot_id,
                    table=table, product_id=product
                )


def _attested_quotes(rows, cutoff, revisions):
    """Retain actual contributing origins even when fields became known at different times."""
    def origin(selected, current, proof):
        key = tuple(proof.get(key) for key in ("source_root", "snapshot_id", "product_id", "source_ref"))
        return selected.setdefault(key, dict(code=current["code"], date=current["date"],
                                             source_root=key[0], snapshot_id=key[1],
                                             product_id=key[2], source_ref=key[3]))

    for current in _join_daily(rows, cutoff, revisions):
        selected = {}
        for field, proof in current.get("field_evidence", {}).items():
            record = origin(selected, current, proof)
            record[field] = current[field]
            if field == "amount_cny":
                record["field_evidence"] = {field: proof}
        for field, conflicts in current.get("_conflicts", {}).items():
            for proof in conflicts:
                origin(selected, current, proof).setdefault("_conflicts", set()).add(field)
        yield from selected.values()


def _archive_browse_bars(tables, policy, scopes, selection):
    """Merge equal-value archive bar copies after revision/policy adjudication while preserving field provenance."""
    from hetu_data.library import _archive_query_primary_bars

    from hetu_quant.factors.archive_inputs import (
        _amount_conflicts,
        _invalid_quote_field,
        _number,
        _quote_currency,
    )
    from hetu_quant.factors.sources import _apply_quote

    quotes = tables.get("daily_bars")
    if quotes is None or quotes.empty:
        return []
    if policy is not None and set(_BAR_FIELDS).issubset(quotes):
        quotes = _archive_query_primary_bars(
            quotes, pd.DataFrame(columns=("reason", "code")), policy, [], retain_equal_primary=True,
        )
    allowed = {
        (entry["root"], entry["snapshot_id"], entry["product_id"]): set(entry["fields"])
        for entry in scopes if entry["table"] == "daily_bars" and entry["allowed"]
    }
    coordinates = ("code", "date", "product_id", "source_root", "snapshot_id", "available_at", "source_ref")
    rows = []
    for (code, _), group in quotes.groupby(["code", "date"], sort=False):
        candidates = [
            {key: value for key, value in record.items() if pd.notna(value)}
            for record in group.to_dict("records")
        ]
        for item in candidates:
            for field in _BAR_FIELDS:
                if _invalid_quote_field(item, field):
                    del item[field]
                    if field == "amount_cny":
                        item.pop("_amount_proof", None)
        conflicts = {}
        for field in _BAR_FIELDS:
            if len({value for item in candidates if (value := _number(item.get(field))) is not None}) > 1:
                conflicts[field] = [
                    dict({key: item[key] for key in coordinates if key in item}, value=item[field])
                    for item in candidates if _number(item.get(field)) is not None
                ]
        if "amount_cny" not in conflicts and any("_amount_proof" in item for item in candidates):
            if amount_conflicts := _amount_conflicts(candidates):
                conflicts["amount_cny"] = amount_conflicts
        eligible = [
            item for item in candidates
            if (item["source_root"], item["snapshot_id"], item["product_id"]) in allowed
            and (not selection.product_id or item["product_id"] == selection.product_id)
        ]
        if not eligible:
            continue

        def _fields(item):
            return allowed[(item["source_root"], item["snapshot_id"], item["product_id"])]

        def _coord_rank(item):
            f = _fields(item)
            return (
                "code" in f and "date" in f,
                "code" in f,
                "date" in f,
                sum(field in f and _number(item.get(field)) is not None for field in _BAR_FIELDS),
                item["source_root"],
                item["snapshot_id"],
                item["product_id"],
            )

        chosen = max(eligible, key=_coord_rank)
        row = {key: chosen[key] for key in (*coordinates, *_BAR_FIELDS) if key in chosen}
        if conflicts:
            row["_conflicts"] = conflicts
        currency = _quote_currency(code, row["product_id"])
        if (proof := chosen.get("_amount_proof")) and "amount_cny" not in conflicts:
            _apply_quote(row, "amount_cny", proof)
        elif "amount_cny" in row and currency.get("currency") == "CNY":
            row.update(amount_cny_currency="CNY", amount_cny_unit="元")

        def _matches_values(item, base=chosen):
            if item is base:
                return True
            comparable = False
            for field in _BAR_FIELDS:
                witness = f"_quote_witness_{field}"
                a, b = _number(base.get(witness, base.get(field))), _number(item.get(witness, item.get(field)))
                if field in selection.columns and _number(base.get(field)) is not None and b is None:
                    return False
                if a is not None and b is not None:
                    if a != b:
                        return False
                    comparable = True
            return comparable

        ref_candidates = [
            item for item in eligible
            if "source_ref" in _fields(item)
            and str(item.get("source_ref") or "").strip()
            and _matches_values(item)
        ]
        if ref_candidates:
            ref_owner = min(
                ref_candidates,
                key=lambda item: (
                    str(item["source_ref"]), item["source_root"], item["snapshot_id"], item["product_id"],
                ),
            )
            row["source_ref"] = ref_owner["source_ref"]
            row["source_ref_origin"] = dict(
                source_ref=ref_owner["source_ref"],
                source_root=ref_owner["source_root"],
                snapshot_id=ref_owner["snapshot_id"],
                product_id=ref_owner["product_id"],
            )
        rows.append(row)
    return rows


def _archive_records(store, selection, request):
    from hetu_quant.factors.archive_inputs import _read_archive_inputs, archive_current_rights

    table = selection.table
    tables, access, policy = _read_archive_inputs(
        store, selection.source, selection.start, request, needed={table: _ARCHIVE_FIELDS[table]},
        attest_amount_if_available=True, allow_partial_fields=table == "daily_bars",
    )
    scopes = tuple(
        dict(root=root, snapshot_id=version, table=kind, product_id=product, allowed=True,
             fields=TABLE_SCHEMAS[table]["columns"] if fields is None else fields)
        for (root, version, kind, product), (_, _, fields, _) in archive_current_rights(
            store, selection.source, access,
        ).items() if kind == table
    )
    if table == "daily_bars":
        return _archive_browse_bars(tables, policy, scopes, selection), scopes
    frame = tables.get(table, pd.DataFrame())
    if table == "calendar" and not frame.empty:
        frame["is_trading_day"] = frame["is_trading_day"].map(_query_boolean)
    return frame.astype(object).where(frame.notna(), None).to_dict("records"), scopes


def _registered_records(store, selection, request, scopes):
    table, codes = selection.table, request.subjects
    source = selection.source
    manifest = library_metadata(store, source, table=table) if isinstance(source, LibraryRef) else {}
    revisions = [rule for rule in manifest.get("revision_selections", ()) if rule["table"] == table]
    replacements = revision_replacements(revisions, table)
    registered = {(asset["root"], asset["snapshot_id"]) for asset in manifest.get("asset_snapshots", ())
                  if "knowledge_evidence" in asset["tables"]}
    allowed = {(scope["root"], scope["snapshot_id"], scope["product_id"]): scope
               for scope in scopes if scope["allowed"] and scope["table"] == table}
    rows = []
    for owner, ref, document in selected_snapshot_assets(
        store, source, table, calendar_window=(selection.start, selection.end),
    ):
        asset = str(owner.root.resolve()), ref.snapshot_id
        for product in sorted(_table_products(document, table)):
            key = (*asset, product)
            scope = allowed.get(key)
            if not scope or selection.product_id and product != selection.product_id:
                continue
            if table == "calendar":
                rows.extend(read_calendar_product(
                    owner, ref, document, product, selection.purpose, scope["start"], scope["end"],
                    selection.cutoff, replacement=key in replacements,
                ))
                continue
            if isinstance(source, LibraryRef) and asset not in registered:
                continue
            if table == "daily_bars":
                rows.extend(_daily_records(
                    owner, ref, document, request, _BAR_FIELDS, codes, selection.start, product,
                    selection.purpose, defaultdict(set), replacement=key in replacements,
                ))
                continue
            identity = ("code", "date", "source_ref", "product_id")
            fields = tuple(field for field in scope["fields"] if field not in identity)
            permitted = tuple(code for code in codes if code in scope["subjects"])
            if not fields or not permitted:
                continue
            frame = owner.read_range(
                ref, table, codes=permitted, start=scope["start"], end=scope["end"],
                columns=(*identity, *fields), product_id=product,
            )
            record_keys = tuple(f"{row.code}|{row.date}|{field}" for row in frame.itertuples() for field in fields)
            if record_keys:
                proofs = _proof_fields(
                    owner, ref, document, table, fields, purpose=selection.purpose, record_keys=record_keys,
                )
                native = _native_records(table, frame, fields, proofs, owner=owner, products={product})
                rows.extend(dict(row, source_root=asset[0], snapshot_id=asset[1]) for row in native)
    if table == "daily_bars":
        return _attested_quotes(rows, selection.cutoff, revisions)
    if table != "calendar":
        return select_versions(rows, selection.cutoff, table=table)
    return calendar_records(rows, selection.cutoff, revisions)


def _trial_records(store, selection, scopes):
    """Use the factor readers for native tables that have no row publication clock."""
    codes = tuple(
        code for code in selection.subjects if not selection.market or calendar_market(code) == selection.market
    )
    if selection.table != "calendar" and not codes:
        return [], scopes
    request = SimpleNamespace(subjects=codes, trade_date=selection.end, cutoff=selection.cutoff, parameters={})
    if selection.archive_replay and selection.table in _ARCHIVE_FIELDS:
        rows, scopes = _archive_records(store, selection, request)
    else:
        rows = _registered_records(store, selection, request, scopes)
    if selection.table == "calendar" and selection.market:
        dates = calendar_witnesses(rows, selection.market)
        rows = [row for group in dates.values() for row in group]
    if selection.table == "daily_bars" and "amount_cny" in selection.columns:
        rows = list(rows)
        for row in rows:
            proof = (row.get("field_evidence") or {}).get("amount_cny", {})
            row["成交额币种"], row["成交额单位"] = _amount_basis(
                proof.get("currency", row.get("amount_cny_currency")), proof.get("unit", row.get("amount_cny_unit")),
            )
    return rows, scopes


def _amount_basis(currency, unit):
    currency = currency or _unit_currency(unit)
    if unit in ("元", "人民币元", "万元", "亿元") and not currency:
        currency = "CNY"
    return currency or "未知", unit or "未知"


def _describe_amounts(store, selection, rows, source_refs):
    amounts = rows.loc[rows["amount_cny"].notna()].groupby(["source_root", "snapshot_id"])
    assets = {
        (str(owner.root.resolve()), ref.snapshot_id): (owner, ref, manifest)
        for owner, ref, manifest in selected_snapshot_assets(
            store, selection.source, "knowledge_evidence", members=set(amounts.groups), for_scope=True,
        )
    }
    keys = ("成交额币种", "成交额单位", "成交额依据")
    descriptions = {}
    cutoff = selection.cutoff or datetime.now(CN)
    for asset, frame in amounts:
        if asset not in assets:
            continue
        owner, ref, manifest = assets[asset]
        record_keys = tuple(f"{row.code}|{row.date}|amount_cny" for row in frame.itertuples())
        proofs = _proof_fields(
            owner, ref, manifest, "daily_bars", ("amount_cny",), purpose=selection.purpose, record_keys=record_keys
        )
        for index, row in frame.iterrows():
            observed = dict(row.to_dict(), source_ref=source_refs.at[index])
            candidates = _attested([observed], ("amount_cny",), proofs, None)
            coordinate = row["code"], row["date"], "amount_cny"
            proof = _resolve_group(
                [p for p in candidates.get(coordinate, ()) if _known(p["available_at"], cutoff)],
                quote_field="amount_cny",
            )
            if not proof:
                continue
            if proof.get("_conflicts"):
                descriptions[index] = ("待核对", "待核对", "原件冲突")
            elif proof.get("matched"):
                reference = proof["evidence_ref"]
                if pd.isna(row["source_ref"]) and reference == observed["source_ref"]:
                    reference = "已核对获准金额凭据"
                descriptions[index] = (*_amount_basis(proof.get("currency"), proof.get("unit")), reference)
    values = [
        descriptions.get(i, ("未知", "未知", "缺少匹配的金额原件"))
        if pd.notna(rows.at[i, "amount_cny"]) else ("", "", "")
        for i in rows.index
    ]
    return pd.DataFrame(values, columns=keys, index=rows.index)


def _switch(page):
    st.session_state["next_page"] = page


def open_factor_evidence(
    attempt_id: str, *, row_index=None, gap_index=None, part="current", trigger=None, trigger_text=None,
) -> None:
    if (row_index is None) == (gap_index is None):
        raise ValueError("证据定位需要恰好一个行或缺口索引")
    if part not in ("current", "reference"):
        raise ValueError("证据定位只区分本期与最近可算")
    st.session_state["factor_evidence_location"] = (attempt_id, row_index, gap_index, part)
    # 显式查看的进入原因：只有本次跳转和证据页内重绘继续占用该定位。
    st.session_state["factor_evidence_view"] = True
    # 记录触发控件，返回时按原目录位置与触发控件恢复阅读位置。
    st.session_state["factor_return_trigger"] = (
        {"key": trigger, "text": trigger_text or ""} if trigger else None
    )
    _switch("数据")


def clear_evidence_location():
    """侧栏离开或普通进入数据页：只清理本次定位与专用焦点，不动草稿与尝试。"""
    state = st.session_state
    for key in ("factor_browser_selection", "daily_input_selection"):
        if getattr(state.get(key), "cutoff", None) is not None:
            state.pop(key, None)
    for key in ("factor_evidence_location", "factor_evidence_view", "factor_return_trigger",
                "factor_browser_location", "factor_browser_daily_source", "factor_browser_cutoff"):
        state.pop(key, None)


def _return_to_draft():
    state = st.session_state
    state.pop("factor_evidence_location", None)
    state.pop("factor_evidence_view", None)
    state["factor_return_focus"] = state.pop("factor_return_trigger", None)
    state["factor_restore_draft"] = True
    _switch("因子库")


def _browse_regular_data(*, factor_inputs=False, location=None):
    """证据不可定位或用户不想继续查看时，转入常规数据查询。"""
    clear_evidence_location()
    if factor_inputs:
        st.session_state["factor_data_mode"] = "因子输入"
    if location is not None:
        st.session_state.update(
            factor_browser_location=location,
            factor_data_input_kind="按日数据" if isinstance(location.source, DailyRef) else "库或快照",
        )
    _switch("数据")


def _render_gap_detail(item, trial, reason):
    gap = item or {}
    subject = gap.get("subject") or trial.subjects
    if isinstance(subject, (list, tuple)):
        subject = "、".join(map(str, subject))
    period = gap.get("period")
    if isinstance(period, (list, tuple)):
        period = " 至 ".join(dict.fromkeys(map(str, period)))
    field = str(gap.get("field") or "").rsplit(".", 1)[-1]
    label = input_field_label(field)
    if not label or label.isascii():
        label = "本次试算所需资料"
    reason = gap.get("reason") or reason or "本次所选资料不足，无法得到该项读数。"
    if field == "calendar" and reason == "缺少当日交易日或窗口日历":
        reason = "本次数据版本缺少请求日或回看区间的交易日历记录，无法确定该用哪几天的行情。"

    st.markdown(f"**证券或对象**　{subject}")
    st.markdown(f"**缺口日期或期间**　{period or '待核对'}")
    st.markdown(f"**缺少或待核对的资料**　{label}")
    st.markdown(f"**为什么算不出**　{reason}")
    if isinstance(trial.source, TeachingSource):
        next_step = "返回试算配置，在「完整档案 · 公式与示例」核对样例包含的资料和日期。"
    elif item is None:
        next_step = "当前无法定位可查的资料。请返回试算配置，核对本次使用的对象与数据版本。"
    else:
        query = (
            "按证券所属市场核对交易日历是否覆盖缺口日期和计算所需的回看区间。"
            if field == "calendar"
            else f"按上面的对象和日期或报告期核对{label}。"
        )
        next_step = f"点击「去因子输入查询」，用本次试算的版本和缺口日期直接查询「数据 → 因子输入」。{query}"
    st.markdown(f"**下一步去哪查**　{next_step}")


def _gap_browser_location(trial, gap, access):
    if isinstance(trial.source, TeachingSource) or gap is None:
        return None
    subjects = gap.get("subject") or trial.subjects
    if isinstance(subjects, str):
        subjects = subjects.replace(",", " ").replace("、", " ").split()
    markets = {calendar_market(code) for code in subjects}
    market = next(iter(markets)) if len(markets) == 1 else None
    period = gap.get("period")
    parts = period if isinstance(period, (list, tuple)) else (period,)
    days = sorted(date.fromisoformat(day) for bound in parts if (day := period_day(bound)))
    raw_field = str(gap.get("field") or "").split(".")
    table = next((part for part in raw_field if part in TABLE_SCHEMAS), None)
    if table is None:
        # An index can be the actual price provider even when the formula requests daily quotes.
        assets = {
            (entry.get("source_root"), entry.get("snapshot_id"), entry.get("product_id"))
            for entry in gap.get("evidence") or () if isinstance(entry, dict)
        }
        origins = {item["table"] for item in access if item.get("table") in TABLE_SCHEMAS
                   and (item.get("root"), item.get("id"), item.get("product")) in assets}
        table = next(iter(origins)) if len(origins) == 1 else None
    if table is None:
        field = raw_field[-1]
        names = {field, "close_raw"} if field == "close" else {field}
        matches = [name for name, required in get_factor(trial.factor_id).fields.items()
                   if name in TABLE_SCHEMAS and names.intersection(required)]
        table = matches[0] if len(matches) == 1 else None
    return InputBrowserLocation(
        trial.source, table, tuple(subjects), (days[0], days[-1]) if days else (), market or "",
        trial.cutoff, trial.archive_replay,
    )


def render_factor_data(store, *, browser_location=None):
    state = st.session_state
    if location := state.get("factor_evidence_location"):
        attempt_id, row_index, gap_index, *rest = location
        part = rest[0] if rest else "current"
        if part not in ("current", "reference"):
            st.warning("证据定位的部分标识无效，已按本期读取。")
            part = "current"
        attempt = state.get("factor_attempts", {}).get(attempt_id)
        st.subheader("本次试算的输入")
        left, right = st.columns(2)
        left.button("返回试算配置", key="factor_return_to_draft", on_click=_return_to_draft)
        is_gap = gap_index is not None
        if not is_gap:
            right.button("进入常规查询", key="factor_evidence_browse", on_click=_browse_regular_data)
        if attempt is None or attempt.result is None:
            st.warning("当前会话无法定位该次计算。")
            return True
        trial, result = attempt.trial, attempt.result
        label = "本期"
        if part == "reference":
            label = "最近可算"
            if attempt.reference is None:
                st.warning("该次计算没有最近可算读数。")
                return True
            trial, result = attempt.reference
        requested = trial.trade_date
        trial = trial.for_result(result)
        dates = f"请求日 {requested}"
        if requested != trial.trade_date:
            dates += f" · 实际计算日 {trial.trade_date}"
        cutoff = trial.cutoff.astimezone(CN)
        st.caption(
            f"{label} · {get_factor(trial.factor_id).name} · {dates} · "
            f"信息截止 {cutoff:%Y-%m-%d %H:%M:%S}（北京时间） · 数据版本 {result.source['id']}"
        )
        try:
            live_store = store.current_daily_permissions()
            detail = visible_evidence(live_store, trial, result, row_index=row_index, gap_index=gap_index)
            download = visible_evidence(
                live_store, trial, result, row_index=row_index, gap_index=gap_index, operation="download"
            )
        except SnapshotTamperedError:
            st.warning("试算所用的固定发布与原登记不一致，已停止展示和下载。"
                       "请恢复原件后刷新，或返回试算配置更换版本。")
        except (ValueError, OSError, KeyError, TypeError):
            st.warning("当前无法核对该证据的位置或读取许可。请恢复原件后刷新，或返回试算配置更换版本。")
        else:
            item = detail.get("item")
            if is_gap:
                target = _gap_browser_location(trial, item, result._access)
                if target:
                    right.button(
                        "去因子输入查询", key="factor_evidence_browse", on_click=_browse_regular_data,
                        kwargs={"factor_inputs": True, "location": target},
                    )
                _render_gap_detail(item, trial, detail["reason"])
                if item is not None:
                    with st.expander("原始明细（JSON）"):
                        st.json(item)
            else:
                if item is not None:
                    st.json(item)
                if detail["reason"]:
                    st.info(detail["reason"])
            if download["permitted"]:
                def download_evidence():
                    current = visible_evidence(
                        store, trial, result, row_index=row_index, gap_index=gap_index, operation="download",
                    )
                    if not current["permitted"]:
                        raise PermissionError(current["reason"])
                    return json.dumps(current["item"], ensure_ascii=False, default=str).encode("utf-8")

                st.download_button(
                    "下载该项获准证据",
                    download_evidence,
                    file_name=f"{attempt_id}-{part}-{trial.trade_date}-evidence.json",
                    mime="application/json",
                )
            elif download["reason"]:
                st.caption(download["reason"])
        return True
    incoming = render_input_browser(
        store,
        describe_amounts=lambda selection, rows, refs: _describe_amounts(store, selection, rows, refs),
        registration_scope=paid_registration_scope,
        scopes_for=lambda selection: _scopes(store, selection),
        evidence_reader=lambda selection, scopes: _trial_records(store, selection, scopes),
        field_label=input_field_label,
        location=browser_location,
        lookup_for=lambda source, day, name, cutoff: object_candidates(
            DataStore(store.root), source, day, "factor_calculation", name, cutoff=cutoff,
        ),
    )
    if incoming:
        state["factor_browse_incoming"] = incoming
        state["factor_restore_draft"] = True
        state["next_page"] = "因子库"
        st.rerun()
    return False


def object_candidates(store, source, day, purpose, needle, *, cutoff=None):
    from hetu_data.browse import IDENTITY_NAME_TABLES, BrowseSelection, lookup_objects

    scopes = []
    for table in IDENTITY_NAME_TABLES:
        for owner, ref, manifest in selected_snapshot_assets(store, source, table, for_scope=True):
            for product in sorted(_table_products(manifest, table)):
                scope = product_scope(
                    owner,
                    ref,
                    manifest,
                    table=table,
                    product_id=product,
                    purpose=purpose,
                    subjects=(),
                    start=day,
                    end=day,
                    fields=TABLE_SCHEMAS[table]["columns"],
                )
                scopes.append(
                    dict(
                        scope,
                        root=str(owner.root.resolve()),
                        snapshot_id=ref.snapshot_id,
                        table=table,
                        product_id=product,
                    )
                )
    selection = BrowseSelection(source, purpose, "object_lookup", (), (), day, day, cutoff=cutoff)
    return lookup_objects(store, selection, scopes=scopes, needle=needle)
