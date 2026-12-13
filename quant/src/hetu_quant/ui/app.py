"""04.3 网页研究闭环：数据、研究提交、任务找回、两榜阅读与导出。

Streamlit 只负责交互与读取：刷新只查询，提交使用持久化提交标识，
图表只读 03 保存的序列，导出不重新计算、不提交新任务。
root 默认仓库下 .hetu/quant；测试以 HETU_QUANT_ROOT 指向临时目录。
"""

from __future__ import annotations

import hashlib
import json
import os
import sqlite3
import tempfile
import uuid
from datetime import date, datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

import pandas as pd
import streamlit as st

from hetu_quant.backtest_models import backtest_definition_to_dict
from hetu_quant.data import DataStore
from hetu_quant.experiments import ExperimentStore
from hetu_quant.jobs import JobService
from hetu_quant.models import (
    PURPOSES,
    DataRequest,
    RankingDefinition,
    SnapshotRef,
    data_request_to_dict,
    ranking_definition_to_dict,
)
from hetu_quant.ranking import (
    freeze_ranking_protocol,
    prepare_ranking_inputs,
    resolve_ranking_parameters,
)
from hetu_quant.reporting import deferred_result_download, export_result, require_after_close_download
from hetu_quant.ui.data_page import (
    browsable_libraries,
    render_archive,
    render_library,
    render_maintenance,
    render_maintenance_job,
    submit_data_plan,
)
from hetu_quant.ui.submission import bind_click, take_click

CN = ZoneInfo("Asia/Shanghai")

_PAGES = ("因子库", "数据", "研究提交", "策略目录", "回测", "任务列表", "结果与导出")

_DEFINITION_ENCODERS = {
    "data": data_request_to_dict,
    "maintenance": dict,
    "ranking": ranking_definition_to_dict,
    "backtest": backtest_definition_to_dict,
}


# ---- 接缝：测试以替身隔离网络与长计算，生产走真实实现 ----


def _data_root() -> Path:
    env = os.environ.get("HETU_QUANT_ROOT")
    if env:
        return Path(env)
    return Path(__file__).resolve().parents[4] / ".hetu" / "quant"


def _make_store(root: Path) -> DataStore:
    return DataStore(root)


def _parse_cn(text: str) -> datetime:
    parsed = datetime.fromisoformat(text.strip())
    if parsed.tzinfo is None or parsed.utcoffset() is None:
        raise ValueError("as_of 必须带 Asia/Shanghai 时区偏移（如 +08:00）")
    if parsed.utcoffset() != timedelta(hours=8):
        raise ValueError("as_of 必须处于 Asia/Shanghai 时区")
    return parsed.astimezone(CN)


# ---- 数据页 ----


# 快照来源记录可能显式登记的业务日或期间；任何同名 date/period 只有在此列明才
# 当作业务时点，不从表内容、取得时刻或覆盖边界反推。
_BUSINESS_TIME_KEYS = ("business_day", "business_date", "business_period", "report_period", "period")


def _source_time(value) -> str:
    """按原件已有精度写北京时间；没有值写「未知」，不用取得时刻补齐。"""
    if value is None:
        return "未知"
    text = str(value).strip()
    if not text:
        return "未知"
    try:
        moment = datetime.fromisoformat(text)
    except ValueError:
        return text
    if moment.tzinfo is not None:
        moment = moment.astimezone(CN)
    # 仅能证明日期时保留日期精度，不补时分，也不暗示收盘前已知。
    if len(text) == 10:
        return moment.date().isoformat()
    if moment.second or moment.microsecond:
        return moment.strftime("%Y-%m-%d %H:%M:%S")
    return moment.strftime("%Y-%m-%d %H:%M")


def _business_time(source: dict) -> str:
    """只取来源记录里显式列出的业务日或期间；缺失即「未知」。"""
    for key in _BUSINESS_TIME_KEYS:
        value = source.get(key)
        if isinstance(value, str) and value.strip():
            return value.strip()
    start, end = source.get("business_start"), source.get("business_end")
    if all(isinstance(item, str) and item.strip() for item in (start, end)):
        return f"{start.strip()} 至 {end.strip()}"
    return "未知"


def _range_text(start, end) -> str:
    def normalize(value) -> str:
        text = str(value).strip()
        if len(text) == 8 and text.isdigit():
            return f"{text[:4]}-{text[4:6]}-{text[6:]}"
        return text

    return f"{normalize(start)} 至 {normalize(end)}"


def _query_range(query) -> str:
    """来源项自带查询范围时另列；范围不被推成单一业务日。"""
    if not isinstance(query, dict):
        return "不适用"
    params = query.get("params") if isinstance(query.get("params"), dict) else query
    start = params.get("start") or params.get("start_date")
    end = params.get("end") or params.get("end_date")
    if not start or not end:
        return "不适用"
    return _range_text(start, end)


def _snapshot_source_row(snapshot_id: str, item: dict, failures: dict) -> dict:
    """单项来源的时点行：公开、取得、业务与查询范围各自独立，不跨行借值。"""
    source = item.get("source") or {}
    return {
        "快照": snapshot_id,
        "产品": item.get("product_id", ""),
        "原始来源": source.get("name", ""),
        "费用": source.get("fee_class", ""),
        "公开时点": _source_time(source.get("published_at")),
        "取得时点": _source_time(source.get("obtained_at")),
        "业务时点": _business_time(source),
        "查询范围": _query_range(item.get("query")),
        "本次更新失败": failures.get(item.get("product_id"), ""),
    }


def _readable_item(store: DataStore, mode: str, item: dict) -> bool:
    try:
        store.check_access(mode, store.product(item.get("product_id", "")), operation="read")
    except (PermissionError, KeyError, ValueError):
        return False
    return True


def _restricted_row(row: dict) -> dict:
    """未获准读取时不展示原时刻、原件坐标或失败原文；保留快照、产品与费用。"""
    return {
        **row,
        "原始来源": "受限",
        "公开时点": "受限",
        "取得时点": "受限",
        "业务时点": "受限",
        "查询范围": "受限",
        # 失败文本可能带来源 URL 或路径，受限行只标状态。
        "本次更新失败": "受限" if row.get("本次更新失败") else "",
    }


def _authorized_range(request, product_id: str) -> str:
    """快照只记录查询范围时另列范围，不据此推定单一业务日。"""
    if not isinstance(request, dict):
        return ""
    products = {str(pid) for pid in request.get("product_ids") or ()}
    start, end = request.get("start"), request.get("end")
    if product_id not in products or not start or not end:
        return ""
    return _range_text(start, end)


def _page_data(root: Path, store: DataStore) -> None:
    from hetu_data.daily_store import daily_state
    from hetu_data.library import library_read_scope
    from hetu_data.ui.data_page import render_daily_inputs

    from hetu_quant.ui.factor_navigation import render_factor_data

    st.header("数据")
    has_daily = daily_state(store) is not None
    # 只有显式查看依据的本次跳转或证据页内重绘占用定位；普通侧栏进入照常查询。
    if st.session_state.get("factor_evidence_location") and st.session_state.get("factor_evidence_view"):
        with library_read_scope(index_dir=_data_root() / "member-index"):
            render_factor_data(store)
        return
    show = st.radio("查看", ["档案与维护", "因子输入"], horizontal=True, key="factor_data_mode")
    if show == "因子输入":
        location = st.session_state.pop("factor_browser_location", None)
        if has_daily and st.radio(
            "发布类型", ["按日数据", "库或快照"], horizontal=True, key="factor_data_input_kind",
        ) == "按日数据":
            render_daily_inputs(store, location=location)
        else:
            with library_read_scope(index_dir=_data_root() / "member-index"):
                render_factor_data(store, browser_location=location)
        return
    libraries = browsable_libraries(store)
    unreadable_snapshots: list[tuple[str, Exception]] = []
    archives = store.list_snapshot_ids(
        daily_only=True,
        on_unreadable=lambda sid, error: unreadable_snapshots.append((sid, error)),
    )
    for sid, error in unreadable_snapshots:
        st.warning(f"快照 {sid} 清单损坏或不可读（{error}），已跳过；其余有效快照仍可使用。")
    choices = (["库发布"] if libraries or has_daily else []) + (["档案快照"] if archives else [])
    if st.session_state.get("library_suggested") and libraries:
        st.session_state["archive_query_kind"] = "库发布"
    if choices:
        kind = st.radio("查询来源", choices, key="archive_query_kind", horizontal=True)
        with st.container(border=True, key="platform_panel_archive"):
            if kind == "库发布":
                with library_read_scope(index_dir=_data_root() / "member-index"):
                    render_library(store, compact=True, libraries=libraries)
            else:
                selected = st.selectbox("档案快照", archives, key="archive_snapshot")
                try:
                    render_archive(store, SnapshotRef(snapshot_id=selected, root=root), compact=True)
                except (OSError, ValueError, KeyError, PermissionError) as error:
                    st.error(f"快照 {selected} 无法读取。{error}。可重新选择档案。")
    else:
        st.info("尚无已发布日线档案。可在下方导入文件或检查维护计划。")
    with st.expander("数据根与读取说明"):
        st.caption(f"数据根：{root.resolve()}")
        st.info("更新入口默认 free。本地查询按所选发布及当前读取授权核验。")
    def submit_maintenance(plan) -> None:
        tasks = ExperimentStore(root)
        job = submit_data_plan(tasks, plan)
        if job is not None:
            st.session_state["data_task_receipt"] = (str(tasks.root), job.job_id, "maintenance")

    with st.expander("维护、产品来源与导入"):
        render_maintenance(store, submit_maintenance, libraries=libraries)
        _data_task_receipt()
        st.subheader("产品与来源")
        rows = []
        for product_id, product in sorted(store.config.get("products", {}).items()):
            permission = product.get("permission") or {}
            rows.append(
                {
                    "产品": product_id,
                    "提供方": product.get("provider", ""),
                    "费用": product.get("fee_class", ""),
                    "权限": permission.get("status", ""),
                    "市场": ",".join(product.get("markets", []) or []),
                    "来源说明": permission.get("basis", ""),
                }
            )
        st.dataframe(pd.DataFrame(rows), hide_index=True, key="product_table")
        st.subheader("最后成功截止")
        last_success = store._last_success()
        if last_success:
            st.markdown(
                "\n".join(
                    f"- {product_id}：{at}"
                    for product_id, at in sorted(last_success.items())
                )
            )
        else:
            st.markdown("- 尚无成功更新记录")
        st.subheader("已发布快照（原始来源 / 公开时点 / 取得时点 / 业务时点 / 本次更新失败）")
        all_snapshot_ids = store.list_snapshot_ids(on_unreadable=lambda sid, error: None)
        load_snapshot_details = len(all_snapshot_ids) <= 32 or st.session_state.get("show_all_snapshot_details", False)
        if not load_snapshot_details:
            st.caption(f"共 {len(all_snapshot_ids):,} 个有效已发布快照。为避免首次进页全量解析清单，按需展开详情。")
            if st.button("展开全部快照详情", key="expand_snapshot_table"):
                st.session_state["show_all_snapshot_details"] = True
                load_snapshot_details = True
        if load_snapshot_details:
            snapshots = store._published_manifests(labels_only=True, on_unreadable=lambda sid, error: None)
            snap_rows = []
            readable: dict[tuple[str, str], bool] = {}
            for snapshot_id, manifest in snapshots:
                failures = {
                    item.get("product_id"): item.get("error", "")
                    for item in manifest.get("failures", [])
                }
                mode = str(manifest.get("mode", "free"))
                request = manifest.get("request")
                for item in manifest.get("items", []):
                    row = _snapshot_source_row(snapshot_id, item, failures)
                    scope = (mode, row["产品"])
                    if scope not in readable:
                        readable[scope] = _readable_item(store, mode, item)
                    if not readable[scope]:
                        row = _restricted_row(row)
                    elif row["查询范围"] == "不适用":
                        row["查询范围"] = _authorized_range(request, row["产品"]) or "不适用"
                    snap_rows.append(row)
            if snap_rows:
                st.dataframe(pd.DataFrame(snap_rows), hide_index=True, key="snapshot_table")
        st.caption(
            "原始来源以快照 manifest 声明为准；“本地导入”不算原始来源，"
            "付费文件不得改标免费。"
        )
        with st.expander("文件导入（manifest + 文件路径）"):
            manifest_text = st.text_input("manifest 路径", key="import_manifest_path")
            files_text = st.text_input(
                "文件路径（逗号分隔）", key="import_files_paths"
            )
            if st.button("执行导入", key="import_files_btn"):
                try:
                    files = tuple(
                        Path(item.strip())
                        for item in files_text.split(",")
                        if item.strip()
                    )
                    ref = store.import_files(Path(manifest_text), files)
                except Exception as error:  # noqa: BLE001 - 缺口如实展示
                    st.error(f"导入失败：{type(error).__name__}: {error}")
                else:
                    st.success(f"导入完成：快照 {ref.snapshot_id}")
        st.subheader("缺口更新（仅免费源）")
        product_ids = sorted(store.config.get("products", {}).keys())
        chosen = st.multiselect(
            "产品", product_ids, default=product_ids, key="gap_products"
        )
        codes_text = st.text_input("代码（逗号分隔；目录/日历产品可留空）", key="gap_codes")
        col_start, col_end = st.columns(2)
        start = col_start.date_input("开始", value=date(2024, 1, 1), key="gap_start")
        end = col_end.date_input("结束", value=date(2024, 6, 30), key="gap_end")
        as_of_text = st.text_input(
            "信息截止 as_of（Asia/Shanghai）",
            value=datetime.now(CN).isoformat(),
            key="gap_as_of",
        )
        purpose = st.selectbox("用途", list(PURPOSES), key="gap_purpose")
        if st.button("执行缺口更新", key="update_data"):
            try:
                codes = tuple(
                    item.strip() for item in codes_text.split(",") if item.strip()
                )
                request = DataRequest(
                    product_ids=tuple(chosen),
                    codes=codes,
                    start=start,
                    end=end,
                    as_of=_parse_cn(as_of_text),
                    purpose=purpose,
                    mode="free",
                )
            except ValueError as error:
                st.error(f"请求无效：{error}")
            else:
                _submit(ExperimentStore(root), "data", request)


# ---- 研究提交 ----


def _new_submission_id() -> str:
    return f"ui-{uuid.uuid4().hex[:12]}"


# 绑定生命周期：session_state 中的 (definition_id, submission_id, job_id) 绑定
# 只在绑定任务尚未终结（queued/running/cancel_requested）时复用，用于识别
# 同一次提交操作在 Streamlit rerun 中的传输重发；任务进入终态
# （succeeded/failed/cancelled/interrupted）后绑定清除，用户再次点击提交视为
# 新的明确提交操作，生成新定义与新提交标识。
_ACTIVE_JOB_STATES = ("queued", "running", "cancel_requested")


def _binding_expired(service: JobService, bound: tuple) -> bool:
    """绑定不可检查（旧格式/任务缺失）或绑定任务已终结时视为过期。"""
    if len(bound) < 3:
        return True
    try:
        return service.get(bound[2]).state not in _ACTIVE_JOB_STATES
    except KeyError:
        return True


def _task_location(root) -> tuple[str, bool]:
    """以实际接收提交的任务库为准，按解析后的目录与主列表研究根比较。"""
    research = _data_root().resolve()
    actual = Path(root).resolve()
    if actual == research:
        return f"存放于研究根 {actual}；在侧栏「任务列表」按任务号查找。", True
    return (
        f"存放于数据根 {actual}（与当前研究根 {research} 不同）；"
        "主网页「任务列表」只读取研究根，请用该数据根打开独立数据网页「任务列表」查找："
        f"hetu-data web --root {actual}",
        False,
    )


def _data_task_receipt() -> None:
    """数据页回执写种类、任务号和实际存放位置；分根不提供指向错误列表的跳转。"""
    receipt = st.session_state.get("data_task_receipt")
    if not receipt:
        return
    stored_root, job_id, kind = receipt
    location, same = _task_location(Path(stored_root))
    st.caption(f"回执 · {_JOB_KINDS[kind]} · {job_id}；{location}")
    if same and st.button("查看任务", key="maintenance_open_job"):
        st.session_state.update(next_page="任务列表", suggested_job=job_id)
        st.rerun()


def _mark_submission_failed(kind: str, message: str) -> None:
    """本次点击未提交：保留失败标记直到下次成功提交，并如实展示原因。"""
    st.session_state["submission_failed:" + kind] = str(message)
    st.error(message)


def _submit(store: ExperimentStore, kind: str, definition, *, show_feedback: bool = True) -> None:
    to_dict = _DEFINITION_ENCODERS.get(kind)
    if to_dict is None:
        raise ValueError(f"unknown definition kind: {kind!r}")
    payload = json.loads(json.dumps(to_dict(definition), ensure_ascii=False))
    fingerprint = hashlib.sha256(
        json.dumps(payload, sort_keys=True, ensure_ascii=False).encode("utf-8")
    ).hexdigest()[:16]
    key = f"submission::{kind}::{fingerprint}"
    service = JobService(store)
    try:
        bound = st.session_state.get(key)
        if bound is not None and _binding_expired(service, bound):
            del st.session_state[key]
            bound = None
        if bound is None:
            definition_id = store.save_definition(kind, definition)
            submission_id = _new_submission_id()
            job = service.submit(definition_id, submission_id)
            st.session_state[key] = (definition_id, submission_id, job.job_id)
        else:
            definition_id, submission_id = bound[0], bound[1]
            job = service.submit(definition_id, submission_id)
    except (TypeError, ValueError) as error:
        _mark_submission_failed(kind, f"提交失败：{error}")
    else:
        st.session_state.pop("submission_failed:" + kind, None)
        location, _ = _task_location(store.root)
        receipt = (
            f"已提交任务 {job.job_id}（{_JOB_KINDS[kind]} · 定义 {definition_id}，"
            f"提交标识 {job.submission_id}）；{location}"
        )
        if show_feedback:
            st.success(receipt)
        else:
            st.session_state["submission_receipt:" + kind] = (definition_id, job.submission_id, job.job_id)


def _research_receipt(kind: str) -> None:
    if receipt := st.session_state.get("submission_receipt:" + kind):
        definition_id, submission_id, job_id = receipt[:3]
        location, _ = _task_location(_data_root())
        text = (
            f"任务 {job_id}（{_JOB_KINDS[kind]} · 冻结定义 {definition_id}，"
            f"提交标识 {submission_id}）；{location}"
        )
        if st.session_state.get("submission_failed:" + kind):
            # 失败标记保留到下次成功提交：重绘也不能把旧任务显示成这次的成功结果。
            st.caption(f"上次已提交{text}本次点击未提交新任务。")
        else:
            st.success(f"本会话已提交{text}")
        if st.button("查看任务", key="research_open_job"):
            st.session_state.update(next_page="任务列表", suggested_job=job_id)
            st.rerun()


_BENCHMARK_NAMES = {"000300.SH": "沪深 300"}
_RETURN_BASIS_LABELS = {"price": "价格收益"}


def _benchmark_text(benchmark) -> str:
    """只读基准行：名称、取价代码、收益口径与协议标识同源于冻结协议。"""
    code = str(benchmark.get("code", ""))
    basis = str(benchmark.get("return_basis", ""))
    return (
        f"{_BENCHMARK_NAMES.get(code, code)} · {code} · "
        f"{_RETURN_BASIS_LABELS.get(basis, basis)} · 标识 "
        f"{benchmark.get('benchmark_id', '')}"
    )


def _ranking_ref(store: DataStore, definition: RankingDefinition):
    from hetu_quant.daily_research import registered_daily_ref

    daily = registered_daily_ref(store, definition.snapshot_id)
    return daily or SnapshotRef(definition.snapshot_id, store.root.resolve())


def _ranking_coverage(store: DataStore, definition: RankingDefinition, purpose: str, ref):
    """原资料覆盖口径：只说明已取得资料的合格对象，不构造执行窗口。"""
    from hetu_quant.daily_research import DailyResearchInputs

    start = (pd.Timestamp(definition.cutoff) - pd.DateOffset(months=6)).date()
    daily = ref if not isinstance(ref, SnapshotRef) else None
    if daily is not None:
        owner = (
            store
            if daily.root == store.root.resolve()
            else _make_store(daily.root)
        )
        reader = DailyResearchInputs(
            owner, daily, purpose, start, definition.cutoff, definition.as_of
        )
    else:
        reader = store
    manifest = reader.load_manifest(ref)
    product_ids = tuple(
        sorted({str(item["product_id"]) for item in manifest.get("items", [])})
    )
    codes = sorted(
        {
            str(code)
            for code in reader.read_table(ref, "daily_bars")["code"].dropna()
        }
    )
    request = DataRequest(
        product_ids=product_ids,
        codes=tuple(codes),
        start=start,
        end=definition.cutoff,
        as_of=definition.as_of,
        purpose=purpose,
    )
    return reader.qualify(request, ref, record=False)


def _ranking_definition_changes(before: dict, after: dict, prefix: str = "") -> list[str]:
    changes = []
    for key in sorted(before.keys() | after.keys()):
        path = f"{prefix}{key}"
        old, new = before.get(key), after.get(key)
        if isinstance(old, dict) and isinstance(new, dict):
            changes.extend(_ranking_definition_changes(old, new, path + "."))
        elif old != new or (key in before) != (key in after):
            detail = "已变化" if isinstance(old, (dict, list)) or isinstance(new, (dict, list)) else f"{old} → {new}"
            changes.append(f"{path} {detail}")
    return changes


def _page_research(root: Path, store: DataStore, *, ranking_click=None, data_click=None) -> None:
    st.header("研究提交")
    experiments = ExperimentStore(root)
    kind = st.radio(
        "类型", ("排名研究", "数据请求", "盘后研究"), horizontal=True, key="research_kind"
    )
    if kind == "盘后研究":
        from hetu_quant.ui.after_close_page import render_after_close_form

        data_root = Path(os.environ.get("HETU_DATA_ROOT") or root).expanduser()
        render_after_close_form(_make_store(data_root), root)
        return
    if kind == "排名研究":
        from hetu_quant.daily_research import local_research_inputs

        unreadable: list[tuple[str, Exception]] = []
        snapshots = local_research_inputs(
            store, selected=st.session_state.get("research_snapshot"),
            on_unreadable=lambda sid, error: unreadable.append((sid, error)),
        )
        for sid, error in unreadable:
            st.warning(f"快照 {sid} 清单损坏或不可读（{error}），已跳过；其余有效快照仍可选择。")
        if not snapshots:
            st.session_state.pop("research_qualification", None)
            if ranking_click is not None:
                _mark_submission_failed("ranking", "点击前选择的固定来源不可用，本次未提交。")
            st.warning("尚无已发布快照，请先在数据页更新或导入。")
            if st.button("去数据页", key="research_to_data", type="primary"):
                from hetu_quant.ui.factor_navigation import clear_evidence_location

                clear_evidence_location()
                st.session_state["factor_data_mode"] = "档案与维护"
                st.session_state["next_page"] = "数据"
                st.rerun()
            _research_receipt("ranking")
            return
        snapshot_id = st.selectbox("冻结快照", snapshots, key="research_snapshot")
        cutoff = st.date_input(
            "共同截止 cutoff", value=date(2024, 6, 28), key="research_cutoff"
        )
        as_of_text = st.text_input(
            "信息截止 as_of",
            value=datetime.now(CN).isoformat(),
            key="research_as_of",
        )
        purpose = st.selectbox(
            "用途", ("ranking_current", "ranking_historical"), key="research_purpose"
        )
        try:
            protocol = resolve_ranking_parameters({"purpose": purpose})
            benchmark = protocol["benchmark"]
            benchmark_id = str(benchmark["benchmark_id"])
            definition = freeze_ranking_protocol(
                RankingDefinition(
                    as_of=_parse_cn(as_of_text),
                    cutoff=cutoff,
                    snapshot_id=snapshot_id,
                    benchmark_id=benchmark_id,
                    parameters={"purpose": purpose},
                    frozen_protocol=protocol,
                )
            )
            source_ref = _ranking_ref(store, definition)
        except (OSError, KeyError, ValueError, sqlite3.Error) as error:
            st.session_state.pop("research_qualification", None)
            if ranking_click is not None:
                _mark_submission_failed("ranking", f"定义或固定来源无效，本次未提交：{error}")
            else:
                st.error(f"定义或固定来源无效：{error}")
            _research_receipt("ranking")
            return
        frozen = ranking_definition_to_dict(definition)
        st.caption(f"共同截止 {cutoff} · 来源 {snapshot_id} · 用途 {purpose}")
        st.markdown(
            "**共同基准（只读）** "
            + _benchmark_text(definition.frozen_protocol["benchmark"])
        )
        legacy_benchmark = st.session_state.get("research_benchmark")
        benchmark_conflict = legacy_benchmark is not None and str(
            legacy_benchmark
        ) != benchmark_id
        if benchmark_conflict:
            st.warning(
                f"旧草稿共同基准 {legacy_benchmark} 与冻结协议 {benchmark_id}"
                f"（{definition.frozen_protocol['benchmark']['code']} · "
                f"{definition.frozen_protocol['benchmark']['return_basis']}）不一致；"
                "以冻结协议为准，停止预查与提交，可显式恢复协议基准。"
            )
            if st.button("恢复协议基准", key="research_benchmark_restore"):
                st.session_state["research_benchmark"] = benchmark_id
                st.rerun()
        with st.expander("冻结定义（提交后不可修改）"):
            st.json(frozen)
        coverage = None
        coverage_error = None
        report = None
        admission_error = None
        if not benchmark_conflict:
            try:
                coverage = _ranking_coverage(store, definition, purpose, source_ref)
            except Exception as error:  # noqa: BLE001 - 缺口如实展示
                coverage_error = f"{type(error).__name__}: {error}"
            try:
                report = prepare_ranking_inputs(definition, source_ref, record=False)["report"]
            except Exception as error:  # noqa: BLE001 - 缺口如实展示
                admission_error = str(error)
        current = (frozen, source_ref, report)
        checked = st.session_state.get("research_qualification")
        if checked is not None and (coverage_error or checked[0] != current):
            st.session_state.pop("research_qualification", None)
            checked = None
        can_submit = bool(report is not None and report.can_run)
        if coverage is not None:
            st.markdown(
                "**资料覆盖**（仅说明资料可得性，与本次可否运行分列）："
                f"合格对象 {len(coverage.eligible_ids)} 个；"
                f"排除 {len(coverage.excluded)} 个；请求截止 {cutoff}"
            )
        elif coverage_error:
            st.warning(f"资料覆盖读取受限：{coverage_error}")
        if not benchmark_conflict:
            if admission_error:
                st.error(f"不可提交 · {admission_error}")
            elif report is not None and not report.can_run:
                st.error(
                    "不可提交 · 用途资格未通过："
                    + "；".join(report.limitations)
                )
            elif can_submit:
                st.success("当前定义资格已核对")
                st.markdown(
                    "**本次可否运行**：可运行（模式 free · "
                    f"来源 {snapshot_id} · 共同截止 {cutoff} · 用途 {purpose} · "
                    f"用途资格合格对象 {len(report.eligible_ids)} 个）"
                )
        if checked is not None:
            st.json(checked[1])
        if st.button("检查资格与限制", key="check_qualification"):
            st.session_state.pop("research_qualification", None)
            if benchmark_conflict:
                st.error(
                    f"基准冲突：旧草稿 {legacy_benchmark} 与冻结协议 {benchmark_id}；"
                    "停止检查与提交"
                )
            elif coverage_error or admission_error:
                st.error(f"资格检查失败：{coverage_error or admission_error}")
            elif report is not None and not report.can_run:
                st.error(
                    "当前定义不可运行："
                    + "；".join(report.limitations)
                )
            elif report is None:
                st.error("资格检查未完成，请重试")
            else:
                summary = {
                    "can_run": bool(report.can_run),
                    "allowed_uses": list(report.allowed_uses),
                    "eligible": len(report.eligible_ids),
                    "excluded": {
                        key: list(value)
                        for key, value in report.excluded.items()
                    },
                    "limitations": list(report.limitations),
                }
                st.session_state["research_qualification"] = (current, summary)
                if checked is None:
                    st.json(summary)
        st.button(
            "提交任务", key="submit_job", type="primary", disabled=not can_submit,
            on_click=bind_click if can_submit else None,
            args=("submit_job", (definition, source_ref, report)),
        )
        if ranking_click is not None:
            confirmed, old_ref, old_report = ranking_click
            differences = _ranking_definition_changes(ranking_definition_to_dict(confirmed), frozen)
            if old_ref != source_ref:
                differences.append(f"固定来源 {old_ref} → {source_ref}")
            if benchmark_conflict:
                differences.append(f"基准冲突：旧草稿 {legacy_benchmark} 与冻结协议 {benchmark_id}")
            elif admission_error:
                differences.append(admission_error)
            elif not can_submit:
                differences.extend(report.limitations if report is not None else ("资格待证",))
            elif report != old_report:
                differences.append("用途资格或限制已变化，请重新核对本次可运行范围")
            if differences:
                st.session_state.pop("research_qualification", None)
                _mark_submission_failed(
                    "ranking",
                    "点击前的提交条件已变化，本次未提交。请核对后重新点击。"
                    + "；".join(differences),
                )
            else:
                _submit(experiments, "ranking", confirmed, show_feedback=False)
        _research_receipt("ranking")
    else:
        product_ids = sorted(store.config.get("products", {}).keys())
        chosen = st.multiselect(
            "产品", product_ids, default=product_ids, key="data_products"
        )
        codes_text = st.text_input("代码（逗号分隔）", key="data_codes")
        col_start, col_end = st.columns(2)
        start = col_start.date_input("开始", value=date(2024, 1, 1), key="data_start")
        end = col_end.date_input("结束", value=date(2024, 6, 30), key="data_end")
        as_of_text = st.text_input(
            "信息截止 as_of",
            value=datetime.now(CN).isoformat(),
            key="data_as_of",
        )
        purpose = st.selectbox("用途", list(PURPOSES), key="data_purpose")
        try:
            codes = tuple(
                item.strip() for item in codes_text.split(",") if item.strip()
            )
            definition = DataRequest(
                product_ids=tuple(chosen),
                codes=codes,
                start=start,
                end=end,
                as_of=_parse_cn(as_of_text),
                purpose=purpose,
                mode="free",
            )
        except (TypeError, ValueError) as error:
            if data_click is not None:
                _mark_submission_failed("data", f"请求无效，本次未提交。{error}")
                _research_receipt("data")
            else:
                st.error(f"请求无效：{error}")
            return
        st.caption(f"免费数据请求 · {start} 至 {end} · {purpose}")
        with st.expander("冻结定义（提交后不可修改）"):
            st.json(data_request_to_dict(definition))
        displayed = (experiments.root.resolve(), definition)
        st.button("提交数据请求", key="submit_data_job", type="primary",
                  on_click=bind_click, args=("submit_data_job", displayed))
        if data_click is not None:
            if data_click != displayed:
                _mark_submission_failed("data", "点击前的数据请求已变化，本次未提交。请核对冻结定义后重新点击。")
            else:
                _submit(experiments, "data", definition, show_feedback=False)
        _research_receipt("data")


# ---- 任务列表 ----


_JOB_LABELS = {
    "queued": "排队", "running": "运行中", "cancel_requested": "已请求取消",
    "cancelled": "已取消", "succeeded": "已完成", "failed": "失败", "interrupted": "已中断",
}
_JOB_KINDS = {"ranking": "排名研究", "backtest": "回测", "data": "数据请求", "maintenance": "数据维护"}


def _job_time(value: str | None) -> str:
    try:
        stamp = datetime.fromisoformat(value) if value else None
    except ValueError:
        stamp = None
    return stamp.astimezone(CN).strftime("%Y-%m-%d %H:%M:%S") if stamp and stamp.utcoffset() is not None else "未知"


def _page_jobs(root: Path) -> None:
    st.header("任务列表")
    research = Path(root).resolve()
    data_root = Path(os.environ.get("HETU_DATA_ROOT") or root).expanduser().resolve()
    split = data_root != research
    st.caption(
        f"查询范围：研究根 {research}。"
        + (
            f"数据根 {data_root} 的维护、缺口更新等任务不在此列表，"
            f"请用该根打开独立数据网页「任务列表」查找（hetu-data web --root {data_root}）。"
            if split
            else ""
        )
    )
    if st.button("刷新", key="refresh_jobs"):
        st.caption("已查询最新任务状态（刷新不产生新任务）")
    try:
        experiments = ExperimentStore(root)
        service = JobService(experiments)
        jobs = service.list()
    except (OSError, ValueError, KeyError, sqlite3.Error) as error:
        st.error(f"任务列表读取失败：{error}。可点「刷新」重读。")
        return
    by_id = {job.job_id: job for job in jobs}
    suggested = st.session_state.pop("suggested_job", None)
    if suggested is not None:
        if suggested in by_id:
            st.session_state["selected_job_id"] = suggested
        else:
            st.warning(
                f"任务 {suggested} 在研究根 {research} 中不可读取。"
                "请核对任务存放位置与编号，可点「刷新」重读。"
            )
    if not jobs:
        with st.container(border=True, key="platform_panel_empty_jobs"):
            st.subheader("暂无任务")
            st.caption(
                "当前研究根暂无任务；数据根中的维护、缺口更新等任务请用该数据根"
                "打开独立数据网页「任务列表」查找。"
                if split
                else "提交后可以在这里查看进度和结果。"
            )
            if st.button("去研究提交", key="jobs_to_research", type="primary"):
                st.session_state["next_page"] = "研究提交"
                st.rerun()
        return

    selected = st.session_state.get("selected_job_id")
    if selected in by_id:
        st.session_state["job_detail"] = selected
    chosen = st.selectbox("查看任务详情", by_id, index=None, key="job_detail", placeholder="选择任务",
                          format_func=lambda job_id: f"{_JOB_LABELS[by_id[job_id].state]} · {job_id}",
                          on_change=lambda: st.session_state.update(
                              selected_job_id=st.session_state["job_detail"]))
    kinds = {job.job_id: experiments.definition_kind(job.definition_id) for job in jobs}
    if feedback := st.session_state.get("job_feedback"):
        st.success(feedback)
    if chosen is not None:
        job = by_id[chosen]
        kind = kinds[chosen]
        with st.container(border=True, key="platform_panel_job"):
            st.subheader(f"{_JOB_KINDS[kind]} · {_JOB_LABELS[job.state]}")
            st.caption(f"任务号 {chosen} · 北京时间")
            progress, created, updated = st.columns(3)
            progress.metric("进度", f"{job.progress:.0%}")
            created.metric("创建时间", _job_time(job.created_at))
            updated.metric("最近更新时间", _job_time(job.updated_at))
            if job.reason:
                st.warning(job.reason)
            if job.output and kind in ("ranking", "backtest") and st.button("打开已发布产物", key="job_open"):
                st.session_state["next_page"] = "回测" if kind == "backtest" else "结果与导出"
                st.session_state["suggested_result"] = job.output.name
                st.rerun()
            if job.state in ("queued", "running") and st.button(
                "请求取消" if job.state == "running" else "取消任务", key=f"cancel::{chosen}",
            ):
                record = service.cancel(chosen)
                st.session_state["job_feedback"] = f"{chosen} · {_JOB_LABELS[record.state]}"
                st.rerun()
            if job.state == "cancel_requested":
                st.caption("等待 worker 确认停止。可刷新状态。")
            if job.state in ("failed", "cancelled", "interrupted") and st.button(
                "按原定义重试", key=f"retry::{chosen}", type="primary",
            ):
                record = service.retry(chosen, _new_submission_id())
                st.session_state["job_feedback"] = (
                    f"原任务 {chosen} · 新任务 {record.job_id} · "
                    f"提交标识 {record.submission_id} · 尝试 {record.attempt}"
                )
                st.session_state["suggested_job"] = record.job_id
                st.rerun()
            if kind == "maintenance":
                render_maintenance_job(job)
            with st.expander("冻结定义与尝试记录"):
                try:
                    definition = _DEFINITION_ENCODERS[kind](experiments.read_definition(job.definition_id))
                    lineage = {chosen}
                    parent = job.retry_of_job_id
                    while parent in by_id and parent not in lineage:
                        lineage.add(parent)
                        parent = by_id[parent].retry_of_job_id
                    children = {}
                    for item in jobs:
                        children.setdefault(item.retry_of_job_id, []).append(item.job_id)
                    descendants = lineage.copy()
                    remaining = list(lineage)
                    while remaining:
                        for child in children.get(remaining.pop(), ()):
                            if child not in descendants:
                                descendants.add(child)
                                remaining.append(child)
                    st.json({"definition": definition, "state": job.state, "reason": job.reason,
                             "submission_id": job.submission_id,
                             "attempts": [{"job_id": item.job_id, "attempt": item.attempt, "state": item.state,
                                           "retry_of_job_id": item.retry_of_job_id}
                                          for item in jobs if item.job_id in descendants]})
                except (OSError, ValueError, KeyError, TypeError) as error:
                    st.warning(f"已冻结定义读取受限：{error}")
    st.dataframe(pd.DataFrame([
        {"任务号": job.job_id, "类型": _JOB_KINDS[kinds[job.job_id]], "状态": _JOB_LABELS[job.state],
         "进度": f"{job.progress:.0%}", "创建时间": _job_time(job.created_at),
         "最近更新时间": _job_time(job.updated_at), "产物": job.output.name if job.output else ""}
        for job in jobs
    ]), hide_index=True, key="jobs_table")


# ---- 结果与导出 ----


_METRIC_COLUMNS = (
    "excess_3m",
    "excess_6m",
    "max_drawdown_6m",
    "up_amount_60d",
    "volatility_60d",
    "trend_pct",
    "drawdown_pct",
    "volume_pct",
    "risk_pct",
    "score",
    "benchmark_return_6m",
    "n_sessions_6m",
)

# 空表（如零席位全排除结果）读回时可能无列；页面按此补齐列名再访问。
_TABLE_SCHEMAS: dict[str, tuple[str, ...]] = {
    "boards": ("board_id", "board_kind", "name", "rank", "selected", "score"),
    "slots": ("board_id", "code", "rank", "score", "duplicate_count"),
    "metrics": ("entity_kind", "entity_id", "group_id") + _METRIC_COLUMNS,
    "cards": (
        "entity_id",
        "group_id",
        "rationale",
        "counter_evidence",
        "limitations",
        "next_check",
        "clue_types",
        "gate_state",
    ),
    "aux": (
        "entity_id",
        "ret_20d",
        "ret_20d_pct",
        "overheated",
        "width_60d_ma",
        "concentration_proxy",
        "range_position",
    ),
    "overlap": ("board_a", "board_b", "intersection_count", "union_count", "jaccard"),
    "series": ("entity_id", "series_kind", "date", "value"),
}


def _read_tables(result_dir: Path, names) -> tuple[dict[str, pd.DataFrame], dict[str, str]]:
    tables = {}
    issues = {}
    for name in names:
        columns = _TABLE_SCHEMAS[name]
        try:
            table = pd.read_parquet(result_dir / f"{name}.parquet")
            if not table.empty and not set(columns).issubset(table.columns):
                raise ValueError("已发布表缺少所需列")
        except (OSError, ValueError, TypeError) as error:
            issues[name] = str(error)
            table = pd.DataFrame(columns=columns)
        tables[name] = table.reindex(columns=columns) if table.empty else table
    return tables, issues


def _series_chart(series: pd.DataFrame, entity_id: str) -> None:
    if not len(series):
        return
    own = series[series["entity_id"] == entity_id]
    for kind_name, label, unit in (
        ("price_indexed", "自身走势（起点 100）", "指数点"),
        ("drawdown", "距自身历史高点的回撤", "%"),
        ("relative_bench", "相对共同基准走势", "指数点"),
    ):
        part = own.loc[own["series_kind"] == kind_name, ["date", "value"]].sort_values("date")
        known = part.dropna()
        if not known.empty:
            st.markdown(f"**{label}**")
            st.caption(f"{unit} · {known['date'].iloc[0]} 至 {known['date'].iloc[-1]} · {len(known)} 个观测")
            if kind_name == "drawdown":
                part["value"] *= 100
            st.line_chart(part, x="date", y="value", x_label="交易日", y_label=unit, height=160)


def _card_markdown(row: pd.Series) -> str:
    return (
        f"- 入选依据（原值／贡献）：{row['rationale']}\n"
        f"- 风险反证：{row['counter_evidence']}\n"
        f"- 缺口与限制：{row['limitations']}\n"
        f"- 下一项核验：{row['next_check']}\n"
        f"- Gate 状态：{row['gate_state']}（网页不改人工 Gate）"
    )


def _page_results(root: Path, *, export_click=None) -> None:
    st.header("结果与导出")
    experiments = ExperimentStore(root)
    result_ids = experiments.list_results()
    suggested = st.session_state.pop("suggested_result", None)
    if suggested in result_ids:
        st.session_state.pop("missing_result_target", None)
        st.session_state["result_select"] = suggested
    elif suggested is not None:
        st.session_state["missing_result_target"] = suggested
        st.session_state.pop("export_payload", None)
    if missing := st.session_state.get("missing_result_target"):
        st.warning(f"所请求的发布 {missing} 无法读取。请返回来源任务或另选发布。")
        if st.button("返回任务列表", key="results_missing_to_jobs"):
            st.session_state.pop("missing_result_target", None)
            st.session_state["next_page"] = "任务列表"
            st.rerun()
        if not result_ids or not st.button("选择其他发布", key="results_choose_other"):
            return
        st.session_state.pop("missing_result_target", None)
    if not result_ids:
        st.info("尚无已发布结果。可查看任务进度，或到回测页查看其他账户。")
        if st.button("查看任务", key="results_to_jobs", type="primary"):
            st.session_state["next_page"] = "任务列表"
            st.rerun()
        if experiments.list_backtests() and st.button("查看已发布回测", key="results_to_backtest"):
            st.session_state.update(next_page="回测", open_backtest_results=True)
            st.rerun()
        return
    result_id = st.selectbox("结果", result_ids, key="result_select",
                             on_change=lambda: st.session_state.pop("export_payload", None))
    if st.session_state.get("selected_job_id") and st.button("返回任务", key="results_return_to_job"):
        st.session_state["next_page"] = "任务列表"
        st.rerun()
    result_dir = root / "results" / result_id
    try:
        with st.spinner(f"读取发布 {result_id}"):
            ref = experiments.get_result(result_id)
            manifest = json.loads((result_dir / "result.json").read_text(encoding="utf-8"))
    except (OSError, ValueError, KeyError, TypeError) as error:
        st.session_state.pop("export_payload", None)
        st.error(f"发布 {result_id} 读取失败：{error}。可重新选择或刷新。")
        return
    classification = "盘后研究" if manifest.get("kind") == "after_close" else "排名研究"
    definition = manifest.get("definition") or {}
    with st.container(border=True, key="platform_panel_publication"):
        st.subheader(classification)
        st.caption(f"发布编号 {result_id} · 状态 {'完整' if ref.status == 'complete' else '受限'}")
        source = manifest.get("sources") or manifest.get("source") or {}
        source_id = definition.get("snapshot_id") or source.get("id") or "未知"
        cutoff = definition.get("as_of") or manifest.get("cutoff") or "未知"
        st.caption(f"输入发布 {source_id} · 信息截止 {cutoff}")
        if classification == "排名研究":
            st.caption(f"共同数据截止 {definition.get('cutoff') or '未知'}")
        details = {"sources": source, "definition": definition}
        if classification == "排名研究":
            parameters = manifest.get("parameters")
            if parameters is None:
                parameters = definition.get("frozen_protocol")
            st.caption(f"有效参数：{len(parameters)} 项，可展开核对" if parameters is not None
                       else "该发布未保存有效参数")
            details = {"有效参数": parameters, "提交参数覆盖项": definition.get("parameters", {}), **details}
        with st.expander("输入来源与有效参数"):
            if classification == "排名研究" and parameters is not None:
                ranking = parameters.get("ranking") or {}
                if ranking.get("max_seats") is not None:
                    st.caption(f"席位上限 {ranking['max_seats']}")
                weights = ranking.get("dimension_weights") or {}
                dimensions = {"trend": "趋势", "drawdown": "回撤", "volume": "成交额", "risk": "风险"}
                if weights:
                    st.caption("评分权重 · " + " · ".join(
                        f"{dimensions.get(key, key)} {value:.2%}"
                        if isinstance(value, (int, float)) else f"{dimensions.get(key, key)} {value}"
                        for key, value in weights.items()
                    ))
            st.json(details, expanded=1)
    if manifest.get("kind") == "after_close":
        from hetu_data.library import library_read_scope

        from hetu_quant.ui.after_close_page import render_after_close_result

        with library_read_scope(index_dir=_data_root() / "member-index"):
            try:
                display = render_after_close_result(ref)
            except (OSError, ValueError, KeyError, TypeError) as error:
                st.session_state.pop("export_payload", None)
                st.error(f"发布 {result_id} 的盘后明细读取失败：{error}。可重新选择或刷新。")
                return
            try:
                require_after_close_download(ref, display=display)
            except (OSError, ValueError, KeyError, TypeError) as error:
                _render_export(ref, limitation=str(error))
            else:
                _render_export(ref, deferred=True, clicked=export_click)
        return
    if ref.status == "limited":
        st.warning("研究受限（limited）：席位或口径不足，缺口如实列出，不冒充正常完成")
    else:
        st.success("研究完整（complete）")
    counts = manifest.get("counts") or {}
    st.markdown(" · ".join(f"{label} {counts[key] if counts.get(key) is not None else '未知'}"
                           for key, label in (("slots", "席位"), ("distinct_stocks", "独立股票"),
                                              ("duplicate_stocks", "重复股票"))))
    benchmark = manifest.get("benchmark") or {}
    st.markdown(
        f"- 共同基准：{benchmark.get('code', '')}"
        f"（{benchmark.get('return_basis') or '未知'} 口径）"
    )
    tables, issues = _read_tables(result_dir, _TABLE_SCHEMAS)
    if issues:
        st.session_state.pop("export_payload", None)
        st.warning(f"发布 {result_id} 的部分明细待证：{'、'.join(issues)}。其余表仍可查看。")
        with st.expander("明细读取问题"):
            for name, message in issues.items():
                st.caption(f"{name} · {message}")
    boards = tables["boards"]
    slots = tables["slots"]
    series = tables["series"]
    metrics = tables["metrics"]
    cards = tables["cards"]
    overlap = tables["overlap"]
    aux = tables["aux"]
    if len(metrics):
        board_metrics = metrics[
            (metrics["entity_kind"] == "board") & (metrics["group_id"] == "")
        ]
    else:
        board_metrics = metrics
    for kind, title in (("industry", "行业榜"), ("theme", "主题榜")):
        st.subheader(title)
        selected = boards[(boards["board_kind"] == kind) & (boards["selected"])]
        if "boards" in issues:
            st.markdown("- 入选板块待证。")
        elif not len(selected):
            st.markdown("- （无入选板块）")
        for _, brow in selected.iterrows():
            board_id = str(brow["board_id"])
            st.markdown(f"**{brow['name']}（{board_id}）第 {brow['rank']} 名**")
            mrow = board_metrics[board_metrics["entity_id"] == board_id]
            if len(mrow):
                st.dataframe(
                    mrow[list(_METRIC_COLUMNS)].round(4),
                    hide_index=True,
                    key=f"board_metrics::{board_id}",
                )
            own_slots = slots[slots["board_id"] == board_id]
            if len(own_slots):
                st.dataframe(
                    own_slots[["code", "rank", "score", "duplicate_count"]],
                    hide_index=True,
                    key=f"seats_table::{board_id}",
                )
            arow = aux[aux["entity_id"] == board_id] if len(aux) else aux
            if len(arow):
                st.dataframe(
                    arow[
                        [
                            "ret_20d",
                            "ret_20d_pct",
                            "overheated",
                            "width_60d_ma",
                            "concentration_proxy",
                            "range_position",
                        ]
                    ].round(4),
                    hide_index=True,
                    key=f"aux_table::{board_id}",
                )
            _series_chart(series, board_id)
            card = cards[cards["entity_id"] == board_id] if len(cards) else cards
            if len(card):
                st.markdown(_card_markdown(card.iloc[0]))
            for code in own_slots["code"].astype(str):
                scard = cards[cards["entity_id"] == code] if len(cards) else cards
                if not len(scard):
                    continue
                with st.expander(f"证据 {code}"):
                    st.markdown(_card_markdown(scard.iloc[0]))
                    _series_chart(series, code)
    st.subheader("重复关系（重复股保留各榜关系，不去重补位）")
    duplicated = slots[slots["duplicate_count"] > 0] if len(slots) else slots
    if len(duplicated):
        st.dataframe(
            duplicated[["board_id", "code", "duplicate_count"]],
            hide_index=True,
            key="duplicates_table",
        )
    if len(overlap):
        st.dataframe(overlap.round(4), hide_index=True, key="overlap_table")
    st.subheader("缺口与限制")
    for limitation in manifest.get("limitations", []):
        st.markdown(f"- {limitation}")
    st.caption(
        "价格收益口径：连续价消除送转/拆并机械跳变，保留现金除息影响；"
        "图表只读 03 保存序列，不重新计算、不混用复权总回报。"
    )
    with st.expander("与其他结果逐项对比（不同定义只显示差异，不合并排名）"):
        others = {}
        for item in result_ids:
            if item == result_id:
                continue
            try:
                other_dir = root / "results" / item
                candidate = json.loads((other_dir / "result.json").read_text(encoding="utf-8"))
                if candidate.get("kind") != "after_close":
                    others[item] = candidate
            except (OSError, ValueError, AttributeError) as error:
                st.caption(f"对照发布 {item} 无法读取：{error}")
        other_id = st.selectbox(
            "对比结果", ["（不对比）", *others], key="diff_select"
        )
        if other_id != "（不对比）":
            other_dir = root / "results" / other_id
            other_manifest = others[other_id]
            compared, other_issues = _read_tables(other_dir, ("boards",))
            other_boards = compared["boards"]
            if other_issues or "boards" in issues:
                st.warning(f"发布 {result_id} 与 {other_id} 的榜单比较待证。")
            else:
                mine = manifest.get("definition", {})
                theirs = other_manifest.get("definition", {})
                shown = False
                for key in sorted(set(mine) | set(theirs)):
                    if mine.get(key) != theirs.get(key):
                        st.markdown(f"- {key}：{mine.get(key)} ↔ {theirs.get(key)}")
                        shown = True
                if not shown:
                    st.markdown("- 定义字段无差异")
                for kind in ("industry", "theme"):
                    mine_k = boards[(boards["board_kind"] == kind) & (boards["selected"])]
                    theirs_k = other_boards[
                        (other_boards["board_kind"] == kind)
                        & (other_boards["selected"])
                    ] if len(other_boards) else other_boards
                    merged = mine_k[["board_id", "score"]].merge(
                        theirs_k[["board_id", "score"]],
                        on="board_id",
                        how="outer",
                        suffixes=("_本结果", "_对比结果"),
                    )
                    diff = merged[
                        merged["score_本结果"].fillna(-1)
                        != merged["score_对比结果"].fillna(-1)
                    ]
                    if len(diff):
                        st.dataframe(diff.round(4), hide_index=True, key=f"diff::{kind}")
    blocked = set(issues).intersection(manifest.get("tables") or ())
    _render_export(
        ref, clicked=export_click,
        limitation=f"已发布表待证：{'、'.join(sorted(blocked))}" if blocked else None,
    )


def _render_export(ref, *, deferred=False, limitation: str | None = None, clicked=None) -> None:
    result_id = ref.result_id
    st.caption(f"交付范围：当前发布 {result_id} 的获准内容。")
    if limitation:
        st.session_state.pop("export_payload", None)
        st.warning(f"发布 {result_id} 暂不可导出。{limitation}。")
        return
    displayed = (ref.root.resolve(), result_id, deferred)
    st.button("生成 ZIP", key="export_result", on_click=bind_click, args=("export_result", displayed))
    if clicked is not None and clicked != displayed:
        st.warning("所选发布已变化，本次未生成 ZIP。请核对当前发布后重新点击。")
    if clicked == displayed:
        st.session_state.pop("export_payload", None)
        try:
            zip_path = export_result(ref, Path(tempfile.mkdtemp(prefix="hetu-export-")))
            payload = None if deferred else zip_path.read_bytes()
        except Exception as error:  # noqa: BLE001
            st.error(f"发布 {result_id} 导出失败：{type(error).__name__}: {error}")
        else:
            st.session_state["export_payload"] = (result_id, payload, zip_path.name, displayed)
            st.success(f"已生成 {zip_path.name}")
    cached = st.session_state.get("export_payload")
    if cached and (len(cached) != 4 or cached[3] != displayed):
        st.session_state.pop("export_payload")
        cached = None
    if cached:
        _, payload, name, _ = cached
        st.download_button(
            "下载 ZIP",
            data=(lambda: deferred_result_download(ref)) if deferred else payload,
            file_name=name,
            mime="application/zip",
            key="download_zip",
        )


def main() -> None:
    st.set_page_config(page_title="HETU 量化研究平台（一期）")
    ranking_click = take_click("submit_job")
    data_click = take_click("submit_data_job")
    export_click = take_click("export_result")
    if not st.get_option("client.disableDataExport"):
        # Send the updated client policy before rendering any data on the first run.
        st.set_option("client.disableDataExport", True)
        st.rerun()
    root = _data_root()
    next_page = st.session_state.pop("next_page", None)
    if next_page in _PAGES:
        st.session_state["page_nav"] = next_page
    st.session_state.setdefault("page_nav", "任务列表")
    st.html(Path(__file__).with_name("factor_workbench.css"))
    st.sidebar.html('<div class="factor-nav-brand"><strong>HETU</strong><span>量化研究</span></div>')
    page = st.sidebar.radio("页面", _PAGES, key="page_nav", width="stretch", label_visibility="collapsed")
    if page != "回测":
        take_click("bt_submit_job")
        take_click("bt_export_zip")
    if page != "研究提交":
        take_click("after_close_generate")
    if page != "结果与导出":
        take_click("after_close_revise")
        take_click("after_close_evaluate")
    with st.sidebar.container(key="platform_help"):
        with st.expander("使用说明"):
            sidebar_data_root = Path(os.environ.get("HETU_DATA_ROOT") or root).expanduser().resolve()
            if sidebar_data_root == root.resolve():
                st.caption(
                    f"免费模式。侧栏「任务列表」查询研究根 {root.resolve()}。"
                    "显式提交的任务由本地 worker 执行，关闭页面后可从任务列表找回。"
                )
            else:
                st.caption(
                    f"免费模式。侧栏「任务列表」只查询研究根 {root.resolve()}；"
                    f"数据根 {sidebar_data_root} 的维护、缺口更新等任务请用"
                    f"「hetu-data web --root {sidebar_data_root}」打开独立数据网页「任务列表」查找。"
                )
    prior = st.session_state.get("previous_main_page")
    from hetu_quant.ui.factor_navigation import clear_evidence_location

    if prior == "因子库" and page != "因子库":
        from hetu_quant.ui.factor_page import save_factor_draft

        save_factor_draft()
    if prior == "回测" and page != "回测":
        from hetu_quant.ui.backtest_page import save_backtest_drafts

        save_backtest_drafts()
    if page == "数据":
        if not next_page and prior != "数据":
            # 普通侧栏进入数据页：不沿用上次的证据定位。
            clear_evidence_location()
    elif prior == "数据":
        # 经侧栏离开证据页：清理本次定位与专用焦点，不清草稿与尝试。
        clear_evidence_location()
    if page == "因子库" and prior not in (None, "因子库"):
        st.session_state["factor_restore_draft"] = True
    st.session_state["previous_main_page"] = page
    with st.container(key="platform_workspace"):
        if page == "任务列表":
            _page_jobs(root)
        elif page == "数据":
            data_root = Path(os.environ.get("HETU_DATA_ROOT") or root).expanduser()
            _page_data(data_root, _make_store(data_root))
        elif page == "研究提交":
            try:
                _page_research(root, _make_store(root), ranking_click=ranking_click, data_click=data_click)
            finally:
                take_click("after_close_generate")
        elif page == "策略目录":
            from hetu_quant.ui.strategy_page import render_strategy_page

            render_strategy_page(root, _make_store(root))
        elif page == "回测":
            from hetu_quant.ui.backtest_page import render_backtest_page

            try:
                backtest_store = _make_store(root)
            except (OSError, ValueError, KeyError, TypeError) as error:
                st.session_state.pop("bt_qualification", None)
                if take_click("bt_submit_job") is not None:
                    _mark_submission_failed("backtest", f"回测来源不可用，本次未提交任务。{error}")
                else:
                    st.error(f"回测来源不可用。{error}")
            else:
                render_backtest_page(root, backtest_store)
            finally:
                take_click("bt_submit_job")
                take_click("bt_export_zip")
        elif page == "因子库":
            from hetu_quant.ui.factor_page import render_factor_page

            data_root = Path(os.environ.get("HETU_DATA_ROOT") or root).expanduser()
            with st.container(key="factor_workspace"):
                render_factor_page(_make_store(data_root), root)
        else:
            try:
                _page_results(root, export_click=export_click)
            finally:
                take_click("after_close_revise")
                if take_click("after_close_evaluate") is not None:
                    st.warning("评价未发布。请打开有效的盘后发布，重新核对评价输入并点击。")


if __name__ == "__main__":
    main()
