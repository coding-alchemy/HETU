"""04.2 真实组件：共同样本经正式网页、Notebook、SQL及下载。"""

import io
import json
import re
from datetime import date
from pathlib import Path

import pandas as pd
import pytest
from hetu_data.ui import app as data_app_module
from streamlit.testing.v1 import AppTest

from backtest_cases import build_case_store, make_backtest_case
from hetu_quant.ui import app as app_module

NOTEBOOK = Path(__file__).parents[1] / "notebooks/data_archive.ipynb"
DATA_APP = Path(data_app_module.__file__)


def test_archive_ui_notebook_sql_share_snapshot(tmp_path, monkeypatch):
    store, ref = build_case_store(tmp_path, make_backtest_case("coverage"))
    (store.root / "data-products.json").write_text(json.dumps(store.config))
    monkeypatch.setenv("HETU_QUANT_ROOT", str(store.root))
    monkeypatch.setenv("HETU_ARCHIVE_SNAPSHOT", ref.snapshot_id)
    monkeypatch.setenv("HETU_ARCHIVE_QUERY", json.dumps({
        "codes": ["SYN_EXIT.SZ"], "start": "2023-12-01", "end": "2024-01-04"
    }))
    exported = {}

    def capture(label, data, *args, **kwargs):
        exported[kwargs["key"]] = data() if callable(data) else data
        return False

    # 仅捕获Streamlit传输边界，数据查询、正式页面和序列化保持生产实现。
    monkeypatch.setattr("streamlit.download_button", capture)
    app = AppTest.from_file(str(Path(app_module.__file__))).run()
    app.sidebar.radio[0].set_value("数据").run()
    assert not app.exception
    app.text_input(key="archive_codes").set_value("SYN_EXIT.SZ")
    app.date_input(key="archive_start").set_value(date(2023, 12, 1))
    app.date_input(key="archive_end").set_value(date(2024, 1, 4))
    app.button(key="archive_query").click().run()
    assert not app.exception
    downloaded = pd.read_csv(io.BytesIO(exported["archive_csv"]))
    assert downloaded.date.tolist() == ["2023-12-29"]
    env = {}
    for cell in json.loads(NOTEBOOK.read_text())["cells"]:
        if cell["cell_type"] == "code":
            exec(compile("".join(cell["source"]), str(NOTEBOOK), "exec"), env)
    pd.testing.assert_frame_equal(downloaded, env["bars"], check_dtype=False)
    pd.testing.assert_frame_equal(env["bars"], env["sql_bars"])
    visible = next(x.value for x in app.dataframe if list(x.value.columns) == list(downloaded.columns))
    pd.testing.assert_frame_equal(visible, env["bars"])
    app.text_input(key="archive_codes").set_value("SYN_NEW.BJ")
    app.date_input(key="archive_start").set_value(date(2023, 1, 4))
    app.date_input(key="archive_end").set_value(date(2023, 12, 29))
    app.button(key="archive_query").click().run()
    assert not app.exception
    assert pd.read_csv(io.BytesIO(exported["archive_csv"])).empty
    gaps = next(x.value for x in app.dataframe if "reason" in x.value.columns)
    assert "not_listed" in set(gaps.reason)


def test_data_update_queue_cancel_reopen_and_offline_read(tmp_path, monkeypatch):
    import threading

    from hetu_quant import worker
    from hetu_quant.data_archive import query_archive
    from hetu_quant.experiments import ExperimentStore
    from hetu_quant.jobs import JobService
    from hetu_quant.models import SnapshotRef
    from test_data_sources import request
    from test_data_updates import maintenance_case

    ds, adapter, spec = maintenance_case(tmp_path)
    parent = ds.prepare(request(start="2026-01-05", end="2026-01-05"))
    (ds.root / "data-products.json").write_text(json.dumps(ds.config))
    spec["products"].pop("ts_action_versions")
    config = ds.root / "maintenance-contracts.json"
    config.write_text(json.dumps(spec))
    monkeypatch.setenv("HETU_QUANT_ROOT", str(ds.root))
    import time
    from types import SimpleNamespace

    monkeypatch.setattr("hetu_quant.data_updates.time", SimpleNamespace(sleep=lambda _: None, monotonic=time.monotonic))
    app = AppTest.from_file(str(Path(app_module.__file__))).run()
    app.sidebar.radio[0].set_value("数据").run()
    app.selectbox(key="maintenance_mode").set_value("paid")
    app.date_input(key="maintenance_target").set_value(date(2026, 1, 15))
    count = len(adapter.client.calls)
    app.button(key="maintenance_preview").click().run()
    assert not app.exception
    app.button(key="maintenance_submit").click().run()
    assert not app.exception and len(adapter.client.calls) == count
    service = JobService(ExperimentStore(ds.root))
    job = service.list()[0]
    frozen = service.store.read_definition(job.definition_id)
    assert frozen["request"]["mode"] == "paid" and frozen["target"] == "2026-01-15"
    # 页面刷新及第二会话找回，不新增任务、不执行请求。
    app.run()
    assert len(service.list()) == 1
    reopened = AppTest.from_file(str(Path(app_module.__file__))).run()
    reopened.sidebar.radio[0].set_value("任务列表").run()
    assert job.job_id in next(x.value for x in reopened.dataframe if "任务号" in x.value.columns)["任务号"].tolist()
    entered, release = threading.Event(), threading.Event()
    original = adapter.client.query

    def slow(api, params, fields):
        entered.set()
        assert release.wait(5)
        return original(api, params, fields)

    adapter.client.query = slow
    thread = threading.Thread(target=worker.run_job, args=(job.job_id, service.store, ds))
    thread.start()
    assert entered.wait(5)
    reopened.selectbox(key="job_detail").set_value(job.job_id).run()
    reopened.button(key=f"cancel::{job.job_id}").click().run()
    assert service.get(job.job_id).state == "cancel_requested"
    release.set()
    thread.join(5)
    assert not thread.is_alive()
    cancelled = service.get(job.job_id)
    assert cancelled.state == "cancelled" and len(adapter.client.calls) == count + 1
    report = json.loads((cancelled.output / "update.json").read_text())
    assert report["pending"] and report["incremental_usage"]["provider_fetch"] == 1
    old = query_archive(
        ds, SnapshotRef(parent.snapshot_id, ds.root), codes=("SYNTH.SH",), start=date(2026, 1, 5), end=date(2026, 1, 5)
    )
    assert old["bars"].close_raw.tolist() == [10]
    # 同一冻结计划显式重开任务，账本复用而非重置。
    retry = service.retry(job.job_id, "synthetic-resume")
    adapter.client.query = original
    worker.run_job(retry.job_id, service.store, ds)
    done = service.get(retry.job_id)
    assert done.state == "succeeded"
    final = json.loads((done.output / "update.json").read_text())
    assert final["actual_usage"]["provider_fetch"] > final["incremental_usage"]["provider_fetch"]
    assert final["maintenance"]["domains"][0]["missing"]  # 原始替身始终无1月2日，任务成功不得伪装内容齐备。
    before = len(adapter.client.calls)
    duplicate = service.submit(job.definition_id, "synthetic-recheck")
    worker.run_job(duplicate.job_id, service.store, ds)
    repeated = json.loads((service.get(duplicate.job_id).output / "update.json").read_text())
    assert repeated["incremental_usage"]["provider_fetch"] == 0 and len(adapter.client.calls) == before
    reopened.run()
    assert not reopened.exception
    assert any("本次新增" in x.value for x in reopened.caption)
    # 终态后明确新点击会新建定义，但同一获批账本不能重置或重复发送已完成段。
    cloned = service.store.save_definition("maintenance", frozen)
    cloned_job = service.submit(cloned, "synthetic-new-click-same-approval")
    worker.run_job(cloned_job.job_id, service.store, ds)
    report = json.loads((service.get(cloned_job.job_id).output / "update.json").read_text())
    assert report["incremental_usage"]["provider_fetch"] == 0 and len(adapter.client.calls) == before


def _snapshot_rows(page):
    """按页面实际渲染的快照表读回；列名取自页面。"""
    frame = next(item.value for item in page.dataframe if "公开时点" in item.value.columns)
    return {str(row["产品"]): row for row in frame.to_dict("records")}


def _open_data_page(monkeypatch, root):
    """按 root 打开主网页数据页，并隔离 HETU_DATA_ROOT 使断言不随宿主机环境变化。"""
    monkeypatch.setenv("HETU_QUANT_ROOT", str(root))
    monkeypatch.delenv("HETU_DATA_ROOT", raising=False)
    page = AppTest.from_file(str(Path(app_module.__file__))).run()
    page.sidebar.radio(key="page_nav").set_value("数据").run()
    assert not page.exception
    return page


def test_snapshot_table_keeps_public_and_obtained_times(tmp_path, monkeypatch):
    from datetime import datetime
    from zoneinfo import ZoneInfo

    from factor_cases import local_volume_source
    from hetu_quant.models import DataRequest, data_request_to_dict

    authorized = data_request_to_dict(
        DataRequest(
            ("factor_calendar", "factor_daily"),
            (),
            date(2024, 1, 1),
            date(2024, 6, 30),
            datetime(2024, 4, 4, 9, tzinfo=ZoneInfo("Asia/Shanghai")),
            "daily_archive",
            mode="free",
        )
    )
    authorized_range = "2024-01-01 至 2024-06-30"

    def read(path, published):
        calendar = {"business_period": "2023-10-01 至 2023-12-31"}
        if published is not None:
            calendar["published_at"] = published
        store, _ = local_volume_source(
            path, source_metadata={"calendar": calendar}, request=authorized
        )
        return store, _snapshot_rows(_open_data_page(monkeypatch, store.root))

    complete, rows = read(tmp_path / "complete", "2023-10-01T09:00:00+08:00")
    row = rows["factor_calendar"]
    assert (row["公开时点"], row["取得时点"]) == ("2023-10-01 09:00", "2024-04-03 18:00")
    assert row["业务时点"] == "2023-10-01 至 2023-12-31"
    # 同一快照的另一来源项不借用日历产品的公开时刻，取得时间各自有据。
    assert rows["factor_daily"]["公开时点"] == "未知"
    assert rows["factor_daily"]["取得时点"] == row["取得时点"]
    assert all(item["公开时点"] != "2024-04-03 18:00" for item in rows.values())

    _, date_only_rows = read(tmp_path / "date-only", "2023-10-01")
    date_only = date_only_rows["factor_calendar"]
    assert date_only["公开时点"] == "2023-10-01"

    _, missing_rows = read(tmp_path / "missing", None)
    missing = missing_rows["factor_calendar"]
    assert missing["公开时点"] == "未知" and missing["取得时点"] == row["取得时点"]

    only_range = rows["factor_daily"]
    # 只有查询范围时业务时点保持未知，且范围不被塞进业务时点。
    assert only_range["业务时点"] == "未知" and authorized_range not in only_range["业务时点"]
    asserted_single_business_day = bool(
        re.fullmatch(r"\d{4}-\d{2}-\d{2}", str(only_range["业务时点"]).strip())
    )
    assert only_range["查询范围"] == authorized_range and not asserted_single_business_day

    # 限制公开信息时不泄露原时刻或原件坐标，其他独立获准时点仍在。
    config_path = complete.root / "data-products.json"
    config = json.loads(config_path.read_text(encoding="utf-8"))
    config["products"]["factor_daily"]["permission"]["status"] = "unverified"
    config_path.write_text(json.dumps(config, ensure_ascii=False), encoding="utf-8")
    # 本次更新失败文本可能带来源坐标或 URL：受限产品行不得原样显示，可读行照常显示。
    manifest_path = next((complete.root / "snapshots").glob("*/manifest.json"))
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    manifest["failures"] = [
        {"product_id": "factor_daily", "error": "下载失败 https://provider.example/secret?token=abc"},
        {"product_id": "factor_calendar", "error": "合成更新失败：字段缺失"},
    ]
    manifest_path.write_text(json.dumps(manifest, ensure_ascii=False), encoding="utf-8")
    limited = _snapshot_rows(_open_data_page(monkeypatch, complete.root))
    assert (limited["factor_daily"]["公开时点"], limited["factor_daily"]["取得时点"]) == (
        "受限",
        "受限",
    )
    assert limited["factor_daily"]["原始来源"] == "受限"
    assert limited["factor_daily"]["本次更新失败"] == "受限"
    assert limited["factor_calendar"]["本次更新失败"] == "合成更新失败：字段缺失"
    rendered = " ".join(str(value) for row in limited.values() for value in row.values())
    assert "provider.example" not in rendered and "token=abc" not in rendered
    assert limited["factor_calendar"]["公开时点"] == "2023-10-01 09:00"
    assert limited["factor_calendar"]["取得时点"] == "2024-04-03 18:00"


@pytest.mark.parametrize("same_root", [True, False])
def test_task_receipt_locates_actual_store(tmp_path, monkeypatch, same_root):
    import sys

    from hetu_quant.experiments import ExperimentStore
    from hetu_quant.jobs import JobService
    from test_data_sources import request
    from test_data_updates import maintenance_case

    ds, adapter, spec = maintenance_case(tmp_path)
    ds.prepare(request(start="2026-01-05", end="2026-01-05"))
    (ds.root / "data-products.json").write_text(json.dumps(ds.config))
    spec["products"].pop("ts_action_versions")
    (ds.root / "maintenance-contracts.json").write_text(json.dumps(spec))
    data_root = ds.root
    research_root = data_root if same_root else tmp_path / "research"
    monkeypatch.setenv("HETU_QUANT_ROOT", str(research_root))
    monkeypatch.setenv("HETU_DATA_ROOT", str(data_root))

    app = AppTest.from_file(str(Path(app_module.__file__))).run()
    empty_text = "\n".join(
        [str(item.value) for item in app.caption] + [str(item.value) for item in app.subheader]
    )
    sidebar_text = "\n".join(str(item.value) for item in app.sidebar.get("caption"))
    app.sidebar.radio(key="page_nav").set_value("数据").run()
    app.selectbox(key="maintenance_mode").set_value("paid")
    app.date_input(key="maintenance_target").set_value(date(2026, 1, 15))
    count = len(adapter.client.calls)
    app.button(key="maintenance_preview").click().run()
    assert not app.exception
    app.button(key="maintenance_submit").click().run()
    assert not app.exception and len(adapter.client.calls) == count

    data_service = JobService(ExperimentStore(data_root))
    research_service = JobService(ExperimentStore(research_root))
    created, = data_service.list()  # 唯一维护任务只在实际接收提交的数据根
    data_ids = [job.job_id for job in data_service.list()]
    research_ids = [job.job_id for job in research_service.list()]
    receipt_text = next(item.value for item in app.caption if "回执" in item.value)
    receipt_id = re.search(r"job-\d{8}T\d{6}-[0-9a-f]{8}", receipt_text).group(0)
    wrong_main_link = any(button.key == "maintenance_open_job" for button in app.button)
    assert "数据维护" in receipt_text
    assert str(data_root.resolve()) in receipt_text
    if same_root:
        assert "存放于研究根" in receipt_text
    else:
        assert "存放于数据根" in receipt_text
        assert "独立数据网页「任务列表」" in receipt_text and "hetu-data web --root" in receipt_text

    before_refresh_ids = data_ids
    if same_root:
        app.button(key="maintenance_open_job").click().run()
        assert not app.exception
        assert app.sidebar.radio(key="page_nav").value == "任务列表"
        found_id = app.selectbox(key="job_detail").value
        table = next(item.value for item in app.dataframe if "任务号" in item.value.columns)
        shown_label = table.set_index("任务号").loc[found_id, "状态"]
        shown_state = {label: state for state, label in app_module._JOB_LABELS.items()}[shown_label]
        app.button(key="refresh_jobs").click().run()
    else:
        monkeypatch.setattr(sys, "argv", ["app.py", "--root", str(data_root)])
        data_page = AppTest.from_file(str(DATA_APP)).run()
        assert not data_page.exception
        table = next(item.value for item in data_page.dataframe if "任务号" in item.value.columns)
        found_id = str(table.loc[table["任务号"] == receipt_id, "任务号"].iloc[0])
        shown_state = table.set_index("任务号").loc[found_id, "状态"]
        data_page.run()
    after_refresh_ids = [job.job_id for job in data_service.list()]

    assert receipt_id == created.job_id == found_id and shown_state == created.state
    assert (receipt_id in research_ids) == same_root
    assert receipt_id in data_ids and after_refresh_ids == before_refresh_ids
    assert "查询范围：研究根" in empty_text
    if same_root:
        assert "侧栏「任务列表」查询研究根" in sidebar_text
    else:
        assert "只查询研究根" in sidebar_text and "hetu-data web --root" in sidebar_text
    if not same_root:
        assert "当前研究根暂无任务" in empty_text and not wrong_main_link
        # 数据根还接收缺口更新等数据任务，指引不能只说维护任务。
        assert "维护、缺口更新" in empty_text and "维护、缺口更新" in sidebar_text
        app.sidebar.radio(key="page_nav").set_value("研究提交").run()
        app.radio(key="research_kind").set_value("数据请求").run()
        app.multiselect(key="data_products").set_value(["cn_a_daily"])
        app.text_input(key="data_as_of").set_value("2026-10-25T09:00:00+08:00").run()
        app.button(key="submit_data_job").click().run()
        assert not app.exception
        success_text = next(item.value for item in app.success if "已提交任务" in item.value)
        research_request_id = re.search(r"job-\d{8}T\d{6}-[0-9a-f]{8}", success_text).group(0)
        main_ids_after_request = [job.job_id for job in research_service.list()]
        assert research_request_id in main_ids_after_request
        # 缺口更新同样标识实际数据根，不给错误主跳转。
        app.sidebar.radio(key="page_nav").set_value("数据").run()
        app.multiselect(key="gap_products").set_value(["cn_trade_calendar"])
        app.button(key="update_data").click().run()
        assert not app.exception
        gap_text = next(item.value for item in app.success if "已提交任务" in item.value)
        gap_id = re.search(r"job-\d{8}T\d{6}-[0-9a-f]{8}", gap_text).group(0)
        assert "存放于数据根" in gap_text and "hetu-data web --root" in gap_text
        assert gap_id in [job.job_id for job in data_service.list()]
        assert gap_id not in [job.job_id for job in research_service.list()]
        # 只读核对：独立页继续按原权限显示非维护任务，只给元信息。
        data_page.run()
        assert any(
            gap_id in item.value and "仅显示元信息" in item.value for item in data_page.caption
        )
        assert not any(
            button.key in (f"cancel::{gap_id}", f"retry::{gap_id}") for button in data_page.button
        )

    # 第二会话重开与失效编号：只读恢复，零增量、零重试、零适配器调用。
    research_now = [(job.job_id, job.state) for job in research_service.list()]
    data_now = [(job.job_id, job.state) for job in data_service.list()]
    second = AppTest.from_file(str(Path(app_module.__file__))).run()
    second.session_state["suggested_job"] = "job-20260101T000000-deadbeef"
    second.run()
    assert any(
        "job-20260101T000000-deadbeef" in item.value and "不可读取" in item.value
        for item in second.warning
    )
    second.button(key="refresh_jobs").click().run()
    assert [(job.job_id, job.state) for job in research_service.list()] == research_now
    assert [(job.job_id, job.state) for job in data_service.list()] == data_now
    assert len(adapter.client.calls) == count

def test_data_request_click_cannot_submit_a_new_definition(tmp_path, monkeypatch):
    from hetu_quant.experiments import ExperimentStore
    from hetu_quant.jobs import JobService

    store, _ = build_case_store(tmp_path, make_backtest_case("coverage"))
    (store.root / "data-products.json").write_text(json.dumps(store.config))
    monkeypatch.setenv("HETU_QUANT_ROOT", str(store.root))
    monkeypatch.setenv("HETU_DATA_ROOT", str(store.root))
    page = AppTest.from_file(str(Path(app_module.__file__))).run()
    page.sidebar.radio(key="page_nav").set_value("研究提交").run()
    page.radio(key="research_kind").set_value("数据请求").run()
    page.text_input(key="data_as_of").set_value("2024-07-01T09:00:00+08:00")
    page.text_input(key="data_codes").set_value("A.SH").run()
    assert json.loads(page.json[0].value)["codes"] == ["A.SH"]

    page.text_input(key="data_codes").set_value("B.SH")
    page.button(key="submit_data_job").click().run()
    assert not page.exception
    assert any("本次未提交" in item.value for item in page.error)
    experiments = ExperimentStore(store.root)
    jobs = JobService(experiments)
    assert not jobs.list() and not experiments.list_definitions("data")

    page.run()
    assert not jobs.list()
    assert json.loads(page.json[0].value)["codes"] == ["B.SH"]
    page.button(key="submit_data_job").click().run()
    job, = jobs.list()
    assert job.state == "queued"
    assert experiments.read_definition(job.definition_id).codes == ("B.SH",)


def test_failed_submit_keeps_old_receipt_labelled(tmp_path, monkeypatch):
    """新提交失败后旧回执必须一直标为“上次已提交/本次未提交”，重绘不得变回绿色成功。

    走非排名的数据请求路径：排名提交受 06 准入约束，覆盖材料会被拒绝而到不了 _submit；
    本用例要验证的是真实页面提交与真实 _submit 抛错后的回执标注。
    """
    from hetu_quant.experiments import ExperimentStore
    from hetu_quant.jobs import JobService

    store, _ = build_case_store(tmp_path, make_backtest_case("coverage"))
    (store.root / "data-products.json").write_text(json.dumps(store.config))
    monkeypatch.setenv("HETU_QUANT_ROOT", str(store.root))
    monkeypatch.delenv("HETU_DATA_ROOT", raising=False)
    app = AppTest.from_file(str(Path(app_module.__file__))).run()
    app.sidebar.radio(key="page_nav").set_value("研究提交").run()
    app.radio(key="research_kind").set_value("数据请求").run()
    app.text_input(key="data_as_of").set_value("2024-07-01T09:00:00+08:00").run()
    app.button(key="submit_data_job").click().run()
    assert not app.exception
    service = JobService(ExperimentStore(store.root))
    job, = service.list()
    assert service.store.definition_kind(job.definition_id) == "data"
    assert any(job.job_id in str(item.value) for item in app.success)

    original_submit = app_module.JobService.submit

    def fail_submit(*_args, **_kwargs):
        raise ValueError("合成提交失败")

    monkeypatch.setattr(app_module.JobService, "submit", fail_submit)
    app.button(key="submit_data_job").click().run()
    assert not app.exception
    assert not any(job.job_id in str(item.value) for item in app.success)
    assert any("合成提交失败" in str(item.value) for item in app.error)
    first_caption = next(str(item.value) for item in app.caption if "上次已提交" in str(item.value))
    assert job.job_id in first_caption and "本次点击未提交新任务" in first_caption

    # 重绘不是新的提交：失败标记保持，旧任务不得重新显示为未标注的成功回执。
    for _ in range(2):
        app.run()
        assert not any(job.job_id in str(item.value) for item in app.success)
        assert any(
            job.job_id in str(item.value)
            and "上次已提交" in str(item.value)
            and "本次点击未提交新任务" in str(item.value)
            for item in app.caption
        )

    # 只有新的成功提交才清除标注并恢复成功回执；同一提交标识不新增任务。
    monkeypatch.setattr(app_module.JobService, "submit", original_submit)
    app.button(key="submit_data_job").click().run()
    assert not app.exception
    assert any(job.job_id in str(item.value) for item in app.success)
    assert not any("上次已提交" in str(item.value) for item in app.caption)
    assert [item.job_id for item in service.list()] == [job.job_id]
