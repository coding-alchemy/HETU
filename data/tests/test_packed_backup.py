"""Offline tests for packed recovery points using existing synthetic data facts."""

import hashlib
import json
import socket
from datetime import date
from pathlib import Path

import pytest

from hetu_data import DataStore, LibraryRef
from hetu_data.cli import main
from hetu_data.library import publish_library, query_library, query_library_sql
from hetu_data.store import SnapshotTamperedError
from test_library import CODES, END, START, _shard


@pytest.fixture(autouse=True)
def offline(monkeypatch):
    def no_network(*args, **kwargs):
        raise AssertionError("packed backup must work offline")

    monkeypatch.setattr(socket.socket, "connect", no_network)


@pytest.fixture
def repository(tmp_path, monkeypatch):
    from hetu_data import packed_backup

    mount = tmp_path / "T7"
    mount.mkdir()
    target = mount / "data" / "HETU-backups" / "a-share-daily"
    monkeypatch.setattr(packed_backup, "T7_ROOT", mount)
    monkeypatch.setattr(packed_backup, "_volume_identity", lambda _: "synthetic-T7")
    return target


def allow_backup(asset):
    p = Path(asset["root"]) / "data-entitlements.json"
    doc = json.loads(p.read_text())
    doc["grants"][0]["allowed_operations"].append("backup")
    p.write_text(json.dumps(doc))


def make_library(tmp_path, source_facts):
    store = DataStore(tmp_path / "formal")
    asset = _shard(store.root / "owners/history", source_facts, START)
    allow_backup(asset)
    ref = publish_library(store, asset_snapshots=(asset,))
    return store, ref, asset


def backup(store, repository, plan):
    from hetu_data.packed_backup import execute_packed_backup, plan_packed_backup

    return execute_packed_backup(store, plan_packed_backup(store, repository, output=plan))


def restored_bars(repository, point, destination, lib):
    from hetu_data.packed_backup import restore_packed_backup

    result = restore_packed_backup(repository, point, destination)
    assert lib.library_id in [ref["library_id"] for ref in result["library_refs"]]
    return query_library(
        DataStore(destination), LibraryRef(lib.library_id, destination),
        codes=CODES, start=START, end=date(2026, 1, 7),
    )["bars"].close_raw.tolist()


def test_backup_cli_without_source_root(tmp_path, repository, source_facts):
    store, lib, _ = make_library(tmp_path, source_facts)
    out = backup(store, repository, tmp_path / "cli.json")
    store.root.rename(tmp_path / "unavailable")
    args = ["--repository", str(repository), "--point", out["recovery_point"]]
    assert main(["backup", "verify", *args]) == 0
    destination = tmp_path / "restored"
    assert main(["backup", "restore", *args, "--destination", str(destination)]) == 0
    assert not store.root.exists()
    restored = DataStore(destination)
    result = query_library(restored, LibraryRef(lib.library_id, destination),
                           codes=CODES, start=START, end=START, columns=("close_raw",))
    assert result["bars"].close_raw.tolist() == [10]
    assert query_library_sql(restored, result["selection"], "SELECT * FROM daily_bars").close_raw.tolist() == [10]


def test_fixed_library_standard_backup_preserves_read_and_acquisition_limits(tmp_path, repository, source_facts):
    store, lib, asset = make_library(tmp_path, source_facts)
    grant_path = Path(asset["root"]) / "data-entitlements.json"
    config = json.loads(grant_path.read_text())
    config["grants"][0].update(acquire_until="2000-01-01", read_until="2099-01-01", backup_until="2099-01-01")
    grant_path.write_text(json.dumps(config))
    publish_library(store, asset_snapshots=(asset,))
    plan = tmp_path / "fixed.json"
    assert main(["backup", "plan", "--root", str(store.root), "--repository", str(repository),
                 "--library", lib.library_id, "--exclude-raw-originals", "--output", str(plan)]) == 0
    frozen = json.loads(plan.read_text())
    assert frozen["libraries"] == [lib.library_id]
    assert any("/raw/" in row.get("path", "") for row in frozen["excluded"])
    inventory = plan.with_suffix(".json.jsonl").read_text().splitlines()
    assert all("/raw/" not in json.loads(line)["path"] for line in inventory)
    from hetu_data.packed_backup import execute_packed_backup

    point = execute_packed_backup(store, plan)["recovery_point"]
    dest = tmp_path / "restored"
    assert restored_bars(repository, point, dest, lib) == [10]
    restored = json.loads((dest / grant_path.relative_to(store.root)).read_text())["grants"][0]
    assert restored["acquire_until"] == "2000-01-01" and restored["read_until"] == "2099-01-01"
    assert "backup" not in restored["allowed_operations"] and "backup_until" not in restored


def test_same_backup_content_ignores_mac_volume_attributes(tmp_path, repository, source_facts):
    store, _, _ = make_library(tmp_path, source_facts)
    first = backup(store, repository, tmp_path / "one.json")
    pack = repository / "packs" / (first["packs"][0] + ".tar")
    pack.with_name("._" + pack.name).write_bytes(b"synthetic macOS AppleDouble sidecar")
    second = backup(store, repository, tmp_path / "two.json")
    assert second["new_content_bytes"] == 0
    assert second["packs"] == first["packs"]


def test_incremental_backup_catches_up_and_preserves_revisions(tmp_path, repository, source_facts):
    store, first, old = make_library(tmp_path, source_facts)
    p1 = backup(store, repository, tmp_path / "one.json")
    journal = store.root / "updates/approved-usage/test/usage.jsonl"
    journal.parent.mkdir(parents=True)
    scope = store.root / ".hetu/quant/acceptance/phase3/approved.json"
    scope.parent.mkdir(parents=True)
    scope.write_text('{"purpose":"synthetic"}')
    approval_ref = f"{scope.relative_to(store.root)}#personal"
    journal.write_text(json.dumps({"type": "approval_limits", "limits": {"approved_scope_ref": approval_ref}})
                       + '\n{"usage":{"provider_fetch":42}}\n')
    revision = _shard(Path(old["root"]), source_facts, START, price=17, refresh=True)
    r = Path(revision["root"]) / "revision.json"
    revision["revision_selections"] = [dict(
        root=revision["root"], product_id="ts_a_daily", table="daily_bars",
        superseded_snapshot_id=old["snapshot_id"], selected_snapshot_id=revision["snapshot_id"],
        codes=list(CODES), start=START.isoformat(), end=START.isoformat(), evidence_ref=r.name,
    )]
    r.write_text(json.dumps({k: v for k, v in revision["revision_selections"][0].items() if k != "evidence_ref"}))
    extras = [_shard(store.root / f"owners/{day.day}", source_facts, day, price=11)
              for day in (END, date(2026, 1, 7))]
    for asset in (revision, *extras):
        allow_backup(asset)
    alias_evidence = store.root / "factor-alias-rule.json"
    alias_evidence.write_text('{"kind":"synthetic factor alias"}')
    alias_basis = r.with_name("archive-source-policy.json")
    alias_basis.write_text(json.dumps({"archive_factor_aliases": {
        "evidence_ref": alias_evidence.name,
        "sha256": hashlib.sha256(alias_evidence.read_bytes()).hexdigest(),
    }}))
    revision["source_policy"] = dict(primary_product_id="ts_a_daily", basis_ref=alias_basis.name)
    second = publish_library(store, asset_snapshots=(revision, *extras), previous=first)
    from hetu_data.library import load_library

    assert load_library(store, second)["revision_selections"]
    coverage = store.root / "archive/coverage" / second.library_id / "fixture.json"
    coverage.parent.mkdir(parents=True)
    evidence = store.root / "archive" / "fixture-evidence"
    evidence.mkdir()
    links = {key: evidence / f"{key}.json" for key in (
        "status_differences_ref", "remaining_conflicts_ref", "accepted_exceptions_ref", "status_rule_evidence_ref",
        "factor_alias_evidence_ref", "factor_alias_provenance_ref", "prior_conflicts_ref",
    )}
    for field, path in links.items():
        path.write_text(json.dumps({"field": field, "raw_evidence_ref": str(store.root / "raw/provider.json")}))
    coverage.write_text(json.dumps({
        "library_ref": {"library_id": second.library_id, "root": str(store.root)},
        **{field: str(path) for field, path in links.items()},
    }))
    p2 = backup(store, repository, tmp_path / "two.json")
    p3 = backup(store, repository, tmp_path / "three.json")
    assert 0 < p2["new_content_bytes"] < p2["logical_bytes"]
    assert p3["new_content_bytes"] == 0
    assert restored_bars(repository, p1["recovery_point"], tmp_path / "old", first) == [10]
    assert restored_bars(repository, p2["recovery_point"], tmp_path / "new", second) == [17, 11, 11]
    copied_journal = tmp_path / "new" / journal.relative_to(store.root)
    assert copied_journal.read_bytes() == journal.read_bytes()
    recovered_ref = json.loads(copied_journal.read_bytes().splitlines()[0])["limits"]["approved_scope_ref"]
    assert recovered_ref == approval_ref
    assert (tmp_path / "new" / recovered_ref.partition("#")[0]).read_bytes() == scope.read_bytes()
    restored = json.loads((tmp_path / "new" / coverage.relative_to(store.root)).read_text())
    assert restored["library_ref"]["root"] == str(tmp_path / "new")
    for field, original in links.items():
        local = tmp_path / "new" / original.relative_to(store.root)
        assert restored[field] == str(local)
        assert local.read_bytes() == original.read_bytes()
    assert (tmp_path / "new" / alias_evidence.relative_to(store.root)).read_bytes() == alias_evidence.read_bytes()
    assert not (tmp_path / "new" / "raw/provider.json").exists()


def test_backup_mount_identity_and_interrupt(tmp_path, repository, source_facts, monkeypatch):
    from hetu_data import packed_backup as module

    store, _, _ = make_library(tmp_path, source_facts)
    path = module.plan_packed_backup(store, repository, output=tmp_path / "plan.json")
    with monkeypatch.context() as patch:
        patch.setattr(module, "_volume_identity", lambda _: "different")
        with pytest.raises(OSError, match="identity"):
            module.execute_packed_backup(store, path)
        assert not repository.exists()
    first = module.execute_packed_backup(store, path)
    assert module.verify_packed_backup(repository, first["recovery_point"])["file_count"] > 0
    extra = _shard(store.root / "owners/new", source_facts, END, price=11)
    allow_backup(extra)
    publish_library(store, asset_snapshots=(extra,))
    next_plan = module.plan_packed_backup(store, repository, output=tmp_path / "next.json")
    original = module._write_pack
    monkeypatch.setattr(module, "PACK_BYTES", 10240 + 512)
    sent = []

    def interrupt(repo, identity, group):
        if sent:
            raise OSError("interrupted")
        digest = original(repo, identity, group)
        sent.append(digest)
        return digest

    with monkeypatch.context() as patch:
        patch.setattr(module, "_write_pack", interrupt)
        with pytest.raises(OSError, match="interrupted"):
            module.execute_packed_backup(store, next_plan)
    assert len(list((repository / "points").iterdir())) == 1
    assert module.verify_packed_backup(repository, first["recovery_point"])
    prior_pack = repository / "packs" / f"{sent[0]}.tar"
    unchanged = prior_pack.stat().st_mtime_ns
    module.execute_packed_backup(store, next_plan)
    assert prior_pack.stat().st_mtime_ns == unchanged


def test_backup_scope_and_consistent_metadata(tmp_path, repository, source_facts):
    from hetu_data import packed_backup as module

    store, lib, asset = make_library(tmp_path, source_facts)
    (store.root / "token.txt").write_text("SYNTHETIC_DO_NOT_COPY")
    (store.root / "last_success.json").write_text('{"value": "frozen"}')
    plan = module.plan_packed_backup(store, repository, output=tmp_path / "plan.json")
    (store.root / "last_success.json").write_text('{"value": "newer"}')
    out = module.execute_packed_backup(store, plan)
    dest = tmp_path / "restored"
    assert restored_bars(repository, out["recovery_point"], dest, lib) == [10]
    assert not (dest / "token.txt").exists()
    assert json.loads((dest / "last_success.json").read_text()) == {"value": "frozen"}
    p = Path(asset["root"]) / "data-entitlements.json"
    doc = json.loads(p.read_text())
    doc["grants"][0]["allowed_operations"].remove("backup")
    p.write_text(json.dumps(doc))
    refused = module.plan_packed_backup(store, repository, output=tmp_path / "refused.json")
    assert json.loads(refused.read_text())["excluded"]
    with pytest.raises(PermissionError, match="eligible"):
        module.execute_packed_backup(store, refused)


def test_backup_restores_registered_ledgers_and_license_original(tmp_path, repository, source_facts):
    store, lib, asset = make_library(tmp_path, source_facts)
    owner = Path(asset["root"])
    entitlement = owner / "data-entitlements.json"
    grant = json.loads(entitlement.read_text())
    license_path = owner / "license.md"
    license_path.write_bytes(b"# Synthetic license\r\nPersonal offline backup is allowed.\r\n")
    secret = owner / "excluded.txt"
    secret.write_text("TOKEN=SYNTHETIC_DO_NOT_COPY\n")
    grant["grants"][0].update(license_ref=str(license_path), read_license_ref="missing.md",
                              approved_scope_ref=str(secret))
    entitlement.write_text(json.dumps(grant))

    migration = store.root / "migration/formal"
    ledger = migration / "historical-ledgers/old/usage.jsonl"
    ledger.parent.mkdir(parents=True)
    ledger.write_bytes(b'{"used":42}\n')
    index = migration / "historical-ledger-index.json"
    index.write_text(json.dumps([
        dict(source="/old/root/usage.jsonl", destination=str(ledger.relative_to(migration)),
             sha256=hashlib.sha256(ledger.read_bytes()).hexdigest()),
        dict(source="/old/root/missing.jsonl", destination="historical-ledgers/missing.jsonl", sha256="f" * 64),
    ]))
    active = store.root / "updates/approved-usage/batch/usage.jsonl"
    active.parent.mkdir(parents=True)
    old = b'{"used":1}\n'
    active.write_bytes(old + b'{"used":2}\n')
    active_index = migration / "ledger-index.json"
    active_index.write_text(json.dumps([
        dict(location=str(active.relative_to(store.root)), sha256=hashlib.sha256(old).hexdigest()),
    ]))
    out = backup(store, repository, tmp_path / "ledger.json")
    saved = {p.relative_to(store.root): p.read_bytes() for p in (index, ledger, license_path, active, active_index)}
    store.root.rename(tmp_path / "source-offline")
    destination = tmp_path / "restored-ledger"
    assert restored_bars(repository, out["recovery_point"], destination, lib) == [10]
    for rel, original in saved.items():
        assert (destination / rel).read_bytes() == original
    assert {item["path"] for item in out["excluded"]} >= {
        "historical-ledgers/missing.jsonl", "missing.md", str(secret),
    }
    assert not (destination / secret.relative_to(store.root)).exists()
    restored_grant = json.loads((destination / entitlement.relative_to(store.root)).read_text())["grants"][0]
    assert restored_grant["license_ref"] == str(destination / license_path.relative_to(store.root))


@pytest.mark.parametrize(
    "change", ["unrelated", "copied_basis", "changed_basis", "changed_fragment", "revoked", "expired", "narrowed"],
)
def test_resume_revalidates_only_used_backup_permissions(tmp_path, repository, source_facts, monkeypatch, change):
    from hetu_data import packed_backup as module

    store, lib, asset = make_library(tmp_path, source_facts)
    entitlements = Path(asset["root"]) / "data-entitlements.json"
    basis = entitlements.with_name("license.md")
    basis.write_bytes(b"# Synthetic personal backup license\n")
    doc = json.loads(entitlements.read_text())
    doc["grants"][0].update(license_ref="license.md#personal", read_license_ref="license.md#personal")
    entitlements.write_text(json.dumps(doc))
    plan = module.plan_packed_backup(store, repository, output=tmp_path / "resume.json")
    with monkeypatch.context() as patch:
        def interrupted(*_):
            raise OSError("interrupted before pack")

        patch.setattr(module, "_write_pack", interrupted)
        with pytest.raises(OSError, match="interrupted"):
            module.execute_packed_backup(store, plan)
    doc = json.loads(entitlements.read_text())
    grant = doc["grants"][0]
    if change == "unrelated":
        doc["grants"].append(dict(grant, product_id="ts_suspend_events", acquire_until="2000-01-01"))
    elif change in {"copied_basis", "changed_basis"}:
        copy = entitlements.with_name("license-copy.md")
        copy.write_bytes(basis.read_bytes() if change == "copied_basis" else b"Different license terms\n")
        grant.update(license_ref=f"{copy}#personal", read_license_ref=f"{copy}#personal")
    elif change == "changed_fragment":
        grant["license_ref"] = "license.md#another-use"
    elif change == "revoked":
        grant["allowed_operations"].remove("backup")
    elif change == "expired":
        grant["acquire_until"] = "2000-01-01"
    else:
        grant["end"] = "2000-01-02"
    entitlements.write_text(json.dumps(doc))
    if change not in {"unrelated", "copied_basis"}:
        with pytest.raises(PermissionError):
            module.execute_packed_backup(store, plan)
        assert not list((repository / "points").iterdir())
        return
    out = module.execute_packed_backup(store, plan)
    assert restored_bars(repository, out["recovery_point"], tmp_path / "resumed", lib) == [10]


def test_packed_backup_excludes_out_of_scope_raw_without_dropping_daily_rows(
    tmp_path, repository, source_facts,
):
    from hetu_data import packed_backup as module

    store, lib, asset = make_library(tmp_path, source_facts)
    owner = DataStore(Path(asset["root"]))
    original = owner.load_manifest(module.SnapshotRef(asset["snapshot_id"], owner.root))
    raw = next(row for row in original["items"][0]["raw_files"] if "params" in row)
    # Expand only the observed request, then lock it in a new synthetic library.
    raw["params"]["start_date"] = "19990101"
    raw["query_observation"] = "success_empty"
    manifest = owner.root / "snapshots" / asset["snapshot_id"] / "manifest.json"
    manifest.write_text(json.dumps(original))
    for file in (store.root / "libraries" / lib.library_id).iterdir():
        file.unlink()
    (store.root / "libraries" / lib.library_id).rmdir()
    ref = publish_library(store, asset_snapshots=({**asset, "raw_products": ["ts_a_daily"]},))
    path = module.plan_packed_backup(store, repository, output=tmp_path / "raw.json")
    doc = json.loads(path.read_text())
    assert any("raw backup query outside granted period" in item["reason"] for item in doc["excluded"])
    point = module.execute_packed_backup(store, path)["recovery_point"]
    destination = tmp_path / "raw-restored"
    assert restored_bars(repository, point, destination, ref) == [10]
    assert not any((destination / "owners").glob("*/snapshots/*/raw/**/*.*"))
    from hetu_data.archive import _scan_library_coverage

    coverage = _scan_library_coverage(DataStore(destination), LibraryRef(ref.library_id, destination))
    assert coverage.queries == []
    assert any(row["reason"] == "raw original outside backup scope" for row in coverage.failures)


def test_run_rejects_caller_modified_frozen_plan(tmp_path, repository, source_facts):
    from hetu_data import packed_backup as module

    store, _, _ = make_library(tmp_path, source_facts)
    plan = module.plan_packed_backup(store, repository, output=tmp_path / "plan.json")
    values = json.loads(plan.read_text())
    values["permissions"] = {}
    plan.write_text(json.dumps(values))
    with pytest.raises(PermissionError, match="frozen source registration"):
        module.execute_packed_backup(store, plan)
    assert not repository.exists()


@pytest.mark.parametrize("damage", ["missing", "tampered", "unsafe_path", "unregistered_table"])
def test_restore_requires_complete_verified_dependencies(tmp_path, repository, source_facts, damage):
    from hetu_data import packed_backup as module

    store, _, _ = make_library(tmp_path, source_facts)
    out = backup(store, repository, tmp_path / "plan.json")
    p = next((repository / "packs").glob("*.tar"))
    if damage == "missing":
        p.unlink()
    elif damage == "tampered":
        with p.open("ab") as stream:
            stream.write(b"tampered")
    else:
        point = repository / "points" / out["recovery_point"]
        index = point / "files.jsonl"
        rows = [json.loads(line) for line in index.read_text().splitlines()]
        if damage == "unsafe_path":
            rows[0]["path"] = "../escape"
        else:
            removed = next(row for row in rows if row["path"].endswith(".parquet"))
            rows.remove(removed)
        index.write_text("".join(json.dumps(row) + "\n" for row in rows))
        report = point / "report.json"
        values = json.loads(report.read_text())
        values["manifest_sha256"] = module._sha256(index)
        if damage == "unregistered_table":
            values["file_count"] -= 1
            values["packs"] = sorted({row["pack"] for row in rows})
        report.write_text(json.dumps(values))
    with pytest.raises((OSError, ValueError, SnapshotTamperedError)):
        module.restore_packed_backup(repository, out["recovery_point"], tmp_path / "restore")
    assert not (tmp_path / "restore").exists()


def test_paid_partition_outside_grant_does_not_block_other_libraries(tmp_path, repository, source_facts):
    store, first, asset = make_library(tmp_path, source_facts)
    denied = _shard(store.root / "owners/denied", source_facts, END)
    allow_backup(denied)
    second = publish_library(store, asset_snapshots=(denied,))
    contract = Path(denied["root"]) / "data-entitlements.json"
    value = json.loads(contract.read_text())
    value["grants"][0]["end"] = START.isoformat()
    contract.write_text(json.dumps(value))
    out = backup(store, repository, tmp_path / "partial.json")
    assert out["libraries"] == [first.library_id]
    assert any(item["library_id"] == second.library_id and "period grant" in item["reason"]
               for item in out["excluded"])
    assert restored_bars(repository, out["recovery_point"], tmp_path / "partial", first) == [10]


@pytest.mark.parametrize("custom_config", [False, True])
def test_shared_owner_product_configuration_survives_restore(tmp_path, repository, source_facts, custom_config):
    store, first, asset = make_library(tmp_path, source_facts)
    owner = DataStore(Path(asset["root"]))
    path = owner.root / "data-entitlements.json"
    value = json.loads(path.read_text())
    product = "ts_suspend_events"
    value["grants"].append(dict(value["grants"][0], product_id=product, allowed_operations=[
        "read", "import", "backup",
    ]))
    path.write_text(json.dumps(value))
    raw = owner.root / "events.csv"
    raw.write_text(f"code,date,event_type,suspend_timing\n{CODES[0]},{END},S,\n")
    request = owner.root / "import.json"
    request.write_text(json.dumps(dict(mode="paid", items=[dict(
        product_id=product, table="security_events", files=[raw.name],
        source=dict(name="synthetic", fee_class="paid", obtained_at="2026-01-07T00:00:00+08:00",
                    permission_basis="synthetic"),
    )])))
    event = owner.import_files(request, (raw,))
    event_asset = dict(root=str(owner.root), snapshot_id=event.snapshot_id, tables=["security_events"])
    if custom_config:
        config = owner.root / "alternate.json"
        config.write_text(json.dumps({"products": {product: owner.config["products"][product]}}))
        event_asset["config_path"] = str(config)
    second = publish_library(store, asset_snapshots=[event_asset])
    out = backup(store, repository, tmp_path / "shared.json")
    assert set(out["libraries"]) == {first.library_id, second.library_id}
    destination = tmp_path / "shared"
    assert restored_bars(repository, out["recovery_point"], destination, first) == [10]
    query = query_library(DataStore(destination), LibraryRef(second.library_id, destination),
                          codes=CODES, start=END, end=END)
    assert "suspended" in query["gaps"].reason.tolist()


def test_daily_restore_offline_with_ledgers_and_scoped_ref(tmp_path, repository):
    from hetu_data.daily_read import pin_daily, read_daily_facts
    from hetu_data.daily_store import initialize_daily, publish_batch
    from hetu_data.models import SnapshotRef

    source = tmp_path / "daily-root"
    source.mkdir()
    policy = {
        "status": "declared_free", "allowed_uses": ["daily_archive"],
        "allowed_operations": ["read", "backup"], "allowed_fields": ["code", "date", "close_raw", "available_at"],
    }
    products = {"quotes": {"fee_class": "free", "permission": policy}}
    (source / "data-products.json").write_text(json.dumps({"products": products}))
    store = DataStore(source)
    initialize_daily(store)

    def append(operation, value, revision, replaces=None):
        return publish_batch(store, operation_id=operation, originals=(), coverage=(), records=[{
            "table": "daily_bars", "coordinate": "A", "source": "fixture",
            "revision_id": revision, "supersedes": replaces,
            "values": {"code": "SYNTH.SH", "date": "2026-01-05", "close_raw": value,
                       "product_id": "quotes", "amount_cny": 32100, "source_ref": "restricted-original-path",
                       "available_at": "2026-01-05T14:55:00+08:00" if not replaces else "2026-01-07T14:55:00+08:00"},
        }])

    append("old-member", 10, "old")
    append("amendment", 12, "new", "old")
    ledger = source / "updates/approved-usage/fixture/usage.jsonl"
    ledger.parent.mkdir(parents=True)
    ledger.write_text('{"usage":{"provider_fetch":1}}\n')
    plan = tmp_path / "daily-plan.json"
    args = ["--root", str(source)]
    assert main(["backup", "plan", *args, "--repository", str(repository), "--output", str(plan)]) == 0
    append("beyond-pin", 19, "later", "new")
    ledger.write_text(ledger.read_text() + '{"usage":{"provider_fetch":1}}\n')
    assert main(["backup", "run", *args, "--plan", str(plan)]) == 0
    point = json.loads(plan.read_text())["point"]
    source.rename(tmp_path / "disabled")
    destination = tmp_path / "restored"
    location = ["--repository", str(repository), "--point", point]
    assert main(["backup", "verify", *location]) == 0
    assert main(["backup", "restore", *location, "--destination", str(destination)]) == 0
    recovered = DataStore(destination)
    result = read_daily_facts(
        recovered, pin_daily(recovered), "daily_bars", start=START, end=START, codes=("SYNTH.SH",),
        columns=("close_raw", "amount_cny", "source_ref"), purpose="daily_archive",
    )
    assert result["rows"]["close_raw"].tolist() == [12]
    assert result["rows"]["amount_cny"].isna().all()
    assert result["rows"]["source_ref"].isna().all()
    assert recovered.read_table(SnapshotRef("old-member", destination), "daily_bars").close_raw.tolist() == [10]
    assert (destination / ledger.relative_to(source)).read_text() == '{"usage":{"provider_fetch":1}}\n'
    from datetime import datetime

    from hetu_data.catalog import CN

    historical = read_daily_facts(
        recovered, pin_daily(recovered), "daily_bars", start=START, end=START, codes=("SYNTH.SH",),
        columns=("close_raw",), purpose="daily_archive", as_of=datetime(2026, 1, 5, 15, tzinfo=CN),
    )
    assert historical["rows"].close_raw.tolist() == [10]
    import pyarrow.parquet as pq

    data = pq.read_table(next(destination.glob("days/*/*/*.parquet"))).to_pylist()
    assert all(row["daily_bars"]["amount_cny"] is None for row in data)
    assert all(row["daily_bars"]["source_ref"] is None for row in data)


def test_daily_incremental_backup_revisits_historical_day(tmp_path, repository, monkeypatch):
    import pyarrow.parquet as pq

    from hetu_data.daily_read import pin_daily, read_daily_facts
    from hetu_data.daily_store import initialize_daily, publish_batch

    root = tmp_path / "daily"
    root.mkdir()
    config = root / "data-products.json"
    policy = {"status": "declared_free", "allowed_uses": ["daily_archive", "factor_calculation"],
              "allowed_operations": ["read", "backup"]}
    document = {"products": {"quotes": {"fee_class": "free", "permission": dict(policy)},
                             "variable": {"fee_class": "free", "permission": policy}}}
    config.write_text(json.dumps(document))
    store = DataStore(root)
    initialize_daily(store)

    def add(day, value, rev, previous=None, product="quotes"):
        return publish_batch(store, operation_id=f"{day}-{rev}", originals=(), coverage=(), records=[{
            "table": "daily_bars", "source": "synthetic", "coordinate": str(day),
            "revision_id": rev, "supersedes": previous,
            "values": {"product_id": product, "code": "SYNTH.SH", "date": str(day),
                       "close_raw": value, "amount_cny": 32100},
        }])

    writes = []
    write_table = pq.write_table

    def record_backup_write(table, where, *args, **kwargs):
        result = write_table(table, where, *args, **kwargs)
        if isinstance(where, (str, Path)):
            path = Path(where)
            if path.is_relative_to(root / "updates/packed-backup-plans"):
                writes.append((path.stem, path.stat().st_size))
        return result

    monkeypatch.setattr(pq, "write_table", record_backup_write)
    unchanged_day = date(2026, 1, 4)
    add(START, 10, "v1")
    add(unchanged_day, 15, "v1")
    add(END, 11, "v1", product="variable")
    first = backup(store, repository, tmp_path / "first.json")
    assert sorted(day for day, _ in writes) == sorted(map(str, (START, unchanged_day, END)))
    writes.clear()
    assert not list((root / "updates/packed-backup-plans").glob("*-daily/days/*/*/*.parquet"))
    unchanged = backup(store, repository, tmp_path / "unchanged.json")
    assert writes == []
    assert unchanged["recovery_point"] != first["recovery_point"]
    assert not list((root / "updates/packed-backup-plans").glob("*-*/days/*/*/*.parquet"))
    add(START, 12, "v2", "v1")
    publish_batch(store, operation_id="later-qualified-coordinate", originals=(), coverage=(), records=[{
        "table": "daily_bars", "source": "synthetic independent feed", "coordinate": "additional close basis",
        "values": {"product_id": "quotes", "code": "SYNTH.SH", "date": str(START), "close_price_return": 14},
    }])
    plan = tmp_path / "next.json"
    from hetu_data import packed_backup
    from hetu_data.packed_backup import (
        execute_packed_backup,
        plan_packed_backup,
        restore_packed_backup,
        verify_packed_backup,
    )

    plan_packed_backup(store, repository, output=plan)
    policy["allowed_fields"] = ["code", "date", "close_raw"]
    policy["allowed_uses"] = ["daily_archive"]
    config.write_text(json.dumps(document))

    def interrupt(*_args):
        raise OSError("synthetic pack interruption")

    with monkeypatch.context() as patch:
        patch.setattr(packed_backup, "_write_pack", interrupt)
        with pytest.raises(OSError, match="synthetic pack interruption"):
            execute_packed_backup(store, plan)
    assert sorted(day for day, _ in writes) == sorted(map(str, (START, END)))
    assert not list((root / "updates/packed-backup-plans").glob("*-run-*"))
    assert verify_packed_backup(repository, first["recovery_point"])["recovery_point"] == first["recovery_point"]
    assert len(list((repository / "points").iterdir())) == 2
    writes.clear()
    second = execute_packed_backup(store, plan)
    assert [day for day, _ in writes] == [str(END)]
    assert not list((root / "updates/packed-backup-plans").glob("*-*/days/*/*/*.parquet"))
    assert execute_packed_backup(store, plan)["recovery_point"] == second["recovery_point"]
    assert len(list((repository / "points").iterdir())) == 3
    root.rename(tmp_path / "offline-source")

    def recovered(point, folder, purpose="daily_archive"):
        dest = tmp_path / folder
        restore_packed_backup(repository, point["recovery_point"], dest)
        restored = DataStore(dest)
        return read_daily_facts(
            restored, pin_daily(restored), "daily_bars", codes=("SYNTH.SH",), start=unchanged_day, end=END,
            columns=("close_raw", "amount_cny", "date"), purpose=purpose,
        )["rows"]

    older = recovered(first, "first")
    assert older["close_raw"].tolist() == [15, 10, 11]
    assert older["amount_cny"].tolist() == [32100, 32100, 32100]
    assert recovered(unchanged, "unchanged").equals(older)
    latest = recovered(second, "second")
    assert latest["close_raw"].tolist() == [15, 12, 11]
    assert latest["amount_cny"].iloc[:2].tolist() == [32100, 32100]
    assert latest["amount_cny"].iloc[2:].isna().all()
    factor_inputs = recovered(second, "factor-inputs", purpose="factor_calculation")
    assert factor_inputs.close_raw.dropna().tolist() == [15, 12]


@pytest.mark.parametrize("narrow_before_run", [False, True])
def test_daily_backup_keeps_only_whole_originals_still_authorized(tmp_path, repository, narrow_before_run):
    from hetu_data.daily_read import pin_daily, read_daily_facts, read_daily_original
    from hetu_data.daily_store import initialize_daily
    from hetu_data.packed_backup import execute_packed_backup, plan_packed_backup, restore_packed_backup

    root = tmp_path / "daily"
    root.mkdir()
    policy = {"status": "declared_free", "allowed_uses": ["daily_archive"],
              "allowed_operations": ["read", "import", "backup", "evidence"]}
    config = {"products": {"fixture": {"kind": "market", "provider": "local_file",
                                       "fee_class": "free", "tables": ["daily_bars"], "permission": policy}}}
    config_path = root / "data-products.json"
    config_path.write_text(json.dumps(config))
    original = tmp_path / "file.csv"
    original.write_text(f"date,code,close_raw,amount_cny\n{START},SYNTH.SH,10,555\n")
    manifest = tmp_path / "import.json"
    manifest.write_text(json.dumps({"items": [{"product_id": "fixture", "files": [original.name],
        "table": "daily_bars", "source": {"name": "synthetic", "permission_basis": "synthetic",
                                          "obtained_at": f"{START}T15:00:00+08:00", "fee_class": "free"}}]}))
    store = DataStore(root)
    initialize_daily(store)
    store.import_files(manifest, (original,))
    plan = tmp_path / "backup.json"
    plan_packed_backup(store, repository, output=plan)
    if narrow_before_run:
        policy["allowed_fields"] = ["code", "date", "close_raw", "source_ref"]
        config_path.write_text(json.dumps(config))
    point = execute_packed_backup(store, plan)
    root.rename(tmp_path / "source-disabled")
    destination = tmp_path / "restored"
    restore_packed_backup(repository, point["recovery_point"], destination)
    recovered = DataStore(destination)
    fixed = pin_daily(recovered)
    data = read_daily_facts(recovered, fixed, "daily_bars", start=START, end=START, codes=("SYNTH.SH",),
                            columns=("close_raw", "source_ref"), purpose="daily_archive")
    assert data["rows"].close_raw.tolist() == [10]
    if narrow_before_run:
        assert data["rows"].source_ref.isna().all()
        assert not list(destination.glob("daily-originals/*/*"))
    else:
        origin = data["sources"][0]
        location = {field: origin[field] for field in ("day", "ordinal", "sequence")}
        assert read_daily_original(recovered, fixed, "daily_bars", location, purpose="daily_archive") == (
            original.read_bytes()
        )


@pytest.mark.parametrize("include_code", [True, False])
def test_daily_backup_keeps_a_restricted_correction_from_reviving_the_old_value(tmp_path, repository, include_code):
    from datetime import datetime

    from hetu_data.catalog import CN
    from hetu_data.daily_read import pin_daily, read_daily_facts
    from hetu_data.daily_store import initialize_daily, publish_batch
    from hetu_data.packed_backup import restore_packed_backup

    source = tmp_path / "source"
    source.mkdir()
    (source / "data-products.json").write_text(json.dumps({"products": {"quotes": {
        "fee_class": "free", "permission": {"status": "declared_free", "allowed_uses": ["daily_archive"],
                                            "allowed_operations": ["read", "backup"]},
    }}}))
    store = DataStore(source)
    initialize_daily(store)
    first = {
        "table": "daily_bars", "source": "fixture", "coordinate": "quote", "revision_id": "original",
        "values": {"code": "SYNTH.SH", "date": str(START), "product_id": "quotes", "close_raw": 10,
                   "available_at": f"{START}T14:59:00+08:00", "volume_shares": 80},
    }
    next_quote = {
        **first, "revision_id": "corrected", "supersedes": "original",
        "authority": {"allowed_fields": [*(("code",) if include_code else ()),
                                         "date", "available_at", "volume_shares"]},
        "values": {**first["values"], "close_raw": 12, "volume_shares": 100,
                   "available_at": f"{START}T18:00:00+08:00"},
    }
    independent = {"table": "daily_bars", "source": "other", "values": {
        "code": "SYNTH.SH", "date": str(START), "product_id": "quotes", "amount_cny": 555,
    }}
    publish_batch(store, operation_id="original", records=[first, independent], originals=(), coverage=())
    publish_batch(store, operation_id="correction", records=[next_quote], originals=(), coverage=())
    point = backup(store, repository, tmp_path / "point.json")
    source.rename(tmp_path / "offline")
    destination = tmp_path / "restored"
    restore_packed_backup(repository, point["recovery_point"], destination)
    recovered = DataStore(destination)

    def read(root, as_of=None):
        return read_daily_facts(
            root, pin_daily(root), "daily_bars", codes=("SYNTH.SH",), start=START, end=START,
            columns=("close_raw", "volume_shares", "amount_cny"), purpose="daily_archive", as_of=as_of,
        )

    current = read(recovered)
    assert current["rows"].close_raw.isna().all()
    assert current["rows"].amount_cny.tolist() == [555]
    original = read(recovered, datetime.combine(START, datetime.min.time(), CN).replace(hour=15))
    if include_code:
        assert current["rows"].volume_shares.tolist() == [100]
        assert {"field": "close_raw", "reason": "restricted"} in current["gaps"]
        assert original["rows"].close_raw.tolist() == [10]
    else:
        assert current["rows"].volume_shares.isna().all()
        assert original["rows"].close_raw.isna().all()


def test_daily_backup_keeps_a_restricted_membership_revision_from_reviving_the_period(tmp_path, repository):
    from datetime import date

    from hetu_data.daily_read import pin_daily, read_daily_facts
    from hetu_data.daily_store import initialize_daily, publish_batch
    from hetu_data.packed_backup import restore_packed_backup

    source = tmp_path / "source"
    source.mkdir()
    (source / "data-products.json").write_text(json.dumps({"products": {"roster": {
        "fee_class": "free", "permission": {"status": "declared_free", "allowed_uses": ["daily_archive"],
                                            "allowed_operations": ["read", "backup"]},
    }}}))
    store = DataStore(source)
    initialize_daily(store)
    values = dict(code="SYNTH.SH", board_id="R", product_id="roster", effective_from="2024-01-01",
                  effective_to="2024-12-31", available_at="2024-01-01T09:00:00+08:00")
    first = dict(table="memberships", source="exchange", coordinate="member", revision_id="v1",
                 values=dict(values, membership_kind="historical"))
    corrected = dict(first, revision_id="v2", supersedes="v1", values=dict(
        values, effective_from="2024-05-01", available_at="2024-04-01T09:00:00+08:00",
    ), authority={"allowed_fields": ["board_id", "effective_from", "effective_to", "available_at"]})
    publish_batch(store, operation_id="original", records=[first], originals=(), coverage=())
    publish_batch(store, operation_id="correction", records=[corrected], originals=(), coverage=())
    day = date(2024, 2, 1)

    def membership(root):
        return read_daily_facts(
            root, pin_daily(root), "memberships", codes=("SYNTH.SH",), start=day, end=day,
            columns=("membership_kind",), purpose="daily_archive",
        )

    assert membership(store)["rows"].empty
    point = backup(store, repository, tmp_path / "point.json")
    destination = tmp_path / "restored"
    restore_packed_backup(repository, point["recovery_point"], destination)
    result = membership(DataStore(destination))
    assert result["rows"].empty
    assert any(gap["reason"] == "restricted" for gap in result["gaps"])
