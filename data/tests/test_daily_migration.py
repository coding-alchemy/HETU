"""Isolated compatibility intake preserves explicit original root and member scope."""

import json

import pytest

from hetu_data import DataStore, SnapshotRef
from hetu_data.daily_store import initialize_daily
from test_packed_backup import backup
from test_packed_backup import repository as t7_repository  # noqa: F401


@pytest.mark.parametrize("with_backup", [False, True])
def test_legacy_members_survive_resume_and_relocation(tmp_path, t7_repository, with_backup):  # noqa: F811
    from hetu_data.daily_migration import migrate_snapshot

    config = {"products": {"fixture": {
        "provider": "local_file", "kind": "market", "tables": ["daily_bars"], "fee_class": "free",
        "permission": {"status": "declared_free", "allowed_uses": ["daily_archive"],
                       "allowed_operations": ["read", "migrate", "import", "backup", "evidence"]},
    }}}
    destination = tmp_path / "new"
    destination.mkdir()
    (destination / "data-products.json").write_text(json.dumps(config))
    store = DataStore(destination)
    initialize_daily(store)
    old_refs = []
    for name, close in (("left", 10), ("right", 12)):
        root = tmp_path / name
        root.mkdir()
        (root / "data-products.json").write_text(json.dumps(config))
        source = DataStore(root)
        original = root / "input.csv"
        original.write_text(f"date,code,close_raw\n2026-01-05,SYNTH.SH,{close}\n")
        plan = root / "import.json"
        plan.write_text(json.dumps({"items": [{
            "product_id": "fixture", "table": "daily_bars", "files": [original.name],
            "source": {"name": name, "obtained_at": "2026-01-08T15:00:00+08:00",
                       "published_at": "2026-01-05T14:55:00+08:00" if close == 10 else "2026-01-07T18:00:00+08:00",
                       "permission_basis": "synthetic", "fee_class": "free"},
        }]}))
        ref = source.import_files(plan, (original,))
        imported = source.root / "snapshots" / ref.snapshot_id
        shared_name = "same-name"
        manifest = json.loads((imported / "manifest.json").read_text())
        manifest["snapshot_id"] = shared_name
        (imported / "manifest.json").write_text(json.dumps(manifest))
        imported.rename(imported.with_name(shared_name))
        legacy = SnapshotRef(shared_name, root)
        old_refs.append(legacy)
        first = migrate_snapshot(store, legacy)
        assert migrate_snapshot(store, legacy) == first
        root.rename(root.with_name(f"offline-{name}"))
    assert DataStore(destination).read_table(old_refs[0], "daily_bars").close_raw.tolist() == [10]
    assert DataStore(destination).read_table(old_refs[1], "daily_bars").close_raw.tolist() == [12]
    assert len(list(destination.glob("days/*/*/*.parquet"))) == 1

    def historical(root):
        from datetime import date, datetime

        from hetu_data.catalog import CN
        from hetu_data.daily_read import pin_daily, read_daily_facts, read_daily_original
        from hetu_data.library import read_known_closes

        owner = DataStore(root)
        fixed = pin_daily(owner)
        day = date(2026, 1, 5)
        cutoff = datetime(2026, 1, 5, 15, tzinfo=CN)
        output = read_daily_facts(owner, fixed, "daily_bars", codes=("SYNTH.SH",), start=day, end=day,
                                  columns=("close_raw",), purpose="daily_archive", as_of=cutoff)
        assert output["rows"].close_raw.tolist() == [10]
        known, _ = read_known_closes(owner, old_refs[0], codes=("SYNTH.SH",), start=day, end=day, at=cutoff)
        missing, _ = read_known_closes(owner, old_refs[1], codes=("SYNTH.SH",), start=day, end=day, at=cutoff)
        assert known.close_raw.tolist() == [10] and known.snapshot_id.tolist() == ["same-name"]
        assert known.source_root.tolist() == [str(old_refs[0].root)]
        assert missing.empty
        source = output["sources"][0]
        body = read_daily_original(owner, fixed, "daily_bars", source, purpose="daily_archive", as_of=cutoff)
        assert body == b"date,code,close_raw\n2026-01-05,SYNTH.SH,10\n"

    historical(destination)
    if with_backup:
        from hetu_data.packed_backup import restore_packed_backup

        output = backup(store, t7_repository, tmp_path / "migrated.json")
        destination.rename(tmp_path / "offline-migrated")
        recovered = tmp_path / "recovered"
        restore_packed_backup(t7_repository, output["recovery_point"], recovered)
        assert DataStore(recovered).read_table(old_refs[0], "daily_bars").close_raw.tolist() == [10]
        assert DataStore(recovered).read_table(old_refs[1], "daily_bars").close_raw.tolist() == [12]
        historical(recovered)


def test_migration_does_not_expand_source_use_or_target_fields(tmp_path):
    from datetime import date

    from hetu_data.daily_migration import migrate_snapshot
    from hetu_data.daily_read import pin_daily, read_daily_facts
    from hetu_data.daily_store import scan_rows

    product = {"provider": "local_file", "kind": "market", "tables": ["daily_bars"], "fee_class": "free"}
    roots = tuple(tmp_path / name for name in ("source", "target"))
    for root in roots:
        root.mkdir()
    source, target = roots
    operations = ["read", "import", "migrate", "backup"]
    definitions = ({"allowed_uses": ["daily_archive"]},
                   {"allowed_uses": ["daily_archive", "factor_calculation"],
                    "allowed_fields": ["code", "date", "close_raw"]})
    for root, policy in zip(roots, definitions, strict=True):
        (root / "data-products.json").write_text(json.dumps({"products": {"fixture": {
            **product, "permission": {"status": "declared_free", "allowed_operations": operations, **policy},
        }}}))
    raw = tmp_path / "bars.csv"
    raw.write_text("date,code,close_raw,amount_cny\n2026-01-05,SYNTH.SH,10,555\n")
    plan = tmp_path / "import.json"
    plan.write_text(json.dumps({"items": [{"product_id": "fixture", "files": [raw.name],
        "table": "daily_bars", "source": {"name": "synthetic", "obtained_at": "2026-01-05T15:00:00+08:00",
                                          "permission_basis": "synthetic", "fee_class": "free"}}]}))
    original = DataStore(source).import_files(plan, (raw,))
    migrated = DataStore(target)
    initialize_daily(migrated)
    migrate_snapshot(migrated, original)
    ref = pin_daily(migrated)
    rows = scan_rows(migrated, ref.sequence, "daily_bars")
    assert len(rows) == 1 and rows[0]["values"].get("amount_cny") is None
    point = date(2026, 1, 5)
    for purpose, expected in (("daily_archive", [10]), ("factor_calculation", [])):
        result = read_daily_facts(migrated, ref, "daily_bars", codes=("SYNTH.SH",), start=point, end=point,
                                  columns=("close_raw",), purpose=purpose)
        assert result["rows"].close_raw.tolist() == expected


def test_legacy_library_keeps_members_and_explicit_replacement_offline(tmp_path, t7_repository):  # noqa: F811
    from datetime import date, datetime

    from hetu_data.catalog import CN
    from hetu_data.daily_migration import migrate_library
    from hetu_data.library import publish_library, read_known_closes, read_library_range
    from hetu_data.packed_backup import restore_packed_backup

    old_root, new_root = tmp_path / "old", tmp_path / "new"
    product = {"provider": "local_file", "kind": "market", "tables": ["daily_bars"], "fee_class": "free",
               "permission": {"status": "declared_free", "allowed_uses": ["daily_archive"],
                              "allowed_operations": ["read", "migrate", "import", "evidence", "backup"]}}
    for root in (old_root, new_root):
        root.mkdir()
        (root / "data-products.json").write_text(json.dumps({"products": {"fixture": product}}))
    owner, target = DataStore(old_root), DataStore(new_root)
    initialize_daily(target)
    refs = []
    for name, close, published in (("old", 10, "2026-01-05T14:55:00+08:00"),
                                   ("new", 12, "2026-01-06T14:55:00+08:00"),
                                   ("unregistered", 70, "2026-01-05T14:56:00+08:00")):
        raw = tmp_path / f"{name}.csv"
        raw.write_text(f"date,code,close_raw\n2026-01-05,SYNTH.SH,{close}\n")
        plan = tmp_path / f"{name}.json"
        plan.write_text(json.dumps({"items": [{"product_id": "fixture", "table": "daily_bars", "files": [raw.name],
            "source": {"name": "synthetic", "permission_basis": "synthetic", "fee_class": "free",
                       "obtained_at": "2026-01-07T14:55:00+08:00", "published_at": published}}]}))
        refs.append(owner.import_files(plan, (raw,)))
    first, next_ref, _ = refs
    rule = {"root": str(old_root.resolve()), "product_id": "fixture", "table": "daily_bars",
            "superseded_snapshot_id": first.snapshot_id, "selected_snapshot_id": next_ref.snapshot_id,
            "codes": ["SYNTH.SH"], "start": "2026-01-05", "end": "2026-01-05"}
    evidence_dir = old_root / "evidence"
    evidence_dir.mkdir()
    (evidence_dir / "selection.json").write_text(json.dumps(rule))
    library = publish_library(owner, asset_snapshots=(
        {"root": str(old_root.resolve()), "snapshot_id": first.snapshot_id, "tables": ["daily_bars"]},
        {"root": str(old_root.resolve()), "snapshot_id": next_ref.snapshot_id, "tables": ["daily_bars"],
         "revision_selections": [{**rule, "evidence_ref": "evidence/selection.json"}]},
    ))
    day = date(2026, 1, 5)
    window = {"codes": ("SYNTH.SH",), "start": day, "end": day}
    assert read_library_range(owner, library, "daily_bars", columns=("close_raw",), **window).close_raw.tolist() == [12]
    migrate_library(target, library)
    old_root.rename(tmp_path / "unavailable")
    migrated = read_library_range(target, library, "daily_bars", columns=("close_raw",), **window)
    assert migrated.close_raw.tolist() == [12]
    historical, _ = read_known_closes(target, library, at=datetime(2026, 1, 5, 15, tzinfo=CN), **window)
    assert historical.close_raw.tolist() == [10]
    assert historical.snapshot_id.tolist() == [first.snapshot_id]
    point = backup(target, t7_repository, tmp_path / "library.json")
    new_root.rename(tmp_path / "offline-daily")
    recovered = tmp_path / "restored"
    restore_packed_backup(t7_repository, point["recovery_point"], recovered)
    restored = DataStore(recovered)
    assert read_library_range(restored, library, "daily_bars", columns=("close_raw",), **window).close_raw.tolist() == [
        12,
    ]
    historical, _ = read_known_closes(restored, library, at=datetime(2026, 1, 5, 15, tzinfo=CN), **window)
    assert historical.close_raw.tolist() == [10]
    assert historical.snapshot_id.tolist() == [first.snapshot_id]


@pytest.mark.parametrize("deny_first", [False, True])
@pytest.mark.parametrize("paid_tail", [False, True])
def test_cutover_catches_legacy_tail_and_rollback_replays_committed_daily_tail(tmp_path, deny_first, paid_tail):
    from datetime import date

    from hetu_data.access import AccessDenied
    from hetu_data.daily_cutover import activate_daily, register_cutover, rollback_daily
    from hetu_data.daily_read import pin_daily, read_daily_facts, read_daily_original
    from hetu_data.daily_store import operation_receipt, operation_rows, publish_batch

    old, new, fallback, control = (tmp_path / name for name in ("old", "new", "fallback", "control"))
    permissions = {"status": "declared_free", "allowed_uses": ["daily_archive"],
                   "allowed_operations": ["read", "import", "migrate", "backup", "evidence"]}
    product = {"provider": "local_file", "kind": "market", "fee_class": "free", "tables": ["daily_bars"],
               "permission": permissions}
    paid = {"fee_class": "paid", "permission": {"status": "selected_paid"}}
    grant = dict(product_id="paid", license_ref="synthetic", approved_scope_ref="synthetic",
                 acquire_until="2099-12-31", retained_use=True, start="2026-01-05", end="2026-01-06",
                 markets=["SH"], codes=["SYNTH.SH"], allowed_uses=["daily_archive"],
                 allowed_operations=["read", "import", "migrate"])
    for root in (old, new, fallback):
        root.mkdir()
        (root / "data-products.json").write_text(json.dumps({"products": {
            "fixture": product, **({"paid": {**product, **paid}} if paid_tail else {}),
        }}))
        if paid_tail:
            (root / "data-entitlements.json").write_text(json.dumps({"grants": [grant]}))
    original = DataStore(old)
    initialize_daily(DataStore(new))
    initialize_daily(DataStore(fallback))
    register_cutover(control, old)
    stale = DataStore(control)
    assert stale.root == old.resolve()

    raw, plan = tmp_path / "late.csv", tmp_path / "late.json"
    raw.write_text("date,code,close_raw\n2026-01-05,SYNTH.SH,10\n")
    plan.write_text(json.dumps({"items": [{"product_id": "fixture", "table": "daily_bars", "files": [raw.name],
        "source": {"name": "synthetic", "permission_basis": "synthetic", "fee_class": "free",
                   "obtained_at": "2026-01-05T15:00:00+08:00"}}]}))
    old_ref = original.import_files(plan, (raw,))
    use_path = "updates/approved-usage/test/usage.jsonl"
    (old / use_path).parent.mkdir(parents=True)
    first_charge = '{"type":"usage","usage":{"provider_fetch":1}}\n'
    (old / use_path).write_text(first_charge)
    activate_daily(control, new, fallback)
    daily = DataStore(control)
    assert daily.root == new.resolve()
    assert daily.read_table(old_ref, "daily_bars").close_raw.tolist() == [10]
    assert (new / use_path).read_text() == first_charge
    with pytest.raises(AccessDenied, match="writer"):
        stale.import_files(plan, (raw,))

    product_id = "paid" if paid_tail else "fixture"
    tail = [{"table": "daily_bars", "mode": "paid" if paid_tail else "free",
             "values": {"product_id": product_id, "code": "SYNTH.SH",
                        "date": "2026-01-06", "close_raw": 15, "available_at": "2026-01-06T14:55:00+08:00"}}]
    scope = {"table": "daily_bars", "product_id": product_id, "partition": "code=SYNTH.SH",
             "coverage": ["2026-01-05", "2026-01-06"], "date": "2026-01-06"}
    registered = {**scope, "_publication": {"mode": "paid"}} if paid_tail else scope
    native = None
    if not paid_tail:
        source = tmp_path / "tail.csv"
        source.write_text("date,code,close_raw\n2026-01-06,SYNTH.SH,15\n")
        tail_plan = tmp_path / "tail.json"
        template = json.loads(plan.read_text())
        template["items"][0]["files"] = [source.name]
        template["items"][0]["source"].update(
            obtained_at="2026-01-06T15:00:00+08:00", published_at="2026-01-06T14:55:00+08:00",
        )
        tail_plan.write_text(json.dumps(template))
        native = daily.import_files(tail_plan, (source,))
    publish_batch(daily, operation_id="new-root-write", records=() if native else tail,
                  originals=(), coverage=[registered])
    charges = first_charge * 2
    (new / use_path).write_text(charges)
    if deny_first:
        config = fallback / ("data-entitlements.json" if paid_tail else "data-products.json")
        original_config = config.read_text()
        restricted = json.loads(original_config)
        if paid_tail:
            restricted["grants"][0]["start"] = "2026-01-06"  # Price remains licensed. The full coverage span does not.
        else:
            restricted["products"]["fixture"]["permission"]["allowed_fields"] = ["code", "date"]
        config.write_text(json.dumps(restricted))
        with pytest.raises(AccessDenied, match="tail fields"):
            rollback_daily(control)
        assert DataStore(control).root == new.resolve()
        assert (fallback / use_path).read_text() == first_charge
        assert json.loads((control / "active-data-root.json").read_text())["status"] == "paused"
        with pytest.raises(AccessDenied, match="paused"):
            publish_batch(daily, operation_id="blocked-by-pause", records=tail, originals=(), coverage=())
        config.write_text(original_config)
    rollback_daily(control)
    recovered = DataStore(control)
    assert recovered.root == fallback.resolve()
    quotes = read_daily_facts(recovered, pin_daily(recovered), "daily_bars", codes=("SYNTH.SH",),
                              start=date(2026, 1, 5), end=date(2026, 1, 6), columns=("close_raw",),
                              purpose="daily_archive")
    assert quotes["rows"].close_raw.tolist() == [10, 15]
    assert (fallback / use_path).read_text() == charges
    receipt = operation_receipt(recovered, SnapshotRef("new-root-write", recovered.root))
    assert receipt["status"] == "complete"
    assert [row["values"] for row in operation_rows(recovered, receipt, "_coverage")] == [scope]
    if native is not None:
        saved = operation_receipt(recovered, SnapshotRef(native.snapshot_id, recovered.root))
        witness = next(iter(operation_rows(recovered, saved, "daily_bars")))
        body = read_daily_original(recovered, pin_daily(recovered), "daily_bars", witness, purpose="daily_archive")
        assert body == b"date,code,close_raw\n2026-01-06,SYNTH.SH,15\n"
    before = pin_daily(recovered)
    rollback_daily(control)
    assert pin_daily(recovered) == before
    assert (fallback / use_path).read_text() == charges
    with pytest.raises(AccessDenied, match="writer"):
        publish_batch(daily, operation_id="stale-write", records=tail, originals=(), coverage=())


@pytest.fixture
def cutover_roots(tmp_path):
    from hetu_data.daily_cutover import register_cutover

    old, shadow, fallback, control = (tmp_path / name for name in ("old", "shadow", "fallback", "control"))
    config = {"products": {"fixture": {
        "provider": "local_file", "kind": "market", "fee_class": "free", "tables": ["daily_bars"],
        "permission": {"status": "declared_free", "allowed_uses": ["daily_archive"],
                       "allowed_operations": ["read", "import", "migrate"]},
    }}}
    for root in (old, shadow, fallback):
        root.mkdir()
        (root / "data-products.json").write_text(json.dumps(config))
    raw = tmp_path / "bars.csv"
    raw.write_text("date,code,close_raw,amount_cny\n2026-01-05,A.SH,10,555\n")
    plan = tmp_path / "import.json"
    plan.write_text(json.dumps({"items": [{"product_id": "fixture", "files": [raw.name], "table": "daily_bars",
        "source": {"name": "synthetic", "obtained_at": "2026-01-05T15:00:00+08:00",
                   "permission_basis": "synthetic", "fee_class": "free"}}]}))
    original = DataStore(old, providers={}).import_files(plan, (raw,))
    initialize_daily(DataStore(shadow, providers={}))
    initialize_daily(DataStore(fallback, providers={}))
    register_cutover(control, old)
    return original, shadow, fallback, control


@pytest.mark.parametrize("matching_grants", [True, False])
def test_cutover_reconciles_premigrated_fields_against_current_grants(cutover_roots, matching_grants):
    from datetime import date

    from hetu_data.access import AccessDenied
    from hetu_data.daily_cutover import activate_daily
    from hetu_data.daily_migration import migrate_snapshot
    from hetu_data.daily_read import pin_daily, read_daily_facts

    original, shadow, fallback, control = cutover_roots
    shadow_config = shadow / "data-products.json"
    full = shadow_config.read_text()
    restricted = json.loads(full)
    restricted["products"]["fixture"]["permission"]["allowed_fields"] = ["code", "date", "close_raw"]
    shadow_config.write_text(json.dumps(restricted))
    store = DataStore(shadow, providers={})
    migrate_snapshot(store, original)
    premigrated = store.read_table(original, "daily_bars")
    assert premigrated.close_raw.tolist() == [10]
    assert premigrated.amount_cny.isna().all()
    shadow_config.write_text(full)
    if not matching_grants:
        (fallback / shadow_config.name).write_text(json.dumps(restricted))
        with pytest.raises(AccessDenied):
            activate_daily(control, shadow, fallback)
        assert DataStore(control).root == original.root
        assert DataStore(control).read_table(original, "daily_bars").amount_cny.astype(float).tolist() == [555]
        (fallback / shadow_config.name).write_text(full)

    activate_daily(control, shadow, fallback)
    assert DataStore(control).root == shadow
    original.root.rename(original.root.with_name("offline-legacy"))
    day = date(2026, 1, 5)
    for root in (control, fallback):
        store = DataStore(root, providers={})
        prices = store.read_table(original, "daily_bars")
        assert prices.close_raw.tolist() == [10]
        assert prices.amount_cny.tolist() == [555]
        current = read_daily_facts(store, pin_daily(store), "daily_bars", codes=("A.SH",),
                                   start=day, end=day, columns=("close_raw", "amount_cny"), purpose="daily_archive")
        assert current["rows"].to_dict("records") == [{"close_raw": 10, "amount_cny": 555}]


def test_cutover_rejects_conflicting_daily_projection_on_shadow(cutover_roots):
    from datetime import date

    from hetu_data.access import AccessDenied
    from hetu_data.daily_cutover import activate_daily
    from hetu_data.daily_migration import migrate_snapshot
    from hetu_data.daily_read import pin_daily, read_daily_facts
    from hetu_data.daily_store import publish_batch

    original, shadow, fallback, control = cutover_roots
    prospective = DataStore(shadow, providers={})
    migrate_snapshot(prospective, original)
    publish_batch(prospective, operation_id="distinct-registration", originals=(), coverage=(), records=[{
        "table": "daily_bars", "source": "independent synthetic registration",
        "values": {"product_id": "fixture", "code": "A.SH", "date": "2026-01-05", "close_raw": 10, "amount_cny": 556},
    }])
    day = date(2026, 1, 5)
    current = read_daily_facts(prospective, pin_daily(prospective), "daily_bars", codes=("A.SH",),
                               start=day, end=day, columns=("close_raw", "amount_cny"), purpose="daily_archive")
    assert current["rows"].amount_cny.isna().all()
    assert any(gap["reason"] == "conflicting_values" for gap in current["gaps"])

    with pytest.raises(AccessDenied, match="daily projection"):
        activate_daily(control, shadow, fallback)
    active = DataStore(control, providers={})
    assert active.root == original.root
    assert active.read_table(original, "daily_bars").amount_cny.astype(float).tolist() == [555]


@pytest.mark.parametrize("witness_hour", [14, 18], ids=["historical-conflict", "equivalent"])
def test_cutover_projects_legacy_revisions_together(tmp_path, cutover_roots, witness_hour):
    from datetime import date, datetime

    from hetu_data.access import AccessDenied
    from hetu_data.catalog import CN
    from hetu_data.daily_cutover import activate_daily
    from hetu_data.daily_migration import migrate_snapshot
    from hetu_data.daily_read import pin_daily, read_daily_facts
    from hetu_data.daily_store import publish_batch

    original, shadow, fallback, control = cutover_roots
    legacy = DataStore(original.root, providers={})
    refs = []
    for revision, amount, hour, supersedes in (
        ("first", 650, 14, {}), ("correction", 700, 18, {"supersedes": "first"}),
    ):
        raw = tmp_path / f"{revision}.csv"
        raw.write_text(f"date,code,close_raw,amount_cny\n2026-01-05,B.SH,12,{amount}\n")
        manifest = json.loads((tmp_path / "import.json").read_text())
        item = manifest["items"][0]
        item["files"] = [raw.name]
        item["source"].update(coordinate="synthetic-revisions", revision_id=revision,
                              published_at=f"2026-01-05T{hour}:00:00+08:00",
                              obtained_at="2026-01-06T10:00:00+08:00", **supersedes)
        plan = tmp_path / f"{revision}.json"
        plan.write_text(json.dumps(manifest))
        refs.append(legacy.import_files(plan, (raw,)))
    publish_batch(DataStore(shadow, providers={}), operation_id="corroboration", originals=(), coverage=(), records=[{
        "table": "daily_bars", "source": "independent synthetic registration",
        "values": {"product_id": "fixture", "code": "B.SH", "date": "2026-01-05", "close_raw": 12,
                   "amount_cny": 700, "available_at": f"2026-01-05T{witness_hour}:00:00+08:00"},
    }])

    day = date(2026, 1, 5)

    def project(store, as_of=None):
        return read_daily_facts(store, pin_daily(store), "daily_bars", codes=("B.SH",), start=day, end=day,
                                columns=("amount_cny",), purpose="daily_archive", as_of=as_of)

    if witness_hour == 14:
        active_candidate, rollback_candidate = (DataStore(root, providers={}) for root in (shadow, fallback))
        for candidate in (active_candidate, rollback_candidate):
            for ref in refs:
                migrate_snapshot(candidate, ref)
            assert project(candidate)["rows"].amount_cny.tolist() == [700]
        cutoff = datetime(2026, 1, 5, 15, tzinfo=CN)
        assert project(rollback_candidate, cutoff)["rows"].amount_cny.tolist() == [650]
        active_at_cutoff = project(active_candidate, cutoff)
        assert active_at_cutoff["rows"].amount_cny.dropna().empty
        assert any(gap["reason"] == "conflicting_values" for gap in active_at_cutoff["gaps"])
        with pytest.raises(AccessDenied, match="daily projection"):
            activate_daily(control, shadow, fallback)
        assert DataStore(control, providers={}).root == original.root
        return

    activate_daily(control, shadow, fallback)

    for root in (control, fallback):
        store = DataStore(root, providers={})
        assert [store.read_table(ref, "daily_bars").amount_cny.item() for ref in refs] == [650, 700]
        assert project(store)["rows"].amount_cny.tolist() == [700]


def test_rollback_replays_prepared_receipt_without_new_facts(cutover_roots):
    from datetime import date, datetime

    from hetu_data import DataRequest
    from hetu_data.catalog import CN
    from hetu_data.daily_cutover import activate_daily, rollback_daily
    from hetu_data.daily_store import daily_state, operation_receipt

    _, shadow, fallback, control = cutover_roots
    activate_daily(control, shadow, fallback)
    active = DataStore(control, providers={})
    baseline = daily_state(active)
    day = date(2026, 1, 5)
    request = DataRequest(("fixture",), ("A.SH",), day, day, datetime(2026, 1, 5, 16, tzinfo=CN), "daily_archive")

    prepared = active.prepare(request, allow_acquire=False)
    assert active.read_table(prepared, "daily_bars").close_raw.tolist() == [10]
    assert daily_state(active) == baseline
    target = DataStore(fallback, providers={})
    fallback_baseline = daily_state(target)
    rollback_daily(control)

    recovered = DataStore(control, providers={})
    assert recovered.root == fallback
    restored = SnapshotRef(prepared.snapshot_id, recovered.root)
    assert operation_receipt(recovered, restored)["status"] == "complete"
    assert recovered.read_table(prepared, "daily_bars").close_raw.tolist() == [10]
    assert daily_state(recovered) == fallback_baseline
    for root in (shadow, fallback):
        assert not list(root.glob("updates/approved-usage/*/usage.jsonl"))


@pytest.fixture
def legacy_empty_action_query(tmp_path):
    import hashlib

    import pandas as pd

    from hetu_data.store import TABLE_SCHEMAS

    def create(fee, proofs, obtained):
        table = "corporate_actions"
        permission = {"status": "declared_free", "allowed_uses": ["daily_archive", "factor_calculation"],
                      "allowed_operations": ["read", "migrate", "import", "backup"]}
        product = {"provider": "synthetic", "fee_class": fee, "tables": [table], "permission": permission}
        grant = {**permission, "product_id": "actions", "approved_scope_ref": "synthetic scope",
                 "license_ref": "synthetic license", "retained_use": True, "acquire_until": "2199-01-01",
                 "codes": ["SYNTH.SH", "NO-PROOF.SH"], "markets": ["SH"], "start": "2026-01-01", "end": "2026-01-31"}
        old, daily = tmp_path / "legacy", tmp_path / "daily"
        for root in (old, daily):
            root.mkdir()
            (root / "data-products.json").write_text(json.dumps({"products": {"actions": product}}))
            if fee == "paid":
                (root / "data-entitlements.json").write_text(json.dumps({"grants": [grant]}))
        source = DataStore(old, providers={})
        ref = SnapshotRef("empty-actions", old)
        directory = source._snapshot_dir(ref.snapshot_id)
        directory.mkdir()
        path = directory / "empty.parquet"
        pd.DataFrame(columns=TABLE_SCHEMAS[table]["columns"]).to_parquet(path)
        entry = {"table": table, "product_id": "actions", "path": path.name, "partition": "code=SYNTH.SH",
                 "sha256": hashlib.sha256(path.read_bytes()).hexdigest(),
                 "coverage": [min(proof["start"] for proof in proofs), max(proof["end"] for proof in proofs)],
                 "query_coverage": proofs}
        (directory / "manifest.json").write_text(json.dumps({
            "mode": fee, "snapshot_id": ref.snapshot_id, "table_files": [entry],
            "items": [{"product_id": "actions", "source": {"obtained_at": obtained,
                                                           "allowed_uses": ["daily_archive"]}}],
        }))
        return source, ref, DataStore(daily, providers={})

    return create


@pytest.mark.parametrize("fee", ["free", "paid"])
def test_legacy_empty_action_query_remains_dated_scoped_proof(
    tmp_path, t7_repository, fee, legacy_empty_action_query,  # noqa: F811
):
    from datetime import datetime

    from hetu_data.catalog import CN
    from hetu_data.daily_migration import migrate_snapshot
    from hetu_data.daily_read import _known_at, pin_daily
    from hetu_data.daily_store import scan_rows
    from hetu_data.packed_backup import restore_packed_backup
    from hetu_data.store import action_query_covers

    table = "corporate_actions"
    proof = {"basis": "ex_date", "start": "2026-01-05", "end": "2026-01-08"}
    source, ref, target = legacy_empty_action_query(fee, [proof], "2026-01-09T10:00:00+08:00")
    old, daily = source.root, target.root
    assert source.read_table(ref, table).empty
    assert action_query_covers(source.load_manifest(ref)["table_files"][0], "2026-01-05", "2026-01-08")

    initialize_daily(target)
    migrate_snapshot(target, ref)

    def assert_proof(store):
        fixed = pin_daily(store)
        rows = list(scan_rows(store, fixed.sequence, "_coverage"))
        assert len(rows) == 1
        from hetu_data.daily_coverage import read_daily_coverage

        before = datetime(2026, 1, 9, 9, 59, tzinfo=CN)
        after = datetime(2026, 1, 9, 10, tzinfo=CN)
        assert not _known_at(rows[0], before) and _known_at(rows[0], after)
        assert not read_daily_coverage(store, fixed, table, "daily_archive", before)
        available = read_daily_coverage(store, fixed, table, "daily_archive", after)
        assert len(available) == 1
        assert not read_daily_coverage(store, fixed, table, "factor_calculation", after)
        assert available[0]["partition"] == "code=SYNTH.SH"
        assert action_query_covers(available[0], "2026-01-05", "2026-01-08")
        assert not action_query_covers(available[0], "2026-01-05", "2026-01-09")
        assert store.read_table(ref, table).empty

    assert_proof(target)
    old.rename(tmp_path / "offline-legacy")
    output = backup(target, t7_repository, tmp_path / "coverage-plan.json")
    daily.rename(tmp_path / "offline-daily")
    recovered = tmp_path / "recovered"
    restore_packed_backup(t7_repository, output["recovery_point"], recovered)
    restored = DataStore(recovered, providers={})
    assert_proof(restored)
    if fee == "paid":
        from hetu_data.daily_coverage import read_daily_coverage

        entitlement_file = recovered / "data-entitlements.json"
        rights = json.loads(entitlement_file.read_text())
        rights["grants"][0]["end"] = "2026-01-07"
        entitlement_file.write_text(json.dumps(rights))
        after = datetime(2026, 1, 10, 10, tzinfo=CN)
        assert not read_daily_coverage(restored, pin_daily(restored), table, "daily_archive", after)


@pytest.mark.parametrize("fee", ["free", "paid"])
def test_empty_action_query_segments_keep_independent_acquisition_times(
    tmp_path, t7_repository, fee, legacy_empty_action_query,  # noqa: F811
):
    from datetime import datetime

    from hetu_data.daily_coverage import read_daily_coverage, read_snapshot_coverage
    from hetu_data.daily_migration import migrate_snapshot
    from hetu_data.daily_read import pin_daily
    from hetu_data.packed_backup import restore_packed_backup
    from hetu_data.store import action_query_covers

    keys = ("start", "end", "obtained_at")
    expected = [
        ("2026-01-05", "2026-01-05", "2026-01-06T10:00:00+08:00"),
        ("2026-01-06", "2026-01-06", "2026-01-07T10:00:00+08:00"),
    ]
    proofs = [{"basis": "ex_date", **dict(zip(keys, fields, strict=True))} for fields in expected]
    cutoffs = [datetime.fromisoformat(day) for day in (
        "2026-01-06T09:59:59+08:00", "2026-01-06T12:00:00+08:00", "2026-01-07T10:00:00+08:00",
    )]
    source, ref, target = legacy_empty_action_query(fee, proofs, expected[-1][-1])
    assert source.read_table(ref, "corporate_actions").empty
    initialize_daily(target)
    migrate_snapshot(target, ref)

    def assert_readback(label, owner, read):
        for count, cutoff in enumerate(cutoffs):
            entries = read("daily_archive", cutoff)
            observed = sorted(tuple(query[key] for key in keys)
                              for entry in entries for query in entry["query_coverage"])
            print(label, fee, cutoff.isoformat(), "daily_archive", observed)
            assert observed == expected[:count]
            assert len(entries) == count
            assert all(entry["partition"] == "code=SYNTH.SH" for entry in entries)
        assert not read("factor_calculation", cutoffs[-1])
        assert not any(action_query_covers(entry, "2026-01-07", "2026-01-07")
                       for entry in read("daily_archive", cutoffs[-1]))
        if fee == "paid":
            grant_file = owner.root / "data-entitlements.json"
            original = grant_file.read_text()
            grant = json.loads(original)
            grant["grants"][0]["end"] = "2026-01-05"
            grant["grants"][0]["allowed_fields"] = [
                "table", "product_id", "partition", "coverage", "query_coverage",
            ]
            grant_file.write_text(json.dumps(grant))
            narrowed = read("daily_archive", cutoffs[-1])
            assert [entry["query_coverage"] for entry in narrowed] == [proofs[:1]]
            grant["grants"][0]["codes"] = ["NO-PROOF.SH"]
            grant_file.write_text(json.dumps(grant))
            assert not read("daily_archive", cutoffs[-1])
            grant_file.write_text(original)

    table = "corporate_actions"
    assert_readback("legacy", source, lambda use, cutoff: read_snapshot_coverage(source, ref, table, use, cutoff))
    fixed = pin_daily(target)
    assert_readback("migrated", target, lambda use, cutoff: read_daily_coverage(target, fixed, table, use, cutoff))
    source.root.rename(tmp_path / "offline-legacy")
    report = backup(target, t7_repository, tmp_path / "segment-plan.json")
    target.root.rename(tmp_path / "offline-daily")
    recovered = tmp_path / "recovered"
    restore_packed_backup(t7_repository, report["recovery_point"], recovered)
    restored = DataStore(recovered, providers={})
    fixed = pin_daily(restored)
    assert_readback("restored", restored, lambda use, cutoff: read_daily_coverage(restored, fixed, table, use, cutoff))


def test_legacy_archive_accepted_exception_survives_independent_restore(tmp_path, t7_repository, source_facts):  # noqa: F811
    from datetime import timedelta

    from hetu_data.daily_migration import migrate_library
    from hetu_data.library import publish_library, query_library
    from hetu_data.packed_backup import restore_packed_backup
    from test_library import CODES, END, START, _shard

    old, destination = tmp_path / "old", tmp_path / "destination"
    asset = _shard(old, source_facts, START)
    source = DataStore(old, providers={})
    grant_path = old / "data-entitlements.json"
    grants = json.loads(grant_path.read_text())
    rights = grants["grants"][0]
    rights["allowed_uses"] = ["daily_archive"]
    rights["allowed_operations"].extend(["import", "migrate", "backup"])
    grant_path.write_text(json.dumps(grants))
    code = CODES[0]
    day = END.isoformat()
    key = f"{code}/{day}"
    basis = "evidence/exception-policy.json"
    (old / basis).write_text(json.dumps({
        "purpose": "daily_archive", "primary_product_id": "ts_a_daily", "compared_product_ids": ["synthetic_other"],
        "fields": ["amount_cny"], "codes": [code], "start": day, "end": day, "basis": "synthetic approval",
        "archive_status_rule": {"target_id": "synthetic", "start": day, "end": day,
                                "object_days": {key: ["synthetic_no_record"]},
                                "accepted_exceptions": {key: {"decision_ref": "evidence/local-approval.json"}}},
    }))
    asset["source_policy"] = {"primary_product_id": "ts_a_daily", "basis_ref": basis}
    ref = publish_library(source, asset_snapshots=(asset,))

    def assert_query(store):
        result = query_library(store, ref, codes=CODES, start=END, end=END)
        assert result["bars"].empty
        assert [(item["code"], item["date"]) for item in result["accepted_exceptions"]] == [(code, day)]
        unknown = END + timedelta(days=1)
        assert not query_library(store, ref, codes=CODES, start=unknown, end=unknown)["accepted_exceptions"]

    assert_query(source)
    destination.mkdir()
    (destination / grant_path.name).write_text(json.dumps(grants))
    migrated = DataStore(destination, providers={})
    initialize_daily(migrated)
    migrate_library(migrated, ref)
    old.rename(tmp_path / "offline-old")
    assert_query(migrated)
    report = backup(migrated, t7_repository, tmp_path / "exception-plan.json")
    destination.rename(tmp_path / "offline-destination")
    restored = tmp_path / "recovered"
    restore_packed_backup(t7_repository, report["recovery_point"], restored)
    assert_query(DataStore(restored, providers={}))
