"""04.3 网页闭环：AppTest 走真实代码与真实 SQLite/产物，root 为临时目录。

数据与结果用 03 的合成材料（fixtures.ranking_universe / mini_boards）预先发布；
免费源失败以模块级接缝注入，不断网、零收费调用。
"""

from __future__ import annotations

import io
import json
import re
import zipfile
from datetime import date, datetime
from pathlib import Path
from zoneinfo import ZoneInfo

import pandas as pd
from hetu_data.daily_read import pin_daily
from pyarrow import ipc
from streamlit.testing.v1 import AppTest

from fixtures import SYNTHETIC_THEME_AUDIT, annotate_actions_coverage, make_case
from hetu_quant import worker
from hetu_quant.data import DataStore
from hetu_quant.experiments import ExperimentStore
from hetu_quant.jobs import JobService
from hetu_quant.models import RankingDefinition, ranking_definition_to_dict
from hetu_quant.ranking import run_ranking
from hetu_quant.ui import app as app_module

CN = ZoneInfo("Asia/Shanghai")
AS_OF = datetime(2024, 7, 1, 9, 0, tzinfo=CN)
CUTOFF = date(2024, 6, 28)
APP_PATH = Path(app_module.__file__).resolve()
REPO_QUANT = APP_PATH.parents[3]


def _seed_root(tmp_path: Path, case: str = "ranking_universe", variant: str = "base"):
    """临时量化根：产品配置 + 导入快照 + 一次已发布排名结果。"""
    root = tmp_path / "qroot"
    root.mkdir(parents=True)
    config_text = json.dumps(
        make_case("product_config_full", "base"), ensure_ascii=False
    )
    (root / "data-products.json").write_text(config_text, encoding="utf-8")
    store = DataStore(root)
    data = make_case(case, variant)
    manifest_path = tmp_path / "manifest.json"
    manifest_path.write_text(json.dumps(data["manifest"], ensure_ascii=False))
    files = []
    for name, content in data["files"].items():
        path = tmp_path / name
        path.write_text(content, encoding="utf-8")
        files.append(path)
    ref = store.import_files(manifest_path, tuple(files))
    # 已核验空 corporate_actions 表：按代码分区补齐 coverage 元数据（R1）
    annotate_actions_coverage(store, ref, "2023-12-28", "2024-06-28")
    definition = RankingDefinition(
        as_of=AS_OF,
        cutoff=CUTOFF,
        snapshot_id=ref.snapshot_id,
        benchmark_id="csi300_price",
        parameters={
                "purpose": "ranking_current",
                # v2 分类门：合成主题核验条目（THM1–THM6 = industrial_theme）
                "category": {
                    "theme_basis": {"audited_boards": SYNTHETIC_THEME_AUDIT}
                },
            },
    )
    result = run_ranking(definition, ref, root)
    return root, result


def _seed_zero_seat_root(tmp_path: Path) -> tuple[Path, object]:
    """全排除宇宙：清空日线，所有股票因缺行情被排除，产出零席位 limited 结果。"""
    root = tmp_path / "qroot"
    root.mkdir(parents=True)
    (root / "data-products.json").write_text(
        json.dumps(make_case("product_config_full", "base"), ensure_ascii=False),
        encoding="utf-8",
    )
    store = DataStore(root)
    data = make_case("ranking_universe", "base")
    data["files"]["daily_bars.csv"] = "date,code,close_raw,volume_shares,amount_cny\n"
    manifest_path = tmp_path / "manifest.json"
    manifest_path.write_text(json.dumps(data["manifest"], ensure_ascii=False))
    files = []
    for name, content in data["files"].items():
        path = tmp_path / name
        path.write_text(content, encoding="utf-8")
        files.append(path)
    ref = store.import_files(manifest_path, tuple(files))
    # 已核验空 corporate_actions 表：按代码分区补齐 coverage 元数据（R1）
    annotate_actions_coverage(store, ref, "2023-12-28", "2024-06-28")
    definition = RankingDefinition(
        as_of=AS_OF,
        cutoff=CUTOFF,
        snapshot_id=ref.snapshot_id,
        benchmark_id="csi300_price",
        parameters={
                "purpose": "ranking_current",
                # v2 分类门：合成主题核验条目（THM1–THM6 = industrial_theme）
                "category": {
                    "theme_basis": {"audited_boards": SYNTHETIC_THEME_AUDIT}
                },
            },
    )
    result = run_ranking(definition, ref, root)
    return root, result


def _text(container) -> str:
    parts = []
    for element in list(container.markdown) + list(container.subheader):
        parts.append(str(getattr(element, "value", "")))
    return "\n".join(parts)


def _jobs(root: Path) -> list:
    return JobService(ExperimentStore(root)).list()


def test_refresh_and_reopen_find_job(tmp_path, monkeypatch):
    root, _ = _seed_root(tmp_path)
    store = ExperimentStore(root)
    definition_id = store.save_definition(
        "ranking",
        RankingDefinition(
            as_of=AS_OF,
            cutoff=CUTOFF,
            snapshot_id="snap-any",
            benchmark_id="csi300_price",
            parameters={
                "purpose": "ranking_current",
                # v2 分类门：合成主题核验条目（THM1–THM6 = industrial_theme）
                "category": {
                    "theme_basis": {"audited_boards": SYNTHETIC_THEME_AUDIT}
                },
            },
        ),
    )
    first = JobService(store).submit(definition_id, "click-1")
    monkeypatch.setenv("HETU_QUANT_ROOT", str(root))
    app = AppTest.from_file(str(APP_PATH)).run()
    assert not app.exception
    app.button(key="refresh_jobs").click().run()
    assert not app.exception
    assert len(_jobs(root)) == 1, "刷新只查询，不新增任务"
    reopened = AppTest.from_file(str(APP_PATH)).run()
    assert not reopened.exception
    table = reopened.dataframe[0].value
    assert first.job_id in set(table["任务号"].astype(str))


def test_data_update_goes_through_job_queue(tmp_path, monkeypatch):
    """数据页"更新"提交持久化任务：页面立即返回 queued，执行由 worker 完成。

    可控慢源替身验证：取消在边界生效（queued 直接取消，worker 不再执行）；
    失败原因持久化到任务记录，重开网页找回同一任务与原因；
    最后成功旧时点仍在数据页展示。
    """
    root, _ = _seed_root(tmp_path)
    (root / "last_success.json").write_text(
        json.dumps({"test_daily": "2024-06-01T09:00:00+08:00"}), encoding="utf-8"
    )

    def failing_execute(request, data):
        raise ConnectionError("免费源连接失败")

    monkeypatch.setattr(worker, "_execute_data", failing_execute)
    monkeypatch.setenv("HETU_QUANT_ROOT", str(root))
    app = AppTest.from_file(str(APP_PATH)).run()
    app.sidebar.radio[0].set_value("数据").run()
    app.button(key="update_data").click().run()
    assert not app.exception
    jobs = _jobs(root)
    assert len(jobs) == 1, "更新必须进入任务队列而非同步执行"
    job = jobs[0]
    assert job.state == "queued" and job.submission_id.startswith("ui-")
    successes = "\n".join(str(item.value) for item in app.success)
    assert "已提交任务" in successes and job.job_id in successes

    # 取消在边界生效：queued 直接取消，worker 领取不到，计算替身不被调用
    service = JobService(ExperimentStore(root))
    assert service.cancel(job.job_id).state == "cancelled"
    rerun = worker.run_job(job.job_id, ExperimentStore(root), DataStore(root))
    assert rerun.state == "cancelled", "取消后 worker 不得执行"

    # 新会话再次更新：提交新任务，worker 异步执行，失败原因持久化
    app = AppTest.from_file(str(APP_PATH)).run()
    app.sidebar.radio[0].set_value("数据").run()
    app.button(key="update_data").click().run()
    assert not app.exception
    jobs = _jobs(root)
    assert len(jobs) == 2
    failed_job = [item for item in jobs if item.job_id != job.job_id][0]
    done = worker.run_job(failed_job.job_id, ExperimentStore(root), DataStore(root))
    assert done.state == "failed"
    assert "免费源连接失败" in (done.reason or "")

    # 重开：任务列表找回同一任务与失败原因
    reopened = AppTest.from_file(str(APP_PATH)).run()
    assert not reopened.exception
    table = reopened.dataframe[0].value
    assert failed_job.job_id in set(table["任务号"].astype(str))
    reopened.selectbox(key="job_detail").set_value(failed_job.job_id).run()
    assert any("免费源连接失败" in item.value for item in reopened.warning)

    # 数据页仍如实显示最后成功旧时点，不冒充更新成功
    reopened.sidebar.radio[0].set_value("数据").run()
    assert not reopened.exception
    assert "2024-06-01" in _text(reopened)
    assert "更新完成" not in "\n".join(
        str(item.value) for item in reopened.success
    )


def test_two_sessions_submit_distinct_jobs(tmp_path, monkeypatch):
    """两个独立会话各自首次提交都成功入库（提交标识全局唯一，不冲突）。"""
    root, _ = _seed_root(tmp_path)
    monkeypatch.setenv("HETU_QUANT_ROOT", str(root))
    for _ in range(2):
        app = AppTest.from_file(str(APP_PATH)).run()
        assert not app.exception
        app.sidebar.radio[0].set_value("研究提交").run()
        app.button(key="submit_job").click().run()
        assert not app.exception
    jobs = _jobs(root)
    assert len(jobs) == 2, "两个会话各提交一次必须产生两个任务"
    assert len({item.submission_id for item in jobs}) == 2


def test_same_submission_retrigger_does_not_duplicate(tmp_path, monkeypatch):
    """同一会话重复触发同一提交不新增任务（幂等键为定义内容 + 本次提交标识）。"""
    root, _ = _seed_root(tmp_path)
    monkeypatch.setenv("HETU_QUANT_ROOT", str(root))
    app = AppTest.from_file(str(APP_PATH)).run()
    app.sidebar.radio[0].set_value("研究提交").run()
    app.button(key="submit_job").click().run()
    assert not app.exception
    app.button(key="submit_job").click().run()
    assert not app.exception
    jobs = _jobs(root)
    assert len(jobs) == 1, "重复触发同一提交不得新建任务"
    successes = "\n".join(str(item.value) for item in app.success)
    assert jobs[0].job_id in successes


def test_resubmit_after_cancel_creates_new_job(tmp_path, monkeypatch):
    """反例（评审 R4）：任务取消后，同参数再次明确点击提交必须产生新任务与新提交标识，
    不得把原 cancelled 任务当"已提交"返回；同次 rerun 重放仍不产生新任务。"""
    root, _ = _seed_root(tmp_path)
    monkeypatch.setenv("HETU_QUANT_ROOT", str(root))
    app = AppTest.from_file(str(APP_PATH)).run()
    app.sidebar.radio[0].set_value("研究提交").run()
    app.button(key="submit_job").click().run()
    assert not app.exception
    first = _jobs(root)[0]
    # 任务进入终态（cancelled）：session_state 中的提交绑定随之失效
    JobService(ExperimentStore(root)).cancel(first.job_id)

    app.button(key="submit_job").click().run()
    assert not app.exception
    jobs = _jobs(root)
    assert len(jobs) == 2, "取消后的再次明确点击必须新建任务"
    newest = jobs[0]
    assert newest.job_id != first.job_id
    assert newest.submission_id != first.submission_id, "新提交操作必须生成新提交标识"
    assert newest.state == "queued", "页面应展示新任务而非 cancelled 旧任务"
    successes = "\n".join(str(item.value) for item in app.success)
    assert "已提交任务" in successes and newest.job_id in successes


def test_zero_seat_result_page_and_export(tmp_path, monkeypatch):
    """零席位（全排除）limited 结果：页面查看与导出 ZIP 不抛 KeyError，
    各榜如实显示空，导出与库内产物一致。"""
    root, result = _seed_zero_seat_root(tmp_path)
    assert result.status == "limited"
    monkeypatch.setenv("HETU_QUANT_ROOT", str(root))
    app = AppTest.from_file(str(APP_PATH)).run()
    app.sidebar.radio[0].set_value("结果与导出").run()
    assert not app.exception
    warnings = "\n".join(str(item.value) for item in app.warning)
    assert "受限" in warnings
    assert "（无入选板块）" in _text(app), "零席位两榜如实显示为空"
    app.button(key="export_result").click().run()
    assert not app.exception
    _, payload, name, _ = app.session_state["export_payload"]
    assert name.endswith(".zip")
    archive = zipfile.ZipFile(io.BytesIO(payload))
    names = set(archive.namelist())
    for table in ("boards", "slots", "stocks", "metrics", "exclusions", "cards"):
        assert f"{table}.csv" in names
    manifest = json.loads(
        (root / "results" / result.result_id / "result.json").read_text(
            encoding="utf-8"
        )
    )
    assert manifest["counts"]["slots"] == 0
    assert json.loads(archive.read("limitations.json")) == manifest["limitations"]
    published_slots = pd.read_parquet(
        root / "results" / result.result_id / "slots.parquet"
    )
    assert archive.read("slots.csv").decode("utf-8") == published_slots.to_csv(
        index=False
    ), "导出 ZIP 与库内已发布空表一致"


def test_separate_rankings_and_evidence(tmp_path, monkeypatch):
    root, complete = _seed_root(tmp_path)
    limited_root_result = _seed_root(tmp_path / "limited", "mini_boards", "base")
    # 把 limited 结果搬进同一根目录，便于页面切换选择
    limited_src = limited_root_result[0] / "results" / limited_root_result[1].result_id
    limited_dst = root / "results" / limited_root_result[1].result_id
    import shutil

    shutil.copytree(limited_src, limited_dst)
    monkeypatch.setenv("HETU_QUANT_ROOT", str(root))
    app = AppTest.from_file(str(APP_PATH), default_timeout=15).run()
    app.sidebar.radio[0].set_value("结果与导出").run()
    assert not app.exception
    app.selectbox(key="result_select").set_value(complete.result_id).run()
    assert not app.exception
    text = _text(app)
    assert "行业榜" in text and "主题榜" in text, "两榜必须分开呈现"
    assert "共同基准" in text and "000300.SH" in text
    assert "三年走势/回撤均相对该基准" not in text
    assert "自身走势（起点 100）" in text
    assert "距自身历史高点的回撤" in text
    assert "相对共同基准走势" in text
    assert any("指数点" in item.value and "个观测" in item.value for item in app.caption)
    manifest = json.loads((root / "results" / complete.result_id / "result.json").read_text())
    shown = next(item for item in (json.loads(element.value) for element in app.json)
                 if isinstance(item, dict) and "有效参数" in item)
    assert shown["有效参数"] == manifest["parameters"]
    assert shown["提交参数覆盖项"] == manifest["definition"]["parameters"]
    assert any(item.value == "席位上限 50" for item in app.caption)
    assert any(item.value.startswith("评分权重") and item.value.count("25.00%") == 4 for item in app.caption)
    publication = root / "results" / complete.result_id
    boards = pd.read_parquet(publication / "boards.parquet")
    first_board = boards.loc[(boards["board_kind"] == "industry") & boards["selected"], "board_id"].iloc[0]
    series = pd.read_parquet(publication / "series.parquet")
    board_series = series.loc[series["entity_id"] == first_board].sort_values("date")
    first_charts = app.get("vega_lite_chart")[:3]
    for chart, kind, scale in zip(
        first_charts, ("price_indexed", "drawdown", "relative_bench"), (1, 100, 1), strict=True,
    ):
        displayed = ipc.open_stream(chart.proto.datasets[0].data.data).read_all().to_pandas()
        original = board_series.loc[board_series["series_kind"] == kind]
        assert displayed["date"].tolist() == original["date"].tolist()
        pd.testing.assert_series_equal(
            displayed["value"].reset_index(drop=True), (original["value"] * scale).reset_index(drop=True)
        )
    assert "重复" in text
    assert "入选依据" in text, "无 LLM 也显示完整数值证据摘要"
    assert "观察／待人工判断" in text, "行业人工 Gate 不被网页修改"
    assert "价格收益口径" in text
    assert "缺口" in text
    seat_frames = [
        element.value
        for element in app.dataframe
        if element.value is not None
        and {"code", "rank", "score", "duplicate_count"} <= set(element.value.columns)
    ]
    seats = pd.concat(seat_frames, ignore_index=True)
    assert len(seats) == 50
    dup = seats[seats["code"] == "600901.SH"]
    assert len(dup) == 2 and (dup["duplicate_count"] == 1).all(), (
        "600901.SH 重复股两席保留并标注重复"
    )
    # 受限结果保留受限标识
    app.selectbox(key="result_select").set_value(limited_root_result[1].result_id).run()
    warnings = "\n".join(str(item.value) for item in app.warning)
    assert "受限" in warnings


def test_export_reads_existing_result(tmp_path, monkeypatch):
    root, result = _seed_root(tmp_path)
    store = ExperimentStore(root)
    definition_id = store.save_definition(
        "ranking",
        RankingDefinition(
            as_of=AS_OF,
            cutoff=CUTOFF,
            snapshot_id="snap-any",
            benchmark_id="csi300_price",
            parameters={
                "purpose": "ranking_current",
                # v2 分类门：合成主题核验条目（THM1–THM6 = industrial_theme）
                "category": {
                    "theme_basis": {"audited_boards": SYNTHETIC_THEME_AUDIT}
                },
            },
        ),
    )
    JobService(store).submit(definition_id, "click-1")
    monkeypatch.setenv("HETU_QUANT_ROOT", str(root))
    app = AppTest.from_file(str(APP_PATH), default_timeout=15).run()
    app.sidebar.radio[0].set_value("结果与导出").run()
    app.selectbox(key="result_select").set_value(result.result_id).run()
    app.button(key="export_result").click().run()
    assert not app.exception
    _, payload, name, _ = app.session_state["export_payload"]
    assert name.endswith(".zip")
    assert app.download_button(key="download_zip").label == "下载 ZIP"
    archive = zipfile.ZipFile(io.BytesIO(payload))
    names = set(archive.namelist())
    assert "definition.json" in names
    assert "limitations.json" in names
    for table in ("boards", "slots", "stocks", "metrics", "series", "overlap", "cards"):
        assert f"{table}.csv" in names
    manifest = json.loads(
        (root / "results" / result.result_id / "result.json").read_text(
            encoding="utf-8"
        )
    )
    exported = json.loads(archive.read("limitations.json"))
    assert exported == manifest["limitations"]
    slots_csv = pd.read_csv(io.BytesIO(archive.read("slots.csv")))
    assert len(slots_csv) == 50
    assert len(_jobs(root)) == 1, "导出不能提交新任务"


def test_notebook_reads_same_result(tmp_path, monkeypatch):
    root, result = _seed_root(tmp_path)
    monkeypatch.setenv("HETU_QUANT_ROOT", str(root))
    notebook = json.loads(
        (REPO_QUANT / "notebooks" / "read_result.ipynb").read_text(encoding="utf-8")
    )
    namespace: dict[str, object] = {"__name__": "__main__"}
    for cell in notebook["cells"]:
        if cell["cell_type"] != "code":
            continue
        source = "".join(cell["source"])
        exec(compile(source, "read_result.ipynb", "exec"), namespace)  # noqa: S102
    assert namespace["result"].result_id == result.result_id
    assert namespace["result"].status == "complete"
    slots = namespace["slots"]
    assert len(slots) == 50
    assert namespace["zip_path"].exists()
    archive = zipfile.ZipFile(namespace["zip_path"])
    assert "slots.csv" in archive.namelist()


def test_result_export_is_bound_to_selection(tmp_path, monkeypatch):
    root, first = _seed_zero_seat_root(tmp_path)
    # Preserve the second published artifact's own identifier.
    import shutil

    first_dir = root / "results" / first.result_id
    second_id = "res-synthetic-second"
    second_dir = root / "results" / second_id
    shutil.copytree(first_dir, second_dir)
    manifest_path = second_dir / "result.json"
    manifest = json.loads(manifest_path.read_text())
    manifest["result_id"] = second_id
    manifest["limitations"] = ["synthetic second result limitation"]
    manifest_path.write_text(json.dumps(manifest))
    monkeypatch.setenv("HETU_QUANT_ROOT", str(root))
    app = AppTest.from_file(str(APP_PATH)).run()
    app.sidebar.radio[0].set_value("结果与导出").run()
    app.selectbox(key="result_select").set_value(first.result_id).run()
    app.button(key="export_result").click().run()
    assert "export_payload" in app.session_state
    app.selectbox(key="result_select").set_value(second_id).run()
    assert "export_payload" not in app.session_state
    app.button(key="export_result").click().run()
    selected, payload, _, _ = app.session_state["export_payload"]
    assert selected == second_id
    archive = zipfile.ZipFile(io.BytesIO(payload))
    assert json.loads(archive.read("limitations.json")) == ["synthetic second result limitation"]
    assert _jobs(root) == []


def test_formal_data_root_is_separate_from_the_research_root(tmp_path, monkeypatch):
    research, _ = _seed_root(tmp_path / "research")
    formal = tmp_path / "formal"
    formal.mkdir()
    (formal / "last_success.json").write_text(json.dumps({"cn_a_daily": "2026-11-05T15:00:00+08:00"}))
    monkeypatch.setenv("HETU_QUANT_ROOT", str(research))
    monkeypatch.setenv("HETU_DATA_ROOT", str(formal))

    app = AppTest.from_file(str(APP_PATH)).run()
    app.sidebar.radio[0].set_value("数据").run()
    assert not app.exception
    assert any("2026-11-05T15:00:00+08:00" in str(item.value) for item in app.markdown)
    assert any(str(formal) in str(item.value) for item in app.caption)
    assert _jobs(research) == []
    assert not (formal / "catalog.sqlite").exists()


def _after_close_form(monkeypatch, data_root, research_root):
    monkeypatch.setenv("HETU_DATA_ROOT", str(data_root))
    monkeypatch.setenv("HETU_QUANT_ROOT", str(research_root))
    app = AppTest.from_file(str(APP_PATH), default_timeout=180).run()
    app.sidebar.radio[0].set_value("研究提交").run()
    app.radio(key="research_kind").set_value("盘后研究").run()
    return app


def _displayed_input(app):
    """The fixed input line the page shows before the button is clicked."""
    return next(str(item.value) for item in app.markdown if "本次输入" in str(item.value))


def _after_close_app(monkeypatch, data_root, research_root, *, trade_date=None, snapshot_id=None):
    app = _after_close_form(monkeypatch, data_root, research_root)
    if snapshot_id:
        app.selectbox(key="after_close_source").set_value(snapshot_id)
    if trade_date:
        app.date_input(key="after_close_trade_date").set_value(trade_date)
    # Redraw first so the page lists the fixed input, then click the button it just rendered.
    app.run()
    assert _displayed_input(app)
    app.button(key="after_close_generate").click().run()
    assert not app.exception
    assert not app.error, [item.value for item in app.error]
    return app


def test_after_close_month_end_target_and_changes(tmp_path, monkeypatch):
    from after_close_cases import JAN, make_after_close_source

    store, ref = make_after_close_source(tmp_path / "data", prior=True, rankings=True)
    app = _after_close_app(monkeypatch, store.root, tmp_path / "research", trade_date=JAN,
                           snapshot_id=ref.snapshot_id)
    assert "上次有效信号 2023-12-29" in _text(app)
    frame = next(x.value for x in app.dataframe if "target_weight" in x.value.columns)
    assert frame.code.tolist() == ["VOL_01", "VOL_02"]
    assert frame.target_weight.tolist() == [0.25, 0.75]
    assert "2024-02-01" in _text(app)
    change = next(x.value for x in app.dataframe if "change" in x.value.columns)
    assert set(zip(change.code, change.change, strict=True)) == {
        ("VOL_01", "入选"), ("VOL_02", "保留"), ("VOL_03", "退出")
    }
    assert any("board_id" in element.value.columns for element in app.dataframe)
    _print_after_close_page(app)


def _print_after_close_page(app):
    for node in app.main:
        if node.type in ("subheader", "markdown", "success"):
            print(node.value)
    for table in app.dataframe:
        print(table.value.dropna(axis=1, how="all").to_string(index=False))


ORDINARY_TABLES = ("calendar", "corporate_actions", "daily_bars", "historical_securities",
                    "knowledge_evidence", "market_cap", "security_status", "trading_rules",
                    "boards", "memberships", "index_bars", "theme_library")


def _ordinary_marks():
    """仿普通来源：导入前移除全部样例标记。"""
    return {table: None for table in ORDINARY_TABLES}


def test_previous_filters_nature_before_same_day_selection(tmp_path, monkeypatch):
    import re

    from after_close_cases import JAN, make_after_close_source
    from hetu_quant.after_close import generate_after_close, read_after_close

    marks = _ordinary_marks()
    february = date(2024, 2, 29)
    synthetic_store, synthetic_ref = make_after_close_source(tmp_path / "synthetic", change_close=25)
    ordinary_store, ordinary_ref = make_after_close_source(tmp_path / "ordinary", nature_by_table=marks)
    earlier_store, earlier_ref = make_after_close_source(tmp_path / "earlier", prior=True, nature_by_table=marks)
    current_store, current_ref = make_after_close_source(
        tmp_path / "current", bars_through=february, calendar_through=date(2024, 3, 1), nature_by_table=marks,
    )
    sources = {
        "synthetic": (synthetic_store, synthetic_ref, JAN),
        "ordinary": (ordinary_store, ordinary_ref, JAN),
        "earlier": (earlier_store, earlier_ref, date(2023, 12, 29)),
    }

    def publish(root, order, *, distractors):
        ids = {}
        for name in order:
            store, ref, day = sources[name]
            ids[name] = generate_after_close(store, ref, trade_date=day, output_root=root).result_id
        if distractors:
            # 2 月 1 日纯观察与一份修订都不构成合格上期。
            ids["observation"] = generate_after_close(
                current_store, current_ref, trade_date=date(2024, 2, 1), output_root=root,
            ).result_id
            ids["revision"] = generate_after_close(
                ordinary_store, ordinary_ref, trade_date=JAN, output_root=root, revision_of=ids["ordinary"],
            ).result_id
        return ids

    root = tmp_path / "research"
    ids = publish(root, ("synthetic", "ordinary", "earlier"), distractors=True)
    swapped_root = tmp_path / "swapped"
    swapped_ids = publish(swapped_root, ("ordinary", "synthetic", "earlier"), distractors=True)
    control_root = tmp_path / "control"
    control_ids = publish(control_root, ("synthetic", "ordinary", "earlier"), distractors=False)

    app = _after_close_app(monkeypatch, current_store.root, root, trade_date=february,
                           snapshot_id=current_ref.snapshot_id)
    raw = _saved_after_close(app, root)
    swapped = read_after_close(generate_after_close(current_store, current_ref, trade_date=february,
                                                    output_root=swapped_root))
    control = read_after_close(generate_after_close(current_store, current_ref, trade_date=february,
                                                    output_root=control_root))
    reopened_page = AppTest.from_file(str(APP_PATH)).run()
    reopened_page.sidebar.radio[0].set_value("结果与导出").run()
    reopened_page.selectbox(key="result_select").set_value(raw["result_id"]).run()
    reopened = read_after_close(ExperimentStore(root).get_result(raw["result_id"]))

    assert raw["previous"]["result_id"] == ids["ordinary"] != ids["synthetic"]
    assert swapped["previous"]["result_id"] == swapped_ids["ordinary"] != swapped_ids["synthetic"]
    assert raw["previous"]["origin"] == "saved" and raw["previous"]["result_id"] != ids["earlier"]
    assert raw["previous"]["signal_date"] == str(JAN)
    assert {row["code"]: row["target_weight"] for row in raw["previous"]["targets"]} == {
        "VOL_01": .25, "VOL_02": .75,
    }
    assert {row["code"]: row["target_weight"] for row in raw["target"]["targets"]} == {
        "VOL_01": .25, "VOL_02": .75,
    }
    # 合成上期含 VOL_03；同类筛选后不得出现在上期引用或变化里。
    assert {row["code"] for row in raw["changes"]} == {"VOL_01", "VOL_02"}
    assert {row["prior_code"] for row in raw["changes"]} == {"VOL_01", "VOL_02"}
    assert {row["change"] for row in raw["changes"]} == {"保留"}
    assert {row["prior_weight"] for row in raw["changes"]} == {0.25, 0.75}
    assert all(row["reason"] for row in raw["changes"])
    assert raw["changes"] == control["changes"] == reopened["changes"] == swapped["changes"]
    assert ids["observation"] and ids["revision"]
    assert control["previous"]["result_id"] == control_ids["ordinary"] != ids["synthetic"]
    assert control_ids["ordinary"] != ids["ordinary"]
    shown_nature = re.search(r"性质 (\S+)", _displayed_input(app)).group(1)
    assert shown_nature == raw["data_nature"] == "已发布本地输入"
    assert raw["previous"]["result_id"] in _text(reopened_page)
    print(f"selected={raw['previous']['result_id']} synthetic={ids['synthetic']} "
          f"swapped={swapped['previous']['result_id']} nature={shown_nature} "
          f"changes={[(row['change'], row['code'], row['prior_weight'], row['weight']) for row in raw['changes']]}")


def test_no_new_target_keeps_previous_without_changes(tmp_path, monkeypatch):
    from zipfile import ZipFile

    from after_close_cases import JAN, make_after_close_source
    from hetu_quant.after_close import generate_after_close, read_after_close
    from hetu_quant.reporting import export_result

    january_store, january_ref = make_after_close_source(tmp_path / "january")
    root = tmp_path / "research"
    january = generate_after_close(january_store, january_ref, trade_date=JAN, output_root=root)
    jan_id = january.result_id
    saved = read_after_close(january)
    assert saved["target"]["status"] == "ready"
    assert {row["code"]: row["target_weight"] for row in saved["target"]["targets"]} == {"VOL_01": .25, "VOL_02": .75}

    february = date(2024, 2, 29)
    cases = (
        ("ordinary", date(2024, 2, 1), dict(bars_through=february, calendar_through=date(2024, 3, 1)), "ordinary"),
        ("calendar", february, dict(bars_through=february, calendar_through=date(2024, 3, 1),
                                    calendar_gap=str(february)), "calendar_unknown"),
        ("blocked", february, dict(bars_through=february, calendar_through=date(2024, 3, 1),
                                   missing_cap=True, missing_cap_day=february), "blocked"),
    )
    for name, day, options, expected_status in cases:
        store, ref = make_after_close_source(tmp_path / name, **options)
        app = _after_close_app(monkeypatch, store.root, root, trade_date=day, snapshot_id=ref.snapshot_id)
        result_id = app.session_state["after_close_result"]
        ref_result = ExperimentStore(root).get_result(result_id)
        raw = read_after_close(ref_result)
        original = json.loads((root / "results" / result_id / "result.json").read_text(encoding="utf-8"))
        reopened_page = AppTest.from_file(str(APP_PATH)).run()
        reopened_page.sidebar.radio[0].set_value("结果与导出").run()
        reopened_page.selectbox(key="result_select").set_value(result_id).run()
        reopened = read_after_close(ref_result)
        with ZipFile(export_result(ref_result, tmp_path / f"export-{name}")) as archive:
            zipped = json.loads(archive.read("result.json"))
        displayed_changes = [item.value for item in app.dataframe if "change" in item.value.columns]
        displayed_reopen = [item.value for item in reopened_page.dataframe if "change" in item.value.columns]

        assert raw["target"]["status"] == expected_status, (name, raw["target"]["status"])
        assert raw["signal_date"] is None and raw["previous"]["result_id"] == jan_id
        assert {row["code"]: row["target_weight"] for row in raw["previous"]["targets"]} == {
            "VOL_01": .25, "VOL_02": .75,
        }
        assert raw["changes"] == reopened["changes"] == zipped["changes"] == original["changes"] == []
        assert not displayed_changes and not displayed_reopen
        assert "退出" not in "".join(str(item.value) for item in app.dataframe)
        assert jan_id in _text(app) and jan_id in _text(reopened_page)
        reason = {"ordinary": "今日无新调仓信号", "calendar": "交易日或月末待证",
                  "blocked": "正式目标待证"}[name]
        assert reason in _text(app) and reason in _text(reopened_page)
        print(f"{name}: status={raw['target']['status']} previous={raw['previous']['result_id']} "
              f"changes={raw['changes']} zip={zipped['changes']} "
              f"gaps={[gap['reason'] for gap in raw['target']['gaps']]}")


def test_ready_target_keeps_recompute_first_signal_and_reopen_attribution(tmp_path, monkeypatch):
    from after_close_cases import FEB, JAN, make_after_close_source
    from hetu_quant.after_close import generate_after_close, read_after_close
    from hetu_quant.ui import after_close_page

    # 1) A ready month end with no saved original recomputes at the previous original cutoff.
    prior_store, prior_ref = make_after_close_source(tmp_path / "prior", prior=True)
    recomputed = read_after_close(generate_after_close(prior_store, prior_ref, trade_date=JAN,
                                                      output_root=tmp_path / "recomputed"))
    previous = recomputed["previous"]
    assert recomputed["target"]["status"] == "ready" and recomputed["signal_date"] == str(JAN)
    assert recomputed["rankings"]["status"] == "limited"
    assert previous["origin"] == "recomputed" and previous["result_id"] is None
    assert previous["signal_date"] == "2023-12-29" and previous["source_id"] == prior_ref.snapshot_id
    assert previous["computed_at"] and previous["input"]["id"] == prior_ref.snapshot_id
    assert {(row["code"], row["change"]) for row in recomputed["changes"]} == {
        ("VOL_01", "入选"), ("VOL_02", "保留"), ("VOL_03", "退出"),
    }

    # 2) With the earlier material disabled there is no eligible history: only entries, no reference.
    first_store, first_ref = make_after_close_source(tmp_path / "first")
    first_root = tmp_path / "first-out"
    first = read_after_close(generate_after_close(first_store, first_ref, trade_date=JAN, output_root=first_root))
    assert first["target"]["status"] == "ready" and first["previous"] is None and first["previous_gap"]
    assert {row["change"] for row in first["changes"]} == {"入选"}
    assert all(row["prior_code"] is None and row["prior_weight"] is None for row in first["changes"])
    page = _after_close_app(monkeypatch, first_store.root, first_root, trade_date=JAN,
                            snapshot_id=first_ref.snapshot_id)
    assert "首次可证信号" in _text(page)
    assert not [item for item in page.dataframe if "change" in item.value.columns
                and (item.value.change == "退出").any()]

    # 3) An ordinary day keeps the saved original, and later eligible publications never reselect it.
    root = tmp_path / "reopen"
    saved_january = generate_after_close(prior_store, prior_ref, trade_date=JAN, output_root=root)
    later_store, later_ref = make_after_close_source(tmp_path / "later", prior=True, bars_through=FEB)
    february_id = generate_after_close(later_store, later_ref, trade_date=FEB, output_root=root).result_id
    frozen = read_after_close(ExperimentStore(root).get_result(february_id))
    assert frozen["target"]["status"] == "ordinary" and frozen["signal_date"] is None
    assert frozen["previous"]["result_id"] == saved_january.result_id
    assert frozen["previous"]["origin"] == "saved" and frozen["previous"]["data_nature"] == "离线合成样例"
    assert {row["code"]: row["target_weight"] for row in frozen["previous"]["targets"]} == {
        "VOL_01": .25, "VOL_02": .75,
    }
    assert frozen["changes"] == []
    generate_after_close(prior_store, prior_ref, trade_date=JAN, output_root=root)
    generate_after_close(later_store, later_ref, trade_date=FEB, output_root=root)

    def no_calculation(*args, **kwargs):
        raise AssertionError("opening a result must not recalculate it")

    monkeypatch.setattr(after_close_page, "generate_after_close", no_calculation)
    monkeypatch.setenv("HETU_QUANT_ROOT", str(root))
    monkeypatch.setenv("HETU_DATA_ROOT", str(later_store.root))
    reopened = read_after_close(ExperimentStore(root).get_result(february_id))
    assert reopened["previous"] == frozen["previous"] and reopened["changes"] == frozen["changes"]
    reopened_page = AppTest.from_file(str(APP_PATH), default_timeout=180).run()
    reopened_page.sidebar.radio[0].set_value("结果与导出").run()
    reopened_page.selectbox(key="result_select").set_value(february_id).run()
    assert saved_january.result_id in _text(reopened_page)
    assert "今日无新调仓信号" in _text(reopened_page)
    assert not [item for item in reopened_page.dataframe if "change" in item.value.columns]
    print(f"recomputed={previous['signal_date']} first_signal_gap={first['previous_gap']} "
          f"reopen_previous={reopened['previous']['result_id']}")


def test_after_close_daily_version_view_accept_and_cancel(tmp_path, monkeypatch):
    from hetu_data import DataStore as DailyStore
    from hetu_data.daily_store import initialize_daily, publish_batch

    from hetu_quant.after_close import read_after_close

    root = tmp_path / "research"
    daily_root = tmp_path / "days"
    daily_root.mkdir()
    products = {
        name: {"fee_class": "free", "permission": {"status": "declared_free", "allowed_uses": uses}}
        for name, uses in (("calendar", ["daily_archive", "low_volatility_preparation"]),
                           ("bars", ["daily_archive"]))
    }
    (daily_root / "data-products.json").write_text(json.dumps({"products": products}))
    daily = DailyStore(daily_root)
    initialize_daily(daily)
    day = date(2024, 1, 30)
    records = [dict(table="calendar", source="synthetic", values=dict(
        product_id="calendar", date=str(point), available_at="2024-01-29T12:00:00+08:00", is_trading_day=True,
    )) for point in (day, date(2024, 1, 31))]
    records.append(dict(table="daily_bars", source="synthetic", values=dict(
        product_id="bars", date=str(day), code="A.SH", close_raw=10, amount_cny=100,
        available_at="2024-01-30T14:59:00+08:00",
    )))
    publish_batch(daily, operation_id="first", records=records, originals=(), coverage=())
    first = pin_daily(daily).sequence
    counts = lambda: len(ExperimentStore(root).list_results())  # noqa: E731

    def publish_next(name, code):
        publish_batch(daily, operation_id=name, records=[dict(
            table="daily_bars", source="synthetic", values=dict(
                product_id="bars", date=str(day), code=code, close_raw=10, amount_cny=100,
                available_at="2024-01-30T14:59:00+08:00",
            ),
        )], originals=(), coverage=())
        return pin_daily(daily).sequence

    app = _after_close_form(monkeypatch, daily_root, root)
    app.selectbox(key="after_close_source").set_value("按日数据")
    app.date_input(key="after_close_trade_date").set_value(day)
    app.run()
    assert f"日库序号 {first}" in _displayed_input(app)
    before = counts()

    # Viewing a newer background version publishes nothing and shows both identities side by side.
    second = publish_next("second", "B.SH")
    app.run()
    assert counts() == before
    shown = "".join(str(item.value) for item in app.warning) + _text(app)
    assert f"原序号 {first}" in shown and f"新序号 {second}" in shown and "根 " in shown
    assert f"日库序号 {first}" in _displayed_input(app)

    # Cancelling keeps the displayed version and publishes nothing.
    app.button(key="after_close_daily_keep").click().run()
    assert counts() == before
    assert f"日库序号 {first}" in _displayed_input(app)
    app.button(key="after_close_generate").click().run()
    assert not app.exception and not app.error
    kept = read_after_close(ExperimentStore(root).get_result(app.session_state["after_close_result"]))
    assert kept["source"]["sequence"] == first
    before = counts()

    # Confirming only updates the draft; a new displayed-input click is required.
    third = publish_next("third", "C.SH")
    app.run()
    assert counts() == before and f"新序号 {third}" in "".join(str(item.value) for item in app.warning)
    app.button(key="after_close_daily_switch").click().run()
    assert counts() == before
    assert f"日库序号 {third}" in _displayed_input(app)
    app.button(key="after_close_generate").click().run()
    assert not app.exception and not app.error
    switched = read_after_close(ExperimentStore(root).get_result(app.session_state["after_close_result"]))
    assert switched["source"]["sequence"] == third
    before = counts()

    # An unusable displayed version is refused, never silently replaced by another sequence.
    (daily_root / "catalog.sqlite").unlink()
    app.button(key="after_close_generate").click().run()
    assert not app.exception
    assert any("已不可用" in item.value for item in app.warning)
    assert counts() == before
    print(f"view/cancel/confirm published 0; kept={first} switched={third}")


def test_after_close_reports_a_disappeared_source_instead_of_failing(tmp_path, monkeypatch):
    import shutil

    from after_close_cases import JAN, make_after_close_source

    store, ref = make_after_close_source(tmp_path / "data")
    root = tmp_path / "research"
    app = _after_close_form(monkeypatch, store.root, root)
    app.selectbox(key="after_close_source").set_value(ref.snapshot_id)
    app.date_input(key="after_close_trade_date").set_value(JAN)
    app.run()
    assert ref.snapshot_id in _displayed_input(app)
    shutil.rmtree(store.root / "snapshots" / ref.snapshot_id)
    app.run()
    assert not app.exception
    assert any("已不可用" in item.value for item in app.warning)
    assert not any(button.key == "after_close_generate" for button in app.button)
    assert len(ExperimentStore(root).list_results()) == 0
    print("disappeared source reported as a named re-selection state")


def test_after_close_daily_version_offer_shows_affected_inputs_and_reopens(tmp_path, monkeypatch):
    from hetu_data import DataStore as DailyStore
    from hetu_data.daily_store import initialize_daily, publish_batch

    root = tmp_path / "research"
    daily_root = tmp_path / "days"
    daily_root.mkdir()
    products = {
        name: {"fee_class": "free", "permission": {"status": "declared_free", "allowed_uses": uses}}
        for name, uses in (("calendar", ["daily_archive", "low_volatility_preparation"]),
                           ("bars", ["daily_archive"]))
    }
    (daily_root / "data-products.json").write_text(json.dumps({"products": products}))
    daily = DailyStore(daily_root)
    initialize_daily(daily)
    day = date(2024, 1, 30)
    records = [dict(table="calendar", source="synthetic", values=dict(
        product_id="calendar", date=str(point), available_at="2024-01-29T12:00:00+08:00", is_trading_day=True,
    )) for point in (day, date(2024, 1, 31))]
    records.append(dict(table="daily_bars", source="synthetic", values=dict(
        product_id="bars", date=str(day), code="A.SH", close_raw=10, amount_cny=100,
        available_at="2024-01-30T14:59:00+08:00",
    )))
    publish_batch(daily, operation_id="first", records=records, originals=(), coverage=())
    first = pin_daily(daily).sequence
    counts = lambda: len(ExperimentStore(root).list_results())  # noqa: E731

    app = _after_close_form(monkeypatch, daily_root, root)
    app.selectbox(key="after_close_source").set_value("按日数据")
    app.date_input(key="after_close_trade_date").set_value(day)
    app.run()
    before = counts()
    publish_batch(daily, operation_id="second", records=[dict(
        table="daily_bars", source="synthetic", values=dict(
            product_id="bars", date=str(day), code="B.SH", close_raw=11, amount_cny=200,
            available_at="2024-01-30T14:59:00+08:00",
        ),
    )], originals=(), coverage=())
    second = pin_daily(daily).sequence
    app.run()
    assert counts() == before
    offer = "".join(str(item.value) for item in app.warning)
    assert f"原序号 {first}" in offer and f"新序号 {second}" in offer and "根 " in offer
    assert "受影响证券 B.SH" in offer and f"受影响日期 {day}" in offer
    assert "必要字段" in offer and "close_raw" in offer and "amount_cny" in offer
    assert "覆盖" in offer and "待处理" in offer

    # Keeping the original version is reversible: the offer can be reopened.
    app.button(key="after_close_daily_keep").click().run()
    assert counts() == before
    assert not any("版本对比" in str(item.value) for item in app.warning)
    app.button(key="after_close_daily_reopen").click().run()
    assert counts() == before
    assert any("版本对比" in str(item.value) for item in app.warning)
    assert f"日库序号 {first}" in _displayed_input(app)
    app.button(key="after_close_daily_switch").click().run()
    assert counts() == before
    assert f"日库序号 {second}" in _displayed_input(app)
    app.button(key="after_close_generate").click().run()
    assert not app.exception and not app.error
    assert counts() == before + 1
    print(f"offer shows affected securities/dates/fields and coverage; reopen works; kept={first} switched={second}")


def test_daily_version_impact_hides_restricted_rows(tmp_path, monkeypatch):
    from hetu_data import DataStore as DailyStore
    from hetu_data.daily_store import initialize_daily, publish_batch

    root = tmp_path / "research"
    daily_root = tmp_path / "days"
    daily_root.mkdir()
    products = {
        name: {"fee_class": "free", "permission": {"status": "declared_free", "allowed_uses": uses}}
        for name, uses in (("calendar", ["daily_archive", "low_volatility_preparation"]),
                           ("bars", ["daily_archive"]),
                           ("locked", ["ranking_historical"]))
    }
    (daily_root / "data-products.json").write_text(json.dumps({"products": products}))
    daily = DailyStore(daily_root)
    initialize_daily(daily)
    day = date(2024, 1, 30)
    records = [dict(table="calendar", source="synthetic", values=dict(
        product_id="calendar", date=str(point), available_at="2024-01-29T12:00:00+08:00", is_trading_day=True,
    )) for point in (day, date(2024, 1, 31))]
    records.append(dict(table="daily_bars", source="synthetic", values=dict(
        product_id="bars", date=str(day), code="A.SH", close_raw=10, amount_cny=100,
        available_at="2024-01-30T14:59:00+08:00",
    )))
    publish_batch(daily, operation_id="first", records=records, originals=(), coverage=())
    first = pin_daily(daily).sequence
    counts = lambda: len(ExperimentStore(root).list_results())  # noqa: E731

    app = _after_close_form(monkeypatch, daily_root, root)
    app.selectbox(key="after_close_source").set_value("按日数据")
    app.date_input(key="after_close_trade_date").set_value(day)
    app.run()
    before = counts()
    publish_batch(daily, operation_id="second", records=[
        dict(table="daily_bars", source="synthetic", values=dict(
            product_id="bars", date=str(day), code="B.SH", close_raw=11, amount_cny=200,
            available_at="2024-01-30T14:59:00+08:00")),
        dict(table="daily_bars", source="locked", values=dict(
            product_id="locked", date="2024-01-29", code="SECRET.SH", close_raw=1, open_raw=1, high_raw=1,
            low_raw=1, volume_shares=7, amount_cny=3, available_at="2024-01-29T14:59:00+08:00")),
    ], originals=(), coverage=())
    second = pin_daily(daily).sequence
    app.run()
    assert counts() == before
    offer = "".join(str(item.value) for item in app.warning)
    # Permitted affected inputs keep their per-input coverage detail.
    assert f"原序号 {first}" in offer and f"新序号 {second}" in offer
    assert "B.SH" in offer and f"{day}" in offer and "close_raw" in offer and "amount_cny" in offer
    assert "受限输入存在" in offer
    # A restricted newer row contributes nothing identifying.
    for leaked in ("SECRET", "2024-01-29", "open_raw", "high_raw", "low_raw", "volume_shares", "locked"):
        assert leaked not in offer, leaked
    print(f"restricted newer row hidden; permitted detail kept; kept={first} switched={second}")


def test_daily_version_impact_projects_each_granted_field(tmp_path, monkeypatch):
    from hetu_data import DataStore as DailyStore
    from hetu_data.daily_store import initialize_daily, publish_batch

    root = tmp_path / "research"
    daily_root = tmp_path / "days"
    daily_root.mkdir()
    products = {
        name: {"fee_class": "free", "permission": dict({"status": "declared_free", "allowed_uses": uses}, **extra)}
        for name, uses, extra in (
            ("calendar", ["daily_archive", "low_volatility_preparation"], {}),
            ("bars", ["daily_archive", "low_volatility_preparation"], {}),
            ("partial", ["daily_archive", "low_volatility_preparation"],
             {"allowed_fields": ["code", "date", "close_raw"]}),
            ("nocode", ["daily_archive", "low_volatility_preparation"],
             {"allowed_fields": ["close_raw", "amount_cny", "volume_shares"]}),
        )
    }
    (daily_root / "data-products.json").write_text(json.dumps({"products": products}))
    daily = DailyStore(daily_root)
    initialize_daily(daily)
    day = date(2024, 1, 30)
    records = [dict(table="calendar", source="synthetic", values=dict(
        product_id="calendar", date=str(point), available_at="2024-01-29T12:00:00+08:00", is_trading_day=True,
    )) for point in (day, date(2024, 1, 31))]
    records.append(dict(table="daily_bars", source="synthetic", values=dict(
        product_id="bars", date=str(day), code="A.SH", close_raw=10, amount_cny=100,
        available_at="2024-01-30T14:59:00+08:00",
    )))
    publish_batch(daily, operation_id="first", records=records, originals=(), coverage=())
    first = pin_daily(daily).sequence
    counts = lambda: len(ExperimentStore(root).list_results())  # noqa: E731

    app = _after_close_form(monkeypatch, daily_root, root)
    app.selectbox(key="after_close_source").set_value("按日数据")
    app.date_input(key="after_close_trade_date").set_value(day)
    app.run()
    before = counts()
    publish_batch(daily, operation_id="second", records=[
        dict(table="daily_bars", source="bars", values=dict(
            product_id="bars", date=str(day), code="FULL.SH", close_raw=11, amount_cny=200, volume_shares=5,
            available_at="2024-01-30T14:59:00+08:00")),
        dict(table="daily_bars", source="partial", values=dict(
            product_id="partial", date=str(day), code="PARTIAL.SH", close_raw=12, amount_cny=300,
            volume_shares=6, available_at="2024-01-30T14:59:00+08:00")),
        dict(table="daily_bars", source="nocode", values=dict(
            product_id="nocode", date="2024-01-29", code="NOCODE.SH", close_raw=13, amount_cny=400,
            volume_shares=7, available_at="2024-01-29T14:59:00+08:00")),
    ], originals=(), coverage=())
    second = pin_daily(daily).sequence
    app.run()
    assert counts() == before
    offer = "".join(str(item.value) for item in app.warning)
    # (c) a fully permitted row still shows its details.
    assert "FULL.SH" in offer and "close_raw" in offer and "amount_cny" in offer and "volume_shares" in offer
    # (a) a partial grant shows only the granted field names.
    assert "PARTIAL.SH" in offer
    detail = offer.split("受影响输入明细", 1)[1]
    partial_entry = next(entry for entry in detail.split("；") if "PARTIAL.SH" in entry)
    assert "close_raw" in partial_entry
    assert "amount_cny" not in partial_entry and "volume_shares" not in partial_entry
    # (b) a row without a granted code/date is non-identifying restricted input.
    assert "受限输入存在 1 项" in offer
    for leaked in ("NOCODE", "2024-01-29"):
        assert leaked not in offer, leaked
    print(f"field-level projection holds; kept={first} switched={second}")


def test_daily_version_impact_caps_the_detail_list(tmp_path, monkeypatch):
    from hetu_data import DataStore as DailyStore
    from hetu_data.daily_store import initialize_daily, publish_batch

    root = tmp_path / "research"
    daily_root = tmp_path / "days"
    daily_root.mkdir()
    products = {
        name: {"fee_class": "free", "permission": {"status": "declared_free", "allowed_uses": uses}}
        for name, uses in (("calendar", ["daily_archive", "low_volatility_preparation"]),
                           ("bars", ["daily_archive", "low_volatility_preparation"]))
    }
    (daily_root / "data-products.json").write_text(json.dumps({"products": products}))
    daily = DailyStore(daily_root)
    initialize_daily(daily)
    day = date(2024, 1, 30)
    records = [dict(table="calendar", source="synthetic", values=dict(
        product_id="calendar", date=str(point), available_at="2024-01-29T12:00:00+08:00", is_trading_day=True,
    )) for point in (day, date(2024, 1, 31))]
    records.append(dict(table="daily_bars", source="synthetic", values=dict(
        product_id="bars", date=str(day), code="A.SH", close_raw=10, amount_cny=100,
        available_at="2024-01-30T14:59:00+08:00",
    )))
    publish_batch(daily, operation_id="first", records=records, originals=(), coverage=())
    counts = lambda: len(ExperimentStore(root).list_results())  # noqa: E731
    app = _after_close_form(monkeypatch, daily_root, root)
    app.selectbox(key="after_close_source").set_value("按日数据")
    app.date_input(key="after_close_trade_date").set_value(day)
    app.run()
    before = counts()
    publish_batch(daily, operation_id="second", records=[
        dict(table="daily_bars", source="synthetic", values=dict(
            product_id="bars", date=str(day), code=f"BULK_{index:02d}.SH", close_raw=11, amount_cny=200,
            available_at="2024-01-30T14:59:00+08:00")) for index in range(14)
    ], originals=(), coverage=())
    app.run()
    assert counts() == before
    offer = "".join(str(item.value) for item in app.warning)
    detail = offer.split("受影响输入明细", 1)[1]
    assert "另有 4 项" in detail
    assert "BULK_00.SH" in detail and "BULK_09.SH" in detail
    assert "BULK_10.SH" not in detail and "BULK_13.SH" not in detail
    print("detail list capped with a non-identifying overflow count")


def _shown_fields(line):
    import re

    return dict(root=re.search(r"来源根 (\S+)", line).group(1),
                nature=re.search(r"性质 (\S+)", line).group(1),
                day=re.search(r"请求日 (\S+)", line).group(1))


def test_after_close_click_requires_displayed_input(tmp_path, monkeypatch):
    import shutil

    from hetu_data import DataStore as DailyStore
    from hetu_data.daily_store import initialize_daily, publish_batch

    from after_close_cases import FEB, JAN, make_after_close_source
    from hetu_quant.after_close import read_after_close

    store, ref = make_after_close_source(tmp_path / "data", bars_through=FEB)
    other, other_ref = make_after_close_source(tmp_path / "other", bars_through=FEB)
    _, third_ref = make_after_close_source(tmp_path / "other", bars_through=FEB, change_close=25)
    assert other_ref.snapshot_id != third_ref.snapshot_id
    root = tmp_path / "research"
    counts = lambda: len(ExperimentStore(root).list_results())  # noqa: E731

    # ---- generation: redraw, read the fixed input, then click the button it just rendered.
    app = _after_close_form(monkeypatch, store.root, root)
    app.selectbox(key="after_close_source").set_value(ref.snapshot_id)
    app.date_input(key="after_close_trade_date").set_value(JAN)
    app.run()
    displayed_input = _displayed_input(app)
    assert str(store.root) in displayed_input and f"快照号 {ref.snapshot_id}" in displayed_input
    assert f"请求日 {JAN}" in displayed_input and "性质 " in displayed_input
    before = counts()
    app.button(key="after_close_generate").click().run()
    assert not app.exception and not app.error
    confirmed_delta = counts() - before
    original_id = app.session_state["after_close_result"]
    saved = read_after_close(ExperimentStore(root).get_result(original_id))
    published = json.loads((root / "results" / original_id / "result.json").read_text(encoding="utf-8"))
    saved_input = dict(root=saved["source"]["root"], nature=saved["data_nature"], day=saved["trade_date"])
    assert published["source"]["id"] == ref.snapshot_id and published["trade_date"] == str(JAN)
    assert saved_input == _shown_fields(displayed_input) and saved_input["nature"] == published["data_nature"]
    assert saved["revision_of"] is None
    app.run()
    assert counts() - before == confirmed_delta == 1

    # ---- an unconfirmed click on a changed date publishes nothing now or on the next refresh.
    app.date_input(key="after_close_trade_date").set_value(FEB)
    app.button(key="after_close_generate").click().run()
    assert not app.exception
    assert any("本次未发布" in item.value for item in app.error)
    unconfirmed_delta = counts() - before - confirmed_delta
    app.run()
    refresh_delta = counts() - before - confirmed_delta
    assert (unconfirmed_delta, refresh_delta) == (0, 0)
    assert _shown_fields(_displayed_input(app))["day"] == str(FEB)
    app.button(key="after_close_generate").click().run()
    assert not app.exception and not app.error
    assert counts() - before - confirmed_delta == 1
    confirmed_delta += 1

    # ---- save-as-revision: redraw after choosing the follow-up source, then click.
    published_dir = root / "results" / original_id
    original_bytes = {str(path.relative_to(published_dir)): path.read_bytes()
                      for path in published_dir.rglob("*") if path.is_file()}
    monkeypatch.setenv("HETU_DATA_ROOT", str(other.root))
    page = AppTest.from_file(str(APP_PATH)).run()
    page.sidebar.radio[0].set_value("结果与导出").run()
    page.selectbox(key="result_select").set_value(original_id).run()
    page.selectbox(key="after_close_followup_source").set_value(other_ref.snapshot_id)
    page.run()
    revision_input = next(str(item.value) for item in page.markdown if "本次输入" in str(item.value))
    assert other_ref.snapshot_id in revision_input and f"修订原号 {original_id}" in revision_input
    assert f"原日 {JAN}" in revision_input
    page.button(key="after_close_revise").click().run()
    assert not page.exception and not page.error
    revision_id = page.selectbox(key="result_select").value
    revision = read_after_close(ExperimentStore(root).get_result(revision_id))
    assert revision["revision_of"] == original_id and revision["trade_date"] == str(JAN)
    assert revision["source"]["id"] == other_ref.snapshot_id
    assert {name: path.read_bytes() for name, path in
            ((str(item.relative_to(published_dir)), item) for item in published_dir.rglob("*") if item.is_file())
            } == original_bytes
    page.run()
    assert page.selectbox(key="result_select").value == revision_id

    # ---- an unconfirmed revision click that only changes the source publishes nothing.
    page.selectbox(key="result_select").set_value(original_id).run()
    page.selectbox(key="after_close_followup_source").set_value(other_ref.snapshot_id)
    page.run()
    assert other_ref.snapshot_id in next(str(item.value) for item in page.markdown if "本次输入" in str(item.value))
    before_revision = counts()
    page.selectbox(key="after_close_followup_source").set_value(third_ref.snapshot_id)
    page.button(key="after_close_revise").click().run()
    assert not page.exception
    assert any("本次未发布" in item.value for item in page.error)
    page.run()
    assert counts() - before_revision == 0

    # ---- a background newer daily version never replaces the version the click was displayed with.
    daily_root = tmp_path / "days"
    daily_root.mkdir()
    products = {
        name: {"fee_class": "free", "permission": {"status": "declared_free", "allowed_uses": uses}}
        for name, uses in (("calendar", ["daily_archive", "low_volatility_preparation"]),
                           ("bars", ["daily_archive"]))
    }
    (daily_root / "data-products.json").write_text(json.dumps({"products": products}))
    daily = DailyStore(daily_root)
    initialize_daily(daily)
    day = date(2024, 1, 30)
    records = [dict(table="calendar", source="synthetic", values=dict(
        product_id="calendar", date=str(point), available_at="2024-01-29T12:00:00+08:00", is_trading_day=True,
    )) for point in (day, date(2024, 1, 31))]
    records.append(dict(table="daily_bars", source="synthetic", values=dict(
        product_id="bars", date=str(day), code="A.SH", close_raw=10, amount_cny=100,
        available_at="2024-01-30T14:59:00+08:00",
    )))
    publish_batch(daily, operation_id="first", records=records, originals=(), coverage=())
    shown_sequence = pin_daily(daily).sequence
    daily_app = _after_close_form(monkeypatch, daily_root, root)
    daily_app.selectbox(key="after_close_source").set_value("按日数据")
    daily_app.date_input(key="after_close_trade_date").set_value(day)
    daily_app.run()
    assert f"日库序号 {shown_sequence}" in _displayed_input(daily_app)
    before_daily = counts()
    publish_batch(daily, operation_id="second", records=[dict(
        table="daily_bars", source="synthetic", values=dict(
            product_id="bars", date=str(day), code="A.SH", close_raw=11, amount_cny=100,
            available_at="2024-01-30T14:59:00+08:00",
        ),
    )], originals=(), coverage=())
    assert pin_daily(daily).sequence > shown_sequence
    daily_app.button(key="after_close_generate").click().run()
    assert not daily_app.exception and not daily_app.error
    daily_saved = read_after_close(ExperimentStore(root).get_result(
        daily_app.session_state["after_close_result"]))
    assert daily_saved["source"]["sequence"] == shown_sequence
    switch_delta = counts() - before_daily - 1
    daily_app.run()
    # A redraw keeps the displayed version and offers the newer one side by side; it publishes nothing.
    assert f"日库序号 {shown_sequence}" in _displayed_input(daily_app)
    offer = "".join(str(item.value) for item in daily_app.warning)
    assert f"原序号 {shown_sequence}" in offer and f"新序号 {pin_daily(daily).sequence}" in offer
    switch_delta += counts() - before_daily - 1
    assert switch_delta == 0

    # ---- an unusable displayed version is refused, never silently replaced by another source.
    broken = _after_close_form(monkeypatch, other.root, root)
    broken.selectbox(key="after_close_source").set_value(other_ref.snapshot_id)
    broken.date_input(key="after_close_trade_date").set_value(JAN)
    broken.run()
    assert other_ref.snapshot_id in _displayed_input(broken)
    shutil.rmtree(other.root / "snapshots" / other_ref.snapshot_id)
    before_broken = counts()
    broken.button(key="after_close_generate").click().run()
    assert not broken.exception
    # The displayed version is gone: the page refuses it by name instead of silently using another source.
    assert any("已不可用" in item.value for item in broken.warning)
    assert counts() - before_broken == 0
    print(f"confirmed={confirmed_delta} unconfirmed={unconfirmed_delta} refresh={refresh_delta} "
          f"switch={switch_delta} daily_sequence={shown_sequence} revision={revision_id} of {original_id}")



def test_after_close_ordinary_day_previous_target(tmp_path, monkeypatch):
    from after_close_cases import FEB, make_after_close_source

    store, ref = make_after_close_source(tmp_path / "data", bars_through=FEB, rankings=True)
    app = _after_close_app(monkeypatch, store.root, tmp_path / "research", trade_date=FEB,
                           snapshot_id=ref.snapshot_id)
    assert "今日无新调仓信号" in _text(app)
    assert "上次有效信号 2024-01-31 · 本次按当时事实回算" in _text(app)
    frame = next(x.value for x in app.dataframe if "target_weight" in x.value.columns)
    assert frame.code.tolist() == ["VOL_01", "VOL_02"]
    assert frame.target_weight.tolist() == [0.25, 0.75]
    _print_after_close_page(app)
    other, no_pool = make_after_close_source(tmp_path / "limited", bars_through=FEB, no_pool=True)
    limited = _after_close_app(monkeypatch, other.root, tmp_path / "limited-results", trade_date=FEB,
                               snapshot_id=no_pool.snapshot_id)
    assert "尚无合格历史信号" in _text(limited)


def test_after_close_reopens_saved_result(tmp_path, monkeypatch):
    from after_close_cases import FEB, JAN, make_after_close_source
    from hetu_quant import after_close
    from hetu_quant.ui import after_close_page

    root, rank = _seed_root(tmp_path / "ranking")
    store, ref = make_after_close_source(tmp_path / "data", rankings=True)
    _after_close_app(monkeypatch, store.root, root, trade_date=JAN, snapshot_id=ref.snapshot_id)
    close_id = next(item for item in ExperimentStore(root).list_results() if item != rank.result_id)
    assert "新调仓信号" in _text(_after_close_app(monkeypatch, store.root, root, trade_date=JAN,
                                                    snapshot_id=ref.snapshot_id))
    late = _after_close_app(monkeypatch, store.root, root, trade_date=FEB, snapshot_id=ref.snapshot_id)
    assert _saved_after_close(late, root)["previous"]["result_id"] == close_id
    assert "请求日行情未到，当前观察保留原截止日 2024-01-31" in _text(late)
    late.button(key="after_close_open_earlier").click().run()
    assert not late.exception and "请求交易日 2024-01-31" in _text(late)
    frozen = after_close.read_after_close(ExperimentStore(root).get_result(close_id))
    assert frozen["source"]["root"] == str(store.root)
    assert not list((store.root / "results").glob("*/result.json"))

    def no_calculation(*args, **kwargs):
        raise AssertionError("opening a result must not recalculate it")

    monkeypatch.setattr(after_close_page, "generate_after_close", no_calculation)
    reopened = AppTest.from_file(str(APP_PATH)).run()
    reopened.sidebar.radio[0].set_value("结果与导出").run()
    reopened.selectbox(key="result_select").set_value(close_id).run()
    assert "新调仓信号 2024-01-31" in _text(reopened)
    reopened.button(key="export_result").click().run()
    selected, payload, _, _ = reopened.session_state["export_payload"]
    assert selected == close_id
    archive = zipfile.ZipFile(io.BytesIO(payload))
    assert json.loads(archive.read("result.json")) == frozen
    reopened.selectbox(key="result_select").set_value(rank.result_id).run()
    assert not reopened.exception
    if reopened.selectbox:
        assert all(close_id not in widget.options for widget in reopened.selectbox if widget.key == "diff_select")
    reopened.button(key="export_result").click().run()
    selected, payload, _, _ = reopened.session_state["export_payload"]
    assert selected == rank.result_id and "boards.csv" in zipfile.ZipFile(io.BytesIO(payload)).namelist()


def test_after_close_observation_and_rankings(tmp_path):
    from after_close_cases import JAN, make_after_close_source
    from hetu_quant.after_close import _read_observations

    store, ref = make_after_close_source(tmp_path / "data", rankings=True)
    prepared = _read_observations(store, ref, trade_date=JAN, staging=tmp_path / "nested")
    expected = run_ranking(RankingDefinition(
        as_of=datetime(2024, 1, 31, 23, 59, 59, 999999, tzinfo=CN), cutoff=JAN,
        snapshot_id=ref.snapshot_id, benchmark_id="csi300_price", parameters={"purpose": "ranking_historical"},
    ), ref, tmp_path / "direct")
    boards = pd.read_parquet(tmp_path / "direct/results" / expected.result_id / "boards.parquet")
    actual = pd.DataFrame(prepared["rankings"]["boards"])
    assert set(actual.board_kind) == {"industry", "theme"}
    expected_projection = ["board_kind", "board_id", "rank", "score", "eligible_members", "selected"]
    pd.testing.assert_frame_equal(actual[expected_projection], boards[expected_projection], check_dtype=False)
    assert prepared["actual_cutoff"] == "2024-01-31"
    assert prepared["coverage"]["count"] == 20 and prepared["coverage"]["pool_size"] is None


def test_after_close_shows_observations_with_partial_inputs(tmp_path):
    from after_close_cases import FEB, make_after_close_source
    from hetu_quant.after_close import _read_observations

    store, ref = make_after_close_source(tmp_path / "data", no_pool=True)
    result = _read_observations(store, ref, trade_date=FEB, staging=tmp_path / "out")
    assert result["coverage"]["count"] == 0 and result["actual_cutoff"] == "2024-01-31"
    assert len(result["observations"]) == 20
    assert result["rankings"]["status"] == "limited"
    assert result["coverage"]["pool_size"] is None
    assert any("请求日行情未到" in row["reason"] for row in result["observation_gaps"])


def test_after_close_publication_is_atomic(tmp_path, monkeypatch):
    import pytest

    from after_close_cases import JAN, make_after_close_source
    from hetu_quant import after_close

    store, ref = make_after_close_source(tmp_path / "data", rankings=True)
    output = tmp_path / "results-root"
    before = ExperimentStore(output).list_results()
    with monkeypatch.context() as patch:
        def fail(path, _value):
            assert list((path.parent / "ranking" / "results").glob("*/result.json"))
            raise OSError("simulated publication failure")

        patch.setattr(after_close, "_publish_json", fail)
        with pytest.raises(OSError, match="simulated publication failure"):
            after_close.generate_after_close(store, ref, trade_date=JAN, output_root=output)
    assert list((output / "results").iterdir()) == []
    assert ExperimentStore(output).list_results() == before
    first = after_close.generate_after_close(store, ref, trade_date=JAN, output_root=output)
    second = after_close.generate_after_close(store, ref, trade_date=JAN, output_root=output)
    assert first.result_id != second.result_id
    assert after_close.read_after_close(first)["signal_date"] == str(JAN)


def test_after_close_original_revision_and_follow_up(tmp_path, monkeypatch):
    from after_close_cases import JAN, make_after_close_source
    from hetu_quant.after_close import read_after_close

    store, original_source = make_after_close_source(tmp_path / "input")
    root = tmp_path / "research"
    app = _after_close_app(monkeypatch, store.root, root, trade_date=JAN, snapshot_id=original_source.snapshot_id)
    original_id = app.session_state["after_close_result"]
    published = root / "results" / original_id
    original_bytes = {str(path.relative_to(published)): path.read_bytes()
                      for path in published.rglob("*") if path.is_file()}
    _, corrected = make_after_close_source(tmp_path / "input", correction_only=True)
    app = AppTest.from_file(str(APP_PATH)).run()
    app.sidebar.radio[0].set_value("结果与导出").run()
    app.selectbox(key="result_select").set_value(original_id).run()
    app.selectbox(key="after_close_followup_source").set_value(corrected.snapshot_id).run()
    app.button(key="after_close_revise").click().run()
    assert not app.exception and not app.error
    revision_id = app.selectbox(key="result_select").value
    assert revision_id != original_id
    revision = read_after_close(ExperimentStore(root).get_result(revision_id))
    assert revision["revision_of"] == original_id
    assert any(row["code"] == "VOL_01" and row["field"] == "close_raw" for row in revision["revision_changes"])
    reopened = AppTest.from_file(str(APP_PATH)).run()
    reopened.sidebar.radio[0].set_value("结果与导出").run()
    reopened.selectbox(key="result_select").set_value(original_id).run()
    assert "新调仓信号 2024-01-31" in _text(reopened)
    assert all((published / name).read_bytes() == raw for name, raw in original_bytes.items())
    print(f"original={original_id} revision={revision_id} original_bytes_match=True")


def _saved_after_close(app, root):
    from hetu_quant.after_close import read_after_close

    return read_after_close(ExperimentStore(root).get_result(app.session_state["after_close_result"]))


def test_after_close_page_two_roots_and_known_change(tmp_path, monkeypatch):
    from after_close_cases import FEB, JAN, make_after_close_source

    results, engine = [], []
    monkeypatch.setattr("hetu_quant.backtest.run_engine_subprocess", lambda *a, **kw: engine.append(1))
    for name, options in (("original", {}), ("future", dict(bars_through=FEB, perturb=True)),
                          ("known", dict(change_close=25))):
        store, ref = make_after_close_source(tmp_path / name, **options)
        root = tmp_path / name / "research"
        ledger = root / "research" / "phase2-lowvol" / "trials.jsonl"
        assert not ExperimentStore(root).list_results() and not ledger.exists()
        app = _after_close_app(monkeypatch, store.root, root, trade_date=JAN, snapshot_id=ref.snapshot_id)
        results.append(_saved_after_close(app, root)["target"]["targets"])
        assert not ledger.exists()
    assert results[0] == results[1]
    assert [row["code"] for row in results[2]] == ["VOL_02", "VOL_03"]
    assert [row["target_weight"] for row in results[2]] == [0.5, 0.5]
    assert engine == []
    print("Independent recalculations: " + json.dumps([
        [{key: row[key] for key in ("code", "signal_value", "rank", "target_weight", "reason")} for row in result]
        for result in results
    ], ensure_ascii=False))


def test_after_close_page_calendar_and_original_close(tmp_path, monkeypatch):
    from after_close_cases import JAN, make_after_close_source, make_revision_library

    obtained = []
    for name, values in (("next", {}), ("no_next", dict(calendar_through=JAN)),
                         ("missing_month", dict(calendar_gap=str(JAN)))):
        store, ref = make_after_close_source(tmp_path / name, **values)
        root = tmp_path / name / "research"
        app = _after_close_app(monkeypatch, store.root, root, trade_date=JAN, snapshot_id=ref.snapshot_id)
        obtained.append(_saved_after_close(app, root))
        assert "请求日实到" in _text(app)
    assert obtained[0]["target"]["targets"] == obtained[1]["target"]["targets"]
    assert [row["target"]["executable_from"] for row in obtained] == ["2024-02-01", None, None]
    assert obtained[2]["target"]["status"] == "calendar_unknown" and not obtained[2]["target"]["targets"]
    for correction_only in (False, True):
        store, ref = make_revision_library(tmp_path / f"revision-{correction_only}", correction_only=correction_only)
        root = tmp_path / f"revision-{correction_only}" / "research"
        app = _after_close_app(monkeypatch, store.root, root, trade_date=JAN, snapshot_id=ref.library_id)
        evidence = _saved_after_close(app, root)
        observations = next(x.value for x in app.dataframe if "open_raw" in x.value.columns)
        vol1 = observations[observations.code.eq("VOL_01")].iloc[0]
        assert vol1.close_raw == 12 and str(vol1.revised_published_at).startswith("2024-02-02")
        fact = [r for r in evidence["close_evidence"] if r["date"] == str(JAN) and r["code"] == "VOL_01"]
        if correction_only:
            assert not fact and evidence["target"]["status"] == "blocked"
            signal_gaps = next(x.value for x in app.dataframe if "revised_value" in x.value.columns)
            assert any(row.field == "close_raw" and row.code == "VOL_01" for row in signal_gaps.itertuples())
        else:
            assert fact[0]["close_raw"] == 10
            assert evidence["target"]["targets"] == obtained[0]["target"]["targets"]
        print(f"correction_only={correction_only}, observed={vol1.close_raw}, "
              f"published={vol1.revised_published_at}, formal={fact[0]['close_raw'] if fact else None}, "
              f"status={evidence['target']['status']}")
    print("calendar: " + str([(row["target"]["status"], row["target"]["executable_from"]) for row in obtained]))


def test_after_close_evidence_belongs_to_selected_signal(tmp_path, monkeypatch):
    import pytest

    from after_close_cases import JAN, make_after_close_source
    from backtest_cases import case_definition, make_backtest_case
    from hetu_quant import backtest
    from hetu_quant.after_close import link_after_close_evidence, list_after_close_evidence, read_after_close_evidence
    from hetu_quant.backtest_evaluation import publish_after_close_evaluation

    through = date(2024, 7, 31)
    store, source = make_after_close_source(
        tmp_path / "data", bars_through=through, calendar_through=through,
        future_close={"2024-02-29": 11, "2024-04-30": 12, "2024-07-31": 13},
    )
    root = tmp_path / "research"
    ledger = root / "research" / "phase2-lowvol" / "trials.jsonl"
    assert not ledger.exists()
    actual_engines = []

    def no_engine(*args, **kwargs):
        actual_engines.append(1)
        raise AssertionError("after-close paths must not start an engine")

    monkeypatch.setattr(backtest, "run_engine_subprocess", no_engine)
    first = _after_close_app(monkeypatch, store.root, root, trade_date=JAN, snapshot_id=source.snapshot_id)
    original_id = first.session_state["after_close_result"]
    original = ExperimentStore(root).get_result(original_id)
    original_manifest = root / "results" / original_id / "result.json"
    frozen = original_manifest.read_bytes()
    app = AppTest.from_file(str(APP_PATH)).run()
    app.sidebar.radio[0].set_value("结果与导出").run()
    app.selectbox(key="result_select").set_value(original_id).run()
    app.button(key="after_close_revise").click().run()
    assert not app.exception and not app.error
    revision_id = app.selectbox(key="result_select").value

    app.selectbox(key="result_select").set_value(original_id).run()
    app.date_input(key="after_close_evaluation_through").set_value(date(2024, 2, 29)).run()
    app.button(key="after_close_evaluate").click().run()
    assert not app.exception and not app.error
    evaluation_id = app.session_state["last_after_close_evaluation"]
    assert evaluation_id in _text(app)
    records = list_after_close_evidence(root, original_id)
    assert {record["kind"] for record in records} == {"evaluation"}
    first_labels = read_after_close_evidence(root, records[0])["horizons"]
    assert first_labels[0]["status"] == "mature" and first_labels[0]["label_return"] == pytest.approx(0.1)
    assert all(row["status"] == "pending" for row in first_labels if row["horizon_months"] in (3, 6))
    full_id = publish_after_close_evaluation(store, source, original, through=through)
    after_april_id = publish_after_close_evaluation(store, source, original, through=date(2024, 4, 30))
    by_id = {row["source_id"]: row for row in list_after_close_evidence(root, original_id)}
    full = read_after_close_evidence(root, by_id[full_id])["horizons"]
    april = read_after_close_evidence(root, by_id[after_april_id])["horizons"]
    assert [row["status"] for row in april if row["code"] == "VOL_01"] == ["mature", "mature", "pending"]
    assert [row["label_return"] for row in full if row["code"] == "VOL_01"] == pytest.approx([.1, .2, .3])
    assert list_after_close_evidence(root, revision_id) == []
    assert actual_engines == [] and not ledger.exists()

    qdir = root / "qualification" / "phase2" / "engine-admission-synthetic"
    qdir.mkdir(parents=True)
    (qdir / "engine-admission.json").write_text(json.dumps(dict(decision="candidate_ready")))
    fake_calls = []

    def offline_account(_interpreter, _runner, bundle, output, **_kwargs):
        fake_calls.append(1)
        output.mkdir()
        signal = pd.read_parquet(bundle / "signals.parquet")
        signal.loc[:, list(backtest.TABLE_COLUMNS["signals"])].to_parquet(output / "signals.parquet", index=False)
        signal.loc[:, list(backtest.TABLE_COLUMNS["targets"])].to_parquet(output / "targets.parquet", index=False)
        first = signal.iloc[0]
        day, code = first.executable_from, first.code
        frames = dict(
            orders=[dict(order_id="order-1", signal_at=first.signal_at, submitted_at=day, code=code, side="buy",
                         requested_qty=100, filled_qty=100, status="filled", reason="")],
            trades=[dict(trade_id="trade-1", order_id="order-1", executed_at=day, code=code,
                         side="buy", qty=100, price_raw=10, execution_price=10, commission=5,
                         stamp_tax=0, transfer_fee=0, dividend_tax=0, slippage_cost=0)],
            costs=[dict(date=day, order_id="order-1", code=code, cost_type="commission", amount=5)],
        )
        for table, rows in frames.items():
            pd.DataFrame(rows).to_parquet(output / f"{table}.parquet", index=False)
        (output / "backtest.json").write_text(json.dumps(dict(status="complete", limitations=[])))

    definition = case_definition(make_backtest_case("history"), source.snapshot_id, as_of=datetime(
        2024, 8, 1, 0, tzinfo=CN), start=date(2024, 2, 1), end=date(2024, 2, 29))
    with monkeypatch.context() as isolated:
        isolated.setattr(backtest, "run_engine_subprocess", offline_account)
        account = backtest.run_backtest(definition, store, root, research_context={"after_close_origin": {
            "publication_id": original_id, "strategy_id": "low_volatility", "signal_date": str(JAN),
        }})
    assert len(fake_calls) == 1 and actual_engines == []
    links = list_after_close_evidence(root, original_id)
    assert any(row["source_id"] == account.run_id and row["kind"] == "simulation" for row in links)
    assert len(links) == 4
    for invalid_id, invalid_day, invalid_strategy in (
        (revision_id, JAN, "low_volatility"), (original_id, through, "low_volatility"),
        (original_id, JAN, "universe_vw"),
    ):
        with pytest.raises(ValueError):
            link_after_close_evidence(root, invalid_id, signal_date=invalid_day, strategy_id=invalid_strategy,
                                      kind="simulation", source_id=account.run_id)
    link_after_close_evidence(root, original_id, signal_date=JAN, strategy_id="low_volatility",
                              kind="simulation", source_id=account.run_id)
    assert list_after_close_evidence(root, original_id) == links

    reopened = AppTest.from_file(str(APP_PATH)).run()
    reopened.sidebar.radio[0].set_value("结果与导出").run()
    reopened.selectbox(key="result_select").set_value(original_id).run()
    assert account.run_id in _text(reopened) and evaluation_id in _text(reopened) and full_id in _text(reopened)
    tables = [table.value for table in reopened.dataframe]
    assert any("commission" in value and value.commission.tolist() == [5] for value in tables)
    assert any("order_id" in value and "cost_type" in value and value.amount.tolist() == [5] for value in tables)
    assert original_manifest.read_bytes() == frozen
    reopened.selectbox(key="result_select").set_value(revision_id).run()
    assert account.run_id not in _text(reopened) and evaluation_id not in _text(reopened)
    assert actual_engines == [] and not ledger.exists()
    print(f"original={original_id} revision={revision_id} simulation={account.run_id} "
          f"evaluation_1m={evaluation_id} evaluation_3m={after_april_id} evaluation_6m={full_id} "
          "order=order-1 fill=trade-1 fee=5 real_engine=0 mock_account=1 official_ledger_rows=0")


def test_after_close_evaluation_keeps_original_split(tmp_path, monkeypatch):
    from after_close_cases import JAN, make_after_close_source
    from hetu_quant.after_close import list_after_close_evidence, read_after_close_evidence
    from hetu_quant.backtest_evaluation import publish_after_close_evaluation

    through = date(2024, 7, 31)
    store, source = make_after_close_source(tmp_path / "data", bars_through=through, calendar_through=through,
                                           evaluation_split=["2024-02-01", "2024-03-31"])
    root = tmp_path / "research"
    app = _after_close_app(monkeypatch, store.root, root, trade_date=JAN, snapshot_id=source.snapshot_id)
    identifier = app.session_state["after_close_result"]
    original = ExperimentStore(root).get_result(identifier)
    eval_id = publish_after_close_evaluation(store, source, original, through=through)
    record = next(row for row in list_after_close_evidence(root, identifier) if row["source_id"] == eval_id)
    rows = read_after_close_evidence(root, record)["horizons"]
    assert {row["status"] for row in rows if row["horizon_months"] == 1} == {"mature"}
    assert {row["status"] for row in rows if row["horizon_months"] in (3, 6)} == {"limited"}
    assert {row["reason"] for row in rows if row["status"] == "limited"} == {"越过冻结评价切分"}


def test_after_close_code_change_retains_proved_identity(tmp_path, monkeypatch):
    from after_close_cases import JAN, make_after_close_source

    store, ref = make_after_close_source(tmp_path / "proved", prior=True, rename="proved")
    root = tmp_path / "results"
    app = _after_close_app(monkeypatch, store.root, root, trade_date=JAN, snapshot_id=ref.snapshot_id)
    saved = _saved_after_close(app, root)
    assert saved["signal_date"] == str(JAN)
    row = next(row for row in saved["changes"] if row["code"] == "VOL_RENAMED")
    assert row["change"] == "保留" and row["prior_code"] == "VOL_01"
    assert "已证同一证券换码" in row["reason"]
    assert {fact["code"] for fact in saved["close_evidence"] if fact["target_code"] == "VOL_RENAMED"} == {
        "VOL_01", "VOL_RENAMED",
    }
    other, blocked = make_after_close_source(tmp_path / "unproved", prior=True, rename="unproved")
    blocked_root = tmp_path / "blocked"
    limited = _after_close_app(monkeypatch, other.root, blocked_root, trade_date=JAN,
                               snapshot_id=blocked.snapshot_id)
    saved = _saved_after_close(limited, blocked_root)
    assert saved["signal_date"] is None
    assert any(gap["code"] == "VOL_RENAMED" and gap["field"] == "code_continuity" for gap in saved["target"]["gaps"])


def test_after_close_export_respects_origin_license(tmp_path, monkeypatch):
    import pytest

    from after_close_cases import FEB, JAN, make_after_close_source
    from hetu_quant.after_close import generate_after_close
    from hetu_quant.reporting import export_result

    locked_store, locked = make_after_close_source(tmp_path / "restricted", deny_export=True)
    root = tmp_path / "research"
    app = _after_close_app(monkeypatch, locked_store.root, root, trade_date=JAN, snapshot_id=locked.snapshot_id)
    original = _saved_after_close(app, root)
    assert original["signal_date"] == str(JAN)
    free, source = make_after_close_source(tmp_path / "unrestricted", bars_through=FEB)
    later = _after_close_app(monkeypatch, free.root, root, trade_date=FEB, snapshot_id=source.snapshot_id)
    current = _saved_after_close(later, root)
    assert current["previous"]["result_id"] == original["result_id"]
    ref = ExperimentStore(root).get_result(current["result_id"])
    later.session_state["suggested_result"] = current["result_id"]
    later.sidebar.radio(key="page_nav").set_value("结果与导出").run()
    assert any("未获导出许可" in item.value for item in later.warning)
    assert not any(button.key == "export_result" for button in later.button)
    with pytest.raises(PermissionError, match="未获导出许可"):
        export_result(ref, tmp_path / "export")
    revision = generate_after_close(free, source, trade_date=JAN, output_root=root, revision_of=original["result_id"])
    with pytest.raises(PermissionError, match="未获导出许可"):
        export_result(revision, tmp_path / "export")


def test_platform_navigation_and_task_headings(tmp_path, monkeypatch):
    monkeypatch.setenv("HETU_QUANT_ROOT", str(tmp_path))
    page = AppTest.from_file(str(APP_PATH)).run()
    assert page.sidebar.radio(key="page_nav").value == "任务列表"
    assert tuple(page.sidebar.radio(key="page_nav").options) == app_module._PAGES
    for name in app_module._PAGES:
        page.sidebar.radio(key="page_nav").set_value(name).run()
        heading = "因子试验工作台" if name == "因子库" else name
        assert page.sidebar.radio(key="page_nav").value == name
        assert [element.value for element in page.header].count(heading) == 1
        assert any("量化研究" in str(element.value) for element in page.sidebar.get("html"))
        assert any(element.label == "使用说明" for element in page.sidebar.expander)
        assert not page.title and not page.exception
    assert _jobs(tmp_path) == []


def test_jobs_empty_state_and_selected_actions(tmp_path, monkeypatch):
    monkeypatch.setenv("HETU_QUANT_ROOT", str(tmp_path))
    page = AppTest.from_file(str(APP_PATH)).run()
    assert any("暂无任务" in element.value for element in page.subheader)
    assert not page.dataframe
    page.button(key="jobs_to_research").click().run()
    assert page.sidebar.radio(key="page_nav").value == "研究提交"
    assert _jobs(tmp_path) == []

    store = ExperimentStore(tmp_path)
    definition = RankingDefinition(as_of=AS_OF, cutoff=CUTOFF, snapshot_id="synth", benchmark_id="csi300_price")
    definition_id = store.save_definition("ranking", definition)
    service = JobService(store)
    parent = service.submit(definition_id, "selected-parent")
    other = service.submit(definition_id, "other")
    with store._connect() as conn:
        conn.execute(
            "UPDATE jobs SET state='failed', reason=?, progress=.3, created_at=?, updated_at=? WHERE job_id=?",
            ("合成输入缺少指定字段", "2024-07-01T15:00:00+08:00", "2024-07-01T15:05:00+08:00", parent.job_id),
        )

    page.sidebar.radio(key="page_nav").set_value("任务列表").run()
    page.selectbox(key="job_detail").set_value(parent.job_id).run()
    assert any("合成输入缺少指定字段" in message.value for message in page.warning)
    assert [c.value for c in page.metric if c.label in ("创建时间", "最近更新时间")] == [
        "2024-07-01 15:00:00", "2024-07-01 15:05:00",
    ]
    page.button(key=f"retry::{parent.job_id}").click().run()
    new = next(job for job in service.list() if job.retry_of_job_id == parent.job_id)
    assert (new.definition_id, new.attempt) == (definition_id, parent.attempt + 1)
    assert new.submission_id != parent.submission_id
    assert service.get(other.job_id).state == "queued"


def test_research_receipt_locates_exact_job(tmp_path, monkeypatch):
    root, _ = _seed_root(tmp_path)
    monkeypatch.setenv("HETU_QUANT_ROOT", str(root))
    page = AppTest.from_file(str(APP_PATH)).run()
    page.sidebar.radio(key="page_nav").set_value("研究提交").run()
    page.text_input(key="research_as_of").set_value("2024-07-01T09:00:00+08:00").run()
    displayed = json.loads(page.json[0].value)
    assert "frozen_protocol" in displayed
    page.button(key="check_qualification").click().run()
    assert _jobs(root) == []
    page.button(key="submit_job").click().run()
    job, = _jobs(root)
    saved = json.loads((root / "definitions" / f"{job.definition_id}.json").read_text())
    assert displayed == saved["definition"]
    page.run()
    assert any(job.job_id in item.value for item in page.success)
    page.button(key="research_open_job").click().run()
    assert page.sidebar.radio(key="page_nav").value == "任务列表"
    assert page.selectbox(key="job_detail").value == job.job_id
    assert len(_jobs(root)) == 1


def test_damaged_task_catalog_recovers_on_refresh(tmp_path, monkeypatch):
    monkeypatch.setenv("HETU_QUANT_ROOT", str(tmp_path))
    original = ExperimentStore(tmp_path).db_path
    backup = original.with_suffix(".backup")
    original.rename(backup)
    original.write_bytes(b"not a SQLite database")
    page = AppTest.from_file(str(APP_PATH)).run()
    assert not page.exception and any("任务列表读取失败" in item.value for item in page.error)
    backup.replace(original)
    page.button(key="refresh_jobs").click().run()
    assert not page.exception and any(item.value == "暂无任务" for item in page.subheader)


def test_result_identity_and_failed_export(tmp_path, monkeypatch):
    root, result = _seed_zero_seat_root(tmp_path)
    monkeypatch.setenv("HETU_QUANT_ROOT", str(root))
    page = AppTest.from_file(str(APP_PATH)).run()
    page.session_state["suggested_result"] = result.result_id
    page.sidebar.radio(key="page_nav").set_value("结果与导出").run()
    assert any(result.result_id in c.value for c in page.caption)
    page.button(key="export_result").click().run()
    assert page.session_state["export_payload"][0] == result.result_id

    def fail(*args):
        raise OSError("合成导出失败")

    monkeypatch.setattr("hetu_quant.reporting.export_result", fail)
    page.button(key="export_result").click().run()
    assert "export_payload" not in page.session_state
    assert any(result.result_id in item.value and "合成导出失败" in item.value for item in page.error)
    page.session_state["suggested_result"] = "missing-fixture-result"
    page.run()
    assert any("missing-fixture-result" in item.value for item in page.warning)
    assert not page.exception and _jobs(root) == []


def test_result_zip_requires_click_for_current_publication(tmp_path, monkeypatch):
    from after_close_cases import JAN, make_after_close_source
    from hetu_quant.after_close import generate_after_close

    def unexpected(*args, **kwargs):
        raise AssertionError("本次复验只生成无排名的隔离盘后发布")

    monkeypatch.setattr("hetu_quant.after_close.run_ranking", unexpected)
    monkeypatch.setattr("hetu_quant.ranking.run_ranking", unexpected)
    first_store, first_input = make_after_close_source(tmp_path / "first", bars_through=JAN)
    second_store, second_input = make_after_close_source(tmp_path / "second", bars_through=JAN)
    root = tmp_path / "research"
    first = generate_after_close(first_store, first_input, trade_date=JAN, output_root=root)
    second = generate_after_close(second_store, second_input, trade_date=JAN, output_root=root)
    monkeypatch.setenv("HETU_QUANT_ROOT", str(root))
    monkeypatch.setenv("HETU_DATA_ROOT", str(second_store.root))
    monkeypatch.setattr(app_module.tempfile, "tempdir", str(tmp_path))
    page = AppTest.from_file(str(APP_PATH), default_timeout=15).run()
    page.sidebar.radio(key="page_nav").set_value("结果与导出").run()
    page.selectbox(key="result_select").set_value(first.result_id).run()
    page.selectbox(key="result_select").set_value(second.result_id)
    page.button(key="export_result").click().run()
    assert not page.exception
    assert not list(tmp_path.glob("hetu-export-*/*.zip"))
    assert "export_payload" not in page.session_state
    page.run()
    assert "export_payload" not in page.session_state
    page.button(key="export_result").click().run()
    exported, = tmp_path.glob("hetu-export-*/*.zip")
    with zipfile.ZipFile(exported) as package:
        assert json.loads(package.read("result.json"))["result_id"] == second.result_id


def test_unreadable_ranking_details_preserve_usable_publication(tmp_path, monkeypatch):
    root, result = _seed_zero_seat_root(tmp_path)
    monkeypatch.setenv("HETU_QUANT_ROOT", str(root))
    other = root / "results" / "z-broken-peer"
    other.mkdir()
    (other / "result.json").write_text("{")
    page = AppTest.from_file(str(APP_PATH)).run()
    page.sidebar.radio(key="page_nav").set_value("结果与导出").run()
    assert not page.exception and page.selectbox(key="result_select").value == result.result_id
    assert page.button(key="export_result")
    (root / "results" / result.result_id / "boards.parquet").unlink()
    page.run()
    assert not page.exception
    assert any("boards" in item.value and result.result_id in item.value for item in page.warning)
    assert any("入选板块待证" in item.value for item in page.markdown)
    assert not any(button.key == "export_result" for button in page.button)


def test_research_recheck_failure_drops_previous_qualification(tmp_path, monkeypatch):
    root, _ = _seed_root(tmp_path)
    monkeypatch.setenv("HETU_QUANT_ROOT", str(root))
    page = AppTest.from_file(str(APP_PATH)).run()
    page.sidebar.radio(key="page_nav").set_value("研究提交").run()
    page.button(key="check_qualification").click().run()
    assert "research_qualification" in page.session_state

    def fail(*args, **kwargs):
        raise OSError("合成读取失败")

    monkeypatch.setattr(DataStore, "qualify", fail)
    page.button(key="check_qualification").click().run()
    assert "research_qualification" not in page.session_state
    assert any("合成读取失败" in item.value for item in page.error)
    assert _jobs(root) == []


def _ranking_material(tmp_path: Path, name: str, *, weekend_flag: str | None):
    """两榜合成材料：与 03 的 case 相同，可额外登记周六的日历取值。"""
    base_dir = tmp_path / name
    root = base_dir / "qroot"
    root.mkdir(parents=True)
    (root / "data-products.json").write_text(
        json.dumps(make_case("product_config_full", "base"), ensure_ascii=False),
        encoding="utf-8",
    )
    store = DataStore(root)
    data = make_case("ranking_universe", "base")
    if weekend_flag is not None:
        data["files"]["calendar.csv"] = (
            data["files"]["calendar.csv"].rstrip("\n")
            + f"\n2024-06-29,{weekend_flag}"
        )
    manifest_path = base_dir / "manifest.json"
    manifest_path.write_text(
        json.dumps(data["manifest"], ensure_ascii=False), encoding="utf-8"
    )
    files = []
    for filename, content in data["files"].items():
        path = base_dir / filename
        path.write_text(content, encoding="utf-8")
        files.append(path)
    ref = store.import_files(manifest_path, tuple(files))
    annotate_actions_coverage(store, ref, "2023-12-28", "2024-06-28")
    return root, ref


def _open_ranking_page(monkeypatch, root: Path):
    monkeypatch.delenv("HETU_DATA_ROOT", raising=False)
    monkeypatch.setenv("HETU_QUANT_ROOT", str(root))
    app = AppTest.from_file(str(APP_PATH), default_timeout=180).run()
    app.sidebar.radio(key="page_nav").set_value("研究提交").run()
    app.radio(key="research_kind").set_value("排名研究").run()
    return app


def _fill_ranking_page(app, ref, cutoff):
    app.selectbox(key="research_snapshot").set_value(ref.snapshot_id)
    app.date_input(key="research_cutoff").set_value(cutoff)
    app.text_input(key="research_as_of").set_value("2024-07-01T09:00:00+08:00")
    app.selectbox(key="research_purpose").set_value("ranking_current")
    app.run()
    return app


def _ranking_text(app) -> str:
    parts: list[str] = []
    for collection in (
        app.markdown,
        app.caption,
        app.error,
        app.warning,
        app.success,
        app.info,
        app.subheader,
    ):
        parts.extend(str(getattr(item, "value", "")) for item in collection)
    return "\n".join(parts)


def _definition_count(root: Path) -> int:
    return len(ExperimentStore(root).list_definitions())


def _job_count(root: Path) -> int:
    return len(_jobs(root))


def _result_count(root: Path) -> int:
    results = root / "results"
    if not results.exists():
        return 0
    return len(
        [path for path in results.iterdir() if path.is_dir() and not path.name.startswith(".")]
    )


def _qualification_count(root: Path) -> int:
    qualification = root / "qualification"
    return len(list(qualification.glob("*.json"))) if qualification.exists() else 0


def _coverage_count(text: str) -> int:
    match = re.search(r"资料覆盖[^\n]*?(\d+) 个", text)
    assert match, text
    return int(match.group(1))


def test_ranking_submit_uses_the_protocol_displayed_before_the_click(tmp_path, monkeypatch):
    from hetu_quant import ranking

    root, ref = _ranking_material(tmp_path, "changed-protocol", weekend_flag="False")
    score_calls = []

    def forbidden(*_args, **_kwargs):
        score_calls.append(1)
        raise AssertionError("ranking must not execute during submission")

    monkeypatch.setattr(ranking, "run_ranking", forbidden)
    monkeypatch.setattr(ranking, "_score_table", forbidden)
    monkeypatch.setattr(ranking, "_finalize_table", forbidden)
    monkeypatch.setattr("hetu_quant.after_close.run_ranking", forbidden)
    monkeypatch.setattr(worker, "_execute_ranking", forbidden)
    monkeypatch.setattr(worker, "run_job", forbidden)
    page = _open_ranking_page(monkeypatch, root)
    _fill_ranking_page(page, ref, date(2024, 6, 28))
    page.button(key="check_qualification").click().run()
    displayed = json.loads(page.json[0].value)
    key = "amount_median_20d_min_cny"
    assert displayed["frozen_protocol"]["status_liquidity"][key] == 20_000_000
    assert "资格已核对" in _ranking_text(page)
    assert not page.button(key="submit_job").proto.disabled

    revised_defaults = ranking._default_parameters()
    revised_defaults["status_liquidity"][key] = 25_000_000
    monkeypatch.setattr(ranking, "_default_parameters", lambda: revised_defaults)

    def counts():
        return (_definition_count(root), _job_count(root), _result_count(root), len(score_calls))

    before = counts()
    page.button(key="submit_job").click().run()
    if _jobs(root):
        job = _jobs(root)[0]
        saved = ExperimentStore(root).read_definition(job.definition_id)
        print(f"unconfirmed submission threshold={saved.frozen_protocol['status_liquidity'][key]}")
    print(f"first click counts before={before} after={counts()}")
    assert not page.exception
    assert counts() == before
    assert "research_qualification" not in page.session_state
    text = _ranking_text(page)
    assert key in text and "20000000" in text and "25000000" in text
    page.run()
    assert counts() == before

    page.text_input(key="research_as_of").set_value("invalid cutoff")
    page.button(key="submit_job").click().run()
    assert "定义或固定来源无效，本次未提交" in _ranking_text(page)
    assert counts() == before
    page.text_input(key="research_as_of").set_value("2024-07-01T09:00:00+08:00").run()
    page.sidebar.radio(key="page_nav").set_value("任务列表").run()
    page.sidebar.radio(key="page_nav").set_value("研究提交").run()
    assert counts() == before
    _fill_ranking_page(page, ref, date(2024, 6, 28))

    confirmed = json.loads(page.json[0].value)
    displayed["frozen_protocol"]["status_liquidity"][key] = 25_000_000
    assert confirmed == displayed
    page.button(key="submit_job").click().run()
    job, = _jobs(root)
    assert job.state == "queued"
    saved = ExperimentStore(root).read_definition(job.definition_id)
    assert ranking_definition_to_dict(saved) == confirmed
    assert counts() == (before[0] + 1, before[1] + 1, before[2], before[3])
    print(f"confirmed submission threshold={saved.frozen_protocol['status_liquidity'][key]} counts={counts()}")
    page.run()
    assert _job_count(root) == 1
    page.button(key="submit_job").click().run()
    assert _job_count(root) == 1, "同一活跃任务复用已有提交回执"
    JobService(ExperimentStore(root)).cancel(job.job_id)
    page.button(key="submit_job").click().run()
    assert _job_count(root) == 2, "原任务终结后只接受新点击"
    assert not score_calls and _result_count(root) == 0


def test_ranking_preview_and_direct_submit_share_admission(tmp_path, monkeypatch):
    """06B：休市/待证两入口均拒绝且零增量；恢复 28 日后合法提交只入队一份。"""
    closed_root, closed_ref = _ranking_material(tmp_path, "closed", weekend_flag="False")
    missing_root, missing_ref = _ranking_material(tmp_path, "missing", weekend_flag=None)
    unknown_root, unknown_ref = _ranking_material(tmp_path, "unknown", weekend_flag="")
    friday = date(2024, 6, 28)
    saturday = date(2024, 6, 29)

    blocked_definitions = 0
    blocked_jobs = 0
    blocked_publications = 0
    coverage_count = None
    requested_cutoff = None
    stale_success = True
    closed_text = ""
    missing_text = ""
    unknown_text = ""

    for root, ref, kind in (
        (closed_root, closed_ref, "closed"),
        (missing_root, missing_ref, "missing"),
        (unknown_root, unknown_ref, "unknown"),
    ):
        app = _open_ranking_page(monkeypatch, root)
        _fill_ranking_page(app, ref, friday)
        frozen_text = _ranking_text(app)
        assert "沪深 300 · 000300.SH · 价格收益" in frozen_text, "普通区只读显示协议基准"
        assert "csi300_price" in frozen_text
        previews_before = _qualification_count(root)
        app.button(key="check_qualification").click().run()
        assert not app.exception, [item.value for item in app.error]
        success_text = _ranking_text(app)
        assert "资格已核对" in success_text
        coverage_count = _coverage_count(success_text)
        assert coverage_count == 74, "74 个资料合格对象按原资料口径单列"
        assert "用途资格合格对象" in success_text, "资料覆盖与用途资格分列"
        assert "可执行对象" not in success_text, "不得把用途资格合格数写成可执行能力"
        assert _qualification_count(root) == previews_before, "预查不得写资格记录"

        app.date_input(key="research_cutoff").set_value(saturday).run()
        blocked_text = _ranking_text(app)
        stale_success = "资格已核对" in blocked_text
        if kind == "closed":
            closed_text = blocked_text
        elif kind == "missing":
            missing_text = blocked_text
        else:
            unknown_text = blocked_text
        assert not stale_success, "改期后必须撤下旧通过状态"
        assert _coverage_count(blocked_text) == 74
        requested_cutoff = re.search(
            r"共同截止 (\d{4}-\d{2}-\d{2})", blocked_text
        ).group(1)
        assert requested_cutoff == "2024-06-29", "页面保留原请求日，不平移到周五"

        # 预查入口单独观察：必须给出拒绝原因，且不得留下成功资格状态。
        app.button(key="check_qualification").click().run()
        check_text = _ranking_text(app)
        if kind == "closed":
            assert "共同截止 2024-06-29 非已收盘交易日" in check_text
        else:
            assert "2024-06-29" in check_text and "待证" in check_text
            assert "非已收盘交易日" not in check_text
        assert "资格已核对" not in check_text
        assert "research_qualification" not in app.session_state
        assert _qualification_count(root) == previews_before, "检查失败不得写资格记录"

        # 未预查的直接提交入口单独观察：同样给出原因且零增量。
        direct = _open_ranking_page(monkeypatch, root)
        _fill_ranking_page(direct, ref, saturday)
        before = (
            _definition_count(root),
            _job_count(root),
            _result_count(root),
        )
        assert direct.button(key="submit_job").proto.disabled
        direct_text = _ranking_text(direct)
        assert not direct.exception
        if kind == "closed":
            assert "共同截止 2024-06-29 非已收盘交易日" in direct_text
        else:
            assert "2024-06-29" in direct_text and "待证" in direct_text
            assert "非已收盘交易日" not in direct_text
        assert "资格已核对" not in direct_text, "未预查的直接提交也不得放行"
        assert "research_qualification" not in direct.session_state
        after = (
            _definition_count(root),
            _job_count(root),
            _result_count(root),
        )
        blocked_definitions += after[0] - before[0]
        blocked_jobs += after[1] - before[1]
        blocked_publications += after[2] - before[2]

    preview_writes = (
        _qualification_count(closed_root)
        + _qualification_count(missing_root)
        + _qualification_count(unknown_root)
    )
    assert "共同截止 2024-06-29 非已收盘交易日" in closed_text
    assert (
        "2024-06-29" in missing_text
        and "待证" in missing_text
        and "非已收盘交易日" not in missing_text
    ), "日历无记录只能标待证，不能按周几或开市日集合推断休市"
    assert (
        "2024-06-29" in unknown_text
        and "待证" in unknown_text
        and "非已收盘交易日" not in unknown_text
    ), "空/不可识别的 is_trading_day 只能标待证，不能当作明确休市"
    assert not stale_success and blocked_publications == 0
    assert (blocked_definitions, blocked_jobs, preview_writes) == (0, 0, 0)

    conflict = _open_ranking_page(monkeypatch, closed_root)
    _fill_ranking_page(conflict, closed_ref, friday)
    conflict.session_state["research_benchmark"] = "csi500_price"
    conflict.run()
    assert not conflict.exception
    before = (
        _definition_count(closed_root),
        _job_count(closed_root),
        _result_count(closed_root),
    )
    # 预查入口单独观察：展示双方标识并拒绝，不留成功资格状态。
    conflict.button(key="check_qualification").click().run()
    conflict_check_text = _ranking_text(conflict)
    conflict_ids = {
        item for item in ("csi500_price", "csi300_price") if item in conflict_check_text
    }
    assert {"csi500_price", "csi300_price"} <= conflict_ids
    assert "停止检查与提交" in conflict_check_text
    assert "research_qualification" not in conflict.session_state
    # 直接提交入口单独观察：同样拒绝。
    assert conflict.button(key="submit_job").proto.disabled
    conflict_submit_text = _ranking_text(conflict)
    conflict_ids |= {
        item for item in ("csi500_price", "csi300_price") if item in conflict_submit_text
    }
    assert {"csi500_price", "csi300_price"} <= conflict_ids
    assert "停止检查与提交" in conflict_submit_text
    assert "research_qualification" not in conflict.session_state
    assert (
        _definition_count(closed_root),
        _job_count(closed_root),
        _result_count(closed_root),
    ) == before, "基准冲突不得保存定义、入队或发布"

    conflict.button(key="research_benchmark_restore").click().run()
    assert "csi500_price" not in _ranking_text(conflict)
    conflict.date_input(key="research_cutoff").set_value(friday).run()
    conflict.button(key="check_qualification").click().run()
    assert "资格已核对" in _ranking_text(conflict)

    legal = _open_ranking_page(monkeypatch, closed_root)
    _fill_ranking_page(legal, closed_ref, friday)
    before = (
        _definition_count(closed_root),
        _job_count(closed_root),
        _result_count(closed_root),
    )
    score_calls: list[int] = []

    def forbidden(*args, **kwargs):
        score_calls.append(1)
        raise AssertionError("ranking must not execute during submission")

    monkeypatch.setattr("hetu_quant.ranking.run_ranking", forbidden)
    monkeypatch.setattr("hetu_quant.ranking._score_table", forbidden)
    monkeypatch.setattr("hetu_quant.ranking._finalize_table", forbidden)
    monkeypatch.setattr(worker, "_execute_ranking", forbidden)
    legal.button(key="submit_job").click().run()
    assert not legal.exception
    after = (
        _definition_count(closed_root),
        _job_count(closed_root),
        _result_count(closed_root),
    )
    new_jobs = after[1] - before[1]
    published_results = after[2] - before[2]
    assert (new_jobs, len(score_calls), published_results) == (1, 0, 0)

    definition_id, submission_id, receipt_id = legal.session_state[
        "submission_receipt:ranking"
    ]
    job = JobService(ExperimentStore(closed_root)).get(receipt_id)
    assert job.job_id == receipt_id and job.state == "queued"

    saved_payload = ranking_definition_to_dict(
        ExperimentStore(closed_root).read_definition(definition_id)
    )
    displayed_frozen_payload = None
    for element in legal.json:
        try:
            payload = json.loads(element.value)
        except (TypeError, json.JSONDecodeError):
            continue
        if (
            isinstance(payload, dict)
            and "frozen_protocol" in payload
            and "benchmark_id" in payload
        ):
            displayed_frozen_payload = payload
            break
    assert displayed_frozen_payload is not None
    assert saved_payload == displayed_frozen_payload

    legal.run()
    assert _job_count(closed_root) == 1, "重绘不得重复提交"


def test_blocked_ranking_submit_keeps_old_receipt_labelled(tmp_path, monkeypatch):
    """06 final-fix B2：合法提交后的绿色回执，在后续准入阻断时必须持续标为上次提交。"""
    root, ref = _ranking_material(tmp_path, "blocked-receipt", weekend_flag="False")
    page = _open_ranking_page(monkeypatch, root)
    _fill_ranking_page(page, ref, date(2024, 6, 28))
    score_calls: list[int] = []

    def forbidden(*_args, **_kwargs):
        score_calls.append(1)
        raise AssertionError("ranking must not execute during submission")

    monkeypatch.setattr("hetu_quant.ranking.run_ranking", forbidden)
    monkeypatch.setattr("hetu_quant.ranking._score_table", forbidden)
    monkeypatch.setattr("hetu_quant.ranking._finalize_table", forbidden)
    monkeypatch.setattr(worker, "_execute_ranking", forbidden)

    before = (_definition_count(root), _job_count(root), _result_count(root))
    page.button(key="submit_job").click().run()
    assert not page.exception
    definition_id, submission_id, job_id = page.session_state["submission_receipt:ranking"]
    submitted = (_definition_count(root), _job_count(root), _result_count(root))
    assert submitted[1] - before[1] == 1, "合法提交只入队一份"
    assert submitted[2] == before[2], "提交不得发布结果"
    assert any(job_id in str(item.value) for item in page.success)

    # 改成显式休市日但不先重绘，再点上一画面的按钮。
    page.date_input(key="research_cutoff").set_value(date(2024, 6, 29))
    page.button(key="submit_job").click().run()
    assert not page.exception
    assert page.button(key="submit_job").proto.disabled
    blocked_text = _ranking_text(page)
    assert "共同截止 2024-06-29 非已收盘交易日" in blocked_text, "阻断原因必须展示"
    assert "上次已提交" in blocked_text and "本次点击未提交新任务" in blocked_text
    assert job_id in blocked_text and definition_id in blocked_text and submission_id in blocked_text
    assert not any(job_id in str(item.value) for item in page.success), "不得显示旧成功为本次成功"
    blocked = (_definition_count(root), _job_count(root), _result_count(root))
    assert blocked == submitted, "阻断不得新增定义、任务或发布"

    # 重绘不是新的提交：标注保持，旧成功不得回归。
    for _ in range(2):
        page.run()
        assert not page.exception
        assert not any(job_id in str(item.value) for item in page.success)
        assert any(
            job_id in str(item.value)
            and "上次已提交" in str(item.value)
            and "本次点击未提交新任务" in str(item.value)
            for item in page.caption
        )
        assert (_definition_count(root), _job_count(root), _result_count(root)) == blocked
    assert score_calls == [], "提交或阻断路径都不得评分"


def test_external_admission_change_drops_stale_qualification(tmp_path, monkeypatch):
    """06B/F6：定义未变而外部准入变为不可运行时，撤下旧 can_run: true 汇总。"""
    from hetu_data.models import QualityReport

    root, ref = _ranking_material(tmp_path, "stale", weekend_flag=None)
    page = _open_ranking_page(monkeypatch, root)
    _fill_ranking_page(page, ref, date(2024, 6, 28))
    page.button(key="check_qualification").click().run()
    assert "research_qualification" in page.session_state
    assert any(
        isinstance(payload, dict) and payload.get("can_run") is True
        for payload in (json.loads(item.value) for item in page.json)
    )

    def deny(self, request, ref, *, record=True):
        return QualityReport(
            False, (), (), {}, ("外部准入变更：用途资格未通过",)
        )

    monkeypatch.setattr(DataStore, "qualify", deny)
    page.run()
    assert not page.exception
    assert "research_qualification" not in page.session_state
    assert not any(
        isinstance(payload, dict) and payload.get("can_run") is True
        for payload in (json.loads(item.value) for item in page.json)
    )
    assert any("不可提交" in item.value for item in page.error)
    assert (_definition_count(root), _job_count(root), _result_count(root)) == (0, 0, 0)


def test_legacy_cross_nature_previous_is_historical_not_comparable(tmp_path, monkeypatch):
    """设计 §8.3：旧发布引用异类上期时，重开与导出须标为历史原记录，不能冒充同类比较。"""
    from zipfile import ZipFile

    from after_close_cases import JAN, make_after_close_source
    from hetu_quant.after_close import generate_after_close, read_after_close
    from hetu_quant.reporting import export_result

    ordinary = {table: None for table in (
        "calendar", "corporate_actions", "daily_bars", "historical_securities",
        "knowledge_evidence", "market_cap", "security_status", "trading_rules",
        "boards", "memberships", "index_bars", "theme_library",
    )}
    synthetic_store, synthetic_ref = make_after_close_source(tmp_path / "synthetic")
    ordinary_store, ordinary_ref = make_after_close_source(tmp_path / "ordinary", nature_by_table=ordinary)
    root = tmp_path / "research"
    synthetic = generate_after_close(synthetic_store, synthetic_ref, trade_date=JAN, output_root=root)
    current = generate_after_close(
        ordinary_store, ordinary_ref, trade_date=date(2024, 2, 29), output_root=root,
    )
    path = root / "results" / current.result_id / "result.json"
    document = json.loads(path.read_text(encoding="utf-8"))
    previous_doc = json.loads((root / "results" / synthetic.result_id / "result.json").read_text(encoding="utf-8"))
    targets = list(previous_doc["target"]["targets"])
    document["previous"] = {
        "origin": "saved", "result_id": synthetic.result_id, "signal_date": str(JAN),
        "computed_at": previous_doc["generated_at"], "targets": targets,
        "source_id": previous_doc["source"]["id"], "export_allowed": True,
    }
    document["changes"] = [
        {"change": "退出", "code": row["code"], "prior_code": row["code"],
         "prior_weight": row["target_weight"], "weight": None, "reason": "旧记录原分类"}
        for row in targets
    ]
    path.write_text(json.dumps(document, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    frozen_bytes = path.read_bytes()

    reopened = read_after_close(ExperimentStore(root).get_result(current.result_id))
    assert reopened["data_nature"] == "已发布本地输入"
    assert reopened["previous"]["data_nature"] == "离线合成样例"
    assert reopened["previous"]["input"]["id"] == previous_doc["source"]["id"]
    assert "不同性质" in reopened["previous"]["non_comparable_reason"]
    assert reopened["previous"]["historical"] is True
    assert all(row.get("historical") is True for row in reopened["changes"])
    assert path.read_bytes() == frozen_bytes, "重开不得改写旧发布原件"

    monkeypatch.setenv("HETU_QUANT_ROOT", str(root))
    page = AppTest.from_file(str(APP_PATH)).run()
    page.sidebar.radio[0].set_value("结果与导出").run()
    page.selectbox(key="result_select").set_value(current.result_id).run()
    assert not page.exception
    warning_text = "\n".join(str(item.value) for item in page.warning)
    caption_text = "\n".join(str(item.value) for item in page.caption)
    assert "原发布引用了不同性质的上期，不能作为同类比较" in warning_text
    assert "历史原记录" in caption_text

    archive = export_result(ExperimentStore(root).get_result(current.result_id), tmp_path / "export")
    with ZipFile(archive) as bundle:
        exported = json.loads(bundle.read("result.json"))
    assert "不同性质" in exported["previous"]["non_comparable_reason"]
    assert all(row.get("historical") is True for row in exported["changes"])
    assert path.read_bytes() == frozen_bytes
