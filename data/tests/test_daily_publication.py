"""按日存储的离线写入边界。"""

import json
import multiprocessing
import os
from datetime import date, datetime

import pyarrow.parquet as pq
import pytest

from hetu_data import DataRequest, DataStore
from hetu_data.catalog import CN


def record(table, **values):
    return {"table": table, "values": values, "source": "fixture"}


def test_route_business_dates_and_intervals(tmp_path):
    from hetu_data.daily_store import initialize_daily, operation_receipt, publish_batch

    store = DataStore(tmp_path)
    identity = initialize_daily(store)
    assert initialize_daily(DataStore(tmp_path)) == identity
    ref = publish_batch(
        store, operation_id="initial",
        records=[
            record("daily_bars", code="SYNTH.SH", date="2024-01-25", close_raw=9),
            record("daily_bars", code="SYNTH.SH", date="2024-01-26", close_raw=10),
            record("financial_reports", code="SYNTH.SH", report_period="2023Q4",
                   available_at="2024-01-26T17:00:00Z"),
            record("historical_securities", code="SYNTH.SH", valid_from="2024-01-01", listed=True),
            record("corporate_actions", code="SYNTH.SH", ex_date="2024-01-29"),
        ],
        originals=(), coverage=(),
    )
    paths = sorted(tmp_path.glob("days/*/*/*.parquet"))
    assert [path.stem for path in paths] == ["2024-01-25", "2024-01-26", "2024-01-27"]
    assert [pq.read_table(path)["table_name"].to_pylist() for path in paths] == [
        ["daily_bars"], ["daily_bars"], ["financial_reports"],
    ]
    receipt = operation_receipt(store, ref)
    assert [step["day"] for step in receipt["days"]] == [
        None, "2024-01-25", "2024-01-26", "2024-01-27",
    ]
    assert receipt["status"] == "complete"
    assert receipt["members"][0]["day"] is None


def test_versions_independent_events_and_replay(tmp_path):
    from hetu_data.daily_store import initialize_daily, operation_receipt, publish_batch

    store = DataStore(tmp_path)
    initialize_daily(store)
    same_day = {"code": "SYNTH.SH", "date": "2024-01-26"}
    day_rows = [
        record("daily_bars", **same_day, close_raw=10, volume_shares=100),
        {**record("daily_bars", **same_day, close_raw=11), "source": "witness"},
    ]
    declarations = [
        record("corporate_actions", code="SYNTH.SH", ex_date="2024-01-30", d=2,
               event_id=event, available_at="2024-01-27T11:00:00+08:00")
        for event in ("d1", "d2")
    ]
    ref = publish_batch(store, operation_id="first", records=[*day_rows, *declarations], originals=(), coverage=())
    files = {path: path.stat().st_ino for path in tmp_path.glob("days/*/*/*.parquet")}
    replay = publish_batch(
        store, operation_id="repeat", records=day_rows + declarations, originals=(), coverage=(),
    )
    assert replay != ref
    assert {path: path.stat().st_ino for path in files} == files
    receipt = operation_receipt(store, replay)
    assert len(receipt["members"]) == 4
    assert [step["replaced"] for step in receipt["days"]] == [False, False]
    action_day = tmp_path / "days/2024/01/2024-01-27.parquet"
    assert len(pq.read_table(action_day)) == 2
    with pytest.raises(ValueError, match="operation"):
        publish_batch(store, operation_id="first", records=day_rows, originals=(), coverage=())


def test_import_and_prepare_return_operation_scope(tmp_path):
    from hetu_data.daily_store import initialize_daily

    root = tmp_path / "isolated"
    store = DataStore(root)
    initialize_daily(store)
    day = "2024-01-26"
    raw = tmp_path / "bars.csv"
    raw.write_text(
        "date,code,open_raw,high_raw,low_raw,close_raw,volume_shares,amount_cny\n"
        f"{day},SYNTH.SH,10,10,10,10,100,1000\n"
        f"{day},NEW.SH,11,11,11,11,120,1320\n",
    )
    manifest = tmp_path / "manifest.json"
    manifest.write_text(json.dumps({"items": [{
        "product_id": "cn_a_daily", "table": "daily_bars", "files": [raw.name],
        "source": {"name": "fixture", "obtained_at": "2024-01-26T16:00:00+08:00",
                   "permission_basis": "synthetic", "fee_class": "free"},
    }]}))
    first = store.import_files(manifest, (raw,))
    assert set(store.read_table(first, "daily_bars")["code"]) == {"SYNTH.SH", "NEW.SH"}
    paths = list(root.glob("days/*/*/*.parquet"))
    assert [path.stem for path in paths] == [day]
    assert not list((root / "snapshots").glob("*/tables"))
    req = DataRequest(("cn_a_daily",), ("SYNTH.SH",), date.fromisoformat(day), date.fromisoformat(day),
                      datetime(2024, 1, 26, 16, tzinfo=CN), "daily_archive")
    prepared = store.prepare(req, allow_acquire=False)
    assert store.read_table(prepared, "daily_bars")["code"].tolist() == ["SYNTH.SH"]
    assert not list((root / "snapshots").glob("*/tables"))


@pytest.mark.parametrize("batch", [False, True])
def test_imported_explicit_replacement_uses_its_registered_publication_clock(tmp_path, batch):
    from hetu_data.daily_read import pin_daily, read_daily_facts
    from hetu_data.daily_store import initialize_daily

    store = DataStore(tmp_path / "store")
    initialize_daily(store)
    business_day = date(2024, 1, 31)

    def publish(name, value, published, before=None):
        file = tmp_path / f"{name}.csv"
        other = f"{business_day},OTHER.SH,20\n" if batch else ""
        file.write_text(f"date,code,close_raw\n{business_day},SYNTH.SH,{value}\n" + other)
        manifest = tmp_path / f"{name}.json"
        source = {"name": "synthetic", "obtained_at": "2024-02-03T17:00:00+08:00",
                  "permission_basis": "synthetic", "fee_class": "free", "published_at": published,
                  "coordinate": "synthetic-registration", "revision_id": name}
        if before:
            source["supersedes"] = before
        manifest.write_text(json.dumps({"items": [{"table": "daily_bars", "product_id": "cn_a_daily",
                                                  "files": [file.name], "source": source}]}))
        return store.import_files(manifest, (file,))

    original = publish("old", 10, "2024-01-31T14:59:00+08:00")
    correction = publish("new", 12, "2024-02-02T10:00:00+08:00", before="old")
    assert store.read_table(original, "daily_bars").query("code == 'SYNTH.SH'").close_raw.tolist() == [10]
    assert store.read_table(correction, "daily_bars").query("code == 'SYNTH.SH'").close_raw.tolist() == [12]

    def close(as_of=None):
        return read_daily_facts(store, pin_daily(store), "daily_bars", codes=("SYNTH.SH",),
                                start=business_day, end=business_day, columns=("close_raw",),
                                purpose="daily_archive", as_of=as_of)["rows"].close_raw.tolist()

    assert close() == [12]
    assert close(datetime(2024, 1, 31, 15, tzinfo=CN)) == [10]
    for cutoff, expected, filename in (
        (datetime(2024, 1, 31, 15, tzinfo=CN), 10, "old.csv"),
        (datetime(2024, 2, 2, 15, tzinfo=CN), 12, "new.csv"),
    ):
        request = DataRequest(("cn_a_daily",), ("SYNTH.SH",), business_day, business_day, cutoff, "daily_archive")
        prepared = store.prepare(request, allow_acquire=False)
        frame = store.read_table(prepared, "daily_bars")
        assert frame.close_raw.tolist() == close(cutoff) == [expected]
        assert frame.source_ref.tolist()[0].endswith(filename)


def _publish_in_child(root, point, operation):
    from hetu_data import daily_store

    os_replace = daily_store.os.replace
    original_finish = daily_store._finish_pending

    def replace(source, target):
        if str(target).endswith(".parquet") and point == "before_replace":
            os._exit(65)
        os_replace(source, target)
        if str(target).endswith(".parquet") and point == "after_replace":
            os._exit(65)

    def finish(store, conn):
        pending = conn.execute("SELECT * FROM daily_pending").fetchone() is not None
        original_finish(store, conn)
        if pending and point == "after_commit":
            os._exit(65)

    daily_store.os.replace = replace
    daily_store._finish_pending = finish
    daily_store.publish_batch(DataStore(root), operation_id=operation, records=[
        record("market_cap", code="SYNTH.SH", date="2024-01-26", market_cap_cny=500),
    ], originals=(), coverage=())


def test_disk_full_leaves_completed_day_readable_and_other_day_pending(tmp_path, monkeypatch):
    import errno

    from hetu_data import daily_store
    from hetu_data.models import SnapshotRef

    store = DataStore(tmp_path)
    daily_store.initialize_daily(store)
    observations = [record("daily_bars", code="SYNTH.SH", date=day, close_raw=amount)
                    for day, amount in (("2024-01-25", 10), ("2024-01-26", 12))]
    normal_write = daily_store.pq.write_table

    def out_of_space(table, target, **kwargs):
        if target.name == "2024-01-26.pending":
            target.write_bytes(b"incomplete staging output")
            raise OSError(errno.ENOSPC, "isolated disk-full fault")
        normal_write(table, target, **kwargs)

    given = {"operation_id": "two-days", "records": observations, "originals": (), "coverage": ()}
    with monkeypatch.context() as injected:
        injected.setattr(daily_store.pq, "write_table", out_of_space)
        with pytest.raises(OSError) as raised:
            daily_store.publish_batch(store, **given)
        assert raised.value.errno == errno.ENOSPC
    first_day = daily_store.day_path(tmp_path, "2024-01-25")
    first_inode = first_day.stat().st_ino
    receipt = daily_store.operation_receipt(store, SnapshotRef("two-days", tmp_path))
    assert receipt["status"] == "pending" and receipt["remaining"] == ["2024-01-26"]
    fixed_sequence = daily_store.daily_state(store)[1]
    assert [row["values"]["close_raw"] for row in daily_store.scan_rows(store, fixed_sequence, "daily_bars")] == [10]
    ref = daily_store.publish_batch(DataStore(tmp_path), **given)
    assert daily_store.operation_receipt(store, ref)["status"] == "complete"
    assert first_day.stat().st_ino == first_inode
    assert sorted(path.stem for path in tmp_path.glob("days/*/*/*.parquet")) == ["2024-01-25", "2024-01-26"]


@pytest.mark.parametrize("point,visible", [
    ("before_replace", 1), ("after_replace", 1), ("after_commit", 2),
])
def test_resume_day_at_publish_boundary(tmp_path, point, visible):
    from hetu_data.daily_store import (
        daily_state,
        initialize_daily,
        operation_receipt,
        publish_batch,
        recover_pending,
        scan_rows,
    )

    store = DataStore(tmp_path)
    initialize_daily(store)
    publish_batch(store, operation_id="original", records=[
        record("daily_bars", code="SYNTH.SH", date="2024-01-26", close_raw=10),
    ], originals=(), coverage=())
    original_sequence = daily_state(store)[1]
    ctx = multiprocessing.get_context("spawn")
    process = ctx.Process(target=_publish_in_child, args=(tmp_path, point, "amend"))
    process.start()
    process.join(timeout=15)
    assert process.exitcode == 65
    assert daily_state(store)[1] == visible
    assert scan_rows(store, original_sequence, "market_cap") == []
    recover_pending(DataStore(tmp_path))
    ref = publish_batch(store, operation_id="amend", records=[
        record("market_cap", code="SYNTH.SH", date="2024-01-26", market_cap_cny=500),
    ], originals=(), coverage=())
    assert daily_state(store)[1] == 2
    assert operation_receipt(store, ref)["days"] == [{"day": "2024-01-26", "sequence": 2, "replaced": True}]
    assert scan_rows(store, 2, "market_cap")[0]["values"]["market_cap_cny"] == 500
    assert scan_rows(store, 2, "daily_bars")[0]["values"]["close_raw"] == 10


def test_two_writers_merge_same_day(tmp_path):
    from hetu_data.daily_store import daily_state, initialize_daily, publish_batch, scan_rows
    from hetu_data.locking import worker_lock

    store = DataStore(tmp_path)
    initialize_daily(store)
    ctx = multiprocessing.get_context("spawn")
    with worker_lock(tmp_path):
        first = ctx.Process(target=_publish_in_child, args=(tmp_path, "competing", "cap"))
        first.start()
        first.join(timeout=15)
        assert first.exitcode == 1
        publish_batch(store, operation_id="quote", records=[
            record("daily_bars", code="SYNTH.SH", date="2024-01-26", amount_cny=900),
        ], originals=(), coverage=())
    resumed = ctx.Process(target=_publish_in_child, args=(tmp_path, "competing", "cap"))
    resumed.start()
    resumed.join(timeout=15)
    assert resumed.exitcode == 0
    state = daily_state(store)
    assert [row["values"]["amount_cny"] for row in scan_rows(store, state[1], "daily_bars")] == [900]
    assert [row["values"]["market_cap_cny"] for row in scan_rows(store, state[1], "market_cap")] == [500]
    assert len(list(tmp_path.glob("days/*/*/*.parquet"))) == 1


def test_collecting_a_hundred_rows_replaces_one_day_once(tmp_path, monkeypatch):
    from hetu_data import daily_store

    store = DataStore(tmp_path)
    daily_store.initialize_daily(store)
    dates = []
    replace = daily_store.os.replace

    def count(source, dest):
        if str(dest).endswith(".parquet"):
            dates.append(dest.stem)
        replace(source, dest)

    monkeypatch.setattr(daily_store.os, "replace", count)
    records = [record("daily_bars", code=f"S{idx:05d}.SH", date="2024-01-26", amount_cny=idx)
               for idx in range(100)]
    for operation in ("initial", "independent-replay"):
        daily_store.publish_batch(store, operation_id=operation, records=records, originals=(), coverage=())
    assert dates == ["2024-01-26"]
    assert len(daily_store.scan_rows(store, 1, "daily_bars")) == 100
    assert sum(row["values"]["amount_cny"] for row in daily_store.scan_rows(store, 1, "daily_bars")) == 4950
