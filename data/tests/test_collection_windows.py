"""Scheduled updates use the existing provider ledger and one daily publication."""

from dataclasses import replace

import pytest

from hetu_data import DataStore
from hetu_data.daily_store import daily_state, initialize_daily, scan_rows
from hetu_data.updates import execute_update, plan_update
from test_kernel_locking import kernel_case


def test_update_collects_same_day_before_publication(tmp_path, source_facts, monkeypatch):
    import json

    store, adapter, request, contracts = kernel_case(tmp_path, source_facts)
    initialize_daily(store)
    authorizations = store.root / "data-entitlements.json"
    grants = json.loads(authorizations.read_text())
    grants["grants"][0]["codes"].append("OTHER.SH")
    grants["grants"][0]["allowed_uses"] = [request.purpose]
    authorizations.write_text(json.dumps(grants))
    request = replace(request, codes=("SYNTH.SH", "OTHER.SH"))
    contracts["limits"].update(provider_fetch=2, upstream_product_requests=2,
                               network_attempts=2, requests_per_minute=500)
    plan = plan_update(request, store, contracts)
    original = adapter.client.query
    visible_during_requests = []

    def response(api, params, fields):
        visible_during_requests.append(daily_state(DataStore(store.root))[1])
        return original(api, params, fields)

    monkeypatch.setattr(adapter.client, "query", response)
    path = tmp_path / "usage.jsonl"
    result = execute_update(plan, store, path, cancelled=lambda: False, progress=lambda _: None)
    assert not result["failures"]
    assert visible_during_requests == [0, 0]
    days = result["daily_publication"]["days"]
    assert [row["day"] for row in days if row["replaced"]] == ["2026-01-05"]
    sequence = daily_state(store)[1]
    assert {row["values"]["code"] for row in scan_rows(store, sequence, "daily_bars")} == {"SYNTH.SH", "OTHER.SH"}
    later = plan_update(request, store, contracts)
    assert not later["segments"]
    assert later["counts"]["provider_fetch"] == 0
    assert later["reused_coverage"][0]["daily_sequence"] == sequence
    repeated = execute_update(plan, store, path, cancelled=lambda: False, progress=lambda _: None)
    assert repeated["actual_usage"] == result["actual_usage"]
    assert daily_state(store)[1] == sequence
    assert visible_during_requests == [0, 0]


def test_collection_clock_requires_documented_sessions():
    from datetime import date, datetime

    from hetu_data.catalog import CN
    from hetu_data.collection_windows import due_windows

    friday, saturday, sunday, monday = [date(2026, 1, day) for day in (9, 10, 11, 12)]
    calendar = {friday: True, saturday: False, sunday: False, monday: True}
    assert not due_windows(datetime(2026, 1, 9, 17, 29, tzinfo=CN), friday, calendar)
    assert [(item.name, item.target) for item in due_windows(
        datetime(2026, 1, 9, 17, 30, tzinfo=CN), friday, calendar,
    )] == [("close", friday)]
    assert [(item.name, item.target) for item in due_windows(
        datetime(2026, 1, 12, 8, 0, tzinfo=CN), friday, calendar,
    )] == [("close", friday), ("disclosures", friday), ("catchup", friday)]
    del calendar[saturday]
    assert all(item.name != "catchup" for item in due_windows(
        datetime(2026, 1, 12, 8, 0, tzinfo=CN), friday, calendar,
    ))


def test_a_later_window_does_not_send_an_unresolved_earlier_attempt_again(tmp_path, source_facts):
    from hetu_data.updates import _segment_identity, _write

    store, adapter, request, contracts = kernel_case(tmp_path, source_facts)
    initialize_daily(store)
    phase = plan_update(request, store, contracts)
    attempt = phase["segments"][0]
    attempt["collection_window"] = "morning-catchup"
    prior = _segment_identity({**attempt, "collection_window": "prior-close"})
    ledger = tmp_path / "usage.jsonl"
    _write(ledger, {"type": "approval_limits", "limits": phase["limits"]})
    _write(ledger, {"type": "started", "segment": prior})
    _write(ledger, {"type": "usage", "segment": prior, "usage": {"provider_fetch": 1, "network_attempts": 1}})
    report = execute_update(phase, store, ledger, cancelled=lambda: False, progress=lambda _: None)
    assert report["stop_reason"] == "uncertain"
    assert len(report["pending"]) == 1 and not report["failures"]
    assert not adapter.client.calls and report["incremental_usage"]["network_attempts"] == 0
    assert daily_state(store)[1] == 0


def test_due_window_uses_real_queue_without_prepreview_acquisition(tmp_path, source_facts):
    import json
    from datetime import datetime

    from hetu_data.catalog import CN, DataTaskStore
    from hetu_data.collection_windows import enqueue_windows
    from hetu_data.daily_store import publish_batch
    from hetu_data.jobs import JobService
    from hetu_data.worker import recover_stale_jobs, run_maintenance_job

    store, adapter, req, contracts = kernel_case(tmp_path, source_facts)
    initialize_daily(store)
    store.config["products"]["fixture_calendar"] = {
        "fee_class": "free", "permission": {"status": "declared_free"},
    }
    publish_batch(store, operation_id="proved-calendar", originals=(), coverage=(), records=[
        {"table": "calendar", "source": "synthetic", "values": {
            "product_id": "fixture_calendar", "date": str(req.start), "is_trading_day": True,
        }},
    ])
    tasks = DataTaskStore(store.root)
    filename = store.root / "maintenance-contracts.json"
    contracts["maintenance"] = {"start": str(req.start), "end": str(req.end),
                                "object_filter": {"codes": list(req.codes)}}
    contracts["collection_windows"] = {
        "enabled": False, "mode": "paid", "calendar_products": {"SH": ["fixture_calendar"]},
        "products": {"close": ["ts_a_daily"]},
    }
    filename.write_text(json.dumps(contracts))
    at = datetime(2026, 1, 5, 17, 30, tzinfo=CN)
    assert not enqueue_windows(store, tasks, at)[0]

    contracts["collection_windows"]["enabled"] = True
    filename.write_text(json.dumps(contracts))
    assert not enqueue_windows(store, tasks, at.replace(minute=29))[0]
    enqueued, _ = enqueue_windows(store, tasks, at)
    assert len(enqueued) == 1 and not adapter.client.calls
    assert not enqueue_windows(store, tasks, at)[0]
    job = run_maintenance_job(enqueued[0].job_id, tasks, store)
    assert job.state == "succeeded"
    assert len(adapter.client.calls) == 1
    assert not enqueue_windows(store, tasks, at)[0]
    result = json.loads((job.output / "update.json").read_text())
    assert str(req.start) in [day["day"] for day in result["daily_publication"]["days"] if day["replaced"]]
    first_sequence = daily_state(store)[1]

    # Simulate loss of the task acknowledgement after the catalogue and ledger both committed.
    service = JobService(tasks)
    service._update(job.job_id, state="running")
    assert [item.job_id for item in recover_stale_jobs(tasks, kinds=("maintenance",))] == [job.job_id]
    resumed, _ = enqueue_windows(store, tasks, at)
    assert len(resumed) == 1 and resumed[0].retry_of_job_id == job.job_id
    recovered = run_maintenance_job(resumed[0].job_id, tasks, store)
    assert recovered.state == "succeeded"
    restored_report = json.loads((recovered.output / "update.json").read_text())
    assert restored_report["daily_publication"] == result["daily_publication"]
    assert restored_report["incremental_usage"]["provider_fetch"] == 0
    assert len(adapter.client.calls) == 1
    assert daily_state(store)[1] == first_sequence
    assert not enqueue_windows(store, tasks, at)[0]


def test_catchup_freezes_closed_day_disclosures_without_querying_closed_day_quotes(tmp_path, source_facts):
    import json
    from datetime import date, datetime, timedelta

    from hetu_data.catalog import CN, DataTaskStore
    from hetu_data.collection_windows import enqueue_windows
    from hetu_data.daily_store import publish_batch

    store, adapter, request, contracts = kernel_case(tmp_path, source_facts)
    initialize_daily(store)
    configured = store.config["products"]
    configured["fixture_calendar"] = {"fee_class": "free", "permission": {"status": "declared_free"}}
    configured["fixture_disclosures"] = {
        "kind": "market", "provider": "local_file", "fee_class": "free", "tables": ["financial_reports"],
        "permission": {"status": "declared_free"},
    }
    friday, monday = date(2026, 1, 9), date(2026, 1, 12)
    publish_batch(store, operation_id="calendar", originals=(), coverage=(), records=[
        {"table": "calendar", "values": {
            "product_id": "fixture_calendar", "date": str(day), "is_trading_day": day.weekday() < 5,
        }} for day in (friday + timedelta(days=i) for i in range(4))
    ])
    contracts["products"]["fixture_disclosures"] = {"max_days": 31, "upstream_per_fetch": 1, "sdk_calls": 0}
    contracts["maintenance"] = {"start": str(friday), "end": str(monday),
                                "object_filter": {"codes": list(request.codes)}}
    contracts["collection_windows"] = {
        "enabled": True, "mode": "paid", "calendar_products": {"SH": ["fixture_calendar"]},
        "products": {"catchup": ["ts_a_daily", "fixture_disclosures"]},
    }
    (store.root / "maintenance-contracts.json").write_text(json.dumps(contracts))
    tasks = DataTaskStore(store.root)
    jobs, _ = enqueue_windows(store, tasks, datetime(2026, 1, 12, 8, 0, tzinfo=CN))
    assert len(jobs) == 1 and not adapter.client.calls
    definition = tasks.read_definition(jobs[0].definition_id)
    assert definition["collection"]["target"] == "2026-01-09"
    assert {item["product_id"]: (item["start"], item["end"]) for item in definition["segments"]} == {
        "ts_a_daily": ("2026-01-09", "2026-01-09"),
        "fixture_disclosures": ("2026-01-09", "2026-01-11"),
    }


@pytest.mark.parametrize("failure", [None, "confirmed", "uncertain", "narrowed_scope"])
def test_late_market_cap_waits_for_the_next_window(tmp_path, source_facts, monkeypatch, failure):
    import json
    import os
    from contextlib import closing
    from datetime import datetime, time, timedelta
    from pathlib import Path

    from hetu_data.catalog import CN, DataTaskStore
    from hetu_data.collection_windows import enqueue_windows
    from hetu_data.daily_read import pin_daily, read_daily_facts
    from hetu_data.daily_store import _connect, day_path, publish_batch
    from hetu_data.jobs import JobService
    from hetu_data.worker import recover_stale_jobs, run_maintenance_job

    store, adapter, request, contracts = kernel_case(tmp_path, source_facts)
    initialize_daily(store)
    codes = ("SYNTH.SH", "OTHER.SH")
    target = request.start
    next_open = target + timedelta(days=1)
    path = store.root / "data-entitlements.json"
    grants = json.loads(path.read_text())
    grants["grants"][0]["codes"] = list(codes)
    grants["grants"][0]["allowed_uses"] = ["daily_archive"]
    grants["grants"].append({**grants["grants"][0], "product_id": "ts_a_market_cap"})
    path.write_text(json.dumps(grants))
    store.config["products"]["fixture_calendar"] = {"fee_class": "free", "permission": {"status": "declared_free"}}
    (store.root / "data-products.json").write_text(json.dumps(store.config))
    publish_batch(store, operation_id="sessions", originals=(), coverage=(), records=[
        {"table": "calendar", "values": {"product_id": "fixture_calendar", "date": str(day),
                                         "is_trading_day": True}}
        for day in (target, next_open)
    ])
    contracts["maintenance"] = {"start": str(target), "end": str(next_open),
                                "object_filter": {"codes": list(codes)}}
    contracts["collection_windows"] = {
        "enabled": True, "mode": "paid", "calendar_products": {"SH": ["fixture_calendar"]},
        "products": {
            "close": ["ts_a_daily", "ts_a_market_cap"],
            "disclosures": ["ts_a_daily", "ts_a_market_cap"],
            "catchup": ["ts_a_daily"],
        },
    }
    can_retry = failure == "confirmed"
    limit = 5 if can_retry else 4
    contracts["limits"].update(provider_fetch=limit, network_attempts=limit, upstream_product_requests=limit,
                               retries=int(can_retry),
                               requests_per_minute=500)
    config = store.root / "maintenance-contracts.json"
    config.write_text(json.dumps(contracts))

    query = adapter.client.query
    failed = False

    def respond(api, params, fields):
        nonlocal failed
        lose_response = failure in {"confirmed", "uncertain"} and not failed
        if lose_response and api == "daily_basic" and params["ts_code"] == "OTHER.SH":
            failed = True
            adapter.client.calls.append((api, params, fields))
            if failure == "uncertain":
                raise KeyboardInterrupt("synthetic loss of response after send")
            raise ConnectionError("synthetic failure on the late source")
        if api == "daily_basic" and params["ts_code"] == "OTHER.SH":
            adapter.client.calls.append((api, params, fields))
            return source_facts.response(api, empty=True)
        return query(api, params, fields)

    monkeypatch.setattr(adapter.client, "query", respond)
    replacements = []
    replace_file = os.replace

    def record_replacement(source, destination, *args, **kwargs):
        replace_file(source, destination, *args, **kwargs)
        if Path(destination) == day_path(store.root, str(target)):
            replacements.append(daily_state(store)[1])

    monkeypatch.setattr(os, "replace", record_replacement)

    ran = []

    def poll(at):
        reopened = DataStore(store.root, providers={"tushare": adapter})
        tasks = DataTaskStore(store.root)
        jobs, gaps = enqueue_windows(reopened, tasks, at)
        for job in jobs:
            ran.append(run_maintenance_job(job.job_id, tasks, reopened))
        return [tasks.read_definition(job.definition_id)["collection"]["name"] for job in jobs], gaps

    def pending():
        with closing(_connect(store, readonly=True)) as conn:
            return [tuple(row) for row in conn.execute("SELECT product_id,start,end FROM daily_collection_pending")]

    assert poll(datetime.combine(target, time(17, 29), CN))[0] == []
    close_jobs, gaps = poll(datetime.combine(target, time(17, 30), CN))
    assert close_jobs == ["close"] and any("ts_a_market_cap" in gap for gap in gaps)
    assert pending() == [("ts_a_market_cap", str(target), str(target))]
    assert [(api, params["ts_code"]) for api, params, _ in adapter.client.calls] == [
        ("daily", "SYNTH.SH"), ("daily", "OTHER.SH"),
    ]

    contracts["products"]["ts_a_market_cap"] = contracts["products"]["ts_a_daily"]
    config.write_text(json.dumps(contracts))
    same_window_jobs, _ = poll(datetime.combine(target, time(18), CN))
    between_windows = pending()
    after_close = len(replacements)
    evening = datetime.combine(target, time(22, 30), CN)
    if failure == "narrowed_scope":
        contracts["maintenance"]["object_filter"]["codes"] = ["SYNTH.SH"]
        config.write_text(json.dumps(contracts))
    tasks = DataTaskStore(store.root)
    jobs, gaps = enqueue_windows(store, tasks, evening)
    assert len(jobs) == 1 and any("ts_a_market_cap" in gap for gap in gaps)
    assert pending() == [("ts_a_market_cap", str(target), str(target))]
    assert len(adapter.client.calls) == 2
    if failure == "uncertain":
        with pytest.raises(KeyboardInterrupt):
            run_maintenance_job(jobs[0].job_id, tasks, store)
        reopened = DataStore(store.root, providers={"tushare": adapter})
        tasks = DataTaskStore(store.root)
        interrupted, = recover_stale_jobs(tasks, kinds=("maintenance",))
        assert interrupted.job_id == jobs[0].job_id
        restarted, gaps = enqueue_windows(reopened, tasks, evening)
        assert len(restarted) == 1 and any("ts_a_market_cap" in gap for gap in gaps)
        resumed = run_maintenance_job(restarted[0].job_id, tasks, reopened)
        assert resumed.state == "failed"
        report = json.loads((resumed.output / "update.json").read_text())
        assert report["stop_reason"] == "uncertain"
        assert report["incremental_usage"]["network_attempts"] == 0 and len(adapter.client.calls) == 4
        assert pending() == [("ts_a_market_cap", str(target), str(target))]
        return

    evening_job = run_maintenance_job(jobs[0].job_id, tasks, store)
    if failure == "narrowed_scope":
        assert evening_job.state == "succeeded"
        assert poll(evening)[0] == []
        assert pending() == [("ts_a_market_cap", str(target), str(target))]
        return
    if can_retry:
        assert evening_job.state == "failed"
        assert pending() == [("ts_a_market_cap", str(target), str(target))]
        reopened = DataStore(store.root, providers={"tushare": adapter})
        tasks = DataTaskStore(store.root)
        enqueued, gaps = enqueue_windows(reopened, tasks, evening)
        assert not enqueued and any("ts_a_market_cap" in gap for gap in gaps)
        assert pending() == [("ts_a_market_cap", str(target), str(target))]
        retry = JobService(tasks).retry(evening_job.job_id, "explicit-late-source-retry")
        evening_job = run_maintenance_job(retry.job_id, tasks, reopened)
        assert evening_job.state == "succeeded", evening_job.reason
        assert evening_job.retry_of_job_id == jobs[0].job_id
    else:
        assert evening_job.state == "succeeded", evening_job.reason
    assert tasks.read_definition(evening_job.definition_id)["collection"]["name"] == "disclosures"
    assert poll(evening) == ([], ())
    assert pending() == []
    after_evening = len(replacements)
    morning_jobs, _ = poll(datetime.combine(next_open, time(8), CN))

    evening_replacements = 2 if can_retry else 1
    assert (after_close, after_evening - after_close, len(replacements) - after_evening) == (1, evening_replacements, 0)
    assert all(job.state == "succeeded" for job in ran), [(job.state, job.reason) for job in ran]
    assert same_window_jobs == []
    assert between_windows == [("ts_a_market_cap", str(target), str(target))]
    assert morning_jobs == ["catchup"]
    assert pending() == []
    assert [(api, params["ts_code"]) for api, params, _ in adapter.client.calls] == [
        ("daily", "SYNTH.SH"), ("daily", "OTHER.SH"),
        ("daily_basic", "SYNTH.SH"), ("daily_basic", "OTHER.SH"),
    ] + ([("daily_basic", "OTHER.SH")] if can_retry else [])
    ref = pin_daily(store)
    quotes = read_daily_facts(store, ref, "daily_bars", codes=codes, start=target, end=target,
                             columns=("code", "amount_cny"), purpose="daily_archive")["rows"]
    assert set(quotes.code) == set(codes) and quotes.amount_cny.sum() == 113560
    cap = read_daily_facts(store, ref, "market_cap", codes=codes, start=target, end=target,
                          columns=("code", "market_cap_cny"), purpose="daily_archive")["rows"]
    assert cap[["code", "market_cap_cny"]].values.tolist() == [["SYNTH.SH", 10000000]]


@pytest.mark.parametrize("late_scope", ["covering", "other_only", "other_purpose", "uncertain", "partial"])
def test_late_receipts_cover_pending_codes(tmp_path, source_facts, monkeypatch, late_scope):
    import json
    from contextlib import closing
    from datetime import datetime, time

    from hetu_data.catalog import CN, DataTaskStore
    from hetu_data.collection_windows import enqueue_windows
    from hetu_data.daily_store import _connect, publish_batch
    from hetu_data.worker import recover_stale_jobs, run_maintenance_job

    store, adapter, request, contracts = kernel_case(tmp_path, source_facts)
    initialize_daily(store)
    target = str(request.start)
    codes = ["SYNTH.SH", "OTHER.SH"]
    path = store.root / "data-entitlements.json"
    grants = json.loads(path.read_text())
    grants["grants"][0].update(codes=codes, allowed_uses=["daily_archive", request.purpose])
    grants["grants"].append({**grants["grants"][0], "product_id": "ts_a_market_cap"})
    path.write_text(json.dumps(grants))
    store.config["products"]["fixture_calendar"] = {"fee_class": "free", "permission": {"status": "declared_free"}}
    (store.root / "data-products.json").write_text(json.dumps(store.config))
    publish_batch(store, operation_id="sessions", originals=(), coverage=(), records=[
        {"table": "calendar", "values": {"product_id": "fixture_calendar", "date": target, "is_trading_day": True}},
    ])
    contracts["maintenance"] = {"start": target, "end": target, "object_filter": {"codes": ["SYNTH.SH"]}}
    contracts["collection_windows"] = {
        "enabled": True, "mode": "paid", "calendar_products": {"SH": ["fixture_calendar"]},
        "products": {"close": ["ts_a_daily", "ts_a_market_cap"], "disclosures": ["ts_a_market_cap"]},
    }
    contracts["limits"].update(provider_fetch=3, network_attempts=3, upstream_product_requests=3,
                               requests_per_minute=500)
    config = store.root / "maintenance-contracts.json"
    config.write_text(json.dumps(contracts))

    def pending():
        with closing(_connect(store, readonly=True)) as conn:
            return [tuple(row) for row in conn.execute(
                "SELECT product_id,start,end,scope FROM daily_collection_pending",
            )]

    tasks = DataTaskStore(store.root)
    (close_job,), _ = enqueue_windows(store, tasks, datetime.combine(request.start, time(17, 30), CN))
    assert run_maintenance_job(close_job.job_id, tasks, store).state == "succeeded"
    close_pending = [("ts_a_market_cap", target, target, json.dumps(["paid", "daily_archive", ["SYNTH.SH"]]))]
    assert pending() == close_pending

    contracts["products"]["ts_a_market_cap"] = contracts["products"]["ts_a_daily"]
    contracts["maintenance"]["object_filter"]["codes"] = ["OTHER.SH"] if late_scope == "other_only" else codes
    if late_scope == "other_purpose":
        contracts["collection_windows"]["purpose"] = request.purpose
    config.write_text(json.dumps(contracts))
    evening = datetime.combine(request.start, time(22, 30), CN)
    (queued,), queued_gaps = enqueue_windows(store, tasks, evening)
    assert pending() == close_pending and any("ts_a_market_cap" in gap for gap in queued_gaps)
    assert len(adapter.client.calls) == 1

    if late_scope == "uncertain":
        query = adapter.client.query

        def lost_response(api, params, fields):
            if api == "daily_basic" and params["ts_code"] == "SYNTH.SH":
                adapter.client.calls.append((api, params, fields))
                raise KeyboardInterrupt("synthetic loss of response after send")
            return query(api, params, fields)

        monkeypatch.setattr(adapter.client, "query", lost_response)
        with pytest.raises(KeyboardInterrupt):
            run_maintenance_job(queued.job_id, tasks, store)
        recover_stale_jobs(tasks, kinds=("maintenance",))
        tasks = DataTaskStore(store.root)
        (queued,), _ = enqueue_windows(store, tasks, evening)
    elif late_scope == "partial":
        query = adapter.client.query

        def reject_other(api, params, fields):
            if api == "daily_basic" and params["ts_code"] == "OTHER.SH":
                adapter.client.calls.append((api, params, fields))
                raise ConnectionError("synthetic OTHER.SH failure")
            return query(api, params, fields)

        monkeypatch.setattr(adapter.client, "query", reject_other)

    finished = run_maintenance_job(queued.job_id, tasks, store)
    report = json.loads((finished.output / "update.json").read_text())
    completed = sorted(code for segment in report["completed"] if segment["product_id"] == "ts_a_market_cap"
                       for code in segment["codes"])
    expected = (["OTHER.SH"] if late_scope in {"other_only", "uncertain"} else
                ["SYNTH.SH"] if late_scope == "partial" else sorted(codes))
    assert completed == expected
    assert finished.state == ("failed" if late_scope in {"uncertain", "partial"} else "succeeded")
    if late_scope == "uncertain":
        assert report["stop_reason"] == "uncertain"

    calls = [(api, params["ts_code"]) for api, params, _ in adapter.client.calls]
    reopened = DataStore(store.root, providers={"tushare": adapter})
    new_jobs, gaps = enqueue_windows(reopened, DataTaskStore(store.root), evening)
    remaining = pending()
    print(f"{late_scope}: completed={completed}, state={finished.state}, "
          f"pending={remaining}, gaps={gaps}, calls={calls}")
    assert not new_jobs
    assert [(api, params["ts_code"]) for api, params, _ in adapter.client.calls] == calls
    assert [code for api, code in calls if api == "daily"] == ["SYNTH.SH"]
    if late_scope == "covering":
        assert not remaining and not gaps
    elif late_scope == "partial":
        failure, = report["failures"]
        assert failure["codes"] == ["OTHER.SH"] and "synthetic OTHER.SH failure" in failure["reason"]
        assert not remaining and not any("interface contract missing" in gap for gap in gaps)
        assert any("OTHER.SH" in gap and "synthetic OTHER.SH failure" in gap for gap in gaps)
    else:
        assert remaining == close_pending and any("ts_a_market_cap" in gap for gap in gaps)


def test_cutover_preserves_maintenance_ownership_and_usage(tmp_path, source_facts):
    import json
    from datetime import timedelta

    from hetu_data.access import AccessDenied
    from hetu_data.catalog import DataTaskStore
    from hetu_data.daily_coverage import read_daily_coverage
    from hetu_data.daily_cutover import activate_daily, register_cutover, rollback_daily
    from hetu_data.daily_read import pin_daily
    from hetu_data.jobs import JobService, submit_update_plan
    from hetu_data.updates import _read_events
    from hetu_data.worker import approved_usage_ledger, run_maintenance_job

    legacy, adapter, request, contracts = kernel_case(tmp_path, source_facts)
    adapter.client.empty = True
    shadow, fallback, control = (tmp_path / name for name in ("shadow", "fallback", "control"))
    grant = legacy.root / "data-entitlements.json"
    document = json.loads(grant.read_text())
    document["grants"][0]["allowed_operations"].append("migrate")
    document["grants"][0]["allowed_uses"] = ["daily_archive"]
    grant.write_text(json.dumps(document))
    request = replace(request, purpose="daily_archive")
    contracts["products"]["ts_a_daily"]["max_days"] = 1
    contracts["limits"].update(provider_fetch=3, upstream_product_requests=3, network_attempts=3,
                               requests_per_minute=500)
    contracts["maintenance"] = {"start": str(request.start), "end": str(request.end + timedelta(days=2)),
                                "object_filter": {"codes": list(request.codes)}}
    contract_file = "maintenance-contracts.json"
    (legacy.root / contract_file).write_text(json.dumps(contracts))
    for root in (shadow, fallback):
        root.mkdir()
        (root / grant.name).write_bytes(grant.read_bytes())
        initialize_daily(DataStore(root, providers={}))
    (fallback / contract_file).write_text(json.dumps(contracts))
    register_cutover(control, legacy.root)

    def submit(store, offset, *, start_offset=None):
        start = request.start + timedelta(days=offset if start_offset is None else start_offset)
        end = request.start + timedelta(days=offset)
        frozen = plan_update(replace(request, start=start, end=end), store, contracts)
        return submit_update_plan(DataTaskStore(store.root), frozen, f"synthetic-session-{offset}")

    def charge(root):
        events = _read_events(approved_usage_ledger(root, contracts["limits"]["approved_scope_ref"]))
        return sum(event.get("usage", {}).get("network_attempts", 0) for event in events)

    tasks = DataTaskStore(legacy.root)
    waiting = JobService(tasks).claim(submit(legacy, 1, start_offset=0).job_id)
    first = run_maintenance_job(submit(legacy, 0).job_id, tasks, legacy)
    assert first.state == "succeeded" and charge(legacy.root) == 1
    assert len(tasks.read_definition(waiting.definition_id)["segments"]) == 2
    assert waiting.state == "running"
    with pytest.raises(AccessDenied, match="maintenance contract"):
        activate_daily(control, shadow, fallback)
    assert DataStore(control, providers={}).root == legacy.root.resolve()
    assert JobService(tasks).get(waiting.job_id).state == "running"
    assert charge(shadow) == 0 and len(adapter.client.calls) == 1

    mismatched = {**contracts, "limits": {**contracts["limits"], "network_attempts": 4}}
    (shadow / contract_file).write_text(json.dumps(mismatched))
    with pytest.raises(AccessDenied, match="maintenance contract"):
        activate_daily(control, shadow, fallback)
    assert DataStore(control, providers={}).root == legacy.root.resolve()
    (shadow / contract_file).write_text(json.dumps(contracts, sort_keys=True))
    activate_daily(control, shadow, fallback)
    current = DataStore(control, providers={"tushare": adapter})
    queue = DataTaskStore(current.root)
    assert current.root == shadow and charge(shadow) == 1
    assert JobService(queue).get(waiting.job_id).state == "queued"
    assert JobService(queue).get(first.job_id).state == "succeeded"
    assert (JobService(queue).get(first.job_id).output / "update.json").is_file()
    with pytest.raises(AccessDenied, match="inactive"):
        submit(legacy, 2)
    waiting_again = submit(current, 2, start_offset=1)
    assert len(queue.read_definition(waiting_again.definition_id)["segments"]) == 2
    done = run_maintenance_job(waiting.job_id, queue, current)
    assert done.state == "succeeded" and charge(shadow) == 2, done.reason

    stale_worker = JobService(queue).get(waiting_again.job_id)
    rollback_daily(control)
    restored = DataStore(control, providers={"tushare": adapter})
    queue = DataTaskStore(restored.root)
    assert restored.root == fallback and charge(fallback) == 2
    assert JobService(queue).get(waiting.job_id).state == "succeeded"
    assert JobService(queue).get(waiting_again.job_id).state == "queued"
    with pytest.raises(AccessDenied, match="inactive"):
        run_maintenance_job(stale_worker.job_id, DataTaskStore(current.root), current)
    restored_job = run_maintenance_job(waiting_again.job_id, queue, restored)
    assert restored_job.state == "succeeded" and charge(fallback) == 3, restored_job.reason
    rollback_daily(control)
    assert len(adapter.client.calls) == charge(fallback) == 3
    events = _read_events(approved_usage_ledger(fallback, contracts["limits"]["approved_scope_ref"]))
    dates = ["2026-01-05", "2026-01-06", "2026-01-07"]
    assert [event["segment"]["start"] for event in events if event["type"] == "completed"] == dates
    assert [(event["segment"]["start"], event["response"]["rows"], event["response"]["failed"])
            for event in events if event["type"] == "response"] == [(day, 0, False) for day in dates]
    coverage = read_daily_coverage(restored, pin_daily(restored), "daily_bars", request.purpose, None)
    assert [entry.get("coverage") or [entry["start"], entry["end"]] for entry in coverage
            if entry.get("code") == "SYNTH.SH" or entry.get("partition") == "code=SYNTH.SH|month=2026-01"] == [
        [day, day] for day in dates
    ]


def test_idle_scheduled_worker_releases_the_data_writer_lock(tmp_path, monkeypatch):
    import time
    from concurrent.futures import ThreadPoolExecutor
    from threading import Event
    from types import SimpleNamespace

    from hetu_data import worker
    from hetu_data.daily_store import publish_batch

    store = DataStore(tmp_path)
    initialize_daily(store)
    idle, finish = Event(), Event()

    def pause(_):
        idle.set()
        assert finish.wait(10)
        raise KeyboardInterrupt

    monkeypatch.setattr(worker, "time", SimpleNamespace(sleep=pause, monotonic=time.monotonic))
    with ThreadPoolExecutor(max_workers=1) as executor:
        running = executor.submit(worker.main, ["--root", str(tmp_path), "--scheduled"])
        try:
            assert idle.wait(10)
            publish_batch(store, operation_id="manual", originals=(), coverage=(), records=[{
                "table": "daily_bars", "values": {"product_id": "cn_a_daily", "date": "2026-01-05",
                                                "code": "SYNTH.SH", "close_raw": 10},
            }])
            assert daily_state(store)[1] == 1
        finally:
            finish.set()
        with pytest.raises(KeyboardInterrupt):
            running.result(timeout=10)


def test_resident_worker_follows_the_control_root_after_cutover(tmp_path, monkeypatch):
    import time
    from concurrent.futures import ThreadPoolExecutor
    from threading import Event
    from types import SimpleNamespace

    from hetu_data import worker
    from hetu_data.daily_cutover import activate_daily, register_cutover
    from hetu_data.locking import WorkerBusy, worker_lock

    old, new, fallback, control = (tmp_path / name for name in ("old", "new", "fallback", "control"))
    old.mkdir()
    initialize_daily(DataStore(new, providers={}))
    initialize_daily(DataStore(fallback, providers={}))
    register_cutover(control, old)
    initial_idle, handoff, next_idle, finish = Event(), Event(), Event(), Event()

    def pause(_):
        if not initial_idle.is_set():
            initial_idle.set()
            assert handoff.wait(10)
            return
        next_idle.set()
        assert finish.wait(10)
        raise KeyboardInterrupt

    monkeypatch.setattr(worker, "time", SimpleNamespace(sleep=pause, monotonic=time.monotonic))
    with ThreadPoolExecutor(max_workers=1) as executor:
        running = executor.submit(worker.main, ["--root", str(control), "--scheduled"])
        try:
            assert initial_idle.wait(10)
            activate_daily(control, new, fallback)
            handoff.set()
            assert next_idle.wait(10)
            with worker_lock(old, filename="data-scheduler.lock"), pytest.raises(WorkerBusy):
                with worker_lock(new, filename="data-scheduler.lock"):
                    pass
        finally:
            handoff.set()
            finish.set()
        with pytest.raises(KeyboardInterrupt):
            running.result(timeout=10)
