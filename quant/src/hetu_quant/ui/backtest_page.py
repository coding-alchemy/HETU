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
from decimal import Decimal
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
from hetu_quant.ui.submission import bind_click, take_click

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


def _cost_conversion_rule(base: float, effective: float) -> str:
    """标出基础值到生效值的换算名目，不在页面做乘法或回写基数。"""
    if math.isclose(effective, base, rel_tol=1e-12):
        return "不变"
    if base and math.isclose(effective, base * 2, rel_tol=1e-12):
        return "翻倍"
    return "按协议"


def _format_cost(value: float, *, rate: bool = False) -> str:
    decimal = Decimal(str(value))
    if not rate:
        return f"{decimal.normalize():f} 元"
    integer, _, fraction = format(decimal.scaleb(2).normalize(), "f").partition(".")
    return f"{integer}.{fraction.ljust(2, '0')}%"


def _render_effective_trial(definition: BacktestDefinition) -> None:
    """正式配置：并列基础输入与所选试验展开后的实际生效值；不乘法、不回写基数。"""
    # 冻结定义内的协议是只读代理；导出一次取回纯 JSON，避免与冻结比较时失配。
    selection = backtest_definition_to_dict(definition)["protocol"].get("research_execution")
    if not selection:
        return
    payload = selection["payload"]
    base = payload["definition"]
    base_protocol = base["protocol"]
    split = base_protocol["time_split"]
    protocol = definition.protocol
    trial_id, phase = selection["trial_id"], selection["phase"]
    rows = {row["trial_id"]: row for row in _validation_definitions(payload)}
    row = rows.get(trial_id, {})
    development_end = max(value[1] for key, value in split.items() if key != "final")
    final = split["final"]
    st.caption(
        f"阶段固定边界：开发与验证止于 {development_end}；最终区间 {final[0]} 至 {final[1]}"
    )
    st.caption(
        f"实际运行策略 {definition.strategy_id} · 共同基准 {protocol['benchmark_id']} · "
        f"试验 {trial_id}（{phase}）"
    )
    st.caption(
        f"生效期间 {definition.start.isoformat()} 至 {definition.end.isoformat()}"
        f"（基础输入 {base['start']} 至 {base['end']}）"
    )
    lookback = definition.parameters.get("lookback_months")
    warmup = protocol["warmup_months"]
    dependencies = "、".join(row.get("dependencies", ())) or "无"
    st.caption(
        f"生效回看与预热：回看 {lookback} 月 · 预热 {warmup} 月"
        f"（基础回看 {base['parameters']['lookback_months']} 月，影响依赖 {dependencies}）"
    )
    neighbors = [item for item in rows.values()
                 if item["phase"] == phase and "neighbor_" in item["trial_id"]]
    if neighbors:
        parts = "；".join(
            f"邻域 {item['trial_id']}：回看 {item['definition']['parameters']['lookback_months']} 月 · "
            f"预热 {item['definition']['protocol']['warmup_months']} 月"
            for item in neighbors
        )
        st.caption(f"邻域试验固定回看与预热：{parts}（原因：邻域按冻结协议固定，不随基础输入变化）")
    costs, base_costs = protocol["costs"], base_protocol["costs"]
    commission_rule = _cost_conversion_rule(
        base_costs["commission_rate"], costs["commission_rate"])
    minimum_rule = _cost_conversion_rule(
        base_costs["min_commission_cny"], costs["min_commission_cny"])
    slippage_rule = _cost_conversion_rule(
        base_costs["slippage_rate"], costs["slippage_rate"])
    st.caption(
        f"生效费用：佣金率 {_format_cost(base_costs['commission_rate'], rate=True)} → {commission_rule} → "
        f"{_format_cost(costs['commission_rate'], rate=True)}；"
        f"最低佣金 {_format_cost(base_costs['min_commission_cny'])} → {minimum_rule} → "
        f"{_format_cost(costs['min_commission_cny'])}；"
        f"滑点率 {_format_cost(base_costs['slippage_rate'], rate=True)} → {slippage_rule} → "
        f"{_format_cost(costs['slippage_rate'], rate=True)}；"
        f"法定费用依据 {costs.get('statutory_rules_ref') or '待证'}"
    )


_TRIAL_PURPOSES = {
    "benchmark": "正式共同基准账户",
    "main": "主试验",
    "neighbor": "邻域稳健性",
    "double_costs": "双倍成本敏感性",
    "capacity": "容量敏感性",
}


def _trial_purpose(row: dict) -> str:
    trial_id = str(row["trial_id"])
    for variant, label in _TRIAL_PURPOSES.items():
        if trial_id.endswith("_" + variant) or ("_neighbor_" in trial_id and variant == "neighbor"):
            return label
    return "正式试验"


def _preview_parts(result) -> tuple[object, dict | None]:
    """正式预查返回（报告, 范围）；机制预查仍返回单个 QualityReport。"""
    if isinstance(result, tuple):
        return result[0], result[1]
    return result, None


def _report_facts(report) -> dict | None:
    if report is None:
        return None
    return {
        "can_run": report.can_run,
        "allowed_uses": list(report.allowed_uses),
        "eligible": len(report.eligible_ids),
        "excluded": {key: list(value) for key, value in report.excluded.items()},
        "limitations": list(report.limitations),
    }


def _qualification_entry(stored) -> dict | None:
    if not isinstance(stored, tuple) or len(stored) < 2:
        return None
    return {
        "definition": stored[0],
        "report": stored[1],
        "scope": stored[2] if len(stored) > 2 else None,
    }


def _run_preview_execution(selection: dict, store):
    entry = Path(__file__).resolve().parents[3] / "research" / "run_validation.py"
    return runpy.run_path(str(entry))["preview_execution"](
        selection["payload"], store, phase=selection["phase"], trial_id=selection["trial_id"])


def _recheck_formal_scope(definition: BacktestDefinition, store):
    selection = backtest_definition_to_dict(definition)["protocol"].get("research_execution")
    blocker = {
        "blocker": "正式定义缺少研究执行范围", "can_run": False, "needed": [], "reused": {},
        "unverified": [], "used": 0, "maximum": 0, "additional": 0, "selected": None,
    }
    if not selection:
        return None, blocker
    try:
        return _run_preview_execution(selection, store)
    except (ValueError, FileNotFoundError, KeyError, TypeError) as error:
        return None, {**blocker, "blocker": str(error)}


def _scope_signature(scope: dict | None):
    if not scope:
        return None
    return {
        "needed": [(row["trial_id"], row["lookback_months"], row["warmup_months"])
                   for row in scope.get("needed", ())],
        "reused": dict(scope.get("reused") or {}),
        "used": scope.get("used"),
        "maximum": scope.get("maximum"),
        "additional": scope.get("additional"),
    }


def _describe_reuse(reused: dict) -> str:
    if not reused:
        return "无"
    return "、".join(f"{trial} 运行 {run_id}" for trial, run_id in reused.items())


def _scope_differences(previous: dict | None, current: dict | None) -> list[str]:
    old, new = _scope_signature(previous), _scope_signature(current)
    if old is None or new is None:
        return ["执行范围无法重新核对"]
    differences = []

    def names(items):
        return "、".join(item[0] for item in items) or "无"

    if old["needed"] != new["needed"]:
        differences.append(f"待执行依赖 {names(old['needed'])} → {names(new['needed'])}")
    if old["reused"] != new["reused"]:
        differences.append(f"复用账户 {_describe_reuse(old['reused'])} → {_describe_reuse(new['reused'])}")
    if old["additional"] != new["additional"]:
        differences.append(f"预计新增 {old['additional']} 次 → {new['additional']} 次")
    if (old["used"], old["maximum"]) != (new["used"], new["maximum"]):
        differences.append(
            f"预算已用/上限 {old['used']}/{old['maximum']} → {new['used']}/{new['maximum']}")
    return differences


def _handle_formal_submit(experiments: ExperimentStore, definition: BacktestDefinition, store,
                          prior_scope: dict) -> None:
    """绑定定义已核对；只读重查范围仍成立才入队。"""
    _, scope = _recheck_formal_scope(definition, store)
    differences = _scope_differences(prior_scope, scope)
    if differences:
        st.session_state.pop("bt_qualification", None)
        st.warning("执行范围已变化：" + "；".join(differences)
                   + "。已撤下旧预查，请重新检查资格并明确提交。")
        return
    if scope is None or not scope.get("can_run"):
        st.session_state.pop("bt_qualification", None)
        reason = (scope or {}).get("blocker") or "预查未通过"
        st.error(f"预查受阻：{reason}；本次不会启动。")
        return
    _submit(experiments, "backtest", definition)


def _render_execution_scope(scope: dict) -> None:
    """按执行顺序列出待跑依赖、各自生效值和已核实复用，再并列预算。"""
    st.markdown("**本次执行范围（提交前只读预查）**")
    pending_ids = {row["trial_id"] for row in scope["needed"]}
    rows = []
    for index, row in enumerate(scope["needed"], start=1):
        costs = row["costs"]
        reference = row["reference_trial"]
        if reference is None:
            reused_run = "—"
        elif reference in scope["reused"]:
            reused_run = scope["reused"][reference]
        elif reference in pending_ids:
            reused_run = "同批待跑"
        else:
            reused_run = "待核"
        rows.append({
            "顺序": index,
            "试验": row["trial_id"],
            "用途": _trial_purpose(row),
            "期间": f"{row['start']} 至 {row['end']}",
            "回看月数": row["lookback_months"],
            "预热月数": row["warmup_months"],
            "佣金率": _format_cost(costs["commission_rate"], rate=True),
            "最低佣金": _format_cost(costs["min_commission_cny"]),
            "滑点率": _format_cost(costs["slippage_rate"], rate=True),
            "依赖": "、".join(row["dependencies"]) or "—",
            "复用运行号": reused_run,
        })
    if rows:
        st.dataframe(pd.DataFrame(rows), hide_index=True, key="bt_execution_scope")
    elif scope["blocker"]:
        st.caption("本次未确认可执行依赖；受阻原因见下，不承诺复用。")
    else:
        st.caption("本次无需新跑：所选试验已有已核实的已发布账户。")
    for trial_id, run_id in scope["reused"].items():
        st.caption(f"复用账户：{trial_id} → 运行 {run_id}（已核实，不计入新增启动）")
    if scope["unverified"]:
        st.caption("待核：" + "、".join(scope["unverified"]) + "（尚未完成只读核对，不承诺复用）")
    budget = (f"正式预算：已用 {scope['used']} 次 · 上限 {scope['maximum']} 次 · "
              f"若获准本次预计新增 {scope['additional']} 次")
    if scope["blocker"]:
        budget += "；本次受阻不会启动"
    st.caption(budget)
    if scope["blocker"]:
        st.error(f"预查受阻：{scope['blocker']}；本次不会启动。")
    else:
        st.caption("预查只读：不写资格记录、不登记台账、不入队、不启动引擎。")


def _effective_config() -> dict:
    """当前配置控件的实际取值：会话优先，其次是上次保存的草稿。"""
    draft = st.session_state.get("bt_config_draft", {})
    return {key: st.session_state.get(key, draft.get(key)) for key in _CONFIG_WIDGETS
            if key in st.session_state or key in draft}


def _formal_identity(payload: dict, config: dict) -> dict:
    """用冻结试验定义解析既有草稿实际会运行的策略与阶段。"""
    stage = config.get("bt_stage")
    if stage != "formal":
        return {"stage": stage, "strategy_id": config.get("bt_strategy")}
    phase, trial_id = config.get("bt_phase"), config.get("bt_trial")
    if trial_id is None:
        return {"stage": stage, "strategy_id": None, "phase": phase, "reselect": True}
    try:
        definition = _build_formal_definition(payload, phase, trial_id)
    except (ValueError, KeyError, TypeError) as error:
        return {"stage": stage, "strategy_id": None, "phase": phase, "trial_id": trial_id,
                "invalid": str(error)}
    return {"stage": stage, "strategy_id": definition.strategy_id, "phase": phase, "trial_id": trial_id}


def _strategy_conflict(intent: dict) -> dict | None:
    """目录意图与既有草稿实际运行的策略不同即为冲突；相同则保留适用编辑。"""
    config = _effective_config()
    if not config:
        return None
    protocol_path = Path(__file__).resolve().parents[3] / "research" / "phase2-protocol.json"
    identity = _formal_identity(_formal_payload(protocol_path), config)
    if identity.get("reselect"):
        return {"intent": intent, "original": identity, "invalid": "尚未选择试验"}
    if identity.get("invalid"):
        return {"intent": intent, "original": identity, "invalid": identity["invalid"]}
    if identity.get("strategy_id") == intent.get("strategy_id"):
        return None
    return {"intent": intent, "original": identity}


def _adopt_intent(intent: dict, original: dict) -> None:
    """采用目录意图：同目标保留适用试验与编辑，冲突采用才回到主试验。"""
    if intent["stage"] != "formal":
        st.session_state.update(bt_stage="mechanism", bt_strategy=intent["strategy_id"])
        return
    stage = original.get("stage") or original.get("bt_stage")
    strategy_id = original.get("strategy_id") or original.get("bt_strategy")
    existing_trial = original.get("trial_id") or original.get("bt_trial")
    phase = original.get("phase") or original.get("bt_phase")
    if (stage == "formal" and strategy_id == intent["strategy_id"] and existing_trial
            and not original.get("invalid")):
        # 同一策略：保留既有试验、阶段与普通编辑，只消费一次目录意图。
        st.session_state.update(bt_stage="formal", bt_strategy=intent["strategy_id"])
        return
    if stage != "formal":
        phase = "development_validation"
    trial = "dev_main" if phase == "development_validation" else "final_main"
    if stage == "mechanism":
        st.session_state["bt_strategy_confirm"] = {
            "strategy_id": intent["strategy_id"], "phase": phase, "trial_id": trial,
        }
        return
    st.session_state.update(bt_stage="formal", bt_strategy=intent["strategy_id"],
                            bt_phase=phase, bt_trial=trial)


def _render_strategy_conflict(conflict: dict) -> None:
    intent, original = conflict["intent"], conflict["original"]
    if conflict.get("invalid"):
        st.warning(f"既有草稿的试验选项已失效：{conflict['invalid']}。请重新选择试验，或返回策略目录。")
        if st.button("返回策略目录", key="bt_strategy_back"):
            st.session_state.update(next_page="策略目录")
            st.rerun()
        return
    st.warning(
        f"目录意图 {intent['strategy_id']}（{intent['stage']}）与既有草稿冲突："
        f"原试验 {original.get('trial_id') or '机制演示'} 实际运行 {original.get('strategy_id')}。"
        "确认前保留原稿、撤下旧资格并停止提交。"
    )
    adopt, keep = st.columns(2)
    if adopt.button(f"采用 {intent['strategy_id']}", key="bt_strategy_adopt", type="primary"):
        st.session_state.pop("bt_strategy_conflict", None)
        st.session_state.pop("bt_qualification", None)
        _adopt_intent(intent, original)
        st.rerun()
    if keep.button("保留原试验", key="bt_strategy_keep"):
        st.session_state.pop("bt_strategy_conflict", None)
        st.rerun()


def _render_strategy_confirm(pending: dict) -> None:
    st.warning(
        f"机制用途将转入低波动正式试验：开发与验证主试验 {pending['trial_id']}"
        f"（阶段 {pending['phase']}）。确认后才切换。"
    )
    confirm, cancel = st.columns(2)
    if confirm.button("确认转入低波动", key="bt_strategy_confirm_apply", type="primary"):
        st.session_state.update(bt_stage="formal", bt_strategy=pending["strategy_id"],
                                bt_phase=pending["phase"], bt_trial=pending["trial_id"])
        st.session_state.pop("bt_strategy_confirm", None)
        st.session_state.pop("bt_qualification", None)
        st.rerun()
    if cancel.button("保留机制用途", key="bt_strategy_confirm_cancel"):
        st.session_state.pop("bt_strategy_confirm", None)
        st.rerun()


def _render_configuration(root: Path, store, experiments: ExperimentStore, *,
                          bound=None, blocked: bool = False, reselect: bool = False) -> None:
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
        trial_id = st.selectbox("预算内试验", trials, index=None if reselect else 1, key="bt_trial")
        with st.expander("研究协议与口径说明"):
            for difference in payload.get("method_differences", []):
                st.caption(difference)
    else:
        st.info("透明市值基准 universe_vw 的周/月机制验证：从合格历史池生成市值权重，"
                "只证明信号与账户行为，经济结论为 not_evaluated；低波动研究使用正式月频协议。")
        frequency = st.selectbox("调仓规则", ("monthly", "weekly"), key="bt_frequency")
    from hetu_quant.daily_research import local_research_inputs

    unreadable = []
    snapshots = local_research_inputs(
        store, selected=st.session_state.get("bt_snapshot"),
        on_unreadable=lambda sid, error: unreadable.append((sid, error)),
    )
    for sid, error in unreadable:
        st.warning(f"快照 {sid} 清单损坏或不可读（{error}），已跳过；其余有效快照仍可选择。")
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
        st.session_state.pop("bt_qualification", None)
        st.error(f"定义无效：{error}")
        return

    if stage == "formal":
        _render_effective_trial(definition)
    with st.expander("冻结定义（提交后不可修改；修改请另存新定义）"):
        st.json(backtest_definition_to_dict(definition))
    st.caption(f"实际策略：{definition.strategy_id}；方法标签：{strategy_method_label(definition)}")
    st.caption("信号：收盘；成交：下一交易日开盘。")
    definition_facts = backtest_definition_to_dict(definition)
    source_root = store.root.resolve()
    entry = _qualification_entry(st.session_state.get("bt_qualification"))
    if stage == "formal" and entry is not None and entry["definition"] != definition_facts:
        # 定义变化即撤下旧准入，避免按旧范围提交。
        st.session_state.pop("bt_qualification", None)
        entry = None
        st.info("配置已变化：旧预查已撤下，请重新检查资格。")
    if st.button("检查资格与限制", key="bt_check_qualification"):
        st.session_state.pop("bt_qualification", None)
        # 与 worker 共用 01 的 prepare_backtest；不自行降低门槛
        # prepare_backtest 要求 bundle 目录尚不存在：用临时父目录下的新路径
        try:
            with tempfile.TemporaryDirectory(prefix="hetu-bt-qual-") as workdir:
                result = _preview_qualification(definition, store, Path(workdir) / "bundle")
        except Exception as error:  # noqa: BLE001 - 缺口如实展示
            st.error(f"资格检查失败：{type(error).__name__}: {error}")
        else:
            report, scope = _preview_parts(result)
            facts = (definition_facts, _report_facts(report))
            st.session_state["bt_qualification"] = (*facts, scope) if scope is not None else facts
    if bound is not None and not blocked:
        if bound["definition"] != definition_facts or bound["source_root"] != source_root:
            st.session_state.pop("bt_qualification", None)
            st.warning("生效定义或来源已变化，请核对当前配置后重新提交。")
        elif stage == "formal":
            entry = _qualification_entry(st.session_state.get("bt_qualification"))
            if entry and entry["definition"] == definition_facts and (entry["scope"] or {}).get("can_run"):
                _handle_formal_submit(experiments, definition, store, bound["scope"])
            else:
                st.warning("本次预查已失效，请重新检查资格并明确提交。")
        else:
            _submit(experiments, "backtest", definition, show_feedback=False)
    entry = _qualification_entry(st.session_state.get("bt_qualification"))
    preview_current = bool(entry and entry["definition"] == definition_facts)
    if preview_current:
        if entry["report"]:
            st.json(entry["report"])
        if stage == "formal" and entry["scope"]:
            _render_execution_scope(entry["scope"])
    if stage == "formal":
        can_submit = bool(not blocked and preview_current and entry["scope"]
                          and entry["scope"].get("can_run"))
    else:
        can_submit = bool(not blocked and (stage == "mechanism" or (
            preview_current and entry["report"] and entry["report"]["can_run"])))
    if not can_submit:
        st.info("正式回测须由当前定义通过资格检查。")
    st.button(
        "提交任务", key="bt_submit_job", disabled=not can_submit, type="primary",
        on_click=bind_click,
        args=("bt_submit_job", {
            "definition": definition_facts,
            "source_root": source_root,
            "scope": entry["scope"] if preview_current else None,
        } if can_submit else None),
    )
    _research_receipt("backtest")


def _formal_payload(protocol_path: Path) -> dict:
    return json.loads(protocol_path.read_text(encoding="utf-8"))


def _preview_qualification(definition, store, bundle):
    """正式预查返回（报告, 实际执行范围）；机制预查只返回资格报告。"""
    selection = backtest_definition_to_dict(definition)["protocol"].get("research_execution")
    if selection:
        return _run_preview_execution(selection, store)
    return prepare_backtest(definition, store, bundle, record_qualification=False)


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
_COPY_WIDGET_PREFIX = "bt_copy::"


def save_backtest_drafts() -> None:
    """离开配置前保存本轮最新控件值，避免控件卸载时丢失。"""
    st.session_state["bt_config_draft"] = _effective_config()
    drafts = st.session_state.setdefault("bt_copy_drafts", {})
    for key in st.session_state:
        if key.startswith(_COPY_WIDGET_PREFIX):
            _, definition_id, field = key.split("::", 2)
            drafts.setdefault(definition_id, {})[field] = st.session_state[key]


def render_backtest_page(root: Path, store) -> None:
    bound = take_click("bt_submit_job")
    export_click = take_click("bt_export_zip")
    st.header("回测")
    experiments = ExperimentStore(root)
    intent = st.session_state.pop("strategy_to_backtest", None)
    incoming = st.session_state.pop("suggested_result", None)
    if incoming is not None:
        st.session_state.update(bt_view="查看已发布结果", bt_result_target=incoming)
    elif st.session_state.pop("open_backtest_results", False):
        st.session_state["bt_view"] = "查看已发布结果"
    elif intent:
        st.session_state["bt_view"] = "配置回测"
    view = st.radio("回测视图", ("配置回测", "查看已发布结果"), key="bt_view", horizontal=True)
    if view == "查看已发布结果":
        save_backtest_drafts()
        _render_results(experiments, export_click=export_click)
        return
    draft = st.session_state.get("bt_config_draft", {})
    for key in _CONFIG_WIDGETS:
        if key not in st.session_state and key in draft:
            st.session_state[key] = draft[key]
    if intent:
        # 目录意图一次性消费；旧资格随本次进入撤下。
        st.session_state.pop("bt_qualification", None)
        st.session_state["bt_strategy_conflict"] = _strategy_conflict(intent)
        if st.session_state["bt_strategy_conflict"] is None:
            _adopt_intent(intent, _effective_config())
    conflict = st.session_state.get("bt_strategy_conflict")
    pending = st.session_state.get("bt_strategy_confirm")
    if conflict and conflict.get("invalid"):
        config = _effective_config()
        if config.get("bt_trial") is not None or config.get("bt_stage") != "formal":
            # 先解析最新选择，只有仍失效的试验才清除。
            conflict = _strategy_conflict(conflict["intent"])
            st.session_state["bt_strategy_conflict"] = conflict
        if conflict and conflict.get("invalid"):
            st.session_state.pop("bt_trial", None)
            st.session_state.get("bt_config_draft", {}).pop("bt_trial", None)
    if conflict:
        _render_strategy_conflict(conflict)
    if pending:
        _render_strategy_confirm(pending)
    try:
        _render_configuration(root, store, experiments, bound=bound, blocked=bool(conflict or pending),
                              reselect=bool(conflict and conflict.get("invalid")))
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


def _render_results(experiments: ExperimentStore, *, export_click: object | None) -> None:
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
    displayed = (ref.root.resolve(), run_id)
    st.button("生成回测 ZIP", key="bt_export_zip", on_click=bind_click, args=("bt_export_zip", displayed))
    if export_click is not None and export_click != displayed:
        st.warning("所选回测已变化，本次未生成 ZIP。请核对当前运行后重新点击。")
    if export_click == displayed:
        st.session_state.pop("bt_export_payload", None)
        try:
            zip_path = export_backtest(ref, Path(tempfile.mkdtemp(prefix="hetu-bt-export-")))
            payload_bytes = zip_path.read_bytes()
        except Exception as error:  # noqa: BLE001
            st.error(f"回测 {run_id} 导出失败：{type(error).__name__}: {error}")
        else:
            st.session_state["bt_export_payload"] = (run_id, payload_bytes, zip_path.name, displayed)
            st.success(f"已生成 {zip_path.name}")
    cached_export = st.session_state.get("bt_export_payload")
    if cached_export and (len(cached_export) != 4 or cached_export[3] != displayed):
        del st.session_state["bt_export_payload"]
    if "bt_export_payload" in st.session_state:
        _, payload_bytes, name, _ = st.session_state["bt_export_payload"]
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
                                             key=f"{_COPY_WIDGET_PREFIX}{selected}::{field}")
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
                result = _preview_qualification(candidate, store, Path(workdir) / "bundle")
        except ValueError as error:
            st.error(f"资格检查失败：{error}")
        else:
            report, scope = _preview_parts(result)
            if report is None:
                st.error(f"资格检查失败：{(scope or {}).get('blocker') or '预查受阻'}")
            else:
                st.session_state["bt_copy_qualified"] = (
                    payload, report.can_run, list(report.limitations))
    checked = st.session_state.get("bt_copy_qualified")
    current = checked is not None and checked[0] == payload
    if current:
        st.write({"can_run": checked[1], "limitations": checked[2]})
    if st.button("提交复制定义", key="bt_copy_submit", disabled=not (current and checked[1])):
        _submit(experiments, "backtest", candidate)
