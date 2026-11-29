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
from hetu_quant.ranking import freeze_ranking_protocol
from hetu_quant.reporting import export_result
from hetu_quant.ui.data_page import (
    browsable_libraries,
    render_archive,
    render_library,
    render_maintenance,
    render_maintenance_job,
    submit_data_plan,
)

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


def _page_data(root: Path, store: DataStore) -> None:
    from hetu_quant.ui.factor_navigation import render_factor_data

    st.header("数据")
    if st.session_state.get("factor_evidence_location"):
        render_factor_data(store)
        return
    show = st.radio("查看", ["档案与维护", "因子输入"], horizontal=True, key="factor_data_mode")
    if show == "因子输入":
        render_factor_data(store)
        return
    libraries = browsable_libraries(store)
    archives = [sid for sid, manifest in store._published_manifests()
                if any(e["table"] == "daily_bars" for e in manifest.get("table_files", []))]
    choices = (["库发布"] if libraries else []) + (["档案快照"] if archives else [])
    if st.session_state.get("library_suggested") and libraries:
        st.session_state["archive_query_kind"] = "库发布"
    if choices:
        kind = st.radio("查询来源", choices, key="archive_query_kind", horizontal=True)
        with st.container(border=True, key="platform_panel_archive"):
            if kind == "库发布":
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
    with st.expander("维护、产品来源与导入"):
        render_maintenance(store, lambda plan: submit_data_plan(ExperimentStore(root), plan), libraries=libraries)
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
        st.subheader("已发布快照（原始来源 / 公开时点 / 本次更新失败）")
        snap_rows = []
        for snapshot_id, manifest in store._published_manifests():
            failures = {
                item.get("product_id"): item.get("error", "")
                for item in manifest.get("failures", [])
            }
            for item in manifest.get("items", []):
                source = item.get("source") or {}
                snap_rows.append(
                    {
                        "快照": snapshot_id,
                        "产品": item.get("product_id", ""),
                        "原始来源": source.get("name", ""),
                        "费用": source.get("fee_class", ""),
                        "公开时点": source.get("obtained_at", ""),
                        "本次更新失败": failures.get(item.get("product_id"), ""),
                    }
                )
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
        st.error(f"提交失败：{error}")
    else:
        if show_feedback:
            st.success(f"已提交任务 {job.job_id}（定义 {definition_id}，提交标识 {job.submission_id}）")
        else:
            st.session_state["submission_receipt:" + kind] = (definition_id, job.submission_id, job.job_id)


def _research_receipt(kind: str) -> None:
    if receipt := st.session_state.get("submission_receipt:" + kind):
        definition_id, submission_id, job_id = receipt
        st.success(f"本会话已提交任务 {job_id}（冻结定义 {definition_id}，提交标识 {submission_id}）")
        if st.button("查看任务", key="research_open_job"):
            st.session_state.update(next_page="任务列表", suggested_job=job_id)
            st.rerun()


def _page_research(root: Path, store: DataStore) -> None:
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
        snapshots = [sid for sid, _ in store._published_manifests()]
        if not snapshots:
            st.warning("尚无已发布快照，请先在数据页更新或导入。")
            if st.button("去数据页", key="research_to_data", type="primary"):
                st.session_state.pop("factor_evidence_location", None)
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
        benchmark = st.text_input(
            "共同基准", value="csi300_price", key="research_benchmark"
        )
        purpose = st.selectbox(
            "用途", ("ranking_current", "ranking_historical"), key="research_purpose"
        )
        try:
            definition = freeze_ranking_protocol(RankingDefinition(
                as_of=_parse_cn(as_of_text),
                cutoff=cutoff,
                snapshot_id=snapshot_id,
                benchmark_id=benchmark,
                parameters={"purpose": purpose},
            ))
        except ValueError as error:
            st.error(f"定义无效：{error}")
            _research_receipt("ranking")
            return
        frozen = ranking_definition_to_dict(definition)
        st.caption(f"当前配置 · {snapshot_id} · 共同截止 {cutoff} · {purpose}")
        with st.expander("冻结定义（提交后不可修改）"):
            st.json(frozen)
        ref = SnapshotRef(snapshot_id, store.root)
        if st.button("检查资格与限制", key="check_qualification"):
            st.session_state.pop("research_qualification", None)
            try:
                manifest = store.load_manifest(ref)
                product_ids = tuple(
                    sorted(
                        {str(item["product_id"]) for item in manifest.get("items", [])}
                    )
                )
                codes = sorted(
                    {str(code) for code in store.read_table(ref, "daily_bars")["code"]}
                )
                start = (pd.Timestamp(cutoff) - pd.DateOffset(months=6)).date()
                request = DataRequest(
                    product_ids=product_ids,
                    codes=tuple(codes),
                    start=start,
                    end=cutoff,
                    as_of=definition.as_of,
                    purpose=purpose,
                )
                report = store.qualify(request, ref)
            except Exception as error:  # noqa: BLE001
                st.error(f"资格检查失败：{type(error).__name__}: {error}")
            else:
                st.session_state["research_qualification"] = (frozen, {
                    "can_run": report.can_run, "allowed_uses": list(report.allowed_uses),
                    "eligible": len(report.eligible_ids), "excluded": {k: list(v) for k, v in report.excluded.items()},
                    "limitations": list(report.limitations),
                })
        checked = st.session_state.get("research_qualification")
        if checked and checked[0] == frozen:
            st.caption("当前定义资格已核对" if checked[1]["can_run"] else "当前定义有资格限制")
            st.json(checked[1])
        if st.button("提交任务", key="submit_job", type="primary"):
            _submit(experiments, "ranking", definition, show_feedback=False)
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
        except ValueError as error:
            st.error(f"请求无效：{error}")
            return
        st.caption(f"免费数据请求 · {start} 至 {end} · {purpose}")
        with st.expander("冻结定义（提交后不可修改）"):
            st.json(data_request_to_dict(definition))
        if st.button("提交数据请求", key="submit_data_job", type="primary"):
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
            st.warning(f"任务 {suggested} 不可读取。请刷新或选择其他任务。")
    if not jobs:
        with st.container(border=True, key="platform_panel_empty_jobs"):
            st.subheader("暂无任务")
            st.caption("提交后可以在这里查看进度和结果。")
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


def _page_results(root: Path) -> None:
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
        from hetu_quant.ui.after_close_page import render_after_close_result

        try:
            render_after_close_result(ref)
        except (OSError, ValueError, KeyError, TypeError) as error:
            st.session_state.pop("export_payload", None)
            st.error(f"发布 {result_id} 的盘后明细读取失败：{error}。可重新选择或刷新。")
            return
        _render_export(ref, limitation=None if manifest.get("export_allowed") else "该盘后结果含未获导出许可的输入")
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
    _render_export(ref, limitation=f"已发布表待证：{'、'.join(sorted(blocked))}" if blocked else None)


def _render_export(ref, *, limitation: str | None = None) -> None:
    result_id = ref.result_id
    st.caption(f"交付范围：当前发布 {result_id} 的获准内容。")
    if limitation:
        st.session_state.pop("export_payload", None)
        st.warning(f"发布 {result_id} 暂不可导出。{limitation}。")
        return
    if st.button("生成 ZIP", key="export_result"):
        st.session_state.pop("export_payload", None)
        try:
            zip_path = export_result(ref, Path(tempfile.mkdtemp(prefix="hetu-export-")))
            payload = zip_path.read_bytes()
        except Exception as error:  # noqa: BLE001
            st.error(f"发布 {result_id} 导出失败：{type(error).__name__}: {error}")
        else:
            st.session_state["export_payload"] = (result_id, payload, zip_path.name)
            st.success(f"已生成 {zip_path.name}")
    cached = st.session_state.get("export_payload")
    if cached and (len(cached) != 3 or cached[0] != result_id):
        st.session_state.pop("export_payload")
        cached = None
    if cached:
        _, payload, name = cached
        st.download_button(
            "下载 ZIP",
            data=payload,
            file_name=name,
            mime="application/zip",
            key="download_zip",
        )


def main() -> None:
    st.set_page_config(page_title="HETU 量化研究平台（一期）")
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
    with st.sidebar.container(key="platform_help"):
        with st.expander("使用说明"):
            st.caption("免费模式。显式提交的任务由本地 worker 执行，关闭页面后可从任务列表找回。")
    prior = st.session_state.get("previous_main_page")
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
            _page_research(root, _make_store(root))
        elif page == "策略目录":
            from hetu_quant.ui.strategy_page import render_strategy_page

            render_strategy_page(root, _make_store(root))
        elif page == "回测":
            from hetu_quant.ui.backtest_page import render_backtest_page

            render_backtest_page(root, _make_store(root))
        elif page == "因子库":
            from hetu_quant.ui.factor_page import render_factor_page

            data_root = Path(os.environ.get("HETU_DATA_ROOT") or root).expanduser()
            with st.container(key="factor_workspace"):
                render_factor_page(_make_store(data_root), root)
        else:
            _page_results(root)


if __name__ == "__main__":
    main()
