"""Read the factor catalog and run a selected factor without a research job."""

import copy
import inspect
import json
import logging
import math
import os
import re
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from contextlib import nullcontext
from dataclasses import asdict, replace
from datetime import date, datetime, timedelta
from functools import cache
from html import escape
from importlib.resources import files
from pathlib import Path
from threading import Event

import streamlit as st
from hetu_data.daily_read import pin_daily, read_daily_facts, validate_ref
from hetu_data.daily_store import daily_state, listed_tables
from hetu_data.library import library_index_dir, library_read_scope, list_libraries
from hetu_data.models import DailyRef, LibraryRef, SnapshotRef
from hetu_data.store import SnapshotTamperedError

from hetu_quant.data import DataStore
from hetu_quant.factors import FactorRequest, TeachingSource, close_cutoff, compute_factor, list_factors
from hetu_quant.factors.archive_inputs import (
    archive_date_index,
    archive_identity,
    archive_identity_all,
    archive_latest_day,
    archive_supports,
    select_archive_source,
)
from hetu_quant.factors.catalog import get_factor
from hetu_quant.factors.core import CN, parameter_descriptions, validate_parameter_numbers
from hetu_quant.factors.prices import momentum_window
from hetu_quant.factors.selftest import read_selftest, replay_request, replay_selftest
from hetu_quant.factors.sources import (
    MOMENTUM_PRICE_FACTORS,
    _permitted_products,
    _public_instant,
    _supplementary,
    factor_assets,
    read_calendar_product,
    select_versions,
    teaching_document,
)
from hetu_quant.factors.workbench import build_trial
from hetu_quant.factors.workbench_inputs import preview_inputs, preview_session
from hetu_quant.factors.workbench_reference import latest_reading
from hetu_quant.factors.workbench_selection import (
    _closed_days,
    _daily_rows,
    _index_rows,
    _row_provable,
    match_objects,
    published_sources,
    resolve_defaults,
    sector_proxy_at,
    sector_proxy_versions,
    sources_with_factor_access,
)
from hetu_quant.ui.factor_attempts import SessionRuns
from hetu_quant.ui.factor_result_view import render_attempt, render_result
from hetu_quant.ui.factor_summaries import FACTOR_EXPLANATIONS
from hetu_quant.ui.submission import bind_click, take_click

_RESEARCH_TOPICS = (
    "未来收益标签、分组收益、IC、RankIC 和成本后收益归入后续效果验证",
    "实际成交参与率、组合换手、交易费用、组合优化和实盘委托归入执行或策略研究",
    "线性模型、排序模型、树模型及监督训练归入后续建模研究",
)
_STATES = {"passed": "通过", "failed": "失败", "untested": "未测"}


_ROLE_PARAMETERS = ("benchmark", "group", "market", "event_id")
_POSITION_KEYS = (
    "factor_catalog_page", "factor_search", "factor_category", "factor_subject_kind",
    "factor_output_kind", "factor_id", "factor_archived_attempt",
)
_FULL_CODE = re.compile(r"[0-9A-Za-z]{1,16}\.(?:SH|SZ|BJ)")
_DATED_SNAPSHOT = re.compile(r"(?:imp|prep)-(\d{8}T\d{6})-[0-9a-f]{8}")
_BACKGROUND_LIBRARY_BYTES = 64 * 1024 * 1024
_DATA_READ_ERRORS = (ValueError, OSError, SnapshotTamperedError)
_FINDING_INPUT = "正在查找本次试算可用的数据。"
_NO_VERSION_INPUT = "所选版本没有可用于本次试算的数据。"
CATALOG_PAGE_SIZE = 8
DEFAULT_FACTOR_ID = "up_amount_share"


def workbench_now():
    """页面边界的带时区北京时间；阶段 05 可在服务进程替换，签名不带参数。"""
    return datetime.now(CN)


def _source_key(ref):
    if isinstance(ref, DailyRef):
        return "按日数据"
    return getattr(ref, "library_id", None) or getattr(ref, "snapshot_id", "")


def _daily_ref(store):
    """已确认的按日引用；只在初选或用户明确换版时更新，重绘不得静默换版。"""
    state = st.session_state
    if daily_state(store) is None:
        return None
    confirmed = state.get("factor_daily_ref")
    if confirmed is None:
        confirmed = pin_daily(store)
        state["factor_daily_ref"] = confirmed
    return confirmed


def _source_choices(store):
    libraries = list_libraries(store, on_unreadable=lambda name, error: None, product_labels=True)
    sources = {_source_key(ref): ref for ref in published_sources(store, libraries=libraries)}
    ref = _daily_ref(store)
    if ref is not None:
        sources["按日数据"] = ref
    published = {item["library_id"]: _public_instant(item["created_at"]) for item in libraries}
    labels = {key: _source_label(ref, published) for key, ref in sources.items()}
    counts = Counter(labels.values())
    occurrences = Counter()
    for key, label in labels.items():
        if counts[label] > 1:
            occurrences[label] += 1
            labels[key] = f"{label} · 第 {occurrences[label]} 份"
    archive_versions = {
        item["library_id"] for item in libraries
        if {"ts_a_daily", "ts_a_daily_day"}.intersection(item["product_ids"])
    }
    return sources, labels, published, archive_versions


def _daily_root_label(ref):
    """按日引用的根身份短标识：不同数据根可能重号，序号旁须能区分位置。"""
    return f"根 {ref.root_id[:8]}"


def _source_label(ref, published):
    if isinstance(ref, DailyRef):
        return "按日数据"
    if isinstance(ref, LibraryRef):
        stamp = published.get(ref.library_id)
        return f"{stamp.astimezone(CN):%Y-%m-%d %H:%M:%S} · 数据合集" if stamp else "日期待证 · 数据合集"
    # 标准快照编号的时分秒是本地入库时间（北京时间），不需要打开快照清单。
    if match := _DATED_SNAPSHOT.fullmatch(ref.snapshot_id):
        try:
            stamp = datetime.strptime(match[1], "%Y%m%dT%H%M%S")
        except ValueError:
            pass
        else:
            return f"{stamp:%Y-%m-%d %H:%M:%S} · 独立快照"
    return "日期待证 · 独立快照"


def _needs_source_access_check(store, sources):
    if len(sources) > 128:
        return True
    for source in sources:
        if isinstance(source, LibraryRef):
            try:
                path = store.root / "libraries" / source.library_id / "manifest.json"
                if path.stat().st_size >= _BACKGROUND_LIBRARY_BYTES:
                    return True
            except OSError:
                continue
    return False


def _check_source_access(store, sources):
    state = st.session_state
    previous = state.get("factor_source_access")
    if previous is not None and not previous[1].done():
        if previous[0] != sources:
            previous[2].set()
        return previous[1]
    if previous is not None and previous[0] == sources and not previous[2].is_set():
        return previous[1]
    # Keep a single read-only check in flight per session. This is independent of
    # explicit trial attempts and does not load or compute any factor values.
    cancelled = Event()
    with_nonblocking = ThreadPoolExecutor(max_workers=1, thread_name_prefix="hetu-source")
    try:
        # Only pass the directory across threads. Each worker owns its read and permission checks.
        check = library_read_scope(index_dir=library_index_dir())(sources_with_factor_access)
        future = with_nonblocking.submit(check, store, sources, cancelled=cancelled.is_set)
    finally:
        with_nonblocking.shutdown(wait=False)
    state["factor_source_access"] = (sources, future, cancelled)
    return future


@st.fragment(run_every=0.5)
def _render_source_check(future):
    if future.done():
        st.rerun()
    st.info(_FINDING_INPUT)


def _archive_select_observation(store, candidates, factor_id, subjects, now, *, manual_day=None, parameters=None):
    """Resolve the best archive library and observation date without blocking on large manifests."""
    if not candidates:
        return None, None, None, None, None
    if len(candidates) == 1 and manual_day is None:
        key, source, cutoff = candidates[0]
        day, future = _archive_observation(store, source, factor_id, subjects, cutoff, now)
        return key, source, cutoff, day, future
    ordered = tuple(sorted(candidates, key=lambda item: item[2], reverse=True))
    needs_async = any(_needs_source_access_check(store, (source,)) for _, source, _ in ordered)
    if needs_async:
        state = st.session_state
        stamps = []
        for _, source, _ in ordered:
            try:
                st_info = (store.root / "libraries" / source.library_id / "manifest.json").stat()
                stamps.append((source.library_id, st_info.st_dev, st_info.st_ino, st_info.st_size, st_info.st_mtime_ns))
            except OSError:
                stamps.append((source.library_id, None))
        cache_key = (
            tuple((key, source, cutoff) for key, source, cutoff in ordered),
            factor_id,
            tuple(subjects),
            manual_day,
            json.dumps(parameters or {}, sort_keys=True),
            tuple(stamps),
        )
        previous = state.get("factor_archive_selection")
        if previous and not previous[1].done():
            return None, None, None, None, previous[1]
        if not previous or previous[0] != cache_key:
            pool = ThreadPoolExecutor(max_workers=1, thread_name_prefix="hetu-archive-select")
            try:
                run_select = library_read_scope(index_dir=library_index_dir())(select_archive_source)
                future = pool.submit(
                    run_select, store, ordered, factor_id, subjects, now,
                    manual_day=manual_day, parameters=parameters,
                )
            finally:
                pool.shutdown(wait=False)
            state["factor_archive_selection"] = (cache_key, future)
            return None, None, None, None, future
        try:
            chosen_key, chosen_ref, chosen_cutoff, chosen_day = previous[1].result()
        except _DATA_READ_ERRORS:
            state.pop("factor_archive_selection", None)
            raise
        return chosen_key, chosen_ref, chosen_cutoff, chosen_day, None
    chosen_key, chosen_ref, chosen_cutoff, chosen_day = select_archive_source(
        store, ordered, factor_id, subjects, now, manual_day=manual_day, parameters=parameters,
    )
    return chosen_key, chosen_ref, chosen_cutoff, chosen_day, None


def _archive_observation(store, source, factor_id, subjects, cutoff, now):
    """Parse a large index off the UI thread; recheck grants and rows on every render."""
    limit = min(now, cutoff).astimezone(CN)
    end = limit.date()
    if limit < close_cutoff(end):
        end -= timedelta(days=1)
    index = None
    if _needs_source_access_check(store, (source,)):
        state = st.session_state
        stamp = (store.root / "libraries" / source.library_id / "manifest.json").stat()
        key = (source, subjects, end, stamp.st_dev, stamp.st_ino, stamp.st_size, stamp.st_mtime_ns, stamp.st_ctime_ns)
        previous = state.get("factor_archive_index")
        if previous and not previous[1].done():
            return None, previous[1]
        if not previous or previous[0] != key:
            pool = ThreadPoolExecutor(max_workers=1, thread_name_prefix="hetu-archive-index")
            try:
                read_index = library_read_scope(index_dir=library_index_dir())(archive_date_index)
                future = pool.submit(read_index, store, source, subjects, end)
            finally:
                pool.shutdown(wait=False)
            state["factor_archive_index"] = (key, future)
            return None, future
        try:
            index = previous[1].result()
        except _DATA_READ_ERRORS:
            state.pop("factor_archive_index", None)
            raise
    request = FactorRequest(factor_id, subjects, end, cutoff, {}, archive_replay=True)
    return archive_latest_day(store, source, request, index=index), None


def _request_kind(definition):
    """请求日对应的业务类型：行情、估值、财报、事项或一般资料。"""
    fields = definition.fields
    if "daily_bars" in fields or "index_bars" in fields:
        return "行情"
    if "market_cap" in fields:
        return "估值"
    if "financial_reports" in fields:
        return "财报"
    if "events" in fields:
        return "事项"
    return "资料"


def _request_availability(selection, day):
    """计算前的资料核对状态；只说明缺行、有行缺字段、受限或待算，不宣称已使用请求日。"""
    if selection is None:
        return "待计算核对"
    reasons = [str(gap.get("reason") or "") for gap in selection.gaps]
    same_day = [reason for reason in reasons if str(day) in reason] or reasons
    if any("缺获准行情行" in reason for reason in same_day):
        return "缺获准行情行"
    if any("缺获准市值行" in reason for reason in same_day):
        return "缺获准市值行"
    if any("缺收盘价" in reason for reason in same_day):
        return "有行情行，缺 close_raw"
    if any("缺总市值" in reason for reason in same_day):
        return "有市值行，缺 market_cap_cny"
    if any("未获准" in reason or "受限" in reason for reason in same_day):
        return "所需资料受限"
    if any(gap.get("conflict") for gap in selection.gaps):
        return "原件冲突，请手选来源"
    if selection.day is None and any(gap.get("field") == "calendar" for gap in selection.gaps):
        return "交易日历待证"
    return "待计算核对"


def _catalog_description(item):
    return FACTOR_EXPLANATIONS[item.factor_id][0]


def _clear_filters():
    st.session_state.update(
        factor_search="", factor_category="全部", factor_subject_kind="全部", factor_output_kind="全部"
    )


def _catalog_page_count(total):
    return max(1, (total + CATALOG_PAGE_SIZE - 1) // CATALOG_PAGE_SIZE)


def _catalog_page(matches, current):
    """同一批有序标识决定计数、分页与选中；翻页只改页码，不改选中项。"""
    pages = _catalog_page_count(len(matches))
    target = matches.index(current) // CATALOG_PAGE_SIZE + 1 if current in matches else 1
    signature = (
        current,
        st.session_state.get("factor_search", ""),
        st.session_state.get("factor_category", "全部"),
        st.session_state.get("factor_subject_kind", "全部"),
        st.session_state.get("factor_output_kind", "全部"),
    )
    if st.session_state.get("factor_catalog_signature") != signature:
        st.session_state["factor_catalog_signature"] = signature
        st.session_state["factor_catalog_page"] = target
    page = int(st.session_state.get("factor_catalog_page") or target)
    page = min(max(page, 1), pages)
    st.session_state["factor_catalog_page"] = page
    return page


def _pick_catalog_factor(factor_id, page):
    st.session_state["factor_id"] = factor_id
    st.session_state["factor_catalog_page"] = page
    st.session_state["factor_directory_open"] = False
    # 窄屏选中后定位简介；非窄屏由前端钩子自行跳过。
    st.session_state["factor_scroll_target"] = "intro"


def _turn_catalog_page(delta):
    page = int(st.session_state.get("factor_catalog_page") or 1)
    st.session_state["factor_catalog_page"] = max(1, page + delta)


def _catalog():
    definitions = list_factors()
    search = st.text_input(
        "搜索因子",
        placeholder="输入因子名称或关键词，如价格动量、换手率",
        help="按名称、别名、标识或既有调研章节搜索。",
        key="factor_search",
    ).strip().casefold()
    with st.expander("筛选", key="factor_filters"):
        categories = sorted({d.category for d in definitions})
        category = st.selectbox("类别", ["全部", *categories], key="factor_category")
        kinds = sorted({kind for d in definitions for kind in d.subject_kind})
        kind = st.selectbox("适用对象", ["全部", *kinds], key="factor_subject_kind")
        shape = st.selectbox(
            "结果形态",
            ["全部", *sorted({item.output_shape for item in definitions}), "带日期序列"],
            key="factor_output_kind",
        )
    matches = []
    for item in definitions:
        searchable = " ".join((item.name, item.factor_id, item.chapters, *item.aliases, *item.subject_kind)).casefold()
        if (
            all(token in searchable for token in search.split())
            and (category == "全部" or item.category == category)
            and (kind == "全部" or kind in item.subject_kind)
            and (shape == "全部" or shape == item.output_shape or (shape == "带日期序列" and item.has_dated_series))
        ):
            matches.append(item.factor_id)
    current = st.session_state.get("factor_id")
    if matches and (current is None or (current not in matches and len(matches) == 1)):
        # 唯一命中直接选中该项；首次打开沿用默认因子。
        current = DEFAULT_FACTOR_ID if DEFAULT_FACTOR_ID in matches else matches[0]
        st.session_state["factor_id"] = current
    page = _catalog_page(matches, current) if matches else 1
    pages = _catalog_page_count(len(matches)) if matches else 1
    start = (page - 1) * CATALOG_PAGE_SIZE
    page_ids = matches[start:start + CATALOG_PAGE_SIZE]
    with st.container(key="factor_matches", horizontal=True, vertical_alignment="center"):
        if matches:
            st.caption(f"第 {start + 1}–{start + len(page_ids)} 项，共 {len(matches)} 项")
        else:
            st.caption("找到 0 个因子")
        st.button("清除筛选", key="factor_clear_filters", type="tertiary", on_click=_clear_filters)
    if not matches:
        st.info("没有匹配的计算项。")
        with st.expander("调研条目去向"):
            st.markdown("\n".join(f"- {topic}" for topic in _RESEARCH_TOPICS))
        return None
    if current not in matches:
        # 原选中项被排除时保留其草稿，但不允许按旧因子运行。
        st.info("当前因子已被筛选条件排除，请从下方名单点选。")
    with st.container(key="factor_catalog_entries"):
        for factor_id in page_ids:
            item = get_factor(factor_id)
            selected = factor_id == current
            st.button(
                f"**{item.name}**" if selected else item.name,
                key=f"factor_catalog_choice_{factor_id}",
                type="primary" if selected else "tertiary",
                width="stretch",
                help=_catalog_description(item),
                on_click=_pick_catalog_factor, args=(factor_id, page),
            )
    with st.container(key="factor_catalog_pager", horizontal=True, vertical_alignment="center"):
        st.button(
            "上一页", key="factor_catalog_prev", disabled=page <= 1,
            on_click=_turn_catalog_page, args=(-1,),
        )
        st.caption(f"第 {page} / {pages} 页")
        st.button(
            "下一页", key="factor_catalog_next", disabled=page >= pages,
            on_click=_turn_catalog_page, args=(1,),
        )
    return get_factor(current) if current in matches else None


def _dump(value):
    return json.dumps(value, ensure_ascii=False, indent=2)


def _touch(factor_id):
    st.session_state[f"factor_draft_touched_{factor_id}"] = True


def _parameter_updates(raw):
    updates = json.loads(raw or "")
    if not isinstance(updates, dict):
        raise ValueError("计算参数须为 JSON 对象")
    validate_parameter_numbers(updates)
    return updates


def _set_parameter(raw_key, path, widget_key, factor_id):
    state = st.session_state
    if widget_key not in state:
        return
    try:
        updates = _parameter_updates(state.get(raw_key))
    except ValueError:
        # 同轮高级编辑可能尚未解析成功，保留原文供用户修正。
        return
    parameters = {**copy.deepcopy(get_factor(factor_id).defaults), **updates}
    target = parameters
    for key in path[:-1]:
        target = target.get(key)
        if not isinstance(target, dict):
            return
    if len(path) > 1 and path[-1] not in target:
        return
    value = state[widget_key]
    target[path[-1]] = value
    if len(path) == 1 and path[0] in _ROLE_PARAMETERS:
        roles = dict(state.get(f"factor_bound_roles_{factor_id}") or {})
        roles[path[0]] = value
        state[f"factor_bound_roles_{factor_id}"] = roles
    _touch(factor_id)
    if factor_id == "robust_cross_section_z" and path == ("mode",) and parameters["component"] == "traded_amount":
        nested = parameters.get("component_parameters", {})
        if isinstance(nested, dict):
            parameters["component_parameters"] = {
                **get_factor("traded_amount").defaults, **nested, "mode": parameters["mode"],
            }
    state[raw_key] = _dump(parameters)


def _parameter_label(spec):
    label, unit = spec["label"], spec["unit"]
    return label + (f"（{unit}）" if unit and unit not in label else "")


def _parameter_control(raw_key, path, value, label, *, factor_id, choices=(), minimum=None, help_text=None,
                       disabled=False):
    widget_key = f"{raw_key.replace('factor_parameters_', 'factor_param_').split('_默认')[0]}_{'.'.join(path)}"
    st.session_state[widget_key] = value
    options = dict(
        key=widget_key, on_change=_set_parameter, args=(raw_key, path, widget_key, factor_id), help=help_text,
        disabled=disabled,
    )
    if choices and value in choices:
        st.selectbox(label, choices, **options)
    elif type(value) is bool:
        st.checkbox(label, **options)
    elif type(value) in (int, float):
        lower = type(value)(minimum) if minimum is not None else None
        if type(value) is int and abs(value) > 2**53 - 1:
            # 浏览器数字控件不能无损表示此整数。保留 JSON 原文，普通控件仍允许直接纠正。
            st.session_state[widget_key] = None
            options.update(value=None, step=1, placeholder="超出控件范围，请重新输入")
        elif type(value) is int and lower is None and len(path) > 1:
            # Without a bound or step, Streamlit uses a float widget even for an integer draft.
            options["step"] = 1
        elif type(value) is float and path[-1] == "epsilon":
            options.update(format="%.12g", step=0.001)
        st.number_input(label, min_value=lower, **options)
    elif isinstance(value, str):
        st.text_input(label, **options)


def _role_names(definition):
    descriptions = parameter_descriptions(definition)
    names = set(definition.defaults)
    for preset in definition.presets.values():
        names.update(preset)
    for key in _ROLE_PARAMETERS:
        if key in descriptions and key != "benchmark":
            names.add(key)
    return tuple(key for key in _ROLE_PARAMETERS if key in names)


def _project_roles(definition, raw_key):
    """把已确认的角色写回当前预设的参数，切换预设或恢复默认都不丢绑定。"""
    factor_id = definition.factor_id
    preset = raw_key.rsplit("_", 1)[-1]
    try:
        parameters = _parameter_updates(st.session_state.get(raw_key, _dump(definition.presets.get(preset, {}))))
    except ValueError:
        return
    roles = st.session_state.get(f"factor_bound_roles_{factor_id}") or {}
    for key in _role_names(definition):
        if key in roles:
            parameters[key] = roles[key]
    st.session_state[raw_key] = _dump(parameters)
    if "benchmark" in parameters:
        st.session_state[f"factor_imported_benchmark_{factor_id}"] = parameters["benchmark"]


def _load_sample(factor_id, sample):
    st.session_state.pop(f"factor_browse_context_{factor_id}", None)
    definition = get_factor(factor_id)
    st.session_state.update(
        {
            f"factor_source_{factor_id}": "教学样例",
            f"factor_source_manual_{factor_id}": True,
            f"factor_teaching_loaded_{factor_id}": True,
            f"factor_date_{factor_id}": date.fromisoformat(sample["trade_date"]),
            f"factor_date_manual_{factor_id}": True,
            f"factor_cutoff_{factor_id}": close_cutoff(date.fromisoformat(sample["trade_date"])).time(),
            f"factor_cutoff_manual_{factor_id}": True,
            f"factor_subjects_{factor_id}": " ".join(sample["subjects"]),
            f"factor_preset_{factor_id}": "默认",
        }
    )
    roles = {key: definition.defaults.get(key, "") for key in _role_names(definition)}
    st.session_state[f"factor_bound_roles_{factor_id}"] = roles
    if "benchmark" in roles:
        st.session_state[f"factor_imported_benchmark_{factor_id}"] = roles["benchmark"]
    st.session_state[f"factor_parameters_{factor_id}_默认"] = _dump(definition.defaults)
    for index, code in enumerate(sample["subjects"]):
        st.session_state[f"factor_role_{factor_id}_{index}"] = code
    _touch(factor_id)


def _example_flag(factor_id):
    return f"factor_example_open_{factor_id}"


def _example_snapshot_key(factor_id):
    return f"factor_example_snapshot_{factor_id}"


def _example_open(factor_id):
    return bool(st.session_state.get(_example_flag(factor_id)))


def _drop_example(factor_id, *, restore):
    """离开示例上下文；restore 为真时恢复进入示例前的研究草稿。"""
    state = st.session_state
    if not _example_open(factor_id):
        return
    snapshot = state.pop(_example_snapshot_key(factor_id), None)
    if restore:
        for key in list(state):
            if key.startswith(f"factor_parameters_{factor_id}_") or key.startswith(f"factor_param_{factor_id}_"):
                state.pop(key, None)
        for key in _draft_keys(factor_id):
            state.pop(key, None)
        if snapshot is not None:
            state.update(snapshot["keys"])
            if snapshot.get("touched") is None:
                state.pop(f"factor_draft_touched_{factor_id}", None)
            else:
                state[f"factor_draft_touched_{factor_id}"] = snapshot["touched"]
            if snapshot.get("last") is None:
                state.pop("factor_last_conditions", None)
            else:
                state["factor_last_conditions"] = snapshot["last"]
        if snapshot is not None:
            incoming = snapshot.get("incoming_codes")
            if incoming:
                state[f"factor_incoming_codes_{factor_id}"] = tuple(incoming)
            else:
                state.pop(f"factor_incoming_codes_{factor_id}", None)
    state[_example_flag(factor_id)] = False
    state[f"factor_teaching_loaded_{factor_id}"] = False
    _clear_example_residue(factor_id)


def _open_example(definition, snapshot=None):
    """在独立教学上下文载入随包示例，不覆盖当前因子的研究草稿。"""
    factor_id = definition.factor_id
    state = st.session_state
    if not _example_open(factor_id):
        if snapshot is None:
            snapshot = {
                "keys": _capture_draft(factor_id),
                "touched": state.get(f"factor_draft_touched_{factor_id}"),
                "last": state.get("factor_last_conditions"),
            }
        if not snapshot.get("incoming_codes"):
            # 数据页带入的已确认对象随研究草稿一起跨示例保存。
            current_codes = state.get(f"factor_incoming_codes_{factor_id}")
            if current_codes:
                snapshot = {**snapshot, "incoming_codes": current_codes}
        state[_example_snapshot_key(factor_id)] = snapshot
        state[_example_flag(factor_id)] = True
        for key in list(state):
            if key.startswith(f"factor_parameters_{factor_id}_") or key.startswith(f"factor_param_{factor_id}_"):
                state.pop(key, None)
    _load_sample(factor_id, teaching_document(TeachingSource(definition.example_id)))


def _close_example(definition):
    _drop_example(definition.factor_id, restore=True)


def _close_other_examples(keep):
    opened = [
        key for key, value in st.session_state.items()
        if value and key.startswith("factor_example_open_")
    ]
    for key in opened:
        factor_id = key[len("factor_example_open_"):]
        if factor_id != keep:
            _drop_example(factor_id, restore=True)


def _set_benchmark(definition, benchmark):
    factor_id = definition.factor_id
    preset = st.session_state.get(f"factor_preset_{factor_id}", "默认")
    key = f"factor_parameters_{factor_id}_{preset}"
    if key not in st.session_state:
        local = st.session_state.get(f"factor_source_{factor_id}") != "教学样例"
        roles = st.session_state.get(f"factor_bound_roles_{factor_id}") or {}
        st.session_state[key] = _dump(_initial_parameters(definition, preset, local=local, roles=roles))
    try:
        parameters = json.loads(st.session_state.get(key, _dump(definition.presets[preset])))
    except ValueError:
        return
    if isinstance(parameters, dict):
        st.session_state[key] = _dump(dict(parameters, benchmark=benchmark.strip()))
    roles = dict(st.session_state.get(f"factor_bound_roles_{factor_id}") or {})
    roles["benchmark"] = benchmark.strip()
    st.session_state[f"factor_bound_roles_{factor_id}"] = roles
    _touch(factor_id)


def _set_default(definition):
    factor_id = definition.factor_id
    st.session_state[f"factor_preset_{factor_id}"] = "默认"
    defaults = dict(definition.defaults)
    roles = st.session_state.get(f"factor_bound_roles_{factor_id}") or {}
    for key in _role_names(definition):
        defaults[key] = roles.get(key, "" if st.session_state.get(f"factor_source_{factor_id}") != "教学样例" else
                                  definition.defaults.get(key, ""))
    st.session_state[f"factor_parameters_{factor_id}_默认"] = _dump(defaults)
    if "benchmark" in defaults:
        st.session_state[f"factor_imported_benchmark_{factor_id}"] = defaults["benchmark"]
    _touch(factor_id)


def _benchmark_changed(definition):
    _set_benchmark(definition, st.session_state.get(f"factor_imported_benchmark_{definition.factor_id}", ""))


def _preset_changed(definition):
    factor_id = definition.factor_id
    preset = st.session_state.get(f"factor_preset_{factor_id}", "默认")
    raw_key = f"factor_parameters_{factor_id}_{preset}"
    roles = st.session_state.get(f"factor_bound_roles_{factor_id}") or {}
    if raw_key not in st.session_state:
        local = st.session_state.get(f"factor_source_{factor_id}") != "教学样例"
        st.session_state[raw_key] = _dump(_initial_parameters(definition, preset, local=local, roles=roles))
    else:
        _project_roles(definition, raw_key)
    if factor_id in MOMENTUM_PRICE_FACTORS:
        try:
            parameters = _parameter_updates(st.session_state.get(raw_key, "{}"))
        except ValueError:
            parameters = {}
        if parameters.get("months") and parameters.get("skip") != 0:
            st.session_state[raw_key] = _dump(dict(parameters, skip=0))
    _touch(factor_id)


def _advanced_changed(definition, raw_key):
    """高级 JSON 明确修改角色键时视为已确认绑定；自然月强制 skip=0。"""
    factor_id = definition.factor_id
    try:
        updates = _parameter_updates(st.session_state.get(raw_key))
    except ValueError:
        _touch(factor_id)
        return
    if factor_id in MOMENTUM_PRICE_FACTORS and updates.get("months"):
        updates["skip"] = 0
    roles = dict(st.session_state.get(f"factor_bound_roles_{factor_id}") or {})
    for key in _role_names(definition):
        # 非文本仅作为待修正的 JSON 草稿保留，不能覆盖上次绑定或随预设传给别的因子。
        if isinstance(updates.get(key), str):
            roles[key] = updates[key]
    st.session_state[f"factor_bound_roles_{factor_id}"] = roles
    if isinstance(updates.get("benchmark"), str):
        st.session_state[f"factor_imported_benchmark_{factor_id}"] = updates["benchmark"]
    st.session_state[raw_key] = _dump(updates)
    _touch(factor_id)


def _preview_days(store, source, day, cutoff, subjects, sample=None):
    """按单个实际取价标的核对截至该截止已知、不晚于观察日的开市记录。

    返回 (days, pending, error)；手选观察日不因尚未收盘而排除当天已证开市。
    """
    if source is None:
        return [], [], "没有可用来源"
    if not subjects:
        return [], [], "缺少观察对象"
    code = str(subjects[0])
    if isinstance(source, TeachingSource):
        rows = (sample or {}).get("tables", {}).get("calendar", ())
        days = sorted(
            str(row["date"]) for row in rows
            if row.get("is_trading_day") in (True, "True", "true", 1)
        )
        return days, [], None
    try:
        if isinstance(source, DailyRef):
            from hetu_quant.factors.sources import calendar_market

            rows = read_daily_facts(
                store, source, "calendar", codes=(), start=date.min, end=day,
                columns=("date", "is_trading_day"), purpose="factor_calculation", as_of=cutoff,
                calendar_market=calendar_market(code),
            )["rows"]
            days = sorted({str(item) for item in rows.loc[rows["is_trading_day"].eq(True), "date"]})
            return days, [], None
        closed, pending = _closed_days(store, source, cutoff, day, (code,), closed_only=False)
    except _DATA_READ_ERRORS as error:
        return [], [], f"无法读取有据交易日历：{error}"
    return sorted(closed.get(code, ())), pending, None


def _compute_trial(trial, root):
    request = replace(trial.request, use_previous_session=not isinstance(trial.source, TeachingSource))
    return compute_factor(DataStore(root), trial.source, request)


_BOUND_KEYS = "factor_bound_click_keys"


def _bind_click(key, displayed):
    """登记本会话绑定过的按钮键，并保存按钮渲染时传入的独立值；回调本身不计算。"""
    keys = set(st.session_state.get(_BOUND_KEYS) or ())
    keys.add(key)
    st.session_state[_BOUND_KEYS] = keys
    bind_click(key, displayed)


def _take_bound_clicks():
    """页面边界一次性取走全部绑定点击：按钮不再渲染时也不留可补交的残留值。"""
    taken = {}
    for key in tuple(st.session_state.get(_BOUND_KEYS) or ()):
        taken[key] = take_click(key)
    return taken


def _decline_daily_switch(sequence):
    """取消换版：只记录本次决定，不改变草稿与已确认序号。"""
    st.session_state["factor_daily_offer_declined"] = sequence


def _switch_daily_ref(ref):
    """明确改用新序号：只更新草稿并重查，不立即计算。"""
    st.session_state["factor_daily_ref"] = ref
    st.session_state.pop("factor_daily_offer_declined", None)


def _daily_version_offer(store, trial, container):
    """已确认序号旁并列可选新版：受影响对象、日期、所需字段及覆盖或待核项。"""
    source = trial.source
    if not isinstance(source, DailyRef):
        return
    try:
        newest = pin_daily(store)
    except (ValueError, OSError):
        return
    if newest.root_id != source.root_id or newest.sequence <= source.sequence:
        return
    factor_id = trial.factor_id
    with container:
        st.caption(
            f"按日数据已有新发布 · 本次仍用序号 {source.sequence}（{_daily_root_label(source)}）· "
            f"可改用序号 {newest.sequence}（{_daily_root_label(newest)}）"
        )
        try:
            preview = preview_inputs(store, replace(trial, source=newest))
        except _DATA_READ_ERRORS as error:
            st.caption(f"无法按原检查能力核对序号 {newest.sequence}：{error}")
        else:
            for check in preview.checks:
                period = " 至 ".join(str(check[key]) for key in ("start", "end") if check.get(key) is not None)
                st.caption(
                    f"序号 {newest.sequence} · {check['subject']} · {check['field']} · {period} · "
                    f"{check['state']} · {check['reason']}"
                )
        if st.session_state.get("factor_daily_offer_declined") == newest.sequence:
            st.caption(f"已取消换版，继续使用序号 {source.sequence}（{_daily_root_label(source)}）。")
        left, right = st.columns(2)
        left.button(
            "取消", key=f"factor_daily_cancel_{factor_id}",
            on_click=_decline_daily_switch, args=(newest.sequence,),
        )
        right.button(
            f"改用序号 {newest.sequence}", key=f"factor_daily_switch_{factor_id}",
            on_click=_switch_daily_ref, args=(newest,),
        )


def _run_controls(store, trial, can_submit, actions, bound=None, *, input_notice=None):
    state = st.session_state
    bound = bound or {}
    if "factor_runs" not in state:
        state["factor_runs"] = SessionRuns(state.setdefault("factor_attempts", {}))
    runs = state["factor_runs"]
    runs.collect()

    def submit(query):
        try:
            _check_example(query)
        except ValueError as error:
            st.error(str(error))
            return False
        if isinstance(query.source, DailyRef):
            try:
                validate_ref(store, query.source)
            except ValueError as error:
                st.error(f"已确认的按日发布不可用：{error}。本次未提交，可取消或重选。")
                return False
        try:
            permitted = preview_inputs(store, query).can_submit
        except _DATA_READ_ERRORS:
            permitted = False
        if not permitted:
            st.warning("当前许可或发布已变更，请检查所选输入。")
            return False
        root = store.root.resolve()
        registered = tuple(runs.attempts.values())

        @library_read_scope(index_dir=library_index_dir())
        def compute(frozen):
            result = _compute_trial(frozen, root)
            # 最近可算在同一次显式尝试内核算，不新增尝试；失败与重试仍走原请求。
            reference, note = latest_reading(
                store, frozen.for_result(result), result, registered=registered,
                compute=lambda candidate: _compute_trial(candidate, root),
            )
            return result, reference, note

        runs.start(query, compute)
        runs.collect()
        return True

    def failed_attempt(attempt, *, archived=False):
        query = attempt.trial
        st.error(attempt.error)
        if archived:
            st.json(dict(
                source=str(query.source), subjects=query.subjects, trade_date=str(query.trade_date),
                cutoff=query.cutoff.isoformat(), parameters=query.request.parameters,
            ), expanded=True)
        key = f"factor_retry_{attempt.id}" if archived else "factor_retry"
        disabled = runs.active_id is not None or (not archived and not can_submit)
        st.button("按原配置重试", key=key, disabled=disabled, on_click=_bind_click, args=(key, query))
        clicked = bound.get(key)
        if clicked is not None:
            if disabled:
                st.error("当前不能按原配置重试，本次未提交。")
            elif clicked != query:
                st.error("原配置记录已变化，本次未提交；请核对后重新点击。")
            elif submit(query):
                st.rerun()

    draft_factor = state.get("factor_draft_id")
    example_open = bool(draft_factor) and _example_open(draft_factor)
    compute_key = f"factor_compute_{draft_factor}_{'example' if example_open else 'research'}"
    compute_disabled = trial is None or not can_submit or runs.active_id is not None
    if trial is not None:
        _daily_version_offer(store, trial, actions)
    actions.container(key="factor_compute").button(
        "复算示例" if example_open else "计算因子",
        key=compute_key, type="primary", width="stretch", disabled=compute_disabled,
        on_click=_bind_click, args=(compute_key, trial),
    )
    bound_trial = bound.get(compute_key)
    if bound_trial is not None:
        # 点击后的重绘：先取走点击，再比对本次渲染的有效条件；不一致即丢弃本次动作。
        if trial is None or trial != bound_trial:
            st.error("点击前展示的条件已变化，本次未提交；请核对当前配置后重新点击。")
        elif compute_disabled:
            st.error("当前条件不可提交，本次未提交。")
        elif submit(bound_trial):
            st.rerun()
    attempt = next((item for item in reversed(runs.attempts.values()) if item.trial == trial), None)
    if attempt is None:
        with st.container(key="factor_result_idle"):
            st.subheader("试算结果")
            changed = trial is not None and any(
                item.trial.factor_id == trial.factor_id for item in runs.attempts.values()
            )
            if input_notice == _FINDING_INPUT:
                st.caption(input_notice)
            elif input_notice is not None:
                st.warning(input_notice)
            elif trial is None:
                st.caption("请先核对试算配置。")
            elif example_open:
                st.caption(
                    "示例条件已更改，待复算（未复算前仍待计算）" if changed else "示例条件 · 待复算"
                )
            else:
                st.caption("条件已更改，待计算" if changed else "当前条件 · 待计算")
    elif attempt.state == "completed":
        if state.get("factor_last_completed") != attempt.id:
            state["factor_last_completed"] = attempt.id
            # 窄屏计算完成后定位本次结果；非窄屏由前端钩子跳过。
            state["factor_scroll_target"] = "result"
        render_attempt(store, attempt)
        if isinstance(attempt.trial.source, TeachingSource):
            st.caption("本次结果来自离线合成示例 · 仅用于复算示例，不是本地证券读数。")
    elif attempt.state == "failed":
        failed_attempt(attempt)

    if runs.active_id is not None:

        @st.fragment(run_every=0.3)
        def poll_running():
            runs.collect()
            if runs.active_id is None:
                st.rerun()
            else:
                running = runs.attempts[runs.active_id]
                st.info(f"进行中 · {running.trial.factor_id} · {running.trial.trade_date}")

        poll_running()

    other = [item for item in runs.attempts.values() if item != attempt and item.state != "running"]
    if other:
        history_key = "factor_archived_attempt"
        choices = [None, *[item.id for item in other]]
        if state.get(history_key) not in choices:
            state.pop(history_key, None)
        previous = next((item for item in reversed(other)
                         if trial is not None and item.trial.factor_id == trial.factor_id), None)
        if attempt is None and previous is not None:
            st.button("查看上次试算", key="factor_open_previous",
                      on_click=lambda: state.update({history_key: previous.id}))
        with st.expander("本会话其他试算", expanded=state.get(history_key) is not None):
            chosen = st.selectbox(
                "查看已提交的尝试",
                choices, key=history_key,
                format_func=lambda key: (
                    "请选择"
                    if key is None
                    else f"{runs.attempts[key].trial.factor_id} · {runs.attempts[key].submitted_at}"
                ),
            )
            if chosen:
                archived = runs.attempts[chosen]
                if archived.result is not None:
                    render_attempt(store, archived, archive=True)
                else:
                    failed_attempt(archived, archived=True)


def _draft_keys(factor_id):
    return (
        f"factor_source_{factor_id}", f"factor_source_manual_{factor_id}",
        f"factor_teaching_loaded_{factor_id}", f"factor_archive_replay_{factor_id}",
        f"factor_date_{factor_id}", f"factor_date_manual_{factor_id}",
        f"factor_cutoff_{factor_id}", f"factor_cutoff_manual_{factor_id}",
        f"factor_subjects_{factor_id}", f"factor_role_{factor_id}_0", f"factor_role_{factor_id}_1",
        f"factor_browse_context_{factor_id}", f"factor_imported_benchmark_{factor_id}",
        f"factor_preset_{factor_id}", f"factor_bound_roles_{factor_id}",
    )


def _capture_draft(factor_id):
    """进入示例前独立保存本地草稿；嵌套参数、角色与未解析的高级编辑都按值复制。"""
    state = st.session_state
    prefix = f"factor_parameters_{factor_id}_"
    return {
        key: copy.deepcopy(value) for key, value in state.items()
        if key in _draft_keys(factor_id) or key.startswith(prefix)
    }


def _record_draft(factor_id):
    draft = _capture_draft(factor_id)
    state = st.session_state
    if state.get(f"factor_draft_touched_{factor_id}") and not _example_open(factor_id):
        state.setdefault("factor_drafts", {})[factor_id] = draft
    return draft


def save_factor_draft():
    """离开因子页前把本轮控件编辑保存到原因子，保留原返回位置。"""
    state = st.session_state
    _take_bound_clicks()
    if factor_id := state.get("factor_draft_id"):
        position = {key: value for key, value in state.get("factor_return_state", {}).items()
                    if key in _POSITION_KEYS}
        state["factor_return_state"] = {**position, **_record_draft(factor_id)}


def _clear_example_residue(factor_id):
    """清掉示例与旧候选留下的控件残值，避免合并后再次回填示例的表单值。"""
    state = st.session_state
    for key in list(state):
        if key.startswith(f"factor_pick_{factor_id}") or key.startswith(f"factor_pick_options_{factor_id}"):
            state.pop(key, None)


def _walk_identity(parameters, prefix=""):
    """按路径列出参数里的身份键，包含组件嵌套参数。"""
    for key, value in parameters.items():
        path = f"{prefix}{key}"
        if key in _ROLE_PARAMETERS:
            yield path, key, value
        if isinstance(value, dict):
            yield from _walk_identity(value, f"{path}.")


def _example_role_values(definition, document):
    """示例明确支持的身份参数取值；随包未声明的键没有可用值。"""
    text = json.dumps(document, ensure_ascii=False)
    allowed = {}
    for key in _role_names(definition):
        values = set()
        default = definition.defaults.get(key)
        if default is None or default == "" or str(default) in text:
            values.add(default)
        for rows in (document.get("tables") or {}).values():
            for row in rows or ():
                if isinstance(row, dict) and key in row:
                    values.add(row[key])
        allowed[key] = values
    return allowed


def _check_example(trial):
    """示例复算只能使用该示例声明的有序对象与身份参数；越界一律拒绝。"""
    source = trial.source
    if not isinstance(source, TeachingSource):
        return
    definition = get_factor(trial.factor_id)
    document = teaching_document(source)
    declared = tuple(str(code) for code in document.get("subjects") or ())
    if tuple(trial.subjects) != declared:
        raise ValueError("示例复算只能使用随包示例声明的对象与顺序。")
    allowed = _example_role_values(definition, document)
    for path, key, value in _walk_identity(trial.request.parameters):
        if value not in allowed.get(key, set()):
            raise ValueError(f"示例复算不接受该身份参数 {path}。")


def _initial_parameters(definition, preset, *, local, roles):
    parameters = dict(definition.presets.get(preset, definition.defaults))
    for key in _role_names(definition):
        if local:
            parameters[key] = roles.get(key, "")
        elif key in parameters:
            parameters[key] = roles.get(key, parameters[key])
    return parameters


def _apply_incoming(definition, incoming, choices):
    """按字段合并数据页带入：只替换固定引用、明确带入的对象与角色及行情行日。

    未带入的窗口、预设、手选截止时分与其他仍适用的角色沿用本地编辑；单腿带入不猜另一腿。
    """
    factor_id = definition.factor_id
    state = st.session_state
    source_key = next(
        (key for key, ref in choices.items() if ref == incoming["source"]),
        _source_key(incoming["source"]),
    )
    subjects = tuple(str(code) for code in incoming["subjects"])
    roles = dict(state.get(f"factor_bound_roles_{factor_id}") or {})
    preset = state.get(f"factor_preset_{factor_id}", "默认")
    _clear_example_residue(factor_id)
    state.update(
        {
            f"factor_source_{factor_id}": source_key,
            f"factor_source_manual_{factor_id}": True,
            f"factor_teaching_loaded_{factor_id}": False,
            f"factor_browse_context_{factor_id}": incoming["context"],
        }
    )
    if "配对" in definition.subject_kind:
        for index, code in enumerate(subjects[:2]):
            state[f"factor_role_{factor_id}_{index}"] = code
    else:
        state[f"factor_subjects_{factor_id}"] = " ".join(subjects)
    if incoming["trade_date"]:
        state[f"factor_date_{factor_id}"] = incoming["trade_date"]
        state[f"factor_date_manual_{factor_id}"] = True
    raw_key = f"factor_parameters_{factor_id}_{preset}"
    if raw_key in state:
        _project_roles(definition, raw_key)
    else:
        state[raw_key] = _dump(_initial_parameters(definition, preset, local=True, roles=roles))
    _touch(factor_id)


def _inherit_conditions(definition, last, choices):
    factor_id = definition.factor_id
    state = st.session_state
    if not last or last.get("teaching"):
        return
    if not any(last.get(key) for key in ("source_manual", "date_manual", "cutoff_manual", "subjects", "context")):
        return
    roles = {
        key: (last.get("bound_roles") or {}).get(key, "")
        for key in _role_names(definition)
    }
    preset = state.get(f"factor_preset_{factor_id}", "默认")
    state.setdefault(f"factor_preset_{factor_id}", preset)
    state[f"factor_bound_roles_{factor_id}"] = roles
    if "benchmark" in roles:
        state[f"factor_imported_benchmark_{factor_id}"] = roles["benchmark"]
    if last.get("source_manual") and last.get("source_key") in choices:
        state[f"factor_source_{factor_id}"] = last["source_key"]
        state[f"factor_source_manual_{factor_id}"] = True
    if last.get("date_manual") and last.get("date") is not None:
        state[f"factor_date_{factor_id}"] = last["date"]
        state[f"factor_date_manual_{factor_id}"] = True
    if last.get("cutoff_manual") and last.get("cutoff") is not None:
        state[f"factor_cutoff_{factor_id}"] = last["cutoff"]
        state[f"factor_cutoff_manual_{factor_id}"] = True
    subjects = tuple(last.get("subjects") or ())
    if subjects:
        if "配对" in definition.subject_kind:
            for index, code in enumerate(subjects[:2]):
                state[f"factor_role_{factor_id}_{index}"] = code
            if len(subjects) < 2:
                state[f"factor_role_{factor_id}_1"] = ""
        else:
            state[f"factor_subjects_{factor_id}"] = " ".join(subjects)
    if last.get("context"):
        state[f"factor_browse_context_{factor_id}"] = last["context"]
    raw_key = f"factor_parameters_{factor_id}_{preset}"
    if raw_key not in state:
        state[raw_key] = _dump(_initial_parameters(definition, preset, local=True, roles=roles))
    else:
        _project_roles(definition, raw_key)
    _touch(factor_id)


def _remember_conditions(definition, *, source_key, source_manual, teaching, day, date_manual,
                         cutoff, cutoff_manual, subjects, context, roles):
    meaningful = bool(source_manual or date_manual or cutoff_manual or subjects or context or teaching)
    last = st.session_state.get("factor_last_conditions")
    if not meaningful and last and last.get("factor_id") != definition.factor_id:
        return
    st.session_state["factor_last_conditions"] = {
        "factor_id": definition.factor_id,
        "source_key": source_key,
        "source_manual": source_manual,
        "teaching": teaching,
        "date": day,
        "date_manual": date_manual,
        "cutoff": cutoff,
        "cutoff_manual": cutoff_manual,
        "subjects": tuple(subjects or ()),
        "context": context,
        "bound_roles": dict(roles or {}),
    }


def _mark_manual(factor_id, field):
    st.session_state[f"factor_{field}_manual_{factor_id}"] = True
    st.session_state.pop(f"factor_incoming_codes_{factor_id}", None)
    _touch(factor_id)


def _source_changed(definition):
    factor_id = definition.factor_id
    value = st.session_state.get(f"factor_source_{factor_id}")
    st.session_state[f"factor_source_manual_{factor_id}"] = value != "请选择来源"
    st.session_state.pop(f"factor_incoming_codes_{factor_id}", None)
    # 保留用户编辑，换源后由表单按新发布和截止重新确认对象与基准。
    st.session_state[f"factor_teaching_loaded_{factor_id}"] = False
    st.session_state.pop(f"factor_browse_context_{factor_id}", None)
    _touch(factor_id)


def _latest_date(factor_id):
    st.session_state.pop(f"factor_date_{factor_id}", None)
    st.session_state.pop(f"factor_incoming_codes_{factor_id}", None)
    st.session_state[f"factor_date_manual_{factor_id}"] = False
    _touch(factor_id)


def _go_data_page():
    st.session_state["next_page"] = "数据"
    st.session_state["page_nav"] = "数据"


def _choose_candidate(factor_id, picker_key, role_key, options_key):
    candidate = st.session_state.get(options_key, {}).get(st.session_state.get(picker_key))
    if candidate:
        st.session_state[role_key] = candidate["code"]
        _touch(factor_id)


def _choose_benchmark(definition, picker_key, options_key):
    candidate = st.session_state.get(options_key, {}).get(st.session_state.get(picker_key))
    if candidate:
        st.session_state[f"factor_imported_benchmark_{definition.factor_id}"] = candidate["code"]
        _set_benchmark(definition, candidate["code"])
        _touch(definition.factor_id)


def _identity_evidence(store, sources, definition, code, cutoff):
    """没有名录时，用获准公告、行情或业务事实上的规范代码证明对象存在。"""
    end = cutoff.date() if cutoff is not None else date.max
    for source in sources:
        if isinstance(source, TeachingSource):
            continue
        try:
            rows, _values, proofs_at, *_rest = _daily_rows(
                store, source, (code,), ("close_raw", "amount_cny", "open_raw"), date.min, end,
            )
            indexes = select_versions(_index_rows(store, source, (code,), date.min, end), cutoff, table="index_bars")
        except _DATA_READ_ERRORS:
            rows, proofs_at, indexes = {}, {}, []
        if any(_row_provable(proofs_at, key, cutoff) for key in rows if key[0] == code) or any(
            row.get("return_basis") in ("price", "price_return") for row in indexes
        ):
            return dict(
                code=code, name=None, market=code.rsplit(".", 1)[-1],
                exact=True, unique=True, name_restricted=False, status="business_fact",
                source=source, sources=[source], registrations=[], basis=[],
            )
        identity_fields = {
            **definition.fields,
            **{table: () for table in (
                "index_bars", "events", "market_cap", "financial_reports", "corporate_actions",
            )},
        }
        try:
            if cutoff is not None and definition.factor_id in MOMENTUM_PRICE_FACTORS:
                proxy_request = FactorRequest(definition.factor_id, (code,), end, cutoff, {})
                proxy = sector_proxy_at(sector_proxy_versions(store, source, definition), proxy_request, code)
                if proxy:
                    return dict(
                        code=code, name=None, market=proxy["symbol"].rsplit(".", 1)[-1],
                        exact=True, unique=True, name_restricted=False, status="business_fact",
                        source=source, sources=[source], registrations=[], basis=[proxy],
                    )
                identity_fields.pop("sector_proxies", None)
            tables = _supplementary(store, source, definition, identity_fields)
        except _DATA_READ_ERRORS:
            continue
        for table_rows in tables.values():
            for row in table_rows:
                if str(row.get("code") or "") != code:
                    continue
                moment = _public_instant(row.get("available_at"))
                if cutoff is not None and (moment is None or moment > cutoff):
                    continue
                return dict(
                    code=code, name=row.get("name"), market=code.rsplit(".", 1)[-1],
                    exact=True, unique=True, name_restricted=False, status="business_fact",
                    source=source, sources=[source], registrations=[], basis=[],
                )
    return None


def _identity_search(store, sources, definition, needle, *, day, cutoff):
    try:
        candidates = match_objects(store, sources, needle, day=day, cutoff=cutoff)
    except _DATA_READ_ERRORS as error:
        return None, [], f"无法读取本地对象登记：{error}"
    exact = [item for item in candidates if item["exact"]]
    if len(exact) == 1:
        return exact[0], candidates, None
    if len(exact) > 1 or candidates:
        return None, candidates, "ambiguous"
    try:
        evidence = _identity_evidence(store, sources, definition, needle.strip(), cutoff)
    except _DATA_READ_ERRORS as error:
        return None, [], f"无法读取本地对象登记：{error}"
    if evidence:
        return evidence, [evidence], None
    return None, [], "unknown"


def _daily_identity(store, source, definition, needle, cutoff):
    code = needle.strip().upper()
    if not cutoff or not _FULL_CODE.fullmatch(code):
        return None
    tables = {item["table_name"] for item in listed_tables(store, source.sequence)}
    for table in ("securities", "daily_bars", "index_bars", "market_cap", "financial_reports"):
        if table not in tables:
            continue
        options = dict(codes=(code,), end=cutoff.date(), columns=("code",), required_fields=("code",),
                       purpose=definition.purpose, as_of=cutoff)
        starts = (cutoff.date(), date.min) if table in ("daily_bars", "index_bars") else (date.min,)
        for start in starts:
            if not read_daily_facts(store, source, table, start=start, **options)["rows"].empty:
                return dict(code=code, name=None, market=code.rsplit(".", 1)[-1], exact=True, unique=True,
                            name_restricted=False, status="business_fact", source=source, sources=[source],
                            basis=[], registrations=[])
    return None


def _confirm_identity(store, source, definition, token, candidate, *, day, cutoff):
    if candidate is None:
        return None
    if isinstance(source, DailyRef):
        return _daily_identity(store, source, definition, candidate["code"], cutoff)
    results = match_objects(store, (source,), candidate["code"], day=day, cutoff=cutoff)
    match = next((item for item in results if item["code"] == candidate["code"]), None)
    if match:
        return dict(
            candidate,
            name=match.get("name"),
            name_restricted=bool(match.get("name_restricted")),
            status=match.get("status", candidate.get("status")),
            market=match.get("market") or candidate.get("market"),
        )
    evidence = _identity_evidence(store, (source,), definition, candidate["code"], cutoff)
    if evidence:
        return dict(candidate, name=evidence.get("name"), name_restricted=False, status="business_fact")
    return None


def _calendar_days(store, source, cutoff, sample=None):
    if source is None:
        return []
    if isinstance(source, TeachingSource):
        if sample is None:
            return []
        return sorted(
            str(row["date"]) for row in sample["tables"].get("calendar", ())
            if row.get("is_trading_day") in (True, "True", "true", 1)
        )
    days = set()
    for owner, ref, manifest in factor_assets(store, source, "calendar"):
        for product in sorted(_permitted_products(owner, manifest, "calendar", "factor_calculation")):
            rows = read_calendar_product(
                owner, ref, manifest, product, "factor_calculation", date.min, cutoff.date(), cutoff,
            )
            for row in rows:
                if row.get("is_trading_day") in (True, "True", "true", 1):
                    days.add(str(row["date"]))
    return sorted(days)


def _price_subject(store, definition, source, code, day, cutoff, parameters):
    """按原有代理登记取得实际取价标的；没有登记时就是对象本身。"""
    if source is None or isinstance(source, (TeachingSource, DailyRef)):
        # 没有可用来源、示例与按日数据没有另行登记的板块代理：实际取价标的就是对象本身。
        return code
    try:
        request = FactorRequest(definition.factor_id, (code,), day, cutoff, dict(parameters))
        proxy = sector_proxy_at(sector_proxy_versions(store, source, definition), request, code)
    except _DATA_READ_ERRORS:
        return code
    if proxy and proxy.get("kind") in ("etf", "index") and proxy.get("symbol"):
        return proxy["symbol"]
    return code


def _momentum_hint(store, definition, source, day, parameters, sample=None, *, cutoff=None, subjects=()):
    """按每个有序对象各自的适用市场核对预告；相同区间合并时列全对象。"""
    if definition.factor_id not in MOMENTUM_PRICE_FACTORS:
        return
    months = parameters.get("months", 0)
    if months:
        st.caption(f"比较最近 {months} 个自然月的价格变化，终点使用观察日收盘价。")
    if day is None or not any(key in parameters for key in ("window", "skip", "months")):
        return
    cutoff = cutoff or close_cutoff(day)
    windows, problems = {}, {}
    for code in subjects:
        actual = _price_subject(store, definition, source, code, day, cutoff, parameters)
        label = f"{code}（取价标的 {actual}）" if actual != code else str(code)
        days, pending, error = _preview_days(store, source, day, cutoff, (actual,), sample)
        if error:
            problems.setdefault(error, []).append(label)
            continue
        if str(day) not in days:
            detail = "交易日历待证" if str(day) in pending else "观察日缺已证交易日历"
            problems.setdefault(f"{detail}（{day} 在 {cutoff.isoformat()} 前不可证）", []).append(label)
            continue
        if pending:
            problems.setdefault(f"交易日历待证（{'、'.join(pending[:3])}）", []).append(label)
            continue
        start, end, reason = momentum_window(days, day, parameters)
        if start is None:
            problems.setdefault(reason or "交易日历不足", []).append(label)
            continue
        windows.setdefault((str(start), str(end)), []).append(label)
    for (start, end), labels in windows.items():
        names = "、".join(labels)
        if months:
            st.caption(f"预计起 {start} 至观察日 {end}（{names}）")
        else:
            st.caption(
                f"预计取价 {start} 至 {end}（{names}）· 比较相隔 {parameters.get('window', 1)} 个交易日，"
                f"跳过最近 {parameters.get('skip', 0)} 个交易日；跳过 0 日使用观察日收盘"
            )
    for reason, labels in problems.items():
        st.caption(f"预计取价待证 · {'、'.join(labels)}：{reason}")


def _parameter_hint(definition, parameters):
    if definition.factor_id == "up_amount_share":
        window_value = parameters.get("window", 0)
        if type(window_value) is not int or window_value < 1:
            return
        st.caption(
            f"统计最近 {window_value} 个交易日；判断 {window_value} 次涨跌需要 {window_value + 1} 个可比收盘，"
            "平盘成交额计入分母。"
        )


def _confirmed_subjects(results):
    """所有来源均按已解析的代码检查重复，别名和完整代码指向同一对象。"""
    problems = [item["problem"] for item in results if item["problem"]]
    codes = [item["candidate"]["code"] for item in results if item["candidate"]]
    duplicates = [code for code, count in Counter(codes).items() if count > 1]
    if duplicates:
        problems.append("duplicate")
    subjects = tuple(codes) if not problems and len(codes) == len(results) else ()
    return subjects, problems, duplicates


def _form(store, definition):
    state = st.session_state
    factor_id = definition.factor_id
    sample = teaching_document(TeachingSource(definition.example_id))
    local, source_labels, published, archive_versions = _source_choices(store)
    choices = {"教学样例": TeachingSource(definition.example_id), **local}
    st.subheader("试算配置", anchor="factor-configuration")

    previous_factor = state.get("factor_draft_id")
    if previous_factor is not None and previous_factor != factor_id:
        # 离开示例因子时先恢复它的研究草稿，再载入新因子的草稿或示例。
        _close_other_examples(keep=factor_id)
        state.pop(f"factor_incoming_codes_{previous_factor}", None)
    incoming = state.pop("factor_browse_incoming", None)
    if incoming is not None:
        if _example_open(factor_id):
            # 未退出示例就从数据页带入：先恢复该因子的本地草稿，再合并带入行。
            _drop_example(factor_id, restore=True)
        _apply_incoming(definition, incoming, choices)
        # 数据页显式带入的行已经按来源与角色确认对象；身份不再按截止重查，
        # 该行在截止时的可用性仍由 resolve_defaults／生产读取核对。
        state[f"factor_incoming_codes_{factor_id}"] = tuple(str(code) for code in incoming["subjects"])
    elif state.get("factor_draft_id") != factor_id and not _example_open(factor_id):
        draft = state.get("factor_drafts", {}).get(factor_id)
        if draft:
            state.update(draft)
            state[f"factor_draft_touched_{factor_id}"] = True
        else:
            _inherit_conditions(definition, state.get("factor_last_conditions"), choices)
    state["factor_draft_id"] = factor_id
    for field in ("source", "date", "cutoff"):
        state.setdefault(f"factor_{field}_manual_{factor_id}", False)
    state.setdefault(f"factor_teaching_loaded_{factor_id}", False)

    requested_source = state.get(f"factor_source_{factor_id}")
    source_manual = bool(state.get(f"factor_source_manual_{factor_id}"))
    source_unavailable = bool(
        source_manual and requested_source not in choices
        and requested_source not in (None, "教学样例", "请选择来源")
    )
    if requested_source not in choices and not source_unavailable:
        state[f"factor_source_{factor_id}"] = (
            "教学样例" if state.get(f"factor_teaching_loaded_{factor_id}")
            else "请选择来源"
        )
    teaching = state.get(f"factor_source_{factor_id}") == "教学样例" and bool(
        state.get(f"factor_teaching_loaded_{factor_id}")
    )
    roles = state.get(f"factor_bound_roles_{factor_id}")
    if not isinstance(roles, dict):
        roles = {}
    for key in _role_names(definition):
        roles.setdefault(key, definition.defaults.get(key, "") if teaching else "")
    state[f"factor_bound_roles_{factor_id}"] = roles

    if context := state.get(f"factor_browse_context_{factor_id}"):
        st.caption(
            f"来自数据浏览 · {context['table']} · {context['axis'] or '静态'} "
            f"{context.get('coordinate') or '未知'} · {context['start']} 至 {context['end']}"
        )
        if context.get("record_key"):
            st.caption(f"凭据登记 {context['record_key']}")

    example_open = _example_open(factor_id)
    archive_replay = False
    archive_cutoff = None
    archive_candidates = ()
    if published and not teaching and archive_supports(definition):
        archive_key = f"factor_archive_replay_{factor_id}"
        archive_toggle = f"factor_archive_toggle_{factor_id}"
        archive_allowed = not source_manual or published.get(requested_source) is not None
        if not archive_allowed:
            # A fixed snapshot or daily reference cannot be replayed through an unrelated library.
            state.pop(archive_toggle, None)
        archive_default = archive_versions and (not source_manual or requested_source in archive_versions)
        archive_replay = st.toggle(
            "使用已入库日线复算", value=archive_allowed and bool(state.get(archive_key, archive_default)),
            key=archive_toggle, disabled=not archive_allowed, on_change=_touch, args=(factor_id,),
            help="档案复算适用于有发布日期的数据合集。独立快照和按日数据沿用当前所选版本及信息截止。",
        )
        state[archive_key] = archive_replay
        if archive_replay:
            local = {key: ref for key, ref in local.items() if published.get(key)}
            if source_manual:
                selected_ref = local.get(requested_source)
                if selected_ref is not None:
                    archive_candidates = ((requested_source, selected_ref, published[requested_source]),)
            elif local:
                ordered = sorted(local, key=published.__getitem__, reverse=True)
                archive_candidates = tuple((key, local[key], published[key]) for key in ordered)
                if len(archive_candidates) == 1:
                    state[f"factor_source_{factor_id}"] = archive_candidates[0][0]
            archive_cutoff = published.get(state.get(f"factor_source_{factor_id}"))
    example_subjects = tuple(str(code) for code in sample.get("subjects") or ())
    role_inputs = []
    if example_open:
        # 示例只展示随包声明的有序对象与角色，不提供真实证券输入或名称检索。
        st.markdown("**示例对象（随包声明）**")
        if "配对" in definition.subject_kind:
            for role, code in zip(definition.object_roles, example_subjects, strict=True):
                st.caption(f"{role} · {code}")
        else:
            st.caption(f"示例对象（随包声明）· {'、'.join(example_subjects)}")
        declared_roles = "、".join(
            f"{key} {roles[key]}" for key in _role_names(definition) if roles.get(key) not in (None, "")
        )
        if declared_roles:
            st.caption(f"示例角色（随包声明）· {declared_roles}")
    elif "配对" in definition.subject_kind:
        st.markdown("**观察对象**")
        for index, role in enumerate(definition.object_roles):
            role_key = f"factor_role_{factor_id}_{index}"
            state.setdefault(role_key, "")
            value = st.text_input(
                role, value=None, key=role_key, on_change=_touch, args=(factor_id,),
                help="输入证券代码或名称；配对两侧分别确认。",
            )
            role_inputs.append((index, role_key, (value or "").strip()))
    else:
        subjects_key = f"factor_subjects_{factor_id}"
        state.setdefault(subjects_key, "")
        value = st.text_input(
            "证券代码或名称", value=None, key=subjects_key, on_change=_touch, args=(factor_id,),
            help="完整名称、完整代码或保留前导零的裸代码；多个对象用空格分隔。",
        )
        role_inputs = [(0, subjects_key, (value or "").strip())]

    benchmark_key = f"factor_imported_benchmark_{factor_id}"

    now = workbench_now()
    source_key = state.get(f"factor_source_{factor_id}")
    source_ref = choices.get(source_key) if source_key in choices else None
    date_manual = bool(state.get(f"factor_date_manual_{factor_id}"))
    cutoff_manual = bool(state.get(f"factor_cutoff_manual_{factor_id}"))
    manual_day = state.get(f"factor_date_{factor_id}") if date_manual else None
    manual_cutoff_time = state.get(f"factor_cutoff_{factor_id}") if cutoff_manual else None
    manual_cutoff = None
    if manual_cutoff_time is not None:
        cutoff_day = manual_day or state.get(f"factor_date_{factor_id}") or now.date()
        manual_cutoff = datetime.combine(cutoff_day, manual_cutoff_time, CN)
    elif manual_day is not None:
        manual_cutoff = close_cutoff(manual_day)
    search_cutoff = min(now, manual_cutoff) if manual_cutoff is not None else now
    if source_unavailable or archive_replay:
        search_sources = ()
    elif source_manual and isinstance(source_ref, (SnapshotRef, LibraryRef)):
        search_sources = (source_ref,)
    elif source_manual:
        search_sources = ()
    else:
        search_sources = tuple(ref for ref in local.values() if not isinstance(ref, DailyRef))

    source_check = None
    access_error = None
    has_input = any(text for _, _, text in role_inputs) or bool(roles.get("benchmark"))
    if not teaching and has_input and _needs_source_access_check(store, search_sources):
        future = _check_source_access(store, search_sources)
        bound_sources, _, cancelled = state["factor_source_access"]
        if bound_sources != search_sources or cancelled.is_set() or not future.done():
            source_check = future
        else:
            try:
                eligible, unavailable = future.result()
            except Exception:
                logging.getLogger(__name__).exception("Failed to check local factor source access")
                access_error = "本地数据查找失败，请重试。"
            else:
                search_sources = eligible
                if not eligible:
                    if unavailable:
                        access_error = (
                            "无法读取所选数据版本。" if source_manual else
                            "部分本地版本无法读取，其余版本没有可用于本次试算的数据。"
                        )
                    elif source_manual:
                        access_error = _NO_VERSION_INPUT
                    else:
                        access_error = f"已检查 {len(bound_sources):,} 个本地版本，未找到可用于本次试算的数据。"
    elif previous := state.get("factor_source_access"):
        if not previous[1].done():
            previous[2].set()
    checking_source = source_check is not None or access_error is not None

    identity_cache = {}

    @cache
    def provisional_identity_day():
        if manual_day is not None:
            return manual_day
        latest = None
        calendar_error = None
        for candidate_source in search_sources:
            try:
                days = _calendar_days(store, candidate_source, now)
            except _DATA_READ_ERRORS as error:
                calendar_error = error
                continue
            if days:
                newest = date.fromisoformat(days[-1])
                latest = max(latest, newest) if latest else newest
        if calendar_error is not None:
            st.caption(f"无法读取有据交易日历：{calendar_error}")
        return latest or now.date()

    def search_identity(token):
        if archive_replay:
            pairs = tuple((ref, cutoff) for _, ref, cutoff in archive_candidates)
            lookup_day = manual_day if date_manual else None
            key = (pairs, token, lookup_day)
            if key not in identity_cache:
                try:
                    candidates = archive_identity_all(store, pairs, token, day=lookup_day) if pairs else []
                except _DATA_READ_ERRORS:
                    return None, [], "无法核对该版本的对象登记，请恢复原件或更换本地数据版本。"
                exact = [item for item in candidates if item["exact"]]
                if len(exact) == 1:
                    identity_cache[key] = (exact[0], candidates, None)
                else:
                    identity_cache[key] = (None, candidates, "ambiguous" if candidates else "unknown")
            return identity_cache[key]
        day, cutoff = manual_day, search_cutoff
        if _FULL_CODE.fullmatch(token.strip()):
            day = provisional_identity_day()
            cutoff = manual_cutoff or min(now, close_cutoff(day))
        if source_manual and isinstance(source_ref, DailyRef):
            key = (source_ref, token, cutoff)
            if key not in identity_cache:
                try:
                    match = _daily_identity(store, source_ref, definition, token, cutoff)
                except _DATA_READ_ERRORS as error:
                    identity_cache[key] = (None, [], f"无法读取本地对象登记：{error}")
                else:
                    identity_cache[key] = (match, [match] if match else [], None if match else "unknown")
            return identity_cache[key]
        key = (tuple(_source_key(item) for item in search_sources), token, day, cutoff)
        if key not in identity_cache:
            identity_cache[key] = _identity_search(
                store, search_sources, definition, token, day=day, cutoff=cutoff,
            )
        return identity_cache[key]

    tokens = []
    if not teaching:
        if "配对" in definition.subject_kind:
            tokens = [text for _, _, text in role_inputs]
        else:
            tokens = role_inputs[0][2].split() if role_inputs else []
    if _example_open(factor_id):
        # 示例态的对象是教学样例，不能用它将研究带入豁免清掉；快照在退出时恢复。
        incoming_codes = ()
    else:
        incoming_codes = tuple(state.get(f"factor_incoming_codes_{factor_id}") or ())
        nonempty_tokens = tuple(token.strip() for token in tokens if token.strip())
        if incoming_codes and nonempty_tokens[: len(incoming_codes)] != incoming_codes:
            # 配对带入可能留空第二角色；只比较带入角色对应的非空前缀。
            state.pop(f"factor_incoming_codes_{factor_id}", None)
            incoming_codes = ()

    benchmark_text = ""
    benchmark_candidate = None
    benchmark_problem = None
    benchmark_options = {}
    if "benchmark" in roles:
        preset_value = state.get(f"factor_preset_{factor_id}", "默认")
        if preset_value not in definition.presets:
            preset_value = "默认"
        try:
            stored_parameters = _parameter_updates(
                state.get(f"factor_parameters_{factor_id}_{preset_value}", "{}")
            )
        except (ValueError, AttributeError):
            stored_parameters = {}
            # 不让自动确认上一次的基准改写用户尚待修正的高级参数。
            benchmark_problem = "invalid"
        raw_benchmark = stored_parameters.get("benchmark", roles.get("benchmark", ""))
        if not isinstance(raw_benchmark, str):
            # 高级参数中的错误值留在原文；不要把它当作已确认的证券代码或送入文本控件。
            benchmark_problem = "invalid"
            st.error("参数错误 · benchmark 基准代码或名称须为文本。")
            raw_benchmark = ""
        else:
            roles["benchmark"] = raw_benchmark
        if state.get(benchmark_key) != raw_benchmark:
            state[benchmark_key] = raw_benchmark
        benchmark_text = raw_benchmark.strip()
        if not teaching and not source_unavailable and not checking_source and benchmark_text and not benchmark_problem:
            candidate, candidates, problem = search_identity(benchmark_text)
            if candidate is not None:
                benchmark_candidate = candidate
                state[benchmark_key] = candidate["code"]
                _set_benchmark(definition, candidate["code"])
                benchmark_text = candidate["code"]
            else:
                benchmark_problem = problem
                for item in candidates:
                    name = item.get("name") or ("名称受限" if item.get("name_restricted") else "名称待证")
                    market = item.get("market") or item["code"].rsplit(".", 1)[-1]
                    benchmark_options[f"{name} · {item['code']} · {market}"] = item
        if not example_open:
            st.text_input(
                "基准代码（请显式选择）", value=None, key=benchmark_key,
                on_change=_benchmark_changed, args=(definition,),
                help="本地研究草稿不自动使用教学基准；输入代码或名称。",
            )

    results = []
    if source_unavailable or checking_source:
        problems = ["source"]
    elif teaching:
        problems = []
    else:
        for index, token in enumerate(tokens or ("",)):
            if not token:
                results.append(dict(token=token, index=index, candidate=None, candidates=[], problem="empty"))
                continue
            if token.strip() in incoming_codes:
                # 数据页带入的行已确认该对象；不再用截止后的名称登记覆盖它。
                results.append(dict(
                    token=token, index=index, problem=None, candidates=[],
                    candidate=dict(
                        code=token.strip(), name=None, market=token.strip().rsplit(".", 1)[-1],
                        exact=True, unique=True, name_restricted=False, status="business_fact",
                        source=source_ref, sources=[source_ref] if source_ref is not None else [],
                        registrations=[], basis=[],
                    ),
                ))
                continue
            # 完整代码可由业务事实或公告证明；手选日期或截止只约束名称复核。
            candidate, candidates, problem = search_identity(token)
            results.append(dict(token=token, index=index, candidate=candidate, candidates=candidates, problem=problem))
        problems = [item["problem"] for item in results if item["problem"]]

    picker_conflict = any(item["problem"] == "ambiguous" for item in results)
    for item in results:
        if item["problem"] != "ambiguous":
            continue
        picker_key = f"factor_pick_{factor_id}" if len(results) == 1 else f"factor_pick_{factor_id}_{item['index']}"
        options_key = f"factor_pick_options_{factor_id}_{item['index']}"
        options = {}
        for candidate in item["candidates"]:
            name = candidate.get("name") or ("名称受限" if candidate.get("name_restricted") else "名称待证")
            market = candidate.get("market") or candidate["code"].rsplit(".", 1)[-1]
            options[f"{name} · {candidate['code']} · {market}"] = candidate
        state[options_key] = options
        selected = state.get(picker_key)
        if selected in options:
            item["candidate"] = options[selected]
            item["problem"] = None

    canonical_subjects, problems, duplicates = _confirmed_subjects(results)

    preset_value = state.get(f"factor_preset_{factor_id}", "默认")
    if preset_value not in definition.presets:
        preset_value = "默认"
    raw_key = f"factor_parameters_{factor_id}_{preset_value}"
    if raw_key not in state:
        state[raw_key] = _dump(_initial_parameters(definition, preset_value, local=not teaching, roles=roles))
    try:
        raw_updates = json.loads(state.get(raw_key, "{}") or "")
    except ValueError:
        raw_updates = {}
    if not isinstance(raw_updates, dict):
        raw_updates = {}
    effective_parameters = json.loads(_dump({**definition.presets[preset_value], **raw_updates}))
    for key in _role_names(definition):
        effective_parameters[key] = roles.get(key, "")

    selection = None
    resolution_error = None
    archive_auto_day = None
    archive_day_resolved = False
    archive_read_error = False
    if (
        not teaching
        and archive_replay
        and not source_unavailable
        and canonical_subjects
        and not problems
        and not benchmark_problem
    ):
        targets = (*canonical_subjects, benchmark_candidate["code"]) if benchmark_candidate else canonical_subjects
        if archive_candidates:
            try:
                chosen_key, chosen_ref, chosen_cutoff, archive_auto_day, source_check = _archive_select_observation(
                    store, archive_candidates, factor_id, targets, now,
                    manual_day=manual_day if date_manual else None, parameters=effective_parameters,
                )
            except _DATA_READ_ERRORS:
                archive_read_error = True
            else:
                if source_check is not None:
                    checking_source = True
                elif chosen_key is not None:
                    archive_day_resolved = True
                    if not source_manual:
                        source_key = chosen_key
                        state[f"factor_source_{factor_id}"] = chosen_key
                        source_ref = choices.get(chosen_key, chosen_ref)
                    archive_cutoff = chosen_cutoff
    elif not teaching and not archive_replay and not source_unavailable and canonical_subjects and not problems:
        resolve_sources = search_sources
        if resolve_sources:
            try:
                selection = resolve_defaults(
                    store, resolve_sources, factor_id, canonical_subjects, effective_parameters,
                    now=now, day=manual_day if date_manual else None,
                    cutoff=manual_cutoff if (cutoff_manual and date_manual) else None,
                    cutoff_time=manual_cutoff_time if (cutoff_manual and not date_manual) else None,
                )
            except _DATA_READ_ERRORS as error:
                selection = None
                resolution_error = error
        if selection is not None and selection.source is not None and not source_manual:
            source_key = _source_key(selection.source)
            state[f"factor_source_{factor_id}"] = source_key
            source_ref = choices.get(source_key, selection.source)
    if resolution_error is not None:
        st.caption(f"无法按当前条件解析本地来源与日期：{resolution_error}")
    if selection is not None and selection.day is None:
        reasons = "；".join(dict.fromkeys(gap["reason"] for gap in selection.gaps)) or "没有可用的已收盘交易日"
        if date_manual and manual_day is not None:
            st.caption(f"按当前信息截止，手选日期 {manual_day} 的资料待核对。{reasons}")
        else:
            st.caption(f"未能自动确定观察日：{reasons}；可改手选。")
    conflict = bool(selection is not None and any(gap.get("conflict") for gap in selection.gaps))
    if source_unavailable:
        st.warning("所选版本当前不可用。请更换本地数据版本，原日期与截止保留。")
    source_options = {"请选择来源": None, **local}
    if (conflict or access_error is not None) and not source_manual:
        state[f"factor_source_{factor_id}"] = "请选择来源"
        source_ref = None
    elif source_unavailable:
        source_options[requested_source] = None
        state[f"factor_source_{factor_id}"] = requested_source
    elif state.get(f"factor_source_{factor_id}") not in source_options:
        state[f"factor_source_{factor_id}"] = "请选择来源"

    if teaching:
        state[f"factor_source_{factor_id}"] = "教学样例"
        st.caption("试算数据 · 离线合成示例")
    else:
        if not local:
            st.caption("暂无本地数据版本。可去数据页核对，或在公式档案中查看示例。")
            st.button("去数据页", key="factor_open_data_page", on_click=_go_data_page)
        if local or source_unavailable:
            if source_ref is not None and (source_manual or not checking_source):
                mode = "手动固定" if source_manual else "自动选用"
                st.markdown(f"**本地数据版本**　{source_labels[_source_key(source_ref)]} · {mode}")
            elif not has_input:
                st.caption("输入证券后自动查找适用资料。")
        with st.expander("更换本地数据版本"):
            st.selectbox(
                "本地数据版本",
                list(source_options),
                key=f"factor_source_{factor_id}",
                format_func=lambda key: (
                    "自动选择适用版本" if key == "请选择来源"
                    else source_labels.get(key, "已选版本不可用")
                ),
                help="选项显示数据合集的发布日期或快照的入库日期（北京时间）。请求交易日另行选择。",
                on_change=_source_changed, args=(definition,),
            )
        if source_check is not None:
            _render_source_check(source_check)
        elif access_error is not None:
            st.button("查看本地数据", key="factor_view_local_data", on_click=_go_data_page)
            st.button("重新查找", key="factor_refresh_source_access",
                      on_click=lambda: state.pop("factor_source_access", None))
    source_key = state.get(f"factor_source_{factor_id}")
    source_ref = choices.get(source_key) if source_key in choices else None
    teaching = source_key == "教学样例" and bool(state.get(f"factor_teaching_loaded_{factor_id}"))
    if isinstance(source_ref, DailyRef):
        st.caption("按日数据请填写完整证券代码，并手选观察日。")
    if conflict:
        optional = "、".join(source_labels[_source_key(item)] for item in next(
            gap["sources"] for gap in selection.gaps if gap.get("conflict")
        ))
        if source_manual:
            st.caption(f"已按手选来源计算；原件分歧仍可在证据中查看。可选来源：{optional}")
        else:
            st.error("无法判定较新发布且原件分歧足以影响读数，请手选来源。")
            st.caption(f"可选来源：{optional}")

    date_manual = bool(state.get(f"factor_date_manual_{factor_id}"))
    cutoff_manual = bool(state.get(f"factor_cutoff_manual_{factor_id}"))
    day_key = f"factor_date_{factor_id}"
    cutoff_key = f"factor_cutoff_{factor_id}"
    if teaching:
        state.setdefault(day_key, date.fromisoformat(sample["trade_date"]))
        current_day = state.get(day_key)
        if cutoff_key not in state and current_day is not None:
            state[cutoff_key] = close_cutoff(current_day).time()
    elif source_unavailable:
        # 来源不可用时保留用户原有日期与截止，等待重新选择来源。
        pass
    else:
        if not date_manual:
            state[day_key] = selection.day if selection is not None else None
            if archive_replay and canonical_subjects and not problems and not benchmark_problem:
                if archive_read_error:
                    st.warning("暂时无法核对该版本的行情及交易日历，请恢复原件或更换数据版本。")
                elif source_check is not None:
                    checking_source = True
                elif archive_day_resolved:
                    state[day_key] = archive_auto_day
                    if state[day_key] is None:
                        st.caption("这版数据未查到所选对象共同有行情记录的已收盘交易日，可手选日期或更换版本。")
        if not cutoff_manual and not archive_replay:
            current = state.get(day_key)
            state[cutoff_key] = close_cutoff(current).time() if current is not None else None

    date_col, cutoff_col = st.columns(2)
    day = date_col.date_input(
        "请求交易日", value=None, key=day_key, on_change=_mark_manual, args=(factor_id, "date"),
    )
    if archive_replay:
        cutoff_time = archive_cutoff.astimezone(CN).time() if archive_cutoff else None
        cutoff_col.caption(
            f"信息截止（北京时间）\n\n{archive_cutoff.astimezone(CN):%Y-%m-%d %H:%M:%S}"
            if archive_cutoff else "信息截止 · 待选版本"
        )
    else:
        cutoff_time = cutoff_col.time_input(
            "信息截止（北京时间）", value=None, key=cutoff_key,
            on_change=_mark_manual, args=(factor_id, "cutoff"),
        )
    if example_open:
        st.caption(
            f"示例日期 {day if day is not None else '待补齐'} · "
            f"示例截止 {cutoff_time if cutoff_time is not None else '待补齐'}（可编辑）"
        )
    else:
        cutoff_mode = "按档案发布时间" if archive_replay else ("手选" if cutoff_manual else "自动")
        st.caption(f"日期：{'手选' if date_manual else '自动'} · 截止：{cutoff_mode}")
        if isinstance(source_ref, DailyRef):
            # 按日数据只接受完整代码与手选观察日，不提供会清空日期的自动选日动作。
            if day is None:
                st.caption("观察日：待手选")
        else:
            st.button(
                "使用本地最新日期", key=f"factor_latest_date_{factor_id}", on_click=_latest_date, args=(factor_id,),
                disabled=checking_source,
            )

    cutoff_value = archive_cutoff if archive_replay else (
        datetime.combine(day, cutoff_time, CN) if day is not None and cutoff_time is not None else None
    )
    if not teaching:
        confirm_cache = {}

        def confirm(candidate, token):
            key = (source_ref, candidate["code"], day, cutoff_value, archive_replay)
            if key not in confirm_cache:
                try:
                    if archive_replay:
                        matches = archive_identity(store, source_ref, candidate["code"], cutoff_value, day=day)
                        match = next((item for item in matches if item["code"] == candidate["code"]), None)
                        if match is not None:
                            confirm_cache[key] = dict(
                                candidate,
                                name=match.get("name"),
                                name_restricted=bool(match.get("name_restricted")),
                                status=match.get("status", candidate.get("status")),
                                market=match.get("market") or candidate.get("market"),
                            )
                        else:
                            confirm_cache[key] = None
                    else:
                        confirm_cache[key] = _confirm_identity(
                            store, source_ref, definition, token, candidate, day=day, cutoff=cutoff_value,
                        )
                except _DATA_READ_ERRORS:
                    st.warning("无法复核当前发布中的对象，请恢复原件或更换本地数据版本。")
                    confirm_cache[key] = None
            return confirm_cache[key]

        for item in results:
            candidate = item["candidate"]
            if candidate is not None and source_ref is not None and day is not None and cutoff_value is not None:
                if candidate["code"] not in incoming_codes:
                    candidate = confirm(candidate, item["token"])
                    if candidate is None:
                        item["problem"] = "unknown"
                    item["candidate"] = candidate
        canonical_subjects, problems, duplicates = _confirmed_subjects(results)
        if benchmark_candidate is not None and source_ref is not None and day is not None and cutoff_value is not None:
            benchmark_candidate = confirm(benchmark_candidate, benchmark_candidate["code"])
            if benchmark_candidate is None:
                benchmark_problem = "unknown"
            else:
                _set_benchmark(definition, benchmark_candidate["code"])

    for item in results:
        if not item["token"]:
            st.caption("输入证券代码或名称")
        elif item["problem"] == "unknown":
            reason = (
                "；若为行业，请核对所选发布是否缺获准的行业代理登记"
                if definition.factor_id in MOMENTUM_PRICE_FACTORS else ""
            )
            st.caption(f"未找到可核对的对象{reason}")
        elif item["problem"] == "ambiguous":
            st.caption("找到多个可核对的对象，请选择。")
        elif item["problem"]:
            st.caption(str(item["problem"]))
        elif item["candidate"]:
            candidate = item["candidate"]
            name = candidate.get("name") or ("名称受限" if candidate.get("name_restricted") else "名称待证")
            st.caption(f"{name} · {candidate['code']}")
    if duplicates:
        st.caption(f"重复的规范代码：{'、'.join(duplicates)}；请合并或移除后提交。")
    if "benchmark" in roles and benchmark_text:
        if benchmark_problem == "unknown":
            st.caption("基准未找到可核对的对象")
        elif benchmark_candidate is not None:
            name = benchmark_candidate.get("name") or (
                "名称受限" if benchmark_candidate.get("name_restricted") else "名称待证"
            )
            st.caption(f"基准 {name} · {benchmark_candidate['code']}")
        elif benchmark_problem and benchmark_problem not in ("ambiguous", "invalid"):
            st.caption(f"基准无法确认：{benchmark_problem}")

    for item in results:
        if item["problem"] != "ambiguous" or not item["candidates"]:
            continue
        if "配对" not in definition.subject_kind and len(results) != 1:
            st.caption("多个对象存在候选，请改写输入或移除后再提交。")
            continue
        index = item["index"]
        picker_key = f"factor_pick_{factor_id}" if len(results) == 1 else f"factor_pick_{factor_id}_{index}"
        options_key = f"factor_pick_options_{factor_id}_{index}"
        role_key = (
            f"factor_role_{factor_id}_{index}" if "配对" in definition.subject_kind
            else f"factor_subjects_{factor_id}"
        )
        labels = list(state.get(options_key, {}))
        if state.get(picker_key) not in labels:
            state.pop(picker_key, None)
        st.selectbox(
            "候选对象", labels, key=picker_key, index=None,
            on_change=_choose_candidate, args=(factor_id, picker_key, role_key, options_key),
        )
    if benchmark_problem == "ambiguous" and benchmark_options:
        picker_key = f"factor_pick_benchmark_{factor_id}" if picker_conflict else f"factor_pick_{factor_id}"
        options_key = f"factor_pick_options_benchmark_{factor_id}"
        state[options_key] = benchmark_options
        labels = list(benchmark_options)
        if state.get(picker_key) not in labels:
            state.pop(picker_key, None)
        st.selectbox(
            "基准候选对象", labels, key=picker_key, index=None,
            on_change=_choose_benchmark, args=(definition, picker_key, options_key),
        )

    if teaching:
        st.caption("教学样例已载入，所选对象及期间待计算核对")
    elif day is not None:
        label = source_labels[_source_key(source_ref)] if source_ref is not None else (
            "暂无可用版本" if access_error is not None else "待选版本"
        )
        cutoff_text = f"{cutoff_value.astimezone(CN):%Y-%m-%d %H:%M:%S}" if archive_replay and cutoff_value else (
            f"{cutoff_time:%H:%M}" if cutoff_time is not None else "待填"
        )
        st.caption(
            f"本次请求 {day} {_request_kind(definition)} · 来源 {label} · "
            f"截止 {cutoff_text}（北京时间）"
        )
        if not source_unavailable and not checking_source and not archive_replay:
            st.caption(f"资料核对 · {_request_availability(selection, day)}")
    if selection is not None and selection.source is not None:
        for basis in selection.basis:
            if basis["kind"] == "disclosure":
                st.caption(f"财报报告期 {basis['period']} · 公开于 {basis['published_at']}")
        for reason in dict.fromkeys(gap["reason"] for gap in selection.gaps):
            st.caption(reason)
    has_object_input = teaching or any(token for token in tokens) or any(item["token"] for item in results)
    if has_object_input and not checking_source and not archive_replay:
        if day is None and isinstance(source_ref, DailyRef):
            st.error("请选择观察日。")
        elif day is None or cutoff_time is None:
            st.error("请补齐观察日与信息截止。")

    presets, reset = st.columns([2, 1], vertical_alignment="bottom")
    preset = presets.selectbox(
        "参数预设", definition.presets, key=f"factor_preset_{factor_id}",
        on_change=_preset_changed, args=(definition,),
    )
    reset.button(
        "恢复默认", key=f"factor_reset_{factor_id}", type="tertiary",
        on_click=_bind_click, args=(f"factor_reset_{factor_id}", factor_id),
    )
    raw_key = f"factor_parameters_{factor_id}_{preset}"
    if raw_key not in state:
        state[raw_key] = _dump(_initial_parameters(definition, preset, local=not teaching, roles=roles))
    controls = st.container(key="factor_parameters")
    advanced = st.expander("高级参数 · 查看有效配置")
    if isinstance(source_ref, DailyRef):
        advanced.caption(f"固定数据序号 {source_ref.sequence} · {_daily_root_label(source_ref)}")
    elif source_ref is not None:
        advanced.caption(f"完整版本编号 {_source_key(source_ref)}")
    if factor_id in MOMENTUM_PRICE_FACTORS and raw_key in state:
        try:
            stored = _parameter_updates(state.get(raw_key, "{}"))
        except ValueError:
            stored = {}
        if stored.get("months") and stored.get("skip") != 0:
            state[raw_key] = _dump(dict(stored, skip=0))
    raw = advanced.text_area(
        "完整计算参数", value=None, key=raw_key, on_change=_advanced_changed, args=(definition, raw_key),
    )
    updates = None
    try:
        updates = _parameter_updates(raw)
    except ValueError as error:
        field = f"{error.field} " if hasattr(error, "field") else ""
        controls.error(f"参数错误 · {field}{error}。请修正高级参数或恢复默认。")
    if isinstance(updates, dict) and factor_id in MOMENTUM_PRICE_FACTORS and updates.get("months"):
        updates = dict(updates, skip=0)
    parameters = (
        json.loads(_dump({**definition.presets[preset], **updates})) if isinstance(updates, dict)
        else json.loads(_dump(definition.presets[preset]))
    )
    for key in _role_names(definition):
        parameters[key] = roles.get(key, "")
    if factor_id in MOMENTUM_PRICE_FACTORS and parameters.get("months"):
        parameters["skip"] = 0
    if factor_id == "robust_cross_section_z" and parameters.get("component") == "traded_amount":
        nested = parameters.get("component_parameters")
        if isinstance(nested, dict) and nested.get("mode"):
            parameters["mode"] = nested["mode"]
    descriptions = parameter_descriptions(definition)
    months_mode = bool(parameters.get("months")) and factor_id in MOMENTUM_PRICE_FACTORS
    component_errors = []
    with controls:
        timing_columns = (
            dict(zip(("window", "skip"), st.columns(2), strict=True))
            if {"window", "skip"} <= parameters.keys() and not months_mode else {}
        )
        for name, value in parameters.items():
            if name == "benchmark" or (months_mode and name in ("window", "skip")):
                continue
            if example_open and name in _ROLE_PARAMETERS:
                # 示例内的身份参数只取随包声明的值，不提供编辑框。
                continue
            spec = descriptions.get(name)
            if spec is None:
                continue
            if not isinstance(updates, dict):
                kind = spec["kind"]
                numeric = kind in (int, float) and type(value) in (int, float) and math.isfinite(value)
                if not (numeric or kind in (bool, str) and type(value) is kind):
                    continue
                if spec["minimum"] is not None and value < spec["minimum"]:
                    continue
            if name != "components":
                with timing_columns.get(name, nullcontext()):
                    _parameter_control(
                        raw_key, (name,), value, _parameter_label(spec), factor_id=factor_id,
                        choices=spec["choices"], minimum=spec["minimum"], disabled=updates is None,
                    )
            else:
                if not isinstance(value, dict):
                    component_errors.append("components 需要 JSON 对象")
                    continue
                setting_labels = {"weight": "权重", "direction": "方向", "neutralize": "中性化", "source": "权重出处"}
                child_labels = {
                    "basis": "价格口径", "direction": "方向", "event_type": "事项类型",
                    "filter": "筛选条件", "filter_window": "筛选窗口（交易日）",
                    "forecast_aggregation": "预测汇总口径", "level": "网格级别",
                    "multiplier": "倍数", "period": "报告期",
                }
                for component, settings in value.items():
                    path = f"components.{component}"
                    try:
                        child = get_factor(component)
                    except KeyError:
                        component_errors.append(f"{path} 未登记的截面分量")
                        continue
                    if not isinstance(settings, dict):
                        component_errors.append(f"{path} 需要 JSON 对象")
                        continue
                    st.caption(child.name)
                    child_descriptions = parameter_descriptions(child)
                    for field, setting in settings.items():
                        if field == "parameters":
                            if not isinstance(setting, dict):
                                component_errors.append(f"{path}.parameters 需要 JSON 对象")
                                continue
                            for key, parameter in setting.items():
                                child_spec = child_descriptions.get(key)
                                if child_spec is None:
                                    continue
                                label = (
                                    child_labels.get(key) if child_spec["label"] == key
                                    else _parameter_label(child_spec)
                                )
                                if not label:
                                    continue
                                _parameter_control(
                                    raw_key, (name, component, field, key), parameter, label, factor_id=factor_id,
                                )
                        elif label := setting_labels.get(field):
                            help_text = "正向（+1）保留分量标准分，反向（−1）反转分量标准分，再乘以权重。"
                            _parameter_control(
                                raw_key, (name, component, field), setting, label, factor_id=factor_id,
                                help_text=help_text if field == "direction" else None,
                            )
    for error in component_errors:
        controls.error(f"参数错误 · {error}")
    if component_errors:
        updates = None
    trial = None
    subjects = canonical_subjects
    if (
        not subjects and not teaching and "配对" in definition.subject_kind
        and source_ref is not None and day is not None and cutoff_time is not None
        and isinstance(updates, dict)
    ):
        # 配对一侧留空时仍让冻结请求给出结构性提示，而不是只显示“请先确认对象”。
        partial = tuple(
            item["candidate"]["code"] if item["candidate"] else (item["token"] or "")
            for item in results
        )
        if len(partial) == 2 and any(partial):
            subjects = partial
    if (
        isinstance(updates, dict) and not benchmark_problem
        and (not problems or subjects != canonical_subjects)
        and day is not None and cutoff_time is not None
        and (teaching or (source_ref is not None and subjects))
    ):
        if teaching:
            subjects = example_subjects
        if subjects:
            try:
                trial = build_trial(
                    choices["教学样例"] if teaching else source_ref,
                    FactorRequest(factor_id, subjects, day, cutoff_value, updates, archive_replay=archive_replay),
                )
            except ValueError as error:
                controls.error(f"参数错误 · {getattr(error, 'field', '')} {error}")

    display_only = False
    if (
        not archive_replay and trial is None and problems and not benchmark_problem and isinstance(updates, dict)
        and source_ref is not None and day is not None and cutoff_time is not None
    ):
        raw_subjects = (
            tuple(text for _, _, text in role_inputs) if "配对" in definition.subject_kind
            else tuple(role_inputs[0][2].split()) if role_inputs else ()
        )
        if raw_subjects and all(raw_subjects):
            try:
                trial = build_trial(
                    source_ref,
                    FactorRequest(factor_id, raw_subjects, day, datetime.combine(day, cutoff_time, CN), updates),
                )
                display_only = True
            except ValueError:
                trial = None

    _parameter_hint(definition, parameters)
    preview_trial = trial
    if trial is not None and not checking_source and not archive_replay:
        try:
            preview_trial = preview_session(store, trial, selection)
        except _DATA_READ_ERRORS:
            st.warning("无法核对固定发布的交易日历。")
            return None, False, trial.request.parameters, "暂时无法读取所选版本，请重试。"
        if preview_trial.trade_date != trial.trade_date:
            reason = "周末" if trial.trade_date.weekday() >= 5 else "已证休市"
            st.write(
                f"{'、'.join(trial.subjects)} · {trial.trade_date} {reason}，"
                f"预计按 {preview_trial.trade_date} 的 {preview_trial.cutoff:%H:%M}（北京时间）核对资料。"
            )
        _momentum_hint(
            store, definition, trial.source, preview_trial.trade_date, trial.request.parameters,
            sample if teaching else None, cutoff=preview_trial.cutoff, subjects=trial.subjects,
        )

    state["factor_return_state"] = {
        **_record_draft(factor_id),
        **{key: state[key] for key in _POSITION_KEYS if key in state},
    }
    if not _example_open(factor_id):
        _remember_conditions(
            definition, source_key=source_key if source_manual else None, source_manual=source_manual,
            teaching=teaching, day=day, date_manual=bool(state.get(f"factor_date_manual_{factor_id}")),
            cutoff=cutoff_time, cutoff_manual=bool(state.get(f"factor_cutoff_manual_{factor_id}")),
            subjects=canonical_subjects or (tuple(subjects) if trial is not None else tuple()),
            context=state.get(f"factor_browse_context_{factor_id}"),
            roles=state.get(f"factor_bound_roles_{factor_id}") or {},
        )
    if trial is None:
        return None, False, parameters, _FINDING_INPUT if source_check is not None else access_error
    if display_only:
        advanced.caption("本次有效参数")
        advanced.code(_dump(trial.request.parameters), language="json")
        return trial, False, trial.request.parameters, access_error

    advanced.caption("本次有效参数")
    advanced.code(_dump(trial.request.parameters), language="json")
    try:
        preview = preview_inputs(store, preview_trial)
    except _DATA_READ_ERRORS:
        st.warning("无法核对固定发布的覆盖与当前读权。")
        return None, False, trial.request.parameters, "暂时无法读取所选版本，请重试。"
    states = {"covered": "已具备", "missing": "缺输入", "denied": "用途受限", "pending": "待计算核对"}
    with st.expander("输入覆盖与许可"):
        for check in preview.checks:
            period = " 至 ".join(str(check[key]) for key in ("start", "end") if check.get(key) is not None)
            source = " / ".join(str(check[key]) for key in ("source", "product") if check.get(key))
            st.write(
                f"{states[check['state']]} · {check['subject']} · {check['field']} · "
                f"{period} · {check['purpose']} · {source} · {check['reason']}"
            )
    return (
        trial, preview.can_submit and not problems and not benchmark_problem, trial.request.parameters,
        None if preview.can_submit else _NO_VERSION_INPUT,
    )

_TEACHING_HEADINGS = ("## 教学手算", "## 教学演算与易误读之处")


def _teaching_narrative(definition):
    """档案里的教学段落只属于对应示例，作为示例演算原文展示。"""
    card = files("hetu_quant.factors").joinpath("cards", f"{definition.factor_id}.md").read_text(encoding="utf-8")
    for heading in _TEACHING_HEADINGS:
        section = card.partition(heading)[2].strip()
        if section:
            return section.split("\n\n", 1)[0].strip()
    return None


def _apply_example_click(definition, bound_clicks):
    factor_id = definition.factor_id
    enter_key = "factor_load_teaching"
    exit_key = f"factor_example_exit_{factor_id}"
    # 同一轮可能还有参数失焦回调。等它写完原草稿，再切换示例并清理旧控件。
    if bound_clicks.get(enter_key) == factor_id:
        _open_example(definition)
    elif bound_clicks.get(exit_key) == factor_id:
        _close_example(definition)


def _factor_example(definition):
    factor_id = definition.factor_id
    sample = teaching_document(TeachingSource(definition.example_id))
    with st.container(key=f"factor_example_{factor_id}"):
        st.subheader("公式示例（合成数据）")
        subjects = "、".join(sample["subjects"])
        st.markdown(
            f"**示例问题**　用合成证券 {subjects} 演示「{definition.name}」"
            f"在 {sample['trade_date']} 的计算口径，单位 {definition.unit}。"
        )
        st.caption(
            f"合成对象 {subjects} · 观察日 {sample['trade_date']} · 单位 {definition.unit} · "
            f"参数 {json.dumps(definition.defaults, ensure_ascii=False)}"
        )
        st.code(
            json.dumps(
                {"subjects": sample.get("subjects"), "trade_date": sample.get("trade_date"),
                 "tables": sorted(sample.get("tables", {}))},
                ensure_ascii=False, indent=2,
            ),
            language="json",
        )
        if narrative := _teaching_narrative(definition):
            st.markdown("**示例演算**")
            st.markdown(narrative)
        example = files("hetu_quant.factors").joinpath("examples", f"{definition.example_id}.json")
        st.download_button(
            "下载本示例输入（JSON）",
            example.read_bytes(),
            file_name=f"{definition.example_id}.json",
            mime="application/json",
            key=f"factor_example_download_{factor_id}",
        )
        bars = sample.get("tables", {}).get("daily_bars") or []
        days = sorted(str(row["date"]) for row in bars if row.get("date") is not None)
        span = f"{min(days)} 至 {max(days)}" if days else "无逐日行情"
        st.caption(
            f"字段说明：`subjects` 是对象（{subjects}），`trade_date` 是观察日（{sample['trade_date']}），"
            f"`tables.daily_bars` 是逐日行情（{len(bars)} 行，{span}）。"
        )
        st.caption("在右侧或下方「试算配置」点「计算因子」即用示例输入显式复算，只登记教学来源；退出示例恢复研究草稿。")
        exit_key = f"factor_example_exit_{factor_id}"
        st.button(
            "返回本地数据试算", key=exit_key, on_click=_bind_click, args=(exit_key, factor_id),
        )


def _factor_profile(definition):
    factor_id = definition.factor_id
    st.html(f"""
        <article class="factor-profile" aria-labelledby="selected-factor-title">
          <p class="factor-class">{escape(factor_id)}</p>
          <h2 id="selected-factor-title">{escape(definition.name)}</h2>
          <p class="factor-intro"><strong>衡量什么</strong>　{escape(_catalog_description(definition))}</p>
        </article>
    """)


def _factor_documents(definition):
    factor_id = definition.factor_id
    with st.expander("完整档案 · 公式与示例"):
        if not _example_open(factor_id):
            enter_key = "factor_load_teaching"
            st.button("用合成数据演示公式", key=enter_key, on_click=_bind_click, args=(enter_key, factor_id))
        st.caption(
            f"适用对象 · {'、'.join(definition.subject_kind)} | "
            f"输出 · {definition.output_label} / {definition.unit}"
        )
        st.markdown(files("hetu_quant.factors").joinpath("cards", f"{factor_id}.md").read_text(encoding="utf-8"))
        if definition.direction:
            st.caption(f"比较方向 · {definition.direction}")
    with st.expander("实际 Python 源码"):
        st.code(inspect.getsource(definition.compute), language="python")
    with st.expander("公式所属模块（含共用计算）"):
        module = inspect.getmodule(definition.compute)
        if module is not None:
            st.code(inspect.getsource(module), language="python")


def _factor_validation(root, definition, parameters):
    factor_id = definition.factor_id
    evidence_root = Path(os.environ.get("HETU_FACTOR_EVIDENCE_ROOT") or root)
    selftest = (
        read_selftest(evidence_root, factor_id, definition.version, parameters)
        if parameters is not None
        else {"status": "untested", "cases": []}
    )
    st.subheader(f"逻辑自测 · {_STATES[selftest['status']]}")
    st.caption(f"收据目录 {evidence_root.resolve()}")
    if selftest["status"] == "passed":
        count = selftest.get("formula_cases", 0)
        st.caption(f"基础用例通过，已保存 {count} 项公式专项断言。展开查看各用例的实际证明范围。")
    with st.expander("测试用例、独立预期与实际值"):
        st.caption("历史缺证检查只证明对应资料不足。公式专项列出输入变化、独立期望及实际输出。")
        st.json(
            [{key: value for key, value in row.items() if key != "replay"} for row in selftest["cases"]], expanded=False
        )
        replayable = {}
        for row in selftest["cases"]:
            if "replay" not in row and "execution_parameters" not in row:
                continue
            try:
                replay_request(row)
            except ValueError as error:
                st.warning(f"{row['case_id']} 收据缺少可复算资料。{error}")
            else:
                replayable[row["receipt"]] = row
        if replayable:
            selected = st.selectbox(
                "选择要复算的合成收据",
                replayable,
                format_func=lambda key: (
                    replayable[key]["case_id"] + " · " + str(replayable[key]["execution_parameters"])
                ),
                key=f"factor_replay_{factor_id}",
            )
            row = replayable[selected]
            package = {key: row[key] for key in ("factor_id", "execution_parameters", "replay")}
            package["tested_parameters"] = row.get("tested_parameters", row["parameters"])
            st.download_button(
                "下载此收据的精确输入",
                json.dumps(package, ensure_ascii=False, indent=2),
                file_name=f"{factor_id}-receipt-input.json",
                mime="application/json",
            )
            if st.button("复算所选收据", key="factor_replay_compute"):
                try:
                    render_result(asdict(replay_selftest(row)))
                except (KeyError, OSError, ValueError) as error:
                    st.error(f"无法复算收据。{error}")
    st.subheader("效果未验证")
    st.json(
        dict(
            definition.effect_validation,
            关联=dict(factor_id=factor_id, version=definition.version, parameters=parameters),
        ),
        expanded=False,
    )
    with st.expander("调研条目去向"):
        st.markdown("\n".join(f"- {topic}" for topic in _RESEARCH_TOPICS))




def _render_navigation_hook():
    """一次性前端钩子：恢复返回焦点，或在窄屏定位简介/结果；找不到目标时静默跳过。"""
    state = st.session_state
    focus = state.pop("factor_return_focus", None)
    scroll = state.pop("factor_scroll_target", None)
    if not focus and not scroll:
        return
    actions = []
    if isinstance(focus, dict):
        actions.append(dict(mode="focus", key=focus.get("key"), text=focus.get("text") or ""))
    elif focus:
        actions.append(dict(mode="focus", key=str(focus), text=""))
    if scroll:
        actions.append(dict(mode="scroll", target=scroll))
    payload = json.dumps(actions, ensure_ascii=False)
    script = """<script>
(function () {
  try {
    var doc = window.parent.document;
    var actions = __PAYLOAD__;
    var narrow = window.parent.matchMedia("(max-width: 720px)").matches;
    actions.forEach(function (action) {
      var el = null;
      if (action.mode === "focus") {
        if (action.key) {
          var wrapper = doc.querySelector(".st-key-" + CSS.escape(action.key));
          if (wrapper) { el = wrapper.querySelector("button"); }
        }
        if (!el && action.text) {
          el = Array.prototype.find.call(doc.querySelectorAll("button"), function (node) {
            return (node.innerText || "").trim() === action.text;
          }) || null;
        }
      } else if (action.mode === "scroll" && narrow) {
        if (action.target === "intro") {
          el = doc.querySelector("#selected-factor-title");
        } else if (action.target === "result") {
          el = doc.querySelector(".st-key-factor_result_summary, [class*='st-key-factor_result_summary_']");
        }
      }
      if (!el) { return; }
      if (action.mode === "focus") {
        el.focus({ preventScroll: true });
      }
      el.scrollIntoView({ block: "center" });
    });
  } catch (error) { /* 目标不存在或跨源时静默跳过 */ }
})();
</script>"""
    st.iframe(script.replace("__PAYLOAD__", payload), height=1)


def render_factor_page(store, root):
    # 每次重绘先在页面边界取走全部绑定点击，再处理编辑与跳转。
    bound_clicks = _take_bound_clicks()
    if st.session_state.pop("factor_restore_draft", False):
        saved = st.session_state.get("factor_return_state", {})
        example_open = any(
            value and key.startswith("factor_example_open_") for key, value in st.session_state.items()
        )
        if "factor_browse_incoming" in st.session_state and example_open:
            # 数据页带入只恢复浏览位置；示例的表单值不得在合并之后再次回填，
            # 该因子的本地草稿由示例快照恢复。
            st.session_state.update({key: value for key, value in saved.items() if key in _POSITION_KEYS})
        else:
            st.session_state.update(saved)
    st.header("因子试验工作台")
    with library_read_scope(index_dir=root / "member-index"), st.container(key="factor_desk"):
        with st.container(key="factor_catalog"):
            directory_open = st.session_state.get("factor_directory_open", False)
            is_open = "expanded" if directory_open else "collapsed"
            st.html(f'<span class="factor-directory-{is_open}" hidden></span>')
            toggle = st.empty()
            with st.container(key="factor_catalog_contents"):
                st.subheader("因子目录")
                definition = _catalog()
            directory_label = f"因子目录 · {definition.name}" if definition else "因子目录"
            if toggle.button(
                "收起因子目录" if directory_open else directory_label,
                key="factor_directory_toggle", width="stretch",
            ):
                st.session_state["factor_directory_open"] = not directory_open
                st.rerun()
        previous = st.session_state.get("factor_draft_id")
        if previous is not None and (definition is None or previous != definition.factor_id):
            _record_draft(previous)
        if definition is None:
            # 零命中或原选中项被排除：保留筛选、选中项与已保存草稿，收起配置和运行入口。
            # 目录不渲染时 Streamlit 会清理表单控件状态；示例上下文先退回研究草稿，
            # 返回后由 factor_drafts 恢复。
            _close_other_examples(keep=None)
            st.session_state.pop("factor_draft_id", None)
            return
        if bound_clicks.get(f"factor_reset_{definition.factor_id}") == definition.factor_id:
            _set_default(definition)
        _apply_example_click(definition, bound_clicks)
        with st.container(key="factor_intro"):
            _factor_profile(definition)
            if _example_open(definition.factor_id):
                _factor_example(definition)
        with st.container(key="factor_sheet"):
            trial, can_submit, parameters, input_notice = _form(store, definition)
            actions = st.container()
        with st.container(key="factor_center"):
            _run_controls(store, trial, can_submit, actions, bound=bound_clicks, input_notice=input_notice)
            with st.container(key="factor_reference"):
                _factor_documents(definition)
                _factor_validation(root, definition, parameters)
        _render_navigation_hook()
