"""二期 04.1 回测网页闭环（引擎无关部分）：定义目录、worker 分派、页面、只读导出与比较。

合成闭环只含事实（pipeline case 与显式写入的准入文件）；任务重复、协议冻结、
导出一致性与比较期望留在本测试侧。引擎经 `_execute_backtest` 模块级替身隔离，
真实引擎子进程确认按 test_engine_admission 模式显式受阻跳过。
"""

from __future__ import annotations

import io
import json
import shutil
import threading
import zipfile
from datetime import date, datetime
from pathlib import Path
from zoneinfo import ZoneInfo

import pandas as pd
import pytest
from streamlit.testing.v1 import AppTest

from backtest_cases import build_case_store as _build_store
from backtest_cases import case_definition as _definition
from backtest_cases import make_backtest_case
from fixtures import annotate_actions_coverage
from hetu_quant import worker
from hetu_quant.backtest import TABLE_COLUMNS, run_backtest
from hetu_quant.backtest_models import BacktestRef, backtest_definition_to_dict
from hetu_quant.backtest_reporting import (
    compare_backtests,
    export_backtest,
    read_backtest,
)
from hetu_quant.data import DataStore
from hetu_quant.experiments import ExperimentStore
from hetu_quant.jobs import JobService
from hetu_quant.models import RankingDefinition
from hetu_quant.ui import app as app_module

CN = ZoneInfo("Asia/Shanghai")
APP_PATH = Path(app_module.__file__).resolve()
REPO_ROOT = APP_PATH.parents[4]
PHASE2_QUALIFICATION = REPO_ROOT / ".hetu" / "quant" / "qualification" / "phase2"


def _admission_decision() -> str | None:
    records = sorted(PHASE2_QUALIFICATION.glob("engine-admission-*/engine-admission.json"))
    if not records:
        return None
    return str(json.loads(records[-1].read_text(encoding="utf-8")).get("decision"))


def _admission_cost_semantics() -> str | None:
    """准入记录声明的成本语义；完整税费语义（02.1）完成前为 zero_cost_only。"""
    records = sorted(PHASE2_QUALIFICATION.glob("engine-admission-*/engine-admission.json"))
    if not records:
        return None
    payload = json.loads(records[-1].read_text(encoding="utf-8"))
    semantics = payload.get("semantics") or {}
    return str(semantics.get("costs"))


def _seed_root(tmp_path: Path) -> tuple[Path, object, dict]:
    """临时量化根：pipeline case 快照 + 已核验行动覆盖 + 根级产品配置。"""
    case = make_backtest_case("pipeline")
    store, ref = _build_store(tmp_path / "seed", case)
    shutil.copy(tmp_path / "seed" / "products.json", store.root / "data-products.json")
    coverage = case["actions_coverage"]
    annotate_actions_coverage(
        store, ref, coverage["start"], coverage["end"],
        codes=list(case["codes"]), query_basis="ex_date",  # type: ignore[arg-type]
    )
    return store.root, ref, case


def _jobs(root: Path) -> list:
    return JobService(ExperimentStore(root)).list()


def _publish_fake_backtest(root: Path, run_id: str = "bt-fake-1") -> BacktestRef:
    """直接构造已发布回测目录（九表 + 清单 + evaluation），不跑引擎。"""
    run_dir = Path(root) / "backtests" / run_id
    run_dir.mkdir(parents=True, exist_ok=True)
    days = ["2024-01-03"]
    frames = {
        "cash": pd.DataFrame(
            {
                "date": days,
                "cash_available": [4995.0],
                "receivable": [0.0],
                "dividend_tax_payable": [0.0],
            }
        ),
        "positions": pd.DataFrame(
            {
                "date": days,
                "code": ["SYN_A"],
                "qty": [500],
                "sellable_qty": [0],
                "price_raw": [10.0],
                "market_value": [5000.0],
            }
        ),
        "nav": pd.DataFrame(
            {
                "date": days,
                "gross_nav": [9995.0],
                "net_nav": [9995.0],
                "benchmark_nav": [9995.0],
            }
        ),
    }
    for name, columns in TABLE_COLUMNS.items():
        frames.get(name, pd.DataFrame(columns=list(columns))).to_parquet(
            run_dir / f"{name}.parquet", index=False
        )
    (run_dir / "backtest.json").write_text(
        json.dumps(
            {
                "run_id": run_id,
                "status": "complete",
                "definition": {"strategy_id": "low_volatility"},
                "sources": {"snapshot_id": "snap-x"},
                "limitations": [],
                "tables": {name: f"{name}.parquet" for name in TABLE_COLUMNS},
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    (run_dir / "evaluation.json").write_text(
        json.dumps({"economic_status": "not_evaluated", "reasons": ["stage=mechanism"]}),
        encoding="utf-8",
    )
    (run_dir / "report.md").write_text("# 回测 bt-fake-1\n", encoding="utf-8")
    return BacktestRef(run_id=run_id, root=Path(root), status="complete")


def _paid_guard(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """收费源调用计数守卫：被调用即失败并计数，期望全程为 0。"""
    calls: list[str] = []

    def forbidden(self, *args, **kwargs):
        calls.append(type(self).__name__)
        raise AssertionError("paid-capable fetch must not be called in free flow")

    monkeypatch.setattr("hetu_quant.providers.akshare.AKShareProvider.fetch", forbidden)
    monkeypatch.setattr("hetu_quant.providers.baostock.BaoStockProvider.fetch", forbidden)
    return calls


# ---- test_backtest_page_lifecycle_and_free_boundary ----


def test_backtest_page_lifecycle_and_free_boundary(tmp_path, monkeypatch) -> None:
    root, ref, case = _seed_root(tmp_path)
    paid_calls = _paid_guard(monkeypatch)
    monkeypatch.setenv("HETU_QUANT_ROOT", str(root))

    app = AppTest.from_file(str(APP_PATH)).run()
    assert not app.exception
    app.sidebar.radio[0].set_value("回测").run()
    app.radio(key="bt_stage").set_value("mechanism").run()
    assert not app.exception

    # 预览：解析后的实际定义 + prepare_backtest 资格（不降低门槛）
    app.button(key="bt_check_qualification").click().run()
    assert not app.exception
    previews = [json.loads(element.value) for element in app.json]
    assert any("can_run" in item and item["can_run"] for item in previews), (
        "合格合成输入的资格预览必须显示 can_run=True"
    )

    # 同次重复触发只一个任务
    app.button(key="bt_submit_job").click().run()
    app.button(key="bt_submit_job").click().run()
    assert not app.exception
    jobs = _jobs(root)
    assert len(jobs) == 1, "同次重复触发同一提交不得新建任务"
    first = jobs[0]

    # 双会话各提交一次 → 两个任务
    second_session = AppTest.from_file(str(APP_PATH)).run()
    second_session.sidebar.radio[0].set_value("回测").run()
    second_session.radio(key="bt_stage").set_value("mechanism").run()
    second_session.button(key="bt_submit_job").click().run()
    assert not second_session.exception
    jobs = _jobs(root)
    assert len(jobs) == 2, "两个会话各提交一次必须产生两个任务"

    # 慢引擎替身：queued → running → cancel_requested → cancelled，取消不发布产物
    entered = threading.Event()
    release = threading.Event()
    seen_definitions: list = []

    def slow_execute(definition, data, *, progress, cancelled):
        seen_definitions.append(definition)
        entered.set()
        release.wait(5)
        return _publish_fake_backtest(data.root)

    monkeypatch.setattr(worker, "_execute_backtest", slow_execute)
    service = JobService(ExperimentStore(root))
    outcome: dict = {}

    def run_worker():
        outcome["job"] = worker.run_job(first.job_id, ExperimentStore(root), DataStore(root))

    thread = threading.Thread(target=run_worker)
    thread.start()
    assert entered.wait(5), "worker 必须真正进入回测计算"
    assert service.get(first.job_id).state == "running"
    requested = service.cancel(first.job_id)
    assert requested.state == "cancel_requested"
    release.set()
    thread.join(10)
    final = service.get(first.job_id)
    assert final.state == "cancelled"
    assert final.output is None, "取消后不得发布 complete 产物"
    assert outcome["job"].state == "cancelled"

    # worker 重读冻结定义（页面残留默认值不影响已存定义）
    assert seen_definitions[0].snapshot_id == ref.snapshot_id
    assert seen_definitions[0].protocol["costs"]["commission_rate"] == 0.0003

    # 终态后的明确新点击产生新任务；刷新（重跑页面）不重跑
    app.button(key="bt_submit_job").click().run()
    assert not app.exception
    jobs = _jobs(root)
    assert len(jobs) == 3, "终态后的新点击必须新建任务"
    newest = jobs[0]
    assert newest.job_id != first.job_id and newest.state == "queued"

    fast_calls: list[str] = []

    def fast_execute(definition, data, *, progress, cancelled):
        fast_calls.append(definition.strategy_id)
        return _publish_fake_backtest(data.root)

    monkeypatch.setattr(worker, "_execute_backtest", fast_execute)
    done = worker.run_job(newest.job_id, ExperimentStore(root), DataStore(root))
    assert done.state == "succeeded"
    assert done.output == Path(root) / "backtests" / "bt-fake-1"

    refreshed = AppTest.from_file(str(APP_PATH)).run()
    refreshed.sidebar.radio[0].set_value("回测").run()
    refreshed.radio(key="bt_view").set_value("查看已发布结果").run()
    assert not refreshed.exception
    assert len(_jobs(root)) == 3, "刷新不得产生新任务"
    assert len(ExperimentStore(root).list_backtests()) == 1, "刷新不得重跑已发布回测"
    text = "\n".join(str(item.value) for item in refreshed.markdown)
    assert "not_evaluated" in text or "经济" in text, "结果先显示研究/经济结论"

    # 重开找回：任务与产物在全新会话可见
    reopened = AppTest.from_file(str(APP_PATH)).run()
    table = reopened.dataframe[0].value
    assert first.job_id in set(table["任务号"].astype(str))
    reopened.selectbox(key="job_detail").set_value(newest.job_id).run()
    details = [json.loads(item.value) for item in reopened.json]
    assert any(value.get("definition", {}).get("snapshot_id") == ref.snapshot_id for value in details)
    reopened.button(key="job_open").click().run()
    assert reopened.selectbox(key="bt_result_select").value == "bt-fake-1"
    reopened.sidebar.radio[0].set_value("回测").run()
    assert "bt-fake-1" in "\n".join(
        str(item.value) for item in reopened.selectbox
    )

    assert paid_calls == [], "免费源失败/闭环全程不得产生收费调用"


# ---- test_backtest_definition_freeze_and_old_result_read ----


def test_backtest_definition_freeze_and_old_result_read(tmp_path, monkeypatch) -> None:
    root, ref, case = _seed_root(tmp_path)
    experiments = ExperimentStore(root)

    definition = _definition(case, ref.snapshot_id)
    definition_id = experiments.save_definition("backtest", definition)

    # 保存后改变默认成本/参数（新默认值形成新定义），已存值不受影响
    protocol = json.loads(json.dumps(case["definition"]["protocol"]))  # type: ignore[index]
    protocol["costs"]["commission_rate"] = 0.0006
    protocol["warmup_months"] = 24
    changed = _definition(case, ref.snapshot_id, protocol=protocol)
    changed_id = experiments.save_definition("backtest", changed)
    assert changed_id != definition_id

    frozen = experiments.read_definition(definition_id)
    assert frozen.protocol["costs"]["commission_rate"] == 0.0003
    assert frozen.protocol["warmup_months"] == 12
    reread_changed = experiments.read_definition(changed_id)
    assert reread_changed.protocol["costs"]["commission_rate"] == 0.0006

    # 未知 kind 明确拒绝，不落入 ranking 的 else
    with pytest.raises(ValueError, match="unknown definition kind"):
        experiments.save_definition("mystery", definition)
    mystery_path = experiments.definitions_dir / "def-mystery.json"
    mystery_path.write_text(
        json.dumps(
            {"definition_id": "def-mystery", "kind": "mystery", "definition": {}},
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    with experiments._connect() as conn:
        conn.execute(
            "INSERT INTO definitions VALUES (?, ?, ?, ?)",
            ("def-mystery", "mystery", str(mystery_path), "2026-10-17T00:00:00+08:00"),
        )
    with pytest.raises(ValueError, match="unknown definition kind"):
        experiments.read_definition("def-mystery")

    # 旧 ranking 任务/结果继续可读
    ranking_definition = RankingDefinition(
        as_of=datetime(2024, 7, 1, 9, 0, tzinfo=CN),
        cutoff=date(2024, 6, 28),
        snapshot_id="snap-any",
        benchmark_id="csi300_price",
        parameters={"purpose": "ranking_current"},
    )
    ranking_id = experiments.save_definition("ranking", ranking_definition)
    job = JobService(experiments).submit(ranking_id, "click-ranking-1")
    result_dir = experiments.results_dir / "res-legacy-1"
    result_dir.mkdir(parents=True)
    (result_dir / "result.json").write_text(
        json.dumps({"status": "complete", "definition_id": ranking_id}, ensure_ascii=False),
        encoding="utf-8",
    )
    assert experiments.get_result("res-legacy-1").status == "complete"
    assert "res-legacy-1" in experiments.list_results()
    assert job.definition_id == ranking_id

    # 回测目录独立于 ranking 结果：未完成 backtest 不冒充排名结果
    assert experiments.list_results() == ["res-legacy-1"]
    assert experiments.list_backtests() == []
    with pytest.raises(FileNotFoundError):
        experiments.get_backtest("bt-nothing")
    with pytest.raises(FileNotFoundError):
        experiments.get_result("bt-fake-1")

    # 已发布回测可读
    backtest_ref = _publish_fake_backtest(root)
    assert experiments.list_backtests() == ["bt-fake-1"]
    found = experiments.get_backtest("bt-fake-1")
    assert found.status == "complete" and found.run_id == backtest_ref.run_id


# ---- test_backtest_export_and_comparison ----


def _published_run(case: dict, store, ref, *, protocol=None) -> BacktestRef:
    """经 run_backtest 真实发布链（引擎 seam 写合成轨迹、合成 candidate_ready 准入）。"""
    from hetu_quant.backtest import run_backtest

    output_root = store.root
    admission_dir = Path(output_root) / "qualification" / "phase2" / "engine-admission-test"
    admission_dir.mkdir(parents=True, exist_ok=True)
    (admission_dir / "engine-admission.json").write_text(
        json.dumps({"decision": "candidate_ready"}), encoding="utf-8"
    )

    def fake_engine(engine_python, runner, bundle_dir, out_dir, cancelled=None) -> None:
        out = Path(out_dir)
        out.mkdir(parents=True, exist_ok=True)
        (out / "backtest.json").write_text(json.dumps({"status": "complete", "limitations": []}))
        days = ["2024-06-03"]
        pd.DataFrame(
            {
                "date": days,
                "cash_available": [4995.0],
                "receivable": [0.0],
                "dividend_tax_payable": [0.0],
            }
        ).to_parquet(out / "cash.parquet", index=False)
        pd.DataFrame(
            {
                "date": days,
                "code": ["SYN_A"],
                "qty": [500],
                "sellable_qty": [0],
                "price_raw": [10.0],
                "market_value": [5000.0],
            }
        ).to_parquet(out / "positions.parquet", index=False)
        pd.DataFrame(
            {
                "date": days,
                "gross_nav": [9995.0],
                "net_nav": [9995.0],
                "benchmark_nav": [9995.0],
            }
        ).to_parquet(out / "nav.parquet", index=False)

    import hetu_quant.backtest as backtest_module

    original = backtest_module.run_engine_subprocess
    backtest_module.run_engine_subprocess = fake_engine
    try:
        if protocol:
            definition = _definition(case, ref.snapshot_id, protocol=protocol)
        else:
            definition = _definition(case, ref.snapshot_id)
        return run_backtest(definition, store, output_root)
    finally:
        backtest_module.run_engine_subprocess = original


def test_backtest_export_and_comparison(tmp_path) -> None:
    case = make_backtest_case("pipeline")
    store, ref = _build_store(tmp_path / "seed", case)
    shutil.copy(tmp_path / "seed" / "products.json", store.root / "data-products.json")
    coverage = case["actions_coverage"]
    annotate_actions_coverage(
        store, ref, coverage["start"], coverage["end"],
        codes=list(case["codes"]), query_basis="ex_date",  # type: ignore[arg-type]
    )

    ref_a = _published_run(case, store, ref)
    assert ref_a.status == "complete"

    # 同池故意改成本：仍可并列比较并标明变更
    protocol_b = json.loads(json.dumps(case["definition"]["protocol"]))  # type: ignore[index]
    protocol_b["costs"]["commission_rate"] = 0.0006
    case_b_root = tmp_path / "b"
    case_b_store, ref_b_snap = _build_store(case_b_root, case)
    shutil.copy(case_b_root / "products.json", case_b_store.root / "data-products.json")
    annotate_actions_coverage(
        case_b_store, ref_b_snap, coverage["start"], coverage["end"],
        codes=list(case["codes"]), query_basis="ex_date",  # type: ignore[arg-type]
    )
    ref_b = _published_run(case, case_b_store, ref_b_snap, protocol=protocol_b)

    comparison = compare_backtests(ref_a, ref_b)
    assert comparison["mixed_ranking_allowed"] is True
    assert any("costs" in item for item in comparison["differences"]), (
        "同池成本变更必须作为差异标明"
    )

    # 不同基准：不兼容口径，不混排
    protocol_c = json.loads(json.dumps(protocol_b))
    protocol_c["benchmark_id"] = "csi300_price"
    ref_c = _published_run(case, case_b_store, ref_b_snap, protocol=protocol_c)
    comparison = compare_backtests(ref_a, ref_c)
    assert comparison["mixed_ranking_allowed"] is False
    assert any("benchmark_id" in item for item in comparison["differences"])

    # 导出：九表/evaluation/定义/限制与已发布值逐项一致（空表可导出）
    zip_path = export_backtest(ref_a, tmp_path / "exports")
    assert zip_path.exists() and zip_path.name.endswith(".zip")
    archive = zipfile.ZipFile(zip_path)
    names = set(archive.namelist())
    published = read_backtest(ref_a)
    for name in TABLE_COLUMNS:
        assert f"{name}.csv" in names
        exported = pd.read_csv(io.BytesIO(archive.read(f"{name}.csv")))
        published_table = published["tables"][name]
        assert list(exported.columns) == list(published_table.columns), (
            f"空表/轨迹表 {name} 导出的列必须与已发布一致"
        )
        assert exported.empty == published_table.empty
        if len(published_table):
            pd.testing.assert_frame_equal(
                exported.reset_index(drop=True),
                published_table.reset_index(drop=True),
                check_dtype=False,
            )
    exported_manifest = json.loads(archive.read("definition.json"))
    assert exported_manifest == published["manifest"]["definition"]
    assert json.loads(archive.read("evaluation.json")) == published["evaluation"]
    assert json.loads(archive.read("limitations.json")) == published["manifest"]["limitations"]
    assert "report.md" in names
    assert json.loads(archive.read("backtest.json")) == published["manifest"]
    assert json.loads(archive.read("engine.json")) == published["manifest"].get("engine", {})
    # 导出只读：发布目录字节不变
    before = (Path(ref_a.root) / "backtests" / ref_a.run_id / "backtest.json").read_bytes()
    export_backtest(ref_a, tmp_path / "exports" / "again")
    after = (Path(ref_a.root) / "backtests" / ref_a.run_id / "backtest.json").read_bytes()
    assert before == after

    # limited 结果（空表）同样可查看导出
    case_limited = make_backtest_case("pipeline", variant="unqualified")
    store_limited, ref_limited = _build_store(tmp_path / "c", case_limited)
    limited = run_backtest(
        _definition(case_limited, ref_limited.snapshot_id), store_limited, store_limited.root
    )
    assert limited.status == "limited"
    payload = read_backtest(limited)
    assert payload["manifest"]["limitations"]
    assert all(len(frame) == 0 for frame in payload["tables"].values())
    zip_limited = export_backtest(limited, tmp_path / "exports")
    archive_limited = zipfile.ZipFile(zip_limited)
    assert "signals.csv" in archive_limited.namelist()
    empty_signals = pd.read_csv(io.BytesIO(archive_limited.read("signals.csv")))
    assert list(empty_signals.columns) == list(TABLE_COLUMNS["signals"])
    assert len(empty_signals) == 0


# ---- worker 真实引擎子进程确认：显式受阻跳过 ----


@pytest.mark.skipif(
    _admission_decision() != "candidate_ready" or _admission_cost_semantics() != "full",
    reason=(
        "真实引擎未准入或引擎语义未完整（最新 engine-admission.json decision="
        f"{_admission_decision()!r}, costs={_admission_cost_semantics()!r}，见 "
        f"{PHASE2_QUALIFICATION}）：生产 bundle 含非零成本定义且由 03 信号链接入，"
        "完整引擎语义（02.1）完成前 worker 真实子进程确认显式受阻，禁用替身充当证据"
    ),
)
def test_worker_backtest_runs_real_engine_subprocess(tmp_path, monkeypatch) -> None:
    """准入通过后：worker.run_job 经 run_backtest 启动真实引擎子进程并发布。

    跳过本身不构成准入或机制通过证据（同 test_engine_admission 真实正例模式）。
    """
    root, ref, case = _seed_root(tmp_path)
    # run_backtest 默认从 output_root/runtime/rqalpha/.venv 取引擎解释器：
    # 链接到真实隔离环境，worker 链路不改签名
    engine_bin = Path(root) / "runtime" / "rqalpha" / ".venv" / "bin"
    engine_bin.mkdir(parents=True)
    real_python = (
        REPO_ROOT / ".hetu" / "quant" / "runtime" / "rqalpha" / ".venv" / "bin" / "python"
    ).absolute()
    assert real_python.exists()
    # 经外部符号链接调用 venv python 会丢失 venv 上下文（pyvenv.cfg 按解析后
    # 路径查找）：用包装脚本 exec 真实解释器
    wrapper = engine_bin / "python"
    wrapper.write_text(f'#!/bin/sh\nexec "{real_python}" "$@"\n', encoding="utf-8")
    wrapper.chmod(0o755)
    # 准入门从 output_root/qualification/phase2 读最新记录：复制真实准入记录
    records = sorted(PHASE2_QUALIFICATION.glob("engine-admission-*/engine-admission.json"))
    assert records
    latest = records[-1]
    admission_dir = Path(root) / "qualification" / "phase2" / latest.parent.name
    admission_dir.mkdir(parents=True)
    shutil.copyfile(latest, admission_dir / "engine-admission.json")
    experiments = ExperimentStore(root)
    definition_id = experiments.save_definition("backtest", _definition(case, ref.snapshot_id))
    job = JobService(experiments).submit(definition_id, "click-real-1")
    final = worker.run_job(job.job_id, experiments, DataStore(root))
    assert final.state == "succeeded"
    assert final.output is not None and (final.output / "backtest.json").exists()


def test_configure_strategy_confirms_conflicting_trial(tmp_path, monkeypatch):
    """目录跳转与既有正式草稿冲突时并列原试验与意图，确认前不得提交。"""
    root, _ref, _case = _seed_root(tmp_path)
    monkeypatch.setenv("HETU_QUANT_ROOT", str(root))

    def enter_with_benchmark_draft():
        app = AppTest.from_file(str(APP_PATH)).run()
        app.sidebar.radio(key="page_nav").set_value("回测").run()
        app.radio(key="bt_stage").set_value("formal").run()
        app.selectbox(key="bt_trial").set_value("dev_benchmark").run()
        assert not app.exception
        app.session_state["bt_qualification"] = ("stale-definition", {"can_run": True})
        app.sidebar.radio(key="page_nav").set_value("策略目录").run()
        app.selectbox(key="strategy_asset").set_value("low_volatility").run()
        app.button(key="strategy_configure").click().run()
        assert not app.exception
        return app

    def frozen_definition(app):
        return next(json.loads(item.value) for item in app.json if '"strategy_id"' in item.value)

    app = enter_with_benchmark_draft()
    assert app.radio(key="bt_view").value == "配置回测"
    submit_blocked_during_conflict = app.button(key="bt_submit_job").disabled
    assert submit_blocked_during_conflict
    assert app.session_state.get("bt_qualification") is None
    original = frozen_definition(app)
    assert original["protocol"]["research_execution"]["trial_id"] == "dev_benchmark"
    assert original["strategy_id"] == "universe_vw"
    shown = "\n".join(str(item.value) for item in [*app.markdown, *app.caption, *app.warning])
    assert "dev_benchmark" in shown and "low_volatility" in shown
    assert _jobs(root) == []

    app.button(key="bt_strategy_adopt").click().run()
    assert not app.exception
    adopted = frozen_definition(app)
    assert (adopted["protocol"]["research_execution"]["trial_id"], adopted["strategy_id"],
            adopted["protocol"]["benchmark_id"]) == ("dev_main", "low_volatility", "universe_vw")
    assert app.button(key="bt_submit_job").disabled
    assert _jobs(root) == []

    back = enter_with_benchmark_draft()
    back.button(key="bt_strategy_keep").click().run()
    assert not back.exception
    restored = frozen_definition(back)
    assert (restored["protocol"]["research_execution"]["trial_id"], restored["strategy_id"],
            restored["protocol"]["stage"]) == ("dev_benchmark", "universe_vw", "formal")
    assert back.button(key="bt_submit_job").disabled
    assert _jobs(root) == []


def test_configure_strategy_preserves_same_target_trial(tmp_path, monkeypatch):
    """同一策略再次「配置此策略」保留适用的既有试验与编辑，不重置为主试验。"""
    root, _ref, _case = _seed_root(tmp_path)
    monkeypatch.setenv("HETU_QUANT_ROOT", str(root))

    app = AppTest.from_file(str(APP_PATH)).run()
    app.sidebar.radio(key="page_nav").set_value("回测").run()
    app.radio(key="bt_stage").set_value("formal").run()
    app.selectbox(key="bt_trial").set_value("dev_neighbor_30").run()
    app.date_input(key="bt_start").set_value(date(2020, 1, 2)).run()
    app.number_input(key="bt_commission").set_value(0.0007).run()
    assert not app.exception
    app.session_state["bt_qualification"] = ("stale-definition", {"can_run": True})

    app.sidebar.radio(key="page_nav").set_value("策略目录").run()
    app.selectbox(key="strategy_asset").set_value("low_volatility").run()
    app.button(key="strategy_configure").click().run()
    assert not app.exception

    frozen = next(json.loads(item.value) for item in app.json if '"strategy_id"' in item.value)
    selection = frozen["protocol"]["research_execution"]
    assert (selection["trial_id"], frozen["strategy_id"]) == ("dev_neighbor_30", "low_volatility")
    assert frozen["start"] == "2020-01-02"
    assert frozen["protocol"]["costs"]["commission_rate"] == 0.0007
    assert app.session_state.get("bt_qualification") is None
    assert app.button(key="bt_submit_job").disabled
    assert not any(button.key in ("bt_strategy_adopt", "bt_strategy_keep") for button in app.button)
    assert _jobs(root) == []


def test_configure_strategy_recovers_from_invalid_trial(tmp_path, monkeypatch):
    root, _ref, _case = _seed_root(tmp_path)
    monkeypatch.setenv("HETU_QUANT_ROOT", str(root))
    monkeypatch.setenv("HETU_DATA_ROOT", str(root))

    def enter_with_invalid_draft():
        page = AppTest.from_file(str(APP_PATH)).run()
        page.sidebar.radio(key="page_nav").set_value("策略目录").run()
        page.session_state["bt_config_draft"] = {
            "bt_stage": "formal", "bt_phase": "development_validation", "bt_trial": "retired_trial",
        }
        page.selectbox(key="strategy_asset").set_value("low_volatility").run()
        page.button(key="strategy_configure").click().run()
        assert not page.exception
        assert page.selectbox(key="bt_trial").value is None
        assert any("请重新选择试验" in item.value for item in page.warning)
        return page

    page = enter_with_invalid_draft()
    page.selectbox(key="bt_trial").set_value("dev_main").run()
    print("失效草稿重选后", page.selectbox(key="bt_trial").value,
          [item.value for item in page.warning])
    assert page.selectbox(key="bt_trial").value == "dev_main"
    assert not any("请重新选择试验" in item.value for item in page.warning)
    frozen = next(json.loads(item.value) for item in page.json if '"strategy_id"' in item.value)
    assert frozen["protocol"]["research_execution"]["trial_id"] == "dev_main"
    assert frozen["strategy_id"] == "low_volatility"
    page.button(key="bt_check_qualification").click().run(timeout=30)
    assert not page.exception
    assert any("本次执行范围（提交前只读预查）" in item.value for item in page.markdown)
    page.run()
    assert page.selectbox(key="bt_trial").value == "dev_main"

    conflict = enter_with_invalid_draft()
    conflict.selectbox(key="bt_trial").set_value("dev_benchmark").run()
    assert conflict.selectbox(key="bt_trial").value == "dev_benchmark"
    assert conflict.button(key="bt_submit_job").disabled
    assert any("dev_benchmark" in item.value and "universe_vw" in item.value for item in conflict.warning)
    conflict.button(key="bt_strategy_keep").click().run()
    assert conflict.selectbox(key="bt_trial").value == "dev_benchmark"

    back = enter_with_invalid_draft()
    back.button(key="bt_strategy_back").click().run()
    assert back.sidebar.radio(key="page_nav").value == "策略目录"
    back.selectbox(key="strategy_asset").set_value("low_volatility").run()
    back.button(key="strategy_configure").click().run()
    assert back.selectbox(key="bt_trial").value is None
    assert _jobs(root) == []
    assert ExperimentStore(root).list_definitions("backtest") == []


def test_configure_strategy_confirms_final_and_mechanism_sources(tmp_path, monkeypatch):
    """最终阶段草稿采用后选 final_main；机制来源转入低波动须再次确认。"""
    root, _ref, _case = _seed_root(tmp_path)
    monkeypatch.setenv("HETU_QUANT_ROOT", str(root))

    def frozen_definition(app):
        return next(json.loads(item.value) for item in app.json if '"strategy_id"' in item.value)

    def enter(draft):
        app = AppTest.from_file(str(APP_PATH)).run()
        app.sidebar.radio(key="page_nav").set_value("回测").run()
        draft(app)
        assert not app.exception
        app.sidebar.radio(key="page_nav").set_value("策略目录").run()
        app.selectbox(key="strategy_asset").set_value("low_volatility").run()
        app.button(key="strategy_configure").click().run()
        assert not app.exception
        return app

    def final_draft(app):
        app.radio(key="bt_stage").set_value("formal").run()
        app.selectbox(key="bt_phase").set_value("final").run()
        app.selectbox(key="bt_trial").set_value("final_benchmark").run()

    def mechanism_draft(app):
        app.radio(key="bt_stage").set_value("mechanism").run()

    app = enter(final_draft)
    assert app.button(key="bt_submit_job").disabled
    assert frozen_definition(app)["strategy_id"] == "universe_vw"
    app.button(key="bt_strategy_adopt").click().run()
    adopted = frozen_definition(app)
    assert (adopted["protocol"]["research_execution"]["trial_id"], adopted["strategy_id"]) == (
        "final_main", "low_volatility")
    assert _jobs(root) == []

    back = enter(mechanism_draft)
    assert back.button(key="bt_submit_job").disabled
    assert frozen_definition(back)["protocol"]["stage"] == "mechanism"
    back.button(key="bt_strategy_adopt").click().run()
    assert not back.exception
    # 机制用途转入低波动：先提示开发与验证主试验，等确认。
    assert frozen_definition(back)["protocol"]["stage"] == "mechanism"
    assert any("dev_main" in str(item.value) for item in back.warning)
    assert back.button(key="bt_submit_job").disabled
    back.button(key="bt_strategy_confirm_apply").click().run()
    confirmed = frozen_definition(back)
    assert (confirmed["protocol"]["research_execution"]["trial_id"], confirmed["strategy_id"],
            confirmed["protocol"]["stage"]) == ("dev_main", "low_volatility", "formal")
    assert _jobs(root) == []


def test_formal_controls_show_effective_definition(tmp_path, monkeypatch):
    """普通配置区必须并列基础输入与所选试验展开后的实际生效值。"""
    import re
    import runpy

    from hetu_quant.ui import backtest_page

    payload = json.loads((REPO_ROOT / "quant/research/phase2-protocol.json").read_text())
    payload["definition"]["end"] = "2025-09-30"
    payload["definition"]["protocol"]["time_split"]["final"][1] = "2025-09-30"
    payload["definition"]["parameters"]["lookback_months"] = 42
    payload["definition"]["protocol"]["warmup_months"] = 42
    monkeypatch.setattr("hetu_quant.ui.backtest_page._formal_payload", lambda _path: payload)
    root, _ref, _case = _seed_root(tmp_path)
    monkeypatch.setenv("HETU_QUANT_ROOT", str(root))
    previewed = []
    original_preview = backtest_page._preview_qualification

    def record_preview(definition, store, bundle):
        previewed.append(definition)
        return original_preview(definition, store, bundle)

    monkeypatch.setattr("hetu_quant.ui.backtest_page._preview_qualification", record_preview)

    app = AppTest.from_file(str(APP_PATH)).run()
    app.sidebar.radio(key="page_nav").set_value("回测").run()
    app.number_input(key="bt_lookback").set_value(42).run()
    assert not app.exception

    def captions():
        assert not app.exception
        return [str(item.value) for item in app.caption]

    def line(prefix):
        matches = [text for text in captions() if text.startswith(prefix)]
        assert matches, f"普通配置区缺少「{prefix}」的生效值"
        return matches[0]

    def frozen():
        return next(json.loads(item.value) for item in app.json if '"strategy_id"' in item.value)

    def select(phase, trial):
        app.selectbox(key="bt_phase").set_value(phase).run()
        app.selectbox(key="bt_trial").set_value(trial).run()
        assert not app.exception

    select("development_validation", "dev_main")
    visible_dates = tuple(re.findall(r"\d{4}-\d{2}-\d{2}", line("阶段固定边界")))
    assert visible_dates == ("2023-12-31", "2024-01-01", "2025-09-30")
    visible_month_pairs = [
        (int(lookback), int(warmup))
        for lookback, warmup in re.findall(r"邻域 \S+：回看 (\d+) 月 · 预热 (\d+) 月", line("邻域试验"))
    ]
    assert visible_month_pairs == [(30, 30), (42, 42)]
    assert "回看 42 月 · 预热 42 月" in line("生效回看与预热")

    select("development_validation", "dev_neighbor_30")
    assert "回看 30 月 · 预热 30 月" in line("生效回看与预热")
    select("development_validation", "dev_neighbor_42")
    assert "回看 42 月 · 预热 42 月" in line("生效回看与预热")

    select("final", "final_double_costs")
    visible_costs = [
        (label, base, rule, effective)
        for label, base, rule, effective in re.findall(
            r"(佣金率|最低佣金|滑点率) ([^；]+) → (\S+) → ([^；]+)", line("生效费用"))
    ]
    assert visible_costs == [
        ("佣金率", "0.03%", "翻倍", "0.06%"),
        ("最低佣金", "5 元", "翻倍", "10 元"),
        ("滑点率", "0.05%", "翻倍", "0.10%"),
    ]

    for base, rate_text in (
        (0.00001, "0.001% → 翻倍 → 0.002%"),
        (0.000321, "0.0321% → 翻倍 → 0.0642%"),
        (0, "0.00% → 不变 → 0.00%"),
    ):
        app.number_input(key="bt_commission").set_value(float(base)).run()
        print(line("生效费用"), frozen()["protocol"]["costs"]["commission_rate"])
        assert f"佣金率 {rate_text}" in line("生效费用")
        assert frozen()["protocol"]["costs"]["commission_rate"] == 2 * base
        select("final", "final_main")
        assert frozen()["protocol"]["costs"]["commission_rate"] == base
        select("final", "final_double_costs")
    app.number_input(key="bt_commission").set_value(0.0003).run()

    select("final", "final_main")
    main_costs_visible = [
        (label, base, rule, effective)
        for label, base, rule, effective in re.findall(
            r"(佣金率|最低佣金|滑点率) ([^；]+) → (\S+) → ([^；]+)", line("生效费用"))
    ]
    assert main_costs_visible == [
        ("佣金率", "0.03%", "不变", "0.03%"),
        ("最低佣金", "5 元", "不变", "5 元"),
        ("滑点率", "0.05%", "不变", "0.05%"),
    ]

    app.button(key="bt_check_qualification").click().run()
    assert not app.exception

    definitions = {row["trial_id"]: row for row in runpy.run_path(
        str(REPO_ROOT / "quant/research/run_validation.py"))["validation_definitions"](payload)}

    def costs(definition):
        protocol = definition["protocol"]["costs"]
        return (protocol["commission_rate"], protocol["min_commission_cny"], protocol["slippage_rate"])

    main_costs = costs(definitions["final_main"]["definition"])
    doubled_costs = costs(definitions["final_double_costs"]["definition"])
    assert main_costs == (.0003, 5, .0005) and doubled_costs == (.0006, 10, .001)
    assert costs(frozen()) == main_costs
    # 预查收到的定义必须与冻结定义同口径：按完整定义读回，不走另一套换算。
    previewed_definition = backtest_definition_to_dict(previewed[-1])
    assert costs(previewed_definition) == main_costs
    assert previewed_definition == frozen()
    assert previewed[-1].strategy_id == "low_volatility"
    assert _jobs(root) == []


def test_formal_page_freezes_selected_trial_without_mechanism_downgrade():
    """正式入口保留完整母协议，预览为实际展开试验定义。"""
    from hetu_quant.ui.backtest_page import _build_definition

    payload = json.loads((REPO_ROOT / 'quant/research/phase2-protocol.json').read_text())
    inputs = dict(strategy_id='low_volatility', snapshot_id='synthetic-snapshot',
                  start=date(2019, 11, 1), end=date(2026, 10, 13),
                  as_of=datetime(2026, 10, 17, 21, tzinfo=CN), initial_cash=1_000_000,
                  benchmark_id='universe_vw', commission_rate=.0003,
                  min_commission_cny=5, slippage_rate=.0005, lookback_months=36,
                  stage='formal', research_payload=payload,
                  phase='development_validation', trial_id='dev_main')
    definition = _build_definition(inputs)
    assert definition.protocol['stage'] == 'formal'
    frozen = definition.protocol['research_execution']
    assert definition.start.isoformat() == '2019-11-01'
    assert definition.end.isoformat() == '2023-12-31'
    assert definition.parameters['lookback_months'] == 36
    assert definition.protocol['rebalance']['frequency'] == 'monthly'
    assert frozen['study_id'] == payload['study_id']
    assert frozen['trial_id'] == 'dev_main'
    assert frozen['payload']['definition']['protocol']['time_split']['final'][0] == '2024-01-01'
    payload['definition']['protocol']['costs']['commission_rate'] = .9
    assert definition.protocol['costs']['commission_rate'] == .0003
    with pytest.raises(ValueError, match='phase'):
        _build_definition({**inputs, 'phase': 'final'})


def test_mechanism_page_selects_only_transparent_benchmark(tmp_path, monkeypatch):
    """周/月机制选择必须冻结透明市值基准，不把空信号低波动当能力证据。"""
    from hetu_quant.ui.backtest_page import _build_definition

    root, ref, _ = _seed_root(tmp_path)
    monkeypatch.setenv("HETU_QUANT_ROOT", str(root))
    app = AppTest.from_file(str(APP_PATH)).run()
    app.sidebar.radio[0].set_value("回测").run()
    app.radio(key="bt_stage").set_value("mechanism").run()
    assert app.selectbox(key="bt_strategy").options == ["universe_vw"]
    app.selectbox(key="bt_frequency").set_value("weekly").run()
    previews = [json.loads(element.value) for element in app.json]
    definition = next(item for item in previews if "strategy_id" in item)
    assert definition["strategy_id"] == "universe_vw"
    assert definition["protocol"]["rebalance"]["frequency"] == "weekly"
    assert definition["parameters"] == {}, "页面不得预填信号或交易答案"
    assert definition["protocol"]["warmup_months"] == 0, "市值基准不估计波动率预热"
    assert "not_evaluated" in "\n".join(str(item.value) for item in app.info)
    app.button(key="bt_submit_job").click().run()
    frozen = ExperimentStore(root).read_definition(_jobs(root)[0].definition_id)
    assert frozen.strategy_id == "universe_vw"
    assert frozen.protocol["rebalance"]["frequency"] == "weekly"
    assert frozen.parameters == {}
    with pytest.raises(ValueError, match="universe_vw"):
        _build_definition(dict(stage="mechanism", strategy_id="low_volatility"))
    assert frozen.snapshot_id == ref.snapshot_id


def test_backtest_submit_keeps_selected_daily_version(tmp_path, monkeypatch):
    from hetu_data.daily_read import pin_daily
    from hetu_data.daily_store import initialize_daily, publish_batch

    from hetu_quant.daily_research import daily_id

    monkeypatch.setenv("HETU_QUANT_ROOT", str(tmp_path))
    monkeypatch.setenv("HETU_DATA_ROOT", str(tmp_path))
    store = DataStore(tmp_path)
    initialize_daily(store)

    def publish(day):
        publish_batch(store, operation_id=day, records=[{
            "table": "calendar", "source": "synthetic",
            "values": {"product_id": "calendar", "date": day, "is_trading_day": True},
        }], originals=(), coverage=())
        return daily_id(pin_daily(store))

    first = publish("2024-01-02")
    page = AppTest.from_file(str(APP_PATH)).run()
    page.sidebar.radio(key="page_nav").set_value("回测").run()
    page.radio(key="bt_stage").set_value("mechanism").run()
    frozen = next(json.loads(item.value) for item in page.json if '"strategy_id"' in item.value)
    assert frozen["snapshot_id"] == first
    assert not page.button(key="bt_submit_job").disabled
    second = publish("2024-01-03")
    assert second != first

    page.button(key="bt_submit_job").click().run()
    queued = _jobs(tmp_path)
    print("回测固定旧日库", first, "后台新增", second, "任务数", len(queued))
    assert len(queued) == 1
    saved = queued[0]
    assert saved.state == "queued"
    assert backtest_definition_to_dict(ExperimentStore(tmp_path).read_definition(saved.definition_id)) == frozen
    assert page.selectbox(key="bt_snapshot").value == first
    assert second in page.selectbox(key="bt_snapshot").options


def test_backtest_failed_source_does_not_replay_submit(tmp_path, monkeypatch):
    from hetu_quant.ui import backtest_page

    root, _ref, _case = _seed_root(tmp_path)
    monkeypatch.setenv("HETU_QUANT_ROOT", str(root))
    monkeypatch.setenv("HETU_DATA_ROOT", str(root))
    original_submit = backtest_page._submit
    submitted = []

    def record_submit(experiments, kind, definition, **kwargs):
        submitted.append(backtest_definition_to_dict(definition))
        return original_submit(experiments, kind, definition, **kwargs)

    def prohibited(*args, **kwargs):
        raise AssertionError("page submission must not run the backtest engine")

    monkeypatch.setattr(backtest_page, "_submit", record_submit)
    monkeypatch.setattr("hetu_quant.backtest.run_engine_subprocess", prohibited)
    monkeypatch.setattr("hetu_quant.backtest.run_backtest", prohibited)
    app = AppTest.from_file(str(APP_PATH)).run()
    app.sidebar.radio(key="page_nav").set_value("回测").run()
    app.radio(key="bt_stage").set_value("mechanism").run()
    frozen = next(json.loads(item.value) for item in app.json if '"strategy_id"' in item.value)
    assert not app.button(key="bt_submit_job").disabled
    products = root / "data-products.json"
    original_products = products.read_bytes()
    products.write_text("{", encoding="utf-8")
    app.button(key="bt_submit_job").click().run()
    errors = [item.value for item in app.error]
    exceptions = [item.value for item in app.exception]
    experiments = ExperimentStore(root)

    def counts():
        return len(submitted), len(experiments.list_definitions("backtest")), len(_jobs(root))

    assert counts() == (0, 0, 0)
    products.write_bytes(original_products)
    app.run()
    print("回测来源失效反馈", errors or exceptions, "修复来源后仅刷新时提交/定义/任务", counts())
    assert counts() == (0, 0, 0)
    assert not exceptions
    assert any("回测来源不可用" in error and "本次未提交任务" in error for error in errors)
    assert not app.exception
    assert next(json.loads(item.value) for item in app.json if '"strategy_id"' in item.value) == frozen
    app.button(key="bt_submit_job").click().run()
    assert counts() == (1, 1, 1)
    assert submitted == [frozen]
    assert _jobs(root)[0].state == "queued"
    print("来源恢复后明确提交时提交/定义/任务", counts())


def test_existing_results_remain_readable(tmp_path, monkeypatch):
    ref = _publish_fake_backtest(tmp_path)
    monkeypatch.setenv("HETU_QUANT_ROOT", str(tmp_path))
    app = AppTest.from_file(str(APP_PATH)).run()
    app.sidebar.radio[0].set_value("回测").run()
    assert any("尚无已发布快照" in item.value for item in app.warning)
    app.radio(key="bt_view").set_value("查看已发布结果").run()
    assert app.selectbox(key="bt_result_select").value == ref.run_id
    app.button(key="bt_export_zip").click().run()
    assert app.session_state["bt_export_payload"][0] == ref.run_id
    assert _jobs(tmp_path) == []


def test_backtest_zip_requires_click_for_current_run(tmp_path, monkeypatch):
    alpha = _publish_fake_backtest(tmp_path, "bt-fixture-alpha")
    beta = _publish_fake_backtest(tmp_path, "bt-fixture-beta")
    exported = []

    def observe_export(ref, target):
        exported.append(ref.run_id)
        return export_backtest(ref, target)

    monkeypatch.setattr("hetu_quant.ui.backtest_page.export_backtest", observe_export)
    monkeypatch.setenv("HETU_QUANT_ROOT", str(tmp_path))
    page = AppTest.from_file(str(APP_PATH)).run()
    page.sidebar.radio(key="page_nav").set_value("回测").run()
    page.radio(key="bt_view").set_value("查看已发布结果").run()
    page.selectbox(key="bt_result_select").set_value(alpha.run_id).run()

    page.selectbox(key="bt_result_select").set_value(beta.run_id)
    page.button(key="bt_export_zip").click().run()
    assert not page.exception
    assert page.selectbox(key="bt_result_select").value == beta.run_id
    assert exported == []
    assert not page.get("download_button")
    page.run()
    assert exported == []

    page.button(key="bt_export_zip").click().run()
    run_id, contents, filename, _ = page.session_state["bt_export_payload"]
    assert (run_id, filename) == (beta.run_id, f"{beta.run_id}.zip")
    with zipfile.ZipFile(io.BytesIO(contents)) as archive:
        assert json.loads(archive.read("backtest.json"))["run_id"] == beta.run_id
    assert len(page.get("download_button")) == 1
    page.run()
    assert exported == [beta.run_id]


@pytest.mark.parametrize("interruption", ["sidebar", "source", "published_result"])
def test_backtest_zip_click_does_not_replay_after_interruption(tmp_path, monkeypatch, interruption):
    ref = _publish_fake_backtest(tmp_path)
    monkeypatch.setenv("HETU_QUANT_ROOT", str(tmp_path))
    monkeypatch.setenv("HETU_DATA_ROOT", str(tmp_path))
    page = AppTest.from_file(str(APP_PATH)).run()
    page.sidebar.radio(key="page_nav").set_value("回测").run()
    page.radio(key="bt_view").set_value("查看已发布结果").run()
    page.button(key="bt_export_zip").click()
    if interruption == "sidebar":
        page.sidebar.radio(key="page_nav").set_value("任务列表").run()
        page.session_state["suggested_result"] = ref.run_id
        page.sidebar.radio(key="page_nav").set_value("回测").run()
    else:
        broken = (tmp_path / "data-products.json" if interruption == "source"
                  else tmp_path / "backtests" / ref.run_id / "backtest.json")
        original = broken.read_bytes() if broken.exists() else None
        broken.write_text("{", encoding="utf-8")
        page.run()
        assert page.error and not page.exception
        if original is None:
            broken.unlink()
        else:
            broken.write_bytes(original)
        page.session_state["suggested_result"] = ref.run_id
        page.run()
    assert not page.exception
    assert page.selectbox(key="bt_result_select").value == ref.run_id
    assert not page.get("download_button")


def test_comparison_uses_actual_sample(tmp_path):
    a, b = (_publish_fake_backtest(tmp_path, f"synthetic-{suffix}") for suffix in ("a", "b"))

    def publish_sample(ref, codes):
        bundle = tmp_path / "backtests" / ref.run_id / "bundle"
        bundle.mkdir(exist_ok=True)
        pd.DataFrame({"signal_date": ["2024-01-03"] * len(codes), "code": codes}).to_parquet(
            bundle / "universe.parquet", index=False,
        )

    assert not compare_backtests(a, b)["mixed_ranking_allowed"]
    publish_sample(a, ["SYN_A", "SYN_B"])
    publish_sample(b, ["SYN_A", "SYN_C"])
    comparison = compare_backtests(a, b)
    assert not comparison["mixed_ranking_allowed"]
    assert any("actual_historical_universe" in item for item in comparison["differences"])
    publish_sample(b, ["SYN_B", "SYN_A"])
    assert compare_backtests(a, b)["mixed_ranking_allowed"]


def test_formal_comparison_requires_same_published_benchmark(tmp_path):
    a, b = (_publish_fake_backtest(tmp_path, f"synthetic-{suffix}") for suffix in ("a", "b"))
    paths = []
    for ref in (a, b):
        published = tmp_path / "backtests" / ref.run_id
        paths.append(published)
        manifest_path = published / "backtest.json"
        manifest = json.loads(manifest_path.read_text())
        manifest["definition"]["protocol"] = {"stage": "formal", "benchmark_id": "universe_vw"}
        manifest_path.write_text(json.dumps(manifest))
        bundle = published / "bundle"
        bundle.mkdir()
        pd.DataFrame({"signal_date": ["2024-01-03"], "code": ["SYN_A"]}).to_parquet(bundle / "universe.parquet")
    assert compare_backtests(a, b)["mixed_ranking_allowed"]

    second_nav = paths[1] / "nav.parquet"
    original = pd.read_parquet(second_nav)
    original.assign(benchmark_nav=1234.0).to_parquet(second_nav)
    changed = compare_backtests(a, b)
    assert not changed["mixed_ranking_allowed"]
    assert any("actual_benchmark_nav" in row for row in changed["differences"])

    original.assign(date="2024-01-04").to_parquet(second_nav)
    assert not compare_backtests(a, b)["mixed_ranking_allowed"]
    original.assign(benchmark_nav=None).to_parquet(second_nav)
    assert not compare_backtests(a, b)["mixed_ranking_allowed"]


def test_formal_comparison_rejects_missing_account_nav_with_complete_benchmark(tmp_path):
    a, b = (_publish_fake_backtest(tmp_path, f"synthetic-{suffix}") for suffix in ("a", "b"))
    for ref in (a, b):
        published = tmp_path / "backtests" / ref.run_id
        manifest_path = published / "backtest.json"
        manifest = json.loads(manifest_path.read_text())
        manifest["definition"]["protocol"] = {"stage": "formal", "benchmark_id": "universe_vw"}
        manifest_path.write_text(json.dumps(manifest))
        bundle = published / "bundle"
        bundle.mkdir()
        pd.DataFrame({"signal_date": ["2024-01-03"], "code": ["SYN_A"]}).to_parquet(bundle / "universe.parquet")
        pd.DataFrame({"date": ["2024-01-03", "2024-01-04"], "net_nav": [500.0, 505.0],
                      "benchmark_nav": [500.0, 502.0]}).to_parquet(published / "nav.parquet")
    assert compare_backtests(a, b)["mixed_ranking_allowed"]

    broken_nav = tmp_path / "backtests" / b.run_id / "nav.parquet"
    rows = pd.read_parquet(broken_nav)
    rows.loc[1, "net_nav"] = None
    rows.to_parquet(broken_nav)
    for left, right, side in ((a, b, "right"), (b, a, "left")):
        result = compare_backtests(left, right)
        assert not result["mixed_ranking_allowed"]
        assert len(result["differences"]) == 1
        assert "actual_account_nav" in result["differences"][0]
        assert side in result["differences"][0]
        assert b.run_id in result["differences"][0]


def test_comparison_page_shows_published_sample_cost_nav_and_trial_evidence(tmp_path, monkeypatch):
    a, b = (_publish_fake_backtest(tmp_path, f"synthetic-{suffix}") for suffix in ("a", "b"))
    ledger = tmp_path / "research" / "offline-comparison" / "trials.jsonl"
    ledger.parent.mkdir(parents=True)
    rows = [
        dict(trial_id="original", run_id=a.run_id, status="complete"),
        dict(trial_id="copy", run_id=b.run_id, status="complete"),
        dict(trial_id="third", run_id=None, status="failed"),
        dict(status="refused_budget"),
    ]
    ledger.write_text("".join(json.dumps(row) + "\n" for row in rows))
    statistics = {"months": 11, "net_excess_ci95": [-0.01, 0.02]}

    def publish_values(ref, rate, charge, net_nav, codes):
        run = tmp_path / "backtests" / ref.run_id
        manifest = json.loads((run / "backtest.json").read_text())
        manifest["definition"].update(start="2024-01-02", end="2024-01-03", protocol={
            "stage": "formal", "benchmark_id": "universe_vw", "trial_budget": {"max_runs": 8},
            "costs": {"commission_rate": rate},
        })
        manifest["resolved_inputs"] = {"benchmark": {"run_id": "bt-benchmark", "kind": "account"}}
        (run / "backtest.json").write_text(json.dumps(manifest))
        (run / "evaluation.json").write_text(json.dumps({"statistics": statistics}))
        bundle = run / "bundle"
        bundle.mkdir(exist_ok=True)
        pd.DataFrame({"signal_date": ["2023-12-29"] * len(codes), "code": codes}).to_parquet(
            bundle / "universe.parquet",
        )
        pd.DataFrame({"date": ["2024-01-02", "2024-01-03"], "gross_nav": [50000.0, 51000.0],
                      "net_nav": [50000.0, net_nav], "benchmark_nav": [50000.0, 50500.0]}).to_parquet(
            run / "nav.parquet",
        )
        pd.DataFrame({"date": ["2024-01-03"], "order_id": ["order"], "code": ["SYN_A"],
                      "cost_type": ["commission"], "amount": [charge]}).to_parquet(run / "costs.parquet")

    publish_values(a, 0.0003, 15.0, 50985.0, ["SYN_A", "SYN_B"])
    publish_values(b, 0.0003, 15.0, 50985.0, ["SYN_B", "SYN_A"])
    same = compare_backtests(a, b)
    assert same["mixed_ranking_allowed"]
    assert same["differences"] == []
    assert same["common_interval"] == {"start": "2024-01-02", "end": "2024-01-03", "nav_dates": 2}
    assert same["common_sample"]["security_signal_dates"] == 2
    assert same["left"]["benchmark"]["run_id"] == "bt-benchmark"
    assert same["left"]["trials"]["actual_run_count"] == 3
    assert same["left"]["trials"]["approved_run_count"] == 8
    assert same["left"]["uncertainty"]["statistics"] == statistics

    publish_values(b, 0.0006, 30.0, 50970.0, ["SYN_B", "SYN_A"])
    monkeypatch.setenv("HETU_QUANT_ROOT", str(tmp_path))
    app = AppTest.from_file(str(APP_PATH)).run()
    app.sidebar.radio[0].set_value("回测").run()
    app.radio(key="bt_view").set_value("查看已发布结果").run()
    app.selectbox(key="bt_result_select").set_value(a.run_id).run()
    app.selectbox(key="bt_compare").set_value(b.run_id).run()
    assert not app.exception
    comparison = next(payload for item in app.json if "mixed_ranking_allowed" in (payload := json.loads(item.value)))
    assert comparison == compare_backtests(a, b)
    assert comparison["left"]["costs"]["actual_by_type"] == {"commission": 15.0}
    assert comparison["right"]["costs"]["actual_by_type"] == {"commission": 30.0}
    assert comparison["left"]["ending_net_nav"] == 50985.0
    assert comparison["right"]["ending_net_nav"] == 50970.0
    assert comparison["left"]["common_end_gross_nav"] == comparison["right"]["common_end_gross_nav"] == 51000.0
    assert comparison["common_end_net_nav_difference"] == -15.0
    assert any("commission_rate" in item for item in comparison["differences"])
    assert _jobs(tmp_path) == []


def test_strategy_configuration_without_json(tmp_path, monkeypatch):
    root, ref, _ = _seed_root(tmp_path)
    monkeypatch.setenv("HETU_QUANT_ROOT", str(root))
    app = AppTest.from_file(str(APP_PATH)).run()
    app.sidebar.radio[0].set_value("回测").run()
    assert not app.exception
    assert not any("JSON" in widget.label for widget in app.text_area)
    app.selectbox(key="bt_trial").set_value("dev_main").run()
    definition = next(json.loads(item.value) for item in app.json if '"strategy_id"' in item.value)
    assert definition["snapshot_id"] == ref.snapshot_id
    assert definition["protocol"]["research_execution"]["trial_id"] == "dev_main"
    assert definition["protocol"]["trial_budget"]["max_runs"] == 8


def test_copy_definition_preserves_protocol_and_budget(tmp_path):
    from hetu_quant.ui.backtest_page import _build_formal_definition, copy_backtest_definition

    payload = json.loads((REPO_ROOT / "quant/research/phase2-protocol.json").read_text())
    definition = _build_formal_definition(payload, "development_validation", "dev_main")
    experiments = ExperimentStore(tmp_path)
    key = experiments.save_definition("backtest", definition)
    path = experiments.definitions_dir / f"{key}.json"
    original = path.read_bytes()
    copied, differences = copy_backtest_definition(experiments, key, {"protocol.costs.commission_rate": .001})
    assert differences == [{"path": "protocol.costs.commission_rate", "before": .0003, "after": .001}]
    assert copied.protocol["research_execution"] == definition.protocol["research_execution"]
    assert copied.protocol["trial_budget"] == definition.protocol["trial_budget"]
    assert copied.protocol["universe"] == definition.protocol["universe"]
    assert copied.protocol["execution"] == definition.protocol["execution"]
    assert copied.snapshot_id == definition.snapshot_id and copied.mode == definition.mode
    assert path.read_bytes() == original
    assert experiments.list_definitions("backtest")[0]["definition_id"] == key
    with pytest.raises(ValueError, match="unsupported"):
        copy_backtest_definition(experiments, key, {"protocol.trial_budget.max_runs": 80})


@pytest.mark.parametrize("leave_via_sidebar", [False, True])
def test_backtest_views_restore_draft_and_target_run(tmp_path, monkeypatch, leave_via_sidebar):
    root, snapshot, case = _seed_root(tmp_path)
    experiments = ExperimentStore(root)
    from hetu_quant.ui.backtest_page import _build_definition

    original = _build_definition(dict(
        stage="mechanism", snapshot_id=snapshot.snapshot_id, strategy_id="universe_vw",
        as_of=datetime(2024, 7, 1, tzinfo=CN), start=date(2024, 1, 1), end=date(2024, 6, 28),
        initial_cash=50000, benchmark_id="universe_vw", commission_rate=.0003,
        min_commission_cny=5, slippage_rate=.0005,
    ))
    original_id = experiments.save_definition("backtest", original)
    experiments.save_definition("backtest", _definition(case, snapshot.snapshot_id))
    checked = []

    def check(definition, *args):
        checked.append(definition)
        raise ValueError("定向验收仅记录当前定义")

    monkeypatch.setattr("hetu_quant.ui.backtest_page._preview_qualification", check)
    ref = _publish_fake_backtest(root)
    run = root / "backtests" / ref.run_id
    manifest_path = run / "backtest.json"
    manifest = json.loads(manifest_path.read_text())
    manifest["definition"].update(start="2024-01-02", end="2024-01-03")
    manifest_path.write_text(json.dumps(manifest))
    pd.DataFrame({"date": ["2024-01-03"], "gross_nav": [51000], "net_nav": [50985]}).to_parquet(run / "nav.parquet")
    pd.DataFrame({"cost_type": ["commission"], "amount": [15]}).to_parquet(run / "costs.parquet")
    monkeypatch.setenv("HETU_QUANT_ROOT", str(root))
    page = AppTest.from_file(str(APP_PATH)).run()
    page.sidebar.radio(key="page_nav").set_value("回测").run()
    assert page.radio(key="bt_view").value == "配置回测"
    assert page.button(key="bt_submit_job").disabled
    page.radio(key="bt_stage").set_value("mechanism").run()
    page.selectbox(key="bt_copy_source").set_value(original_id).run()
    fee_key = f"bt_copy::{original_id}::protocol.costs.commission_rate"
    page.number_input(key="bt_capital").set_value(54321)
    page.number_input(key=fee_key).set_value(.0017)
    if leave_via_sidebar:
        page.sidebar.radio(key="page_nav").set_value("任务列表").run()
        page.sidebar.radio(key="page_nav").set_value("回测").run()
    page.radio(key="bt_view").set_value("查看已发布结果").run()
    assert page.selectbox(key="bt_result_select").value == ref.run_id
    assert {item.label: item.value for item in page.metric} == {
        "期末毛净值": "51,000.00 元", "期末净值": "50,985.00 元", "已记录佣金": "15.00 元",
    }
    assert any(item.value == "经济效果未评价" for item in page.caption)
    page.radio(key="bt_view").set_value("配置回测").run()
    assert page.radio(key="bt_stage").value == "mechanism"
    assert page.number_input(key="bt_capital").value == 54321
    assert page.selectbox(key="bt_copy_source").value == original_id
    assert page.number_input(key=fee_key).value == .0017
    assert "0.0017" in page.json[0].value
    page.button(key="bt_copy_qualification").click().run()
    assert checked[-1].protocol["costs"]["commission_rate"] == .0017
    assert experiments.read_definition(original_id).protocol["costs"]["commission_rate"] == .0003
    page.session_state["suggested_result"] = "unavailable-run"
    page.run()
    assert page.radio(key="bt_view").value == "查看已发布结果"
    assert any("unavailable-run" in item.value for item in page.warning)
    assert _jobs(root) == []


def test_single_backtest_summary_distinguishes_missing_end_and_proven_zero(tmp_path, monkeypatch):
    ref = _publish_fake_backtest(tmp_path, "bt-fixture-alpha")
    run = tmp_path / "backtests" / ref.run_id
    manifest_path = run / "backtest.json"
    manifest = json.loads(manifest_path.read_text())
    manifest["definition"].update(start="2024-01-02", end="2024-01-03", protocol={"benchmark_id": "universe_vw"})
    manifest_path.write_text(json.dumps(manifest))
    nav = pd.DataFrame({
        "date": ["2024-01-02", "2024-01-03"], "gross_nav": [50000, 51000], "net_nav": [50000, 50985],
    })
    nav.iloc[:1].to_parquet(run / "nav.parquet")
    pd.DataFrame({"cost_type": ["transfer_fee"], "amount": [1]}).to_parquet(run / "costs.parquet")
    monkeypatch.setenv("HETU_QUANT_ROOT", str(tmp_path))
    page = AppTest.from_file(str(APP_PATH)).run()
    page.sidebar.radio(key="page_nav").set_value("回测").run()
    page.radio(key="bt_view").set_value("查看已发布结果").run()

    def metrics():
        assert not page.exception
        return {item.label: item.value for item in page.metric}

    missing = metrics()
    assert missing == {"期末毛净值": "待证", "期末净值": "待证", "已记录佣金": "待证"}
    recent = next(item.value for item in page.caption if item.value.startswith("最近有据净值"))
    assert "2024-01-02" in recent and "50,000.00" in recent
    print("缺期末和佣金证据", missing, recent)

    nav.to_parquet(run / "nav.parquet")
    pd.DataFrame({"trade_id": ["trade-1"], "qty": [100], "commission": [0]}).to_parquet(run / "trades.parquet")
    page.run()
    complete = metrics()
    assert complete == {"期末毛净值": "51,000.00 元", "期末净值": "50,985.00 元", "已记录佣金": "0.00 元"}
    print("恢复期末且成交佣金为零", complete)

    pd.DataFrame({"trade_id": ["trade-1", "trade-2"], "qty": [100, 100],
                  "commission": [0, None]}).to_parquet(run / "trades.parquet")
    page.run()
    assert metrics()["已记录佣金"] == "待证"

    pd.DataFrame({"cost_type": ["commission"], "amount": [15]}).to_parquet(run / "costs.parquet")
    page.run()
    assert metrics()["已记录佣金"] == "15.00 元"
    print("原费用明细佣金", metrics()["已记录佣金"])

    # 日历为该运行实际使用的冻结输入。请求日是休市日时按实际最后交易日核对。
    manifest["definition"]["end"] = "2024-01-06"
    manifest_path.write_text(json.dumps(manifest))
    schedule = run / "bundle" / "tables"
    schedule.mkdir(parents=True)
    pd.DataFrame({
        "date": ["2024-01-02", "2024-01-05", "2024-01-06"],
        "is_trading_day": [True, True, False],
    }).to_parquet(schedule / "calendar.parquet")
    friday_nav = nav.assign(date=["2024-01-02", "2024-01-05"])
    friday_nav.to_parquet(run / "nav.parquet")
    page.run()
    closed_day = metrics()
    print("周六休市且周五净值齐全", closed_day)
    assert closed_day["期末毛净值"] == "51,000.00 元"
    assert closed_day["期末净值"] == "50,985.00 元"
    assert not any(item.value.startswith("最近有据净值") for item in page.caption)
    assert any(item.value.endswith("期末净值日期 2024-01-05") for item in page.caption)

    friday_nav.iloc[:1].to_parquet(run / "nav.parquet")
    page.run()
    missing_friday = metrics()
    assert missing_friday["期末毛净值"] == missing_friday["期末净值"] == "待证"
    assert any(item.value.endswith("期末净值日期 2024-01-05") for item in page.caption)
    recent = next(item.value for item in page.caption if item.value.startswith("最近有据净值"))
    assert recent == "最近有据净值 2024-01-02 · 50,000.00 元"
    print("周六休市且周五净值缺失", missing_friday, recent)


def test_representative_ui_counts_starts_and_reopens_exact_task(tmp_path, monkeypatch):
    from hetu_quant.backtest_models import backtest_definition_from_dict, backtest_definition_to_dict
    from hetu_quant.ui.backtest_page import _build_formal_definition

    monkeypatch.setenv("HETU_QUANT_ROOT", str(tmp_path))
    monkeypatch.setattr("hetu_quant.data_research.require_representative_inputs", lambda *_: None)
    release = json.loads((REPO_ROOT / "quant/research/phase2-protocol.json").read_text())
    definition = backtest_definition_to_dict(_build_formal_definition(release, "development_validation", "dev_main"))
    definition["protocol"].pop("research_execution")
    submission = "synthetic-rep"
    definition["protocol"]["representative_execution"] = {"study_id": release["study_id"], "submission_id": submission}
    scope = tmp_path / "research" / "representative-runs" / submission / "scope.json"
    scope.parent.mkdir(parents=True)
    scope.write_text(json.dumps({
        "definition": definition, "study_id": release["study_id"], "approval_ref": "synthetic approval",
        "submission_id": submission, "run_count": 1, "benchmark_run_id": "published-benchmark",
    }))
    experiments = ExperimentStore(tmp_path)
    service = JobService(experiments)
    page = AppTest.from_file(str(APP_PATH)).run()
    page.sidebar.radio(key="page_nav").set_value("回测").run()
    next(box for box in page.selectbox if box.label == "代表任务定义").set_value(scope).run()
    assert page.button(key="bt_representative_submit::configuration")
    assert any("已用 0 次 · 剩余 1 次" in item.value for item in page.caption)
    page.button(key="bt_representative_submit::configuration").click().run()
    original, = service.list()
    assert experiments.read_definition(original.definition_id) == backtest_definition_from_dict(definition)

    attempt = scope.with_name("attempt.jsonl")
    attempt.write_text(json.dumps({"status": "failed", "actual_run_count": 0}) + "\n")
    with experiments._connect() as conn:
        conn.execute("UPDATE jobs SET state = 'failed' WHERE job_id = ?", (original.job_id,))
    page.run()
    assert any("尚有未用额度" in item.value for item in page.caption)
    page.button(key="bt_representative_job::configuration").click().run()
    assert page.selectbox(key="job_detail").value == original.job_id
    page.button(key=f"retry::{original.job_id}").click().run()
    retried, parent = service.list()
    assert retried.retry_of_job_id == parent.job_id == original.job_id
    with attempt.open("a") as stream:
        stream.write(json.dumps({"status": "started", "actual_run_count": 1}) + "\n")
        stream.write(json.dumps({"status": "complete", "actual_run_count": 1, "run_id": "published-rep"}) + "\n")
    with experiments._connect() as conn:
        conn.execute("UPDATE jobs SET state = 'succeeded' WHERE job_id = ?", (retried.job_id,))
    page.sidebar.radio(key="page_nav").set_value("回测").run()
    next(box for box in page.selectbox if box.label == "代表任务定义").set_value(scope).run()
    assert any("批准 1 次 · 已用 1 次 · 剩余 0 次" in item.value for item in page.caption)
    assert not any(button.key == "bt_representative_submit::configuration" for button in page.button)
    page.button(key="bt_representative_job::configuration").click().run()
    assert page.selectbox(key="job_detail").value == retried.job_id
    assert len(service.list()) == 2

def test_formal_scope_rechecks_dependencies_before_submit(tmp_path, monkeypatch):
    """从可提交状态核对旧点击：依赖/复用/启动数变化后撤下准入，显式重查后才可提交。"""
    from test_research_protocol import _published_benchmark_case

    store, payload, _scheduler, publish_benchmark = _published_benchmark_case(
        tmp_path / "scope", monkeypatch, base_months=42)
    admission = store.root / "qualification/phase2/engine-admission/engine-admission.json"
    admission.parent.mkdir(parents=True)
    admission.write_text(json.dumps({"decision": "candidate_ready"}))
    facts, protocol = payload["definition"], payload["definition"]["protocol"]
    ledger = store.root / "research/synthetic-reuse/trials.jsonl"
    engine_calls = 0

    def prohibited(*args, **kwargs):
        nonlocal engine_calls
        engine_calls += 1
        raise AssertionError("formal preview and submit recheck must not start the engine")

    monkeypatch.setattr("hetu_quant.backtest.run_backtest", prohibited)
    monkeypatch.setattr("hetu_quant.backtest.run_engine_subprocess", prohibited)
    monkeypatch.setattr("hetu_quant.strategies.build_signals", prohibited)
    monkeypatch.setenv("HETU_QUANT_ROOT", str(store.root))
    monkeypatch.setenv("HETU_DATA_ROOT", str(store.root))
    monkeypatch.setattr("hetu_quant.ui.backtest_page._formal_payload", lambda _path: payload)

    def qualification_files(root):
        return {path.relative_to(root): path.read_bytes()
                for path in (root / "qualification").glob("qual-*.json")}

    def jobs(root):
        return JobService(ExperimentStore(root)).list()

    def ledger_bytes():
        return ledger.read_bytes() if ledger.exists() else b""

    def align(page, page_facts, page_protocol):
        page.selectbox(key="bt_trial").set_value("dev_neighbor_30").run()
        page.number_input(key="bt_lookback").set_value(42).run()
        page.date_input(key="bt_start").set_value(
            pd.Timestamp(page_protocol["time_split"]["development"][0]).date())
        page.date_input(key="bt_end").set_value(
            pd.Timestamp(page_protocol["time_split"]["final"][1]).date())
        page.text_input(key="bt_as_of").set_value(page_facts["as_of"])
        page.number_input(key="bt_slippage").set_value(
            page_protocol["costs"]["slippage_rate"]).run()
        assert not page.exception

    def scope_rows(page):
        frame = page.dataframe[0].value
        return list(zip(frame["试验"], frame["回看月数"], frame["预热月数"], strict=False))

    def captions(page):
        return [str(item.value) for item in page.caption]

    def budget(page):
        return next(text for text in captions(page) if text.startswith("正式预算："))

    def reports(page):
        values = []
        for item in page.json:
            try:
                value = json.loads(item.value)
            except (TypeError, ValueError):
                continue
            if isinstance(value, dict) and "can_run" in value:
                values.append(value)
        return values

    qualification_files_before = qualification_files(store.root)
    page = AppTest.from_file(str(APP_PATH)).run()
    page.sidebar.radio(key="page_nav").set_value("回测").run()
    align(page, facts, protocol)
    page.button(key="bt_check_qualification").click().run(timeout=30)
    assert not page.exception and not page.error
    assert scope_rows(page) == [("dev_benchmark", 42, 42), ("dev_neighbor_30", 30, 30)]
    frame = page.dataframe[0].value
    assert list(frame["用途"]) == ["正式共同基准账户", "邻域稳健性"]
    assert list(frame["期间"]) == ["2023-12-31 至 2024-07-31"] * 2
    assert list(frame["佣金率"]) == ["0.03%", "0.03%"]
    assert list(frame["最低佣金"]) == ["5 元", "5 元"]
    assert list(frame["滑点率"]) == ["0.00%", "0.00%"]
    assert list(frame["复用运行号"]) == ["—", "同批待跑"]
    first_can_run = any(report["can_run"] for report in reports(page))
    first_submit_enabled = not page.button(key="bt_submit_job").disabled
    assert first_can_run and first_submit_enabled
    assert "已用 0 次" in budget(page) and "预计新增 2 次" in budget(page)
    assert not ledger.exists() and qualification_files(store.root) == qualification_files_before

    record = publish_benchmark("original-benchmark", "dev_benchmark")
    ledger.parent.mkdir(parents=True)
    ledger.write_text(json.dumps(record) + "\n")
    queued_before = len(jobs(store.root))
    ledger_before = ledger_bytes()

    # 不重绘，直接点上次渲染时绑定的旧提交：依赖已由待跑变为复用，必须撤下旧准入。
    page.button(key="bt_submit_job").click().run(timeout=30)
    queued_by_stale_click = len(jobs(store.root)) - queued_before
    assert queued_by_stale_click == 0
    notices = [str(item.value) for item in page.warning]
    assert any("执行范围已变化" in text for text in notices)
    assert page.button(key="bt_submit_job").disabled
    assert not page.exception
    assert page.session_state.get("bt_qualification") is None

    refreshed_jobs_before = len(jobs(store.root))
    page.run()
    refreshed_job_delta = len(jobs(store.root)) - refreshed_jobs_before
    assert refreshed_job_delta == 0
    assert not page.exception
    assert page.session_state.get("bt_qualification") is None

    page.button(key="bt_check_qualification").click().run(timeout=30)
    assert not page.exception and not page.error
    assert scope_rows(page) == [("dev_neighbor_30", 30, 30)]
    assert any("original-benchmark" in text for text in captions(page))
    assert "已用 1 次" in budget(page) and "预计新增 1 次" in budget(page)
    rechecked_can_run = any(report["can_run"] for report in reports(page))
    assert rechecked_can_run
    assert not page.button(key="bt_submit_job").disabled
    frame = page.dataframe[0].value
    assert list(frame["试验"]) == ["dev_neighbor_30"]
    assert list(frame["依赖"]) == ["dev_benchmark"]
    assert list(frame["复用运行号"]) == ["original-benchmark"]
    assert ledger_bytes() == ledger_before

    # 定义变化同样撤下旧准入：换试验后旧范围不能再提交。
    page.selectbox(key="bt_trial").set_value("dev_main").run()
    assert not page.exception
    assert page.session_state.get("bt_qualification") is None
    assert page.button(key="bt_submit_job").disabled
    assert any("配置已变化" in str(item.value) for item in page.info)

    from hetu_quant.ui import backtest_page

    original_submit = backtest_page._submit
    submitted = []

    def record_submit(experiments, kind, definition, **kwargs):
        submitted.append(backtest_definition_to_dict(definition))
        return original_submit(experiments, kind, definition, **kwargs)

    monkeypatch.setattr(backtest_page, "_submit", record_submit)
    page.button(key="bt_check_qualification").click().run(timeout=30)
    assert not page.button(key="bt_submit_job").disabled
    experiments = ExperimentStore(store.root)
    as_of = page.text_input(key="bt_as_of").value
    before = (len(jobs(store.root)), len(experiments.list_definitions("backtest")))
    page.text_input(key="bt_as_of").set_value("invalid-as-of")
    page.button(key="bt_submit_job").click().run(timeout=30)
    assert any("定义无效" in item.value for item in page.error)
    assert not submitted
    assert (len(jobs(store.root)), len(experiments.list_definitions("backtest"))) == before
    page.text_input(key="bt_as_of").set_value(as_of).run(timeout=30)
    print("仅恢复有效时间，提交调用/定义/任务", len(submitted),
          len(experiments.list_definitions("backtest")) - before[1],
          len(jobs(store.root)) - before[0])
    assert not submitted
    assert (len(jobs(store.root)), len(experiments.list_definitions("backtest"))) == before
    page.run()
    page.sidebar.radio(key="page_nav").set_value("任务列表").run()
    page.sidebar.radio(key="page_nav").set_value("回测").run()
    assert not submitted
    assert (len(jobs(store.root)), len(experiments.list_definitions("backtest"))) == before
    page.button(key="bt_check_qualification").click().run(timeout=30)
    assert not page.button(key="bt_submit_job").disabled
    displayed = next(json.loads(item.value) for item in page.json if '"strategy_id"' in item.value)
    page.button(key="bt_submit_job").click().run(timeout=30)
    assert submitted == [displayed]
    assert (len(jobs(store.root)), len(experiments.list_definitions("backtest"))) == (
        before[0] + 1, before[1] + 1)
    assert jobs(store.root)[0].state == "queued"
    assert backtest_definition_to_dict(experiments.read_definition(jobs(store.root)[0].definition_id)) == displayed
    print("重新预查、显式点击后，提交调用/定义/任务 1 1 1，任务 queued")

    # 缺证分支：页面点名基准且不可提交。
    missing_store, missing_payload, _missing_scheduler, _ = _published_benchmark_case(
        tmp_path / "missing", monkeypatch, base_months=42, missing_bar_day="2021-02-28")
    missing_admission = (
        missing_store.root / "qualification/phase2/engine-admission/engine-admission.json")
    missing_admission.parent.mkdir(parents=True)
    missing_admission.write_text(json.dumps({"decision": "candidate_ready"}))
    monkeypatch.setenv("HETU_QUANT_ROOT", str(missing_store.root))
    monkeypatch.setenv("HETU_DATA_ROOT", str(missing_store.root))
    monkeypatch.setattr("hetu_quant.ui.backtest_page._formal_payload",
                        lambda _path: missing_payload)
    blocked_page = AppTest.from_file(str(APP_PATH)).run()
    blocked_page.sidebar.radio(key="page_nav").set_value("回测").run()
    align(blocked_page, missing_payload["definition"],
          missing_payload["definition"]["protocol"])
    missing_files_before = qualification_files(missing_store.root)
    missing_ledger = missing_store.root / "research/synthetic-reuse/trials.jsonl"
    blocked_page.button(key="bt_check_qualification").click().run(timeout=30)
    assert not blocked_page.exception
    blocked_reason = "\n".join(str(item.value) for item in blocked_page.error)
    assert "dev_benchmark" in blocked_reason
    blocked_submit_enabled = not blocked_page.button(key="bt_submit_job").disabled
    assert not blocked_submit_enabled
    assert jobs(missing_store.root) == []
    assert qualification_files(missing_store.root) == missing_files_before
    assert not missing_ledger.exists()

    assert first_can_run and first_submit_enabled and rechecked_can_run
    neighbor_only_can_run = rechecked_can_run
    assert neighbor_only_can_run and "dev_benchmark" in blocked_reason and not blocked_submit_enabled
    assert qualification_files(store.root) == qualification_files_before
    assert ledger_bytes() == ledger_before
    assert refreshed_job_delta == 0
    new_trial_rows = ledger_bytes().count(b"\n") - ledger_before.count(b"\n")
    assert (queued_by_stale_click, engine_calls, new_trial_rows) == (0, 0, 0)
