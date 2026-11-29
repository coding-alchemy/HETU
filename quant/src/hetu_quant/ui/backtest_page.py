"""二期 04.1 回测页面：配置→资格预览→提交→结果阅读与只读导出。

Streamlit 只组织交互：预览与 worker 共用 01 的 prepare_backtest 资格，
不自行降低门槛；提交走 JobService 持久化提交标识（同次重复幂等、终态后
新点击产生新任务）；结果区只读已发布产物——先研究/经济结论与限制，再
净值/成本/持仓/成交/信号。页面只构造 mode='free' 定义，任何入口不收
到 paid；未接入候选（E/P 等）只显示规则与缺口，不显示可运行。
"""

from __future__ import annotations

import json
import math
import runpy
import sqlite3
import tempfile
from copy import deepcopy
from datetime import date, datetime
from pathlib import Path
from zoneinfo import ZoneInfo

import pandas as pd
import streamlit as st

from hetu_quant.backtest_data import prepare_backtest
from hetu_quant.backtest_models import (
    BacktestDefinition,
    backtest_definition_from_dict,
    backtest_definition_to_dict,
)
from hetu_quant.backtest_reporting import account_end_date, compare_backtests, export_backtest, read_backtest
from hetu_quant.experiments import ExperimentStore
from hetu_quant.strategies import require_formal_protocol, strategy_method_label
from hetu_quant.ui.app import _parse_cn, _research_receipt, _submit

CN_TZ_NAME = "Asia/Shanghai"

# 未接入候选：只读显示规则与缺口，不提供可运行选项（03 登记后接入）
UNREGISTERED_STRATEGIES = ("ep_value",)


def _default_protocol(
    *,
    initial_cash: float,
    benchmark_id: str,
    commission_rate: float,
    min_commission_cny: float,
    slippage_rate: float,
    start: date,
    end: date,
) -> dict:
    """机制阶段默认协议（stage=mechanism；formal 由 03 接通后另存新定义）。"""
    return {
        "schema_version": 1,
        "stage": "mechanism",
        "universe": {"rule": "phase2_historical_universe"},
        "warmup_months": 0,
        "initial_cash_cny": float(initial_cash),
        "currency": "CNY",
        "account_type": "cash",
        "leverage": 1.0,
        "cash_interest_rate": 0.0,
        "investor_tax_profile": "cn_individual_research",
        "rebalance": {"frequency": "monthly"},
        "benchmark_id": benchmark_id,
        "execution": {
            "signal_time": "close",
            "fill_time": "next_open",
            "order_expiry": "same_day",
            "volume_lookback_days": 20,
            "participation_rate": 0.01,
            "terminal_policy": "hold",
        },
        "costs": {
            "commission_rate": float(commission_rate),
            "min_commission_cny": float(min_commission_cny),
            "slippage_rate": float(slippage_rate),
            "statutory_rules_ref": "phase2-trading-rules",
        },
        "rules_ref": "phase2-trading-rules",
        "time_split": {"final": [start.isoformat(), end.isoformat()]},
        "parameter_family": {"lookback_months": [36]},
        "objectives": {"income": "net_cagr_gt_0"},
        "robustness": {"scenarios": ["double_costs"]},
        "trial_budget": {"max_runs": 8},
        "viewing_record": {"final_seen": False},
    }


def _validation_definitions(payload: dict) -> list[dict]:
    # 复用独立研究调度的同一八项展开，不在网页另建预算或试验定义。
    entry = Path(__file__).resolve().parents[3] / "research" / "run_validation.py"
    return runpy.run_path(str(entry))["validation_definitions"](payload)


def _build_formal_definition(payload: dict, phase: str, trial_id: str) -> BacktestDefinition:
    selected = next((row for row in _validation_definitions(payload)
                     if row["trial_id"] == trial_id), None)
    if selected is None or selected["phase"] != phase:
        raise ValueError("trial/phase mismatch")
    facts = deepcopy(selected["definition"])
    require_formal_protocol(backtest_definition_from_dict(facts))
    facts["protocol"]["research_execution"] = dict(
        study_id=payload["study_id"], trial_id=trial_id, phase=phase, payload=deepcopy(payload))
    return backtest_definition_from_dict(facts)


def _build_definition(root_inputs: dict) -> BacktestDefinition:
    if root_inputs.get("stage") == "formal":
        payload = deepcopy(root_inputs["research_payload"])
        facts = payload["definition"]
        facts.update(as_of=root_inputs["as_of"].isoformat(),
                     snapshot_id=root_inputs["snapshot_id"], mode="free",
                     start=root_inputs["start"].isoformat(), end=root_inputs["end"].isoformat(),
                     strategy_id=root_inputs["strategy_id"],
                     parameters={"lookback_months": int(root_inputs["lookback_months"])})
        protocol = facts["protocol"]
        protocol.update(stage="formal", initial_cash_cny=float(root_inputs["initial_cash"]),
                        benchmark_id=root_inputs["benchmark_id"],
                        warmup_months=int(root_inputs["lookback_months"]))
        protocol["costs"].update(commission_rate=float(root_inputs["commission_rate"]),
                                 min_commission_cny=float(root_inputs["min_commission_cny"]),
                                 slippage_rate=float(root_inputs["slippage_rate"]))
        protocol["time_split"]["development"][0] = facts["start"]
        protocol["time_split"]["final"][1] = facts["end"]
        return _build_formal_definition(payload, root_inputs["phase"], root_inputs["trial_id"])
    strategy_id = root_inputs["strategy_id"]
    if strategy_id != "universe_vw":
        raise ValueError("网页机制验证仅支持透明市值基准 universe_vw；低波动请使用正式月频协议")
    protocol = _default_protocol(
        initial_cash=root_inputs["initial_cash"], benchmark_id=root_inputs["benchmark_id"],
        commission_rate=root_inputs["commission_rate"], min_commission_cny=root_inputs["min_commission_cny"],
        slippage_rate=root_inputs["slippage_rate"], start=root_inputs["start"], end=root_inputs["end"])
    protocol["rebalance"]["frequency"] = root_inputs.get("frequency", "monthly")
    return BacktestDefinition(
        as_of=root_inputs["as_of"],
        snapshot_id=root_inputs["snapshot_id"],
        start=root_inputs["start"],
        end=root_inputs["end"],
        strategy_id=strategy_id,
        parameters={},
        protocol=protocol,
        mode="free",
    )


def _render_configuration(root: Path, store, experiments: ExperimentStore) -> None:
    st.caption("免费模式 free；正式研究与机制演示分别冻结。执行由本地 worker 完成，关闭网页后可找回。")
    definitions = experiments.list_definitions("backtest")
    if definitions:
        with st.expander("复制已保存的回测定义"):
            _render_copy(store, experiments, definitions)
    approvals = sorted((root / "research" / "representative-runs").glob("*/scope.json"))
    approvals = [path for path in approvals if path.resolve().is_relative_to(root.resolve())]
    if approvals:
        with st.expander("已授权的免费代表任务"):
            selected = st.selectbox("代表任务定义", approvals, index=None,
                                    format_func=lambda path: str(path.relative_to(root)))
            if selected is not None:
                _render_representative(store, experiments, selected, entry="configuration")
    stage = st.radio("运行用途", ("formal", "mechanism"), horizontal=True, key="bt_stage")
    mode = st.selectbox("来源模式", ("free", "paid"), key="bt_mode")
    if mode == "paid":
        st.warning("现有研究 worker 不接收 paid 定义。可在数据页使用已获准的付费数据操作。")
        return
    protocol_path = Path(__file__).resolve().parents[3] / "research" / "phase2-protocol.json"
    payload = _formal_payload(protocol_path)
    phase, trial_id = "development_validation", "dev_main"
    frequency = "monthly"
    if stage == "formal":
        st.caption("低波动：36个月月收益、月调仓、最低十分位及市值权重。八项试验共用冻结协议与预算。")
        st.selectbox("股票池规则", (payload["definition"]["protocol"]["universe"]["rule"],), key="bt_pool")
        try:
            rows = _validation_definitions(payload)
        except (ValueError, KeyError, TypeError) as error:
            st.error(f"研究协议无效：{error}")
            return
        phase = st.selectbox("研究阶段", ("development_validation", "final"), key="bt_phase")
        trials = [row["trial_id"] for row in rows if row["phase"] == phase]
        trial_id = st.selectbox("预算内试验", trials, index=1, key="bt_trial")
        with st.expander("研究协议与口径说明"):
            for difference in payload.get("method_differences", []):
                st.caption(difference)
    else:
        st.info("透明市值基准 universe_vw 的周/月机制验证：从合格历史池生成市值权重，"
                "只证明信号与账户行为，经济结论为 not_evaluated；低波动研究使用正式月频协议。")
        frequency = st.selectbox("调仓规则", ("monthly", "weekly"), key="bt_frequency")
    snapshots = [snapshot_id for snapshot_id, _ in store._published_manifests()]
    if not snapshots:
        st.warning("尚无已发布快照，请先在数据页更新或导入。")
        return

    col_left, col_right = st.columns(2)
    strategy_id = col_left.selectbox(
        "已登记策略", ["low_volatility"] if stage == "formal" else ["universe_vw"], key="bt_strategy"
    )
    snapshot_id = col_right.selectbox("冻结快照", snapshots, key="bt_snapshot")
    col_start, col_end = st.columns(2)
    start = col_start.date_input(
        "开始", value=date.fromisoformat(payload["definition"]["start"]) if stage == "formal" else date(2021, 6, 1),
        key="bt_start")
    end = col_end.date_input(
        "结束", value=date.fromisoformat(payload["definition"]["end"]) if stage == "formal" else date(2024, 6, 30),
        key="bt_end")
    col_cash, col_bench = st.columns(2)
    initial_cash = col_cash.number_input(
        "初始资本（CNY）", min_value=0.0, value=1_000_000.0, key="bt_capital"
    )
    benchmark_id = col_bench.selectbox("共同基准", ("universe_vw",), key="bt_benchmark")
    col_comm, col_min, col_slip = st.columns(3)
    commission_rate = col_comm.number_input(
        "佣金率", min_value=0.0, value=0.0003, format="%.6f", key="bt_commission"
    )
    min_commission_cny = col_min.number_input(
        "最低佣金（CNY）", min_value=0.0, value=5.0, key="bt_min_commission"
    )
    slippage_rate = col_slip.number_input(
        "滑点率", min_value=0.0, value=0.0005, format="%.6f", key="bt_slippage"
    )
    lookback_months = 36
    if strategy_id == "low_volatility":
        lookback_months = st.number_input(
            "波动率回看月数", min_value=1, value=36, key="bt_lookback"
        )
    as_of_text = st.text_input(
        "信息截止 as_of（Asia/Shanghai）",
        value=datetime.now(ZoneInfo(CN_TZ_NAME)).isoformat(),
        key="bt_as_of",
    )
    st.info(
        "未接入候选：" + "、".join(UNREGISTERED_STRATEGIES)
        + "（规则与数据合格后以独立定义接入，当前只读显示规则/缺口，不可运行）"
    )

    with st.expander("候选规则与缺口（只读）"):
        candidates = protocol_path.with_name("phase2-candidates.md")
        st.markdown(candidates.read_text(encoding="utf-8"))

    try:
        definition = _build_definition(
            {
                "strategy_id": strategy_id,
                "snapshot_id": snapshot_id,
                "start": start,
                "end": end,
                "as_of": _parse_cn(as_of_text),
                "initial_cash": initial_cash,
                "benchmark_id": benchmark_id,
                "commission_rate": commission_rate,
                "min_commission_cny": min_commission_cny,
                "slippage_rate": slippage_rate,
                "lookback_months": lookback_months,
                "stage": stage, "research_payload": payload,
                "phase": phase, "trial_id": trial_id, "frequency": frequency,
            }
        )
    except (ValueError, KeyError, TypeError) as error:
        st.error(f"定义无效：{error}")
        return

    with st.expander("冻结定义（提交后不可修改；修改请另存新定义）"):
        st.json(backtest_definition_to_dict(definition))
    st.caption(f"实际策略：{definition.strategy_id}；方法标签：{strategy_method_label(definition)}")
    st.caption("信号：收盘；成交：下一交易日开盘。")
    if st.button("检查资格与限制", key="bt_check_qualification"):
        st.session_state.pop("bt_qualification", None)
        # 与 worker 共用 01 的 prepare_backtest；不自行降低门槛
        # prepare_backtest 要求 bundle 目录尚不存在：用临时父目录下的新路径
        try:
            with tempfile.TemporaryDirectory(prefix="hetu-bt-qual-") as workdir:
                report = _preview_qualification(definition, store, Path(workdir) / "bundle")
        except Exception as error:  # noqa: BLE001 - 缺口如实展示
            st.error(f"资格检查失败：{type(error).__name__}: {error}")
        else:
            st.session_state["bt_qualification"] = (backtest_definition_to_dict(definition), {
                    "can_run": report.can_run,
                    "allowed_uses": list(report.allowed_uses),
                    "eligible": len(report.eligible_ids),
                    "excluded": {k: list(v) for k, v in report.excluded.items()},
                    "limitations": list(report.limitations),
                })
    qualified = st.session_state.get("bt_qualification")
    preview_current = bool(qualified and qualified[0] == backtest_definition_to_dict(definition))
    if preview_current:
        st.json(qualified[1])
    can_submit = stage == "mechanism" or (preview_current and qualified[1]["can_run"])
    if not can_submit:
        st.info("正式回测须由当前定义通过资格检查。")
    if st.button("提交任务", key="bt_submit_job", disabled=not can_submit, type="primary"):
        _submit(experiments, "backtest", definition, show_feedback=False)
    _research_receipt("backtest")


def _formal_payload(protocol_path: Path) -> dict:
    return json.loads(protocol_path.read_text(encoding="utf-8"))


def _preview_qualification(definition, store, bundle):
    selection = backtest_definition_to_dict(definition)["protocol"].get("research_execution")
    if selection:
        entry = Path(__file__).resolve().parents[3] / "research" / "run_validation.py"
        return runpy.run_path(str(entry))["preview_validation"](
            selection["payload"], store, phase=selection["phase"], trial_id=selection["trial_id"])
    return prepare_backtest(definition, store, bundle)


def _render_representative(store, experiments, path: Path, *, entry: str) -> None:
    from hetu_quant.backtest import (
        _account_attempt_path,
        account_attempt_available,
        read_account_attempts,
        read_representative_approval,
    )
    from hetu_quant.data_research import require_representative_inputs
    from hetu_quant.jobs import JobService

    try:
        draft = json.loads(path.read_text(encoding="utf-8"))
        definition = backtest_definition_from_dict(draft["definition"])
        approval = read_representative_approval(definition, store.root)
        submission_id = approval["submission_id"]
        attempts = read_account_attempts(_account_attempt_path(store.root, submission_id))
        service = JobService(experiments)
        jobs = service.list()
    except (KeyError, OSError, TypeError, ValueError, sqlite3.Error) as error:
        st.error(f"代表任务定义或运行记录不可读：{error}")
        return
    used = max((attempt.get("actual_run_count", 0) for attempt in attempts or []), default=0)
    approved = approval["run_count"]
    remaining = max(0, approved - used)
    st.caption(f"提交标识 {submission_id} · 批准 {approved} 次 · 已用 {used} 次 · 剩余 {remaining} 次")
    related = set()
    existing = None
    for job in reversed(jobs):
        if job.submission_id == submission_id or job.retry_of_job_id in related:
            related.add(job.job_id)
            existing = job
    with st.expander("代表任务授权原件"):
        st.json(approval)
    if existing:
        if st.button("查看原任务", key=f"bt_representative_job::{entry}"):
            st.session_state.update(next_page="任务列表", suggested_job=existing.job_id)
            st.rerun()
        if remaining and account_attempt_available(attempts) and existing.state in (
            "failed", "cancelled", "interrupted",
        ):
            st.caption("尚有未用额度，可在任务详情中按原定义重试。")
        return
    if not remaining or not account_attempt_available(attempts):
        return
    try:
        require_representative_inputs(approval, store.root)
    except (KeyError, OSError, TypeError, ValueError) as error:
        st.error(f"代表任务定义无效：{error}")
        return
    if st.button("提交已授权代表任务", key=f"bt_representative_submit::{entry}"):
        try:
            prior = next((job for job in service.list() if job.submission_id == submission_id), None)
            if prior and experiments.read_definition(prior.definition_id) != definition:
                raise ValueError("提交标识已关联其他定义")
            definition_id = prior.definition_id if prior else experiments.save_definition("backtest", definition)
            job = service.submit(definition_id, submission_id)
        except (TypeError, ValueError) as error:
            st.error(f"提交失败：{error}")
        else:
            st.success(f"代表任务 {job.job_id} · {job.state}")


def _copy_execution_facts(payload: dict, *, frozen_trial: bool = False) -> dict:
    facts = deepcopy(payload)
    protocol = facts["protocol"]
    protocol.pop("research_execution", None)
    protocol.pop("representative_execution", None)
    if frozen_trial:
        protocol.pop("comparison", None)
    return facts


_CONFIG_WIDGETS = (
    "bt_stage", "bt_mode", "bt_pool", "bt_phase", "bt_trial", "bt_frequency", "bt_strategy", "bt_snapshot",
    "bt_start", "bt_end", "bt_capital", "bt_benchmark", "bt_commission", "bt_min_commission",
    "bt_slippage", "bt_lookback", "bt_as_of",
    "bt_copy_source",
)


def render_backtest_page(root: Path, store) -> None:
    st.header("回测")
    experiments = ExperimentStore(root)
    directed = st.session_state.pop("strategy_to_backtest", False)
    incoming = st.session_state.pop("suggested_result", None)
    if incoming is not None:
        st.session_state.update(bt_view="查看已发布结果", bt_result_target=incoming)
    elif st.session_state.pop("open_backtest_results", False):
        st.session_state["bt_view"] = "查看已发布结果"
    elif directed:
        st.session_state["bt_view"] = "配置回测"
    view = st.radio("回测视图", ("配置回测", "查看已发布结果"), key="bt_view", horizontal=True)
    if view == "查看已发布结果":
        _render_results(experiments)
        return
    draft = st.session_state.get("bt_config_draft", {})
    for key in _CONFIG_WIDGETS:
        if key not in st.session_state and key in draft:
            st.session_state[key] = draft[key]
    if directed:
        # The directory has supplied the intended stage for this configuration.
        st.session_state.pop("bt_qualification", None)
    try:
        _render_configuration(root, store, experiments)
    except (OSError, ValueError, KeyError, TypeError) as error:
        st.error(f"配置不可用：{error}")
    st.session_state["bt_config_draft"] = {
        key: st.session_state[key] for key in _CONFIG_WIDGETS if key in st.session_state
    }


def _recorded_commission(costs: pd.DataFrame, trades: pd.DataFrame) -> float | None:
    if "cost_type" in costs:
        commissions = costs.loc[costs["cost_type"] == "commission"]
        if not commissions.empty:
            if "amount" in commissions:
                amounts = pd.to_numeric(commissions["amount"], errors="coerce")
                if amounts.notna().all() and amounts.map(math.isfinite).all():
                    return amounts.sum()
            return None
    # The engine emits cost rows only for nonzero charges. A nonempty fill trace
    # with explicit zero commission on every row can establish the zero.
    if {"qty", "commission"}.issubset(trades):
        quantity = pd.to_numeric(trades["qty"], errors="coerce")
        amounts = pd.to_numeric(trades["commission"], errors="coerce")
        if (
            quantity.notna().all() and quantity.map(math.isfinite).all() and quantity.gt(0).any()
            and amounts.notna().all() and amounts.eq(0).all()
        ):
            return 0.0
    return None


def _render_results(experiments: ExperimentStore) -> None:
    st.subheader("回测结果")
    run_ids = experiments.list_backtests()
    target = st.session_state.get("bt_result_target")
    if target is not None:
        if target in run_ids:
            st.session_state["bt_result_select"] = target
            st.session_state.pop("bt_result_target")
        else:
            st.session_state.pop("bt_export_payload", None)
            st.warning(f"所请求的回测 {target} 无法读取。可返回来源任务或选择其他运行。")
            if st.button("返回任务", key="bt_missing_to_jobs"):
                st.session_state.update(next_page="任务列表")
                st.session_state.pop("bt_result_target", None)
                st.rerun()
            if not run_ids or not st.button("选择其他运行", key="bt_choose_other"):
                return
            st.session_state.pop("bt_result_target", None)
    if not run_ids:
        st.info("尚无已发布回测。")
        return
    run_id = st.selectbox("回测", run_ids, key="bt_result_select",
                          on_change=lambda: st.session_state.pop("bt_export_payload", None))
    if st.session_state.get("selected_job_id") and st.button("返回任务", key="bt_return_to_job"):
        st.session_state["next_page"] = "任务列表"
        st.rerun()
    try:
        with st.spinner(f"读取回测 {run_id}"):
            ref = experiments.get_backtest(run_id)
            payload = read_backtest(ref)
    except (OSError, ValueError, KeyError, TypeError) as error:
        st.session_state.pop("bt_export_payload", None)
        st.error(f"回测 {run_id} 读取失败：{error}。可重新选择或刷新。")
        return
    manifest = payload["manifest"]
    evaluation = payload["evaluation"]
    definition = manifest.get("definition") or {}
    protocol = definition.get("protocol") or {}
    st.caption(f"运行 {run_id} · 区间 {definition.get('start') or '未知'} 至 {definition.get('end') or '未知'} · "
               f"基准 {protocol.get('benchmark_id') or '未知'}")
    if ref.status == "limited":
        st.warning("回测受限（limited）：资格缺口如实列出，不冒充 complete")
    else:
        st.success("回测完整（complete）")

    tables = payload["tables"]
    nav = tables["nav"].reindex(columns=["date", "gross_nav", "net_nav"])
    nav["date"] = pd.to_datetime(nav["date"], errors="coerce").dt.strftime("%Y-%m-%d")
    end = account_end_date(ref, definition)
    ending = nav.loc[nav["date"].eq(end)]
    final = ending.iloc[0] if len(ending) == 1 else {}
    economics = evaluation.get("economic_status")
    if economics == "not_evaluated":
        st.caption("经济效果未评价")
    elif not economics:
        st.caption("经济评价状态待证")
    if end is not None:
        st.caption(f"应核对的期末净值日期 {end}")
    if not math.isfinite(pd.to_numeric(final.get("net_nav"), errors="coerce")):
        values = pd.to_numeric(nav["net_nav"], errors="coerce").astype(float)
        proven = nav["date"].notna() & ~nav["date"].duplicated(keep=False) & values.map(math.isfinite)
        if end is not None:
            proven &= nav["date"].lt(end)
        recent = nav.loc[proven].sort_values("date").tail(1)
        if not recent.empty:
            day, value = recent[["date", "net_nav"]].iloc[0]
            st.caption(f"最近有据净值 {day} · {float(value):,.2f} 元")
    for column, (label, value) in zip(st.columns(3), (
        ("期末毛净值", final.get("gross_nav")),
        ("期末净值", final.get("net_nav")),
        ("已记录佣金", _recorded_commission(tables["costs"], tables["trades"])),
    ), strict=True):
        number = pd.to_numeric(value, errors="coerce")
        column.metric(label, f"{number:,.2f} 元" if math.isfinite(number) else "待证")

    st.markdown("**研究/经济结论与限制**")
    for field in ("execution_status", "research_status", "economic_status", "research_conclusion"):
        if value := evaluation.get(field):
            st.markdown(f"- {field}: {value}")
    for reason in evaluation.get("reasons", []):
        st.markdown(f"- {reason}")
    for limitation in manifest.get("limitations", []):
        st.markdown(f"- 限制：{limitation}")
    for limitation in evaluation.get("limitations", []):
        st.markdown(f"- 限制：{limitation}")
    with st.expander("完整评价与统计"):
        st.json(evaluation)

    sections = (
        ("nav", "净值（毛/净/基准）"),
        ("costs", "成本"),
        ("positions", "持仓"),
        ("cash", "现金"),
        ("trades", "成交"),
        ("orders", "订单（含未成交原因）"),
        ("signals", "原始信号"),
        ("targets", "目标权重"),
        ("exclusions", "排除与缺口"),
    )
    other_id = st.selectbox("对比回测", ["（不对比）"] + [item for item in run_ids if item != run_id],
                            key="bt_compare")
    if other_id != "（不对比）":
        try:
            comparison = compare_backtests(ref, experiments.get_backtest(other_id))
        except (OSError, ValueError, KeyError, TypeError) as error:
            st.warning(f"运行 {run_id} 与 {other_id} 的比较待证：{error}")
        else:
            st.markdown(f"**比较运行** {run_id} ／ {other_id}")
            common = comparison["common_interval"]
            intervals = common["nav_dates"]
            sample = comparison.get("common_sample") or {}
            st.caption(f"共同区间 {common['start'] or '待证'} 至 {common['end'] or '待证'} · "
                       f"净值日期 {intervals if intervals is not None else '待证'} · "
                       f"证券信号日样本 {sample.get('security_signal_dates', '待证')}")
            st.caption("可并列比较" if comparison["mixed_ranking_allowed"] else "可比性受限")
            def shown(value):
                return f"{value:,.2f}" if value is not None else "待证"

            st.dataframe(pd.DataFrame([
                {"运行": side["run_id"], "共同期末毛净值（元）": shown(side["common_end_gross_nav"]),
                 "共同期末净值（元）": shown(side["common_end_net_nav"]),
                 "账户期末净值（元）": shown(side["ending_net_nav"]),
                 "口径期间": f"{side['window']['start'] or '待证'} 至 {side['window']['end'] or '待证'}",
                 "证券信号日样本": (side.get("actual_sample") or {}).get("security_signal_dates", "待证"),
                 "实际费用（元）": shown(side["costs"]["actual_total"]),
                 "基准": side["benchmark"].get("run_id") or side["benchmark"].get("benchmark_id") or "待证"}
                for side in (comparison["left"], comparison["right"])
            ]), hide_index=True, key="bt_comparison_summary")
            st.caption(f"共同期末净值差（右侧减左侧，元）{shown(comparison['common_end_net_nav_difference'])}")
            for difference in comparison["differences"]:
                st.caption(difference)
            with st.expander("比较依据与完整口径"):
                st.json(comparison)
    for name, title in sections:
        with st.expander(title, expanded=name == "nav"):
            frame = tables[name]
            if len(frame):
                st.dataframe(frame, hide_index=True, key=f"bt_table::{name}")
            else:
                st.caption("暂无已发布记录。")
    with st.expander("定义与来源"):
        st.json({"definition": definition, "sources": manifest.get("sources", {}),
                 "engine": manifest.get("engine", {})})
    if st.button("生成回测 ZIP", key="bt_export_zip"):
        st.session_state.pop("bt_export_payload", None)
        try:
            zip_path = export_backtest(ref, Path(tempfile.mkdtemp(prefix="hetu-bt-export-")))
            payload_bytes = zip_path.read_bytes()
        except Exception as error:  # noqa: BLE001
            st.error(f"回测 {run_id} 导出失败：{type(error).__name__}: {error}")
        else:
            st.session_state["bt_export_payload"] = (run_id, payload_bytes, zip_path.name)
            st.success(f"已生成 {zip_path.name}")
    cached_export = st.session_state.get("bt_export_payload")
    if cached_export and (len(cached_export) != 3 or cached_export[0] != run_id):
        del st.session_state["bt_export_payload"]
    if "bt_export_payload" in st.session_state:
        _, payload_bytes, name = st.session_state["bt_export_payload"]
        st.download_button(
            "下载 ZIP",
            data=payload_bytes,
            file_name=name,
            mime="application/zip",
            key="bt_download_zip",
        )


_EDITABLE_FIELDS = (
    "protocol.costs.commission_rate", "protocol.costs.min_commission_cny",
    "protocol.costs.slippage_rate", "parameters.lookback_months",
)


def copy_backtest_definition(
    store: ExperimentStore, definition_id: str, changes: dict,
) -> tuple[BacktestDefinition, list[dict]]:
    original = store.read_definition(definition_id)
    if not isinstance(original, BacktestDefinition):
        raise ValueError("definition is not a backtest")
    payload = backtest_definition_to_dict(original)
    differences = []
    for path, after in changes.items():
        if path not in _EDITABLE_FIELDS:
            raise ValueError(f"unsupported copy field: {path}")
        *parents, key = path.split(".")
        mapping = payload
        for name in parents:
            mapping = mapping[name]
        if key not in mapping or isinstance(after, bool) or not isinstance(after, (int, float)) or after < 0:
            raise ValueError(f"unsupported value for {path}")
        if path == "parameters.lookback_months" and (type(after) is not int or after < 1):
            raise ValueError("lookback_months must be a positive integer")
        before = mapping[key]
        if before != after:
            mapping[key] = after
            differences.append(dict(path=path, before=before, after=after))
            if path == "parameters.lookback_months" and payload["protocol"]["stage"] == "formal":
                prior_warmup = payload["protocol"]["warmup_months"]
                if prior_warmup != after:
                    payload["protocol"]["warmup_months"] = after
                    differences.append(dict(path="protocol.warmup_months", before=prior_warmup, after=after))
    definition = backtest_definition_from_dict(payload)
    require_formal_protocol(definition)
    return definition, differences


def _render_copy(store, experiments, definitions) -> None:
    choices = {row["definition_id"]: row["created_at"] for row in definitions}
    selected = st.selectbox("来源定义", choices, format_func=lambda key: f"{choices[key]} · {key}",
                            key="bt_copy_source")
    original = experiments.read_definition(selected)
    drafts = st.session_state.setdefault("bt_copy_drafts", {})
    draft = drafts.get(selected, {})
    changed = {}
    for field in _EDITABLE_FIELDS:
        parts = field.split(".")
        if field.startswith("parameters"):
            value = original.parameters.get(parts[-1])
        else:
            value = original.protocol["costs"].get(parts[-1])
        if value is not None:
            changed[field] = st.number_input(field, value=draft.get(field, value), min_value=type(value)(0),
                                             key=f"bt_copy::{selected}::{field}")
    drafts[selected] = changed
    try:
        candidate, differences = copy_backtest_definition(experiments, selected, changed)
    except ValueError as error:
        st.warning(str(error))
        return
    st.json(differences)
    payload = backtest_definition_to_dict(candidate)
    frozen = candidate.protocol.get("research_execution")
    formal = candidate.protocol["stage"] == "formal"
    conforms = not formal or (
        frozen and payload == backtest_definition_to_dict(
            _build_formal_definition(payload["protocol"]["research_execution"]["payload"], frozen["phase"],
                                     frozen["trial_id"])
        )
    )
    if formal and candidate.mode == "free" and not conforms:
        facts = _copy_execution_facts(payload)
        if frozen:
            selected_payload = payload["protocol"]["research_execution"]["payload"]
            frozen_facts = _copy_execution_facts(payload, frozen_trial=True)
            for row in _validation_definitions(selected_payload):
                if _copy_execution_facts(row["definition"], frozen_trial=True) == frozen_facts:
                    candidate = _build_formal_definition(selected_payload, row["phase"], row["trial_id"])
                    payload = backtest_definition_to_dict(candidate)
                    conforms = True
                    st.caption(f"复制后的实际定义对应冻结试验 {row['trial_id']}")
                    break
        if not conforms:
            possible = []
            for path in sorted((store.root / "research" / "representative-runs").glob("*/scope.json")):
                if not path.resolve().is_relative_to(store.root.resolve()):
                    continue
                try:
                    registered = json.loads(path.read_text(encoding="utf-8"))["definition"]
                    if _copy_execution_facts(registered) == facts:
                        possible.append(path)
                except (OSError, TypeError, KeyError, ValueError):
                    continue
            if possible:
                path = st.selectbox("与复制条件相符的代表授权", possible, index=None,
                                    format_func=lambda path: path.parent.name)
                if path is not None:
                    _render_representative(store, experiments, path, entry="copy")
                return
    if candidate.mode != "free" or not conforms:
        st.warning("草稿超出当前冻结试验定义或研究来源范围。正式研究账本和原定义保持。")
        if st.button("保存草稿", key="bt_copy_save"):
            st.success(experiments.save_definition("backtest", candidate))
        return
    if st.button("检查复制定义资格", key="bt_copy_qualification"):
        st.session_state.pop("bt_copy_qualified", None)
        try:
            with tempfile.TemporaryDirectory(prefix="hetu-bt-copy-") as workdir:
                report = _preview_qualification(candidate, store, Path(workdir) / "bundle")
        except ValueError as error:
            st.error(f"资格检查失败：{error}")
        else:
            st.session_state["bt_copy_qualified"] = (payload, report.can_run, list(report.limitations))
    checked = st.session_state.get("bt_copy_qualified")
    current = checked is not None and checked[0] == payload
    if current:
        st.write({"can_run": checked[1], "limitations": checked[2]})
    if st.button("提交复制定义", key="bt_copy_submit", disabled=not (current and checked[1])):
        _submit(experiments, "backtest", candidate)
