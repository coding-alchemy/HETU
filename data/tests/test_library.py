import json
import os
from datetime import date, datetime
from pathlib import Path
from zoneinfo import ZoneInfo

import pandas as pd
import pytest

from hetu_data import DataRequest, DataStore
from hetu_data.access import AccessDenied
from hetu_data.library import load_library, publish_library, query_library, query_library_sql
from hetu_data.providers.tushare import TushareProvider

START, END = date(2026, 1, 5), date(2026, 1, 6)
CODES = ("SYNTH.SH",)


def _shard(root, facts, day, price=10, *, refresh=False):
    root.mkdir(parents=True, exist_ok=True)
    (root / "data-entitlements.json").write_text(json.dumps({"grants": [dict(
        product_id="ts_a_daily", approved_scope_ref="synthetic", license_ref="synthetic",
        allowed_operations=["read", "acquire"], markets=["SH"], codes=list(CODES),
        start="2000-01-01", end="2099-12-31", acquire_until="2099-12-31", retained_use=False,
    )]}))

    class Client:
        def query(self, api, params, fields):
            return facts.response(day=day.strftime("%Y%m%d"), price=price)

    store = DataStore(root, providers={"tushare": TushareProvider(client=Client())})
    ref = store.prepare(DataRequest(
        ("ts_a_daily",), CODES, day, day, datetime(2026, 1, 7, tzinfo=ZoneInfo("Asia/Shanghai")),
        "daily_archive", mode="paid", refresh_from=day if refresh else None,
    ))
    return dict(root=str(root), snapshot_id=ref.snapshot_id, tables=["daily_bars"])


def test_publish_accumulates_registered_shards(tmp_path, source_facts):
    history = _shard(tmp_path / "history", source_facts, START)
    increment = _shard(tmp_path / "increment", source_facts, END, price=11)
    _shard(tmp_path / "unregistered", source_facts, START, price=30)
    store = DataStore(tmp_path / "library")
    first = publish_library(store, asset_snapshots=(history,))
    assert first is not None
    fixed = store.root / "libraries" / first.library_id / "manifest.json"
    prior = fixed.read_bytes()
    both = publish_library(store, asset_snapshots=(increment, history), previous=first)
    manifest = load_library(store, both)
    assert fixed.read_bytes() == prior
    assert len(manifest["table_files"]) == 2
    assert not list(store.root.rglob("*.parquet"))
    assert {s["root"] for s in manifest["sources"]} == {history["root"], increment["root"]}
    assert query_library(store, both, codes=CODES, start=START, end=END)["bars"].date.tolist() == [
        START.isoformat(), END.isoformat(),
    ]
    assert query_library(store, first, codes=CODES, start=START, end=END)["bars"].date.tolist() == [START.isoformat()]


def test_library_revision_and_source_conflicts(tmp_path, source_facts):
    left = _shard(tmp_path / "original", source_facts, START)
    duplicate = _shard(tmp_path / "duplicate", source_facts, START)
    right = _shard(tmp_path / "conflict", source_facts, START, price=11)
    store = DataStore(tmp_path / "library")
    ref = publish_library(store, asset_snapshots=(left, duplicate, right))
    assert ref is not None
    result = query_library(store, ref, codes=CODES, start=START, end=END, columns=("close_raw",))
    assert result["status"] == "limited"
    assert result["bars"].close_raw.tolist() == [11, 10] or result["bars"].close_raw.tolist() == [10, 11]
    assert len(result["sources"]) == 3
    assert "conflicting_bars" in set(result["gaps"].reason)


def test_library_queries_pin_selection_and_permissions(tmp_path, source_facts):
    left = _shard(tmp_path / "history", source_facts, START)
    right = _shard(tmp_path / "increment", source_facts, END, price=11)
    store = DataStore(tmp_path / "library")
    first = publish_library(store, asset_snapshots=(left,))
    assert first is not None
    predicate = {"field": "close_raw", "op": "ge", "value": 10}
    before = query_library(store, first, codes=CODES, start=START, end=END, predicates=(predicate,))
    combined = publish_library(store, asset_snapshots=(right,), previous=first)
    predicate["value"] = 90
    frozen = before["selection"]
    assert frozen["predicates"][0]["value"] == 10
    sql = "SELECT * FROM daily_bars"
    pd.testing.assert_frame_equal(before["bars"], query_library_sql(store, frozen, sql), check_dtype=False)
    scoped = query_library(store, combined, codes=CODES, start=START, end=END,
                           daily_products={(left["root"], left["snapshot_id"]): ("ts_a_daily",)})
    pd.testing.assert_frame_equal(before["bars"], scoped["bars"], check_dtype=False)
    pd.testing.assert_frame_equal(scoped["bars"], query_library_sql(store, scoped["selection"], sql), check_dtype=False)
    for unsafe in ("SELECT * FROM read_parquet('/absent')", "DELETE FROM daily_bars", "SELECT 1; SELECT 2",
                   "SELECT * FROM duckdb_settings()"):
        with pytest.raises((ValueError, AccessDenied)):
            query_library_sql(store, frozen, unsafe)
    grant = Path(left["root"]) / "data-entitlements.json"
    doc = json.loads(grant.read_text())
    doc["grants"][0]["codes"] = []
    grant.write_text(json.dumps(doc))
    with pytest.raises(AccessDenied):
        query_library_sql(store, frozen, sql)


def test_listing_reads_small_published_summaries(tmp_path, source_facts, monkeypatch):
    from hetu_data.library import list_libraries

    shard = _shard(tmp_path / "history", source_facts, START)
    store = DataStore(tmp_path / "library")
    ref = publish_library(store, asset_snapshots=(shard,))
    original = Path.read_text

    def bounded_read(path, *args, **kwargs):
        if path.parent.name == ref.library_id and path.name == "manifest.json":
            raise AssertionError("listing must not load the full file index")
        return original(path, *args, **kwargs)

    monkeypatch.setattr(Path, "read_text", bounded_read)
    assert list_libraries(store)[0]["library_id"] == ref.library_id
    summaries = list_libraries(store, on_unreadable=lambda *_: pytest.fail("valid summary"))
    assert summaries[0]["library_id"] == ref.library_id


def test_product_labels_reuse_only_intact_unchanged_summaries(tmp_path, source_facts, monkeypatch):
    from hetu_data.library import library_read_scope, list_libraries

    shard = _shard(tmp_path / "history", source_facts, START)
    store = DataStore(tmp_path / "library")
    ref = publish_library(store, asset_snapshots=(shard,))
    summary = store.root / "libraries" / ref.library_id / "summary.json"
    indexes = tmp_path / "index"
    expected = list_libraries(store)[0]
    del expected["sources"]
    expected["product_ids"] = ["ts_a_daily"]
    reads = []
    original = Path.open

    def track(path, mode="r", *args, **kwargs):
        if path.parent == summary.parent and "r" in mode:
            reads.append(path.name)
        return original(path, mode, *args, **kwargs)

    monkeypatch.setattr(Path, "open", track)
    for _ in range(2):
        with library_read_scope(index_dir=indexes):
            assert list_libraries(store, product_labels=True) == [expected]
    assert reads == ["summary.json"]
    index, = indexes.glob("*.label-index")
    index.write_bytes(b"damaged")
    with library_read_scope(index_dir=indexes):
        assert list_libraries(store, product_labels=True) == [expected]
        assert reads == ["summary.json"] * 2
        summary.write_text("{")
        failures = []
        assert not list_libraries(store, product_labels=True, on_unreadable=lambda name, _: failures.append(name))
        assert failures == [ref.library_id]


def test_library_read_has_own_expiry(tmp_path, source_facts):
    root = tmp_path / "history"
    shard = _shard(root, source_facts, START)
    store = DataStore(root)
    ref = publish_library(store, asset_snapshots=(shard,))
    path = root / "data-entitlements.json"
    document = json.loads(path.read_text())
    grant = document["grants"][0]
    grant.update(acquire_until="2000-01-01", read_until="2099-12-31")
    path.write_text(json.dumps(document))
    selection = dict(codes=CODES, start=START, end=START)
    assert query_library(DataStore(root), ref, **selection)["bars"].close_raw.tolist() == [10]
    with pytest.raises(AccessDenied):
        store.check_access("paid", store.product("ts_a_daily"), operation="acquire")
    grant["read_until"] = "2000-01-01"
    grant["acquire_until"] = "2099-12-31"
    path.write_text(json.dumps(document))
    with pytest.raises(AccessDenied):
        query_library(DataStore(root), ref, **selection)


def test_browser_reuses_only_unchanged_entitlements(tmp_path, source_facts, monkeypatch):
    from hetu_data.library import _product_read_scope, library_read_scope

    root = tmp_path / "history"
    _shard(root, source_facts, START)
    path = root / "data-entitlements.json"
    original = path.read_bytes()
    store = DataStore(root)
    product = store.product("ts_a_daily")
    reads = []
    read = Path.read_text

    def track(file, *args, **kwargs):
        if file == path:
            reads.append(file)
        return read(file, *args, **kwargs)

    monkeypatch.setattr(Path, "read_text", track)
    with library_read_scope(index_dir=tmp_path / "index"):
        store.check_access("paid", product, operation="read")
        store.check_access("paid", product, operation="read")
        assert reads == [path]
        path.write_bytes(original.replace(b'"read"', b'"none"'))
        with pytest.raises(AccessDenied):
            store.check_access("paid", product, operation="read")
        path.write_bytes(original)
        store.check_access("paid", product, operation="read")
        assert len(reads) == 3
    with library_read_scope(index_dir=tmp_path / "index"):
        store.check_access("paid", product, operation="read")
        assert len(reads) == 4
        def scope(codes):
            return _product_read_scope(store, "ts_a_daily", codes=codes, start=START, end=END)

        assert scope(CODES) == (CODES, START, END)
        assert scope(("OTHER.SH",)) is None
        path.write_bytes(original.replace(b"SYNTH.SH", b"OTHER.SH"))
        assert scope(CODES) is None
        assert scope(("OTHER.SH",)) == (("OTHER.SH",), START, END)
        path.write_bytes(original)
        assert scope(CODES) == (CODES, START, END)


def test_library_reads_full_day_events_without_hiding_trade(tmp_path, source_facts):
    root = tmp_path / "history"
    shard = _shard(root, source_facts, START)
    path = root / "data-entitlements.json"
    document = json.loads(path.read_text())
    product = "ts_suspend_events"
    document["grants"].append(dict(document["grants"][0], product_id=product, allowed_operations=["read", "import"]))
    path.write_text(json.dumps(document))
    raw = tmp_path / "events.csv"
    raw.write_text(f"code,date,event_type,suspend_timing\n{CODES[0]},{START},S,\n{CODES[0]},{END},S,\n")
    import_path = tmp_path / "import.json"
    import_path.write_text(json.dumps(dict(mode="paid", items=[dict(product_id=product, table="security_events",
        files=[raw.name], source=dict(name="synthetic", fee_class="paid", obtained_at="2026-01-07T00:00:00+08:00",
                                      permission_basis="synthetic"))])))
    store = DataStore(root, providers={})
    event = store.import_files(import_path, (raw,))
    ref = publish_library(store, asset_snapshots=(shard, dict(root=str(root), snapshot_id=event.snapshot_id,
                                                             tables=["security_events"])))
    result = query_library(store, ref, codes=CODES, start=START, end=END)
    assert result["bars"].close_raw.tolist() == [10]
    gaps = set(zip(result["gaps"].reason, result["gaps"].start, strict=True))
    assert ("conflicting_trade_evidence", START.isoformat()) in gaps
    assert ("suspended", END.isoformat()) in gaps


def _corrected_shards(root, source_facts):
    old = _shard(root, source_facts, START)
    new = _shard(root, source_facts, START, price=11, refresh=True)
    rule = dict(root=str(root), product_id="ts_a_daily", table="daily_bars",
                superseded_snapshot_id=old["snapshot_id"], selected_snapshot_id=new["snapshot_id"],
                codes=list(CODES), start=START.isoformat(), end=START.isoformat(),
                evidence_ref="evidence/revision.json")
    (root / rule["evidence_ref"]).write_text(json.dumps(rule))
    new["revision_selections"] = [rule]
    return old, new


def test_large_library_keeps_locked_members_and_revision(tmp_path, source_facts, monkeypatch):
    from hetu_data import library
    from hetu_data.store import SnapshotTamperedError

    root = tmp_path / "source"
    old, new = _corrected_shards(root, source_facts)
    store = DataStore(root)
    ref = publish_library(store, asset_snapshots=(old, new))
    full = load_library(store, ref)
    # Force the ordinary publication to span multiple blocks, without changing its contents.
    monkeypatch.setattr(library, "_INDEX_BLOCK", 512)
    with library.library_read_scope():
        metadata = library.library_metadata(store, ref)
        assert metadata == {key: value for key, value in full.items() if key != "table_files"}
        frame = library._read_library_range(
            store, metadata, "daily_bars", codes=CODES, start=START, end=END, columns=("close_raw", "snapshot_id"),
        )
        assert frame.to_dict("records") == [{"close_raw": 11, "snapshot_id": new["snapshot_id"]}]
        # An explicit complete read must still contain the full index.
        assert load_library(store, ref) == full
        member = root / "snapshots" / new["snapshot_id"] / "manifest.json"
        member.write_bytes(member.read_bytes() + b" ")
        with pytest.raises(SnapshotTamperedError):
            list(library.selected_snapshot_assets(store, ref, "daily_bars"))


def test_restored_library_can_republish_verified_revision(tmp_path, source_facts):
    from hetu_data.archive import backup_library

    root = tmp_path / "source"
    old, new = _corrected_shards(root, source_facts)
    grant = root / "data-entitlements.json"
    doc = json.loads(grant.read_text())
    doc["grants"][0]["allowed_operations"].append("backup")
    grant.write_text(json.dumps(doc))
    store = DataStore(root)
    ref = publish_library(store, asset_snapshots=(old, new))
    assert query_library(store, ref, codes=CODES, start=START, end=START)["bars"].close_raw.tolist() == [11]
    restored = backup_library(store, ref, tmp_path / "backup")
    backup = DataStore(restored.root)
    assert query_library(backup, restored, codes=CODES, start=START, end=START)["bars"].close_raw.tolist() == [11]
    increment = publish_library(backup, asset_snapshots=(), previous=restored)
    assert query_library(backup, increment, codes=CODES, start=START, end=START)["bars"].close_raw.tolist() == [11]


@pytest.mark.parametrize("revoke_identity", [False, True])
def test_listed_tushare_identity_and_auxiliary_permission(tmp_path, source_facts, revoke_identity):
    root = tmp_path / "history"
    _shard(root, source_facts, START)
    grants = root / "data-entitlements.json"
    document = json.loads(grants.read_text())
    document["grants"].append(dict(
        document["grants"][0], product_id="ts_a_basic", allowed_operations=["read", "acquire"],
    ))
    grants.write_text(json.dumps(document))

    class Client:
        def query(self, api, params, fields):
            return source_facts.response(api, empty=api == "stock_basic" and params["list_status"] != "L")

    owner = DataStore(root, providers={"tushare": TushareProvider(client=Client())})
    snapshot = owner.prepare(DataRequest(
        ("ts_a_daily", "ts_a_basic"), CODES, START, START, datetime(2026, 1, 7, tzinfo=ZoneInfo("Asia/Shanghai")),
        "daily_archive", mode="paid",
    ))
    store = DataStore(tmp_path / "library")
    ref = publish_library(store, asset_snapshots=(dict(
        root=str(root), snapshot_id=snapshot.snapshot_id, tables=["daily_bars", "securities"],
    ),))
    if revoke_identity:
        document["grants"][1]["allowed_operations"].remove("read")
        grants.write_text(json.dumps(document))
    result = query_library(store, ref, codes=CODES, start=START, end=START)
    assert result["bars"].close_raw.tolist() == [10]
    if revoke_identity:
        assert result["status"] == "limited"
        assert [row["table"] for row in result["auxiliary_limits"]] == ["securities"]
        assert "lifecycle_unknown" in result["gaps"].reason.tolist()
    else:
        assert result["gaps"].empty
        assert result["auxiliary_limits"] == []
        # A still-listed stock can have a completely null exit-date column in Parquet.
        basis = "evidence/lifecycle.json"
        (root / basis).write_text(json.dumps(dict(
            purpose="daily_archive", primary_product_id="ts_a_daily", compared_product_ids=["cn_a_daily"],
            fields=["amount_cny"], codes=CODES, start=str(START), end=str(END), basis="synthetic archive",
            tushare_delist_date_exclusive=True,
        )))
        fixed = publish_library(store, asset_snapshots=(dict(
            root=str(root), snapshot_id=snapshot.snapshot_id, tables=["daily_bars", "securities"],
            source_policy=dict(primary_product_id="ts_a_daily", basis_ref=basis),
        ),))
        observed = query_library(store, fixed, codes=CODES, start=START, end=START)
        assert observed["bars"].close_raw.tolist() == [10]
        assert observed["gaps"].empty and not observed["auxiliary_limits"]
    pd.testing.assert_frame_equal(
        result["bars"], query_library_sql(store, result["selection"], "SELECT * FROM daily_bars"), check_dtype=False,
    )

    from hetu_data.archive import query_archive

    legacy = query_archive(owner, snapshot, codes=CODES, start=START, end=START)
    assert legacy["bars"].close_raw.tolist() == [10]
    pd.testing.assert_frame_equal(legacy["gaps"], result["gaps"])
    assert legacy["auxiliary_limits"] == result["auxiliary_limits"]

    document["grants"][0]["allowed_operations"].remove("read")
    grants.write_text(json.dumps(document))
    with pytest.raises(AccessDenied):
        query_library(store, ref, codes=CODES, start=START, end=START)


def test_daily_bar_versions_at_original_close(tmp_path, source_facts):
    from hashlib import sha256

    from hetu_data.library import read_known_closes
    from hetu_data.models import SnapshotRef

    day = date(2024, 1, 31)
    root = tmp_path / "source"
    old = _shard(root, source_facts, day)
    new = _shard(root, source_facts, day, price=12, refresh=True)
    store = DataStore(root)
    for asset, price, revision, supersedes, stamp in (
        (old, 10, "original", "", "2024-01-31T15:00:00+08:00"),
        (new, 12, "revised", "original", "2024-02-02T12:00:00+08:00"),
    ):
        ref = SnapshotRef(asset["snapshot_id"], root)
        base = root / "snapshots" / ref.snapshot_id
        manifest = store.load_manifest(ref)
        product = "ts_a_daily"
        key = f"{CODES[0]}|{day}|close_raw"
        record = dict(product_id=product, record_key=key, revision_id=revision, published_at=stamp, value=price)
        body = json.dumps(record).encode()
        evidence = root / "evidence" / f"{revision}.json"
        evidence.write_bytes(body)
        product = "local_pit_knowledge"
        config = root / "data-products.json"
        products = dict(store.config["products"])
        products[product] = dict(products["ts_a_daily"], fee_class="free", kind="catalog",
                                 tables=["knowledge_evidence"], permission={"status": "verified_free"})
        config.write_text(json.dumps(dict(store.config, products=products)))
        frame = pd.DataFrame([dict(table_name="daily_bars", record_key=key, revision_id=revision,
                                  supersedes=supersedes, published_at=stamp, verified=True,
                                  evidence_ref=evidence.name, sha256=sha256(body).hexdigest(),
                                  product_id=product, source_ref=evidence.name)])
        relative = "tables/knowledge_evidence/pit.parquet"
        file = base / relative
        file.parent.mkdir(parents=True, exist_ok=True)
        frame.to_parquet(file, index=False)
        manifest["table_files"].append(dict(product_id=product, table="knowledge_evidence", path=relative,
                                            sha256=sha256(file.read_bytes()).hexdigest()))
        (base / "manifest.json").write_text(json.dumps(manifest))
        asset["tables"].append("knowledge_evidence")
    rule = dict(root=str(root), product_id="ts_a_daily", table="daily_bars",
                superseded_snapshot_id=old["snapshot_id"], selected_snapshot_id=new["snapshot_id"],
                codes=list(CODES), start=str(day), end=str(day), evidence_ref="evidence/revision.json")
    (root / rule["evidence_ref"]).write_text(json.dumps(rule))
    new["revision_selections"] = [rule]
    store = DataStore(root)
    library = publish_library(store, asset_snapshots=(old, new))
    scope = dict(codes=CODES, start=day, end=day)
    at = datetime(2024, 1, 31, 15, tzinfo=ZoneInfo("Asia/Shanghai"))
    assert query_library(store, library, **scope)["bars"].close_raw.tolist() == [12]
    known, gaps = read_known_closes(store, library, at=at, **scope)
    assert known.close_raw.tolist() == [10] and known.evidence_ref.item() == "original.json" and gaps.empty
    known, gaps = read_known_closes(store, SnapshotRef(new["snapshot_id"], root), at=at, **scope)
    assert known.empty and gaps.field.tolist() == ["close_raw"]
    assert gaps.revised_value.item() == 12 and pd.Timestamp(gaps.revised_published_at.item()).date() == date(2024, 2, 2)
    (root / "evidence" / "original.json").unlink()
    known, gaps = read_known_closes(store, library, at=at, **scope)
    assert known.empty and gaps.field.tolist() == ["close_raw"]


def test_browse_pins_version_order_and_scope(tmp_path, source_facts):
    from hetu_data.browse import BrowseSelection, browse_page

    first = _shard(tmp_path / "first", source_facts, START)
    second = _shard(tmp_path / "second", source_facts, END)
    store = DataStore(tmp_path / "library")
    ref = publish_library(store, asset_snapshots=(second, first))
    selection = BrowseSelection(ref, "daily_archive", "daily_bars", ("date", "close_raw"), CODES,
                                START, END, sort="close_raw")
    scopes = tuple(dict(root=item["root"], snapshot_id=item["snapshot_id"], table="daily_bars",
                        product_id="ts_a_daily", subjects=CODES, start=START, end=END,
                        fields=("date", "close_raw"), allowed=True) for item in (first, second))
    one = browse_page(store, selection, scopes=scopes, page=1, page_size=1)
    third = _shard(tmp_path / "third", source_facts, date(2026, 1, 7))
    publish_library(store, asset_snapshots=(third,), previous=ref)
    two = browse_page(store, selection, scopes=scopes, page=2, page_size=1)
    assert one.rows["date"].tolist() == [START.isoformat()]
    assert two.rows["date"].tolist() == [END.isoformat()]
    assert one.total == two.total == 2
    narrowed = browse_page(store, selection, scopes=(scopes[0],), page=1, page_size=1)
    assert narrowed.total == 1
    assert narrowed.rows["date"].tolist() == [START.isoformat()]


def test_browse_business_dates_and_name_scope(tmp_path):
    from dataclasses import replace

    from hetu_data.browse import BrowseSelection, browse_page, lookup_objects

    store = DataStore(tmp_path / "data")
    reports = tmp_path / "reports.csv"
    reports.write_text(
        "code,report_period,ann_date,available_at\n"
        "SYNTH.SH,2025-12-31,2026-01-06,2026-01-06T14:00:00+08:00\n"
    )
    securities = tmp_path / "securities.csv"
    securities.write_text(
        "code,name,ipo_date,out_date,status\nSYNTH.SH,同名测试,2020-01-01,,1\nSYNTH.SZ,同名测试,2020-01-01,,1\n"
    )
    products = {"financial_reports": "synthetic_reports", "securities": "synthetic_names"}
    for table, product in products.items():
        store.config["products"][product] = {
            "provider": "local_file", "fee_class": "free", "kind": "catalog", "tables": [table],
            "permission": {"status": "declared_free", "allowed_uses": ["factor_calculation"]},
        }
    doc = tmp_path / "import.json"
    doc.write_text(json.dumps(dict(mode="free", items=[
        dict(product_id=products[table], table=table, files=[file.name], source=dict(
            name="synthetic", fee_class="free", obtained_at="2026-01-07T00:00:00+08:00",
            permission_basis="synthetic")) for table, file in (
                ("financial_reports", reports), ("securities", securities)
            )
    ])))
    ref = store.import_files(doc, (reports, securities))
    fields = ("report_period", "ann_date")
    scopes = tuple(dict(root=str(store.root), snapshot_id=ref.snapshot_id, table=table, product_id=product,
                        subjects=("SYNTH.SH", "SYNTH.SZ"), start=date(2025, 1, 1), end=END,
                        fields=fields if table == "financial_reports" else ("code", "name", "ipo_date", "out_date"),
                        allowed=True) for table, product in products.items())
    selection = BrowseSelection(ref, "factor_calculation", "financial_reports", fields, ("SYNTH.SH",),
                                date(2025, 12, 31), date(2025, 12, 31), market="SH", axis="report_period")
    assert browse_page(store, selection, scopes=scopes, page=1, page_size=25).total == 1
    assert browse_page(store, replace(selection, market="SZ"), scopes=scopes, page=1, page_size=25).total == 0
    by_release = replace(selection, start=END, end=END, axis="ann_date")
    assert browse_page(store, by_release, scopes=scopes, page=1, page_size=25).total == 1
    directory = BrowseSelection(ref, "factor_calculation", "object_lookup", (), (), END, END)
    assert lookup_objects(store, directory, scopes=scopes, needle="同名") == [
        ("SYNTH.SH", "同名测试", "synthetic_names"), ("SYNTH.SZ", "同名测试", "synthetic_names")
    ]


def test_range_index_reuses_locks_but_rechecks_grants_and_files(tmp_path, source_facts, monkeypatch):
    from hetu_data import library
    from hetu_data.store import SnapshotTamperedError, _partition_digest

    # Publish both code/month partitions and a shared year file, as in a mixed archive.
    root = tmp_path / "source"
    config = DataStore(root).config
    config["products"]["ts_a_daily"].pop("storage_layout")
    (root / "data-products.json").write_text(json.dumps(config))
    old, new = _corrected_shards(root, source_facts)
    year = _shard(tmp_path / "annual", source_facts, END, price=12)
    store = DataStore(tmp_path / "library")
    ref = publish_library(store, asset_snapshots=(old, new, year))
    member = root / "snapshots" / new["snapshot_id"] / "manifest.json"
    parquet = next((member.parent / "tables/daily_bars").glob("*.parquet"))
    manifest_bytes = member.read_bytes()
    parquet_bytes = parquet.read_bytes()
    monkeypatch.setattr(library, "_RANGE_INDEX_MIN", 1)
    reads = []
    parquet_checks = []
    original_open = Path.open

    def track(path, *args, **kwargs):
        if path.name == "manifest.json":
            reads.append(path)
        elif path.suffix == ".parquet" and "r" in kwargs.get("mode", args[0] if args else "r"):
            parquet_checks.append(path)
        return original_open(path, *args, **kwargs)

    monkeypatch.setattr(Path, "open", track)

    def read(codes=CODES, left=START, right=END):
        with library.library_read_scope(index_dir=tmp_path / "index"):
            return library.read_library_range(
                store, ref, "daily_bars", codes=codes, start=left, end=right,
                columns=("date", "close_raw", "snapshot_id"),
            ).to_dict("records")

    first = dict(date=str(START), close_raw=11, snapshot_id=new["snapshot_id"])
    last = dict(date=str(END), close_raw=12, snapshot_id=year["snapshot_id"])
    assert read() == [first, last]
    assert member in reads
    assert parquet in parquet_checks
    reads.clear()
    parquet_checks.clear()
    _partition_digest.cache_clear()
    assert read(("OTHER.SH",)) == []
    assert read(right=START) == [first]
    assert read(left=END) == [last]
    assert not reads
    assert not parquet_checks

    # The on-disk verification record must be disposable, even with a cold process cache.
    verified, = (tmp_path / "index").glob("*.verified")
    verified.write_bytes(b"damaged")
    _partition_digest.cache_clear()
    assert read() == [first, last]
    assert parquet in parquet_checks
    parquet_checks.clear()
    _partition_digest.cache_clear()
    assert read() == [first, last]
    assert not parquet_checks

    index, = (tmp_path / "index").glob("*.ranges")
    index.write_bytes(b"damaged")
    assert read() == [first, last]
    assert member in reads

    grant = root / "data-entitlements.json"
    original = grant.read_bytes()
    grant.write_bytes(original.replace(b'"read"', b'"none"'))
    with pytest.raises(AccessDenied):
        read()
    grant.write_bytes(original)
    assert read() == [first, last]
    stamp = parquet.stat()
    changed = bytearray(parquet_bytes)
    changed[len(changed) // 2] ^= 1
    parquet.write_bytes(changed)
    os.utime(parquet, ns=(stamp.st_atime_ns, stamp.st_mtime_ns))
    _partition_digest.cache_clear()
    with pytest.raises(SnapshotTamperedError):
        read()
    parquet.write_bytes(parquet_bytes + b" ")
    with pytest.raises(SnapshotTamperedError):
        read()
    parquet.write_bytes(parquet_bytes)
    assert read() == [first, last]
    member.write_bytes(manifest_bytes + b" ")
    with pytest.raises(SnapshotTamperedError):
        read()
    # A different security does not select the damaged code/month member.
    assert read(("OTHER.SH",)) == []
    index.write_bytes(b"damaged")
    assert read(("OTHER.SH",)) == []
    with pytest.raises(SnapshotTamperedError):
        read()
