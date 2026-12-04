"""Import explicitly granted legacy registrations into an isolated daily destination."""

import json
from collections import defaultdict
from contextlib import closing
from datetime import date
from pathlib import Path

import pandas as pd

from hetu_data.access import AccessDenied
from hetu_data.catalog import _new_id
from hetu_data.daily_coverage import coverage_fields, manifest_coverage
from hetu_data.daily_read import permitted_fields, permitted_local_original
from hetu_data.daily_store import (
    _batch_rows,
    _connect,
    _existing_rows,
    _json,
    _retain_original,
    daily_state,
    decode_row,
    legacy_operation,
    operation_receipt,
    publication_originals,
    publication_record,
    publish_batch,
)
from hetu_data.locking import worker_lock
from hetu_data.models import SnapshotRef
from hetu_data.store import DataStore, SnapshotTamperedError


def _source_records(owner, ref, manifest):
    from hetu_data.library import _close_evidence

    root = owner._snapshot_dir(ref.snapshot_id).resolve()
    bindings = publication_originals(manifest)
    close_proofs = defaultdict(list)
    if {"daily_bars", "knowledge_evidence"} <= {row["table"] for row in manifest.get("table_files", ())}:
        try:
            for claims in _close_evidence(owner, ref, manifest, products=None, start=date.min, end=date.max).values():
                for proof, fact in claims:
                    key = (proof.product_id, proof.record_key, proof.revision_id, proof.evidence_ref, proof.sha256)
                    close_proofs[key].append({field: fact[field] for field in ("product_id", "value", "source_ref")
                                              if field in fact})
        except AccessDenied:
            pass
    partitions = set()
    for entry in manifest.get("table_files", ()):
        table, product = entry["table"], entry["product_id"]
        partition = table, product, entry["path"]
        if partition in partitions:
            continue
        partitions.add(partition)
        owner.check_access(manifest.get("mode", "free"), owner.product(product), operation="read")
        path = (root / entry["path"]).resolve()
        if not path.is_relative_to(root):
            raise SnapshotTamperedError("legacy partition escapes its snapshot")
        owner._verified_source(ref.snapshot_id, entry["path"], {ref.snapshot_id: manifest})
        frame = pd.read_parquet(path)
        for record in frame.to_dict("records"):
            values = {key: val for key, val in record.items() if pd.api.types.is_scalar(val) and not pd.isna(val)}
            if values.get("product_id") != product:
                raise SnapshotTamperedError("legacy partition product differs from registration")
            binding = bindings[product].get(values.get("source_ref"), ({}, {}))
            row = publication_record(table, values, binding, manifest.get("mode", "free"), single=len(frame) == 1)
            row["source"] = f"{ref.root.resolve()}:{row['source'] or product}"
            row["legacy_snapshot"] = ref.snapshot_id
            if table == "knowledge_evidence":
                key = tuple(values.get(field) for field in
                            ("product_id", "record_key", "revision_id", "evidence_ref", "sha256"))
                if claims := close_proofs.get(key):
                    row["legacy_close_claims"] = claims
            yield row


def _migrate_scope(owner, destination, row):
    product = row["values"]["product_id"]
    policy = owner.product(product).get("permission") or {}
    grant = owner._grant(product) or {}
    source = row["authority"]
    uses = {"daily_archive"}
    for restriction in (policy, grant, source):
        if isinstance(restriction.get("allowed_uses"), (list, tuple)):
            uses.update(restriction["allowed_uses"])
    by_use = {}
    allow = coverage_fields if row["table"] == "_coverage" else permitted_fields
    for purpose in uses:
        allowed = allow(owner, row, purpose, "migrate") & allow(destination, row, purpose, "read")
        if allowed:
            by_use[purpose] = allowed
    fields = set().union(*by_use.values())
    operations = [op for op in ("read", "evidence", "download", "backup", "migrate") if all(
        by_use[purpose] <= allow(owner, row, purpose, op) for purpose in by_use
    )]
    return fields, {"allowed_uses": sorted(by_use), "allowed_operations": operations}


def _receipt_rows(store, receipt):
    positions = defaultdict(set)
    for member in receipt["members"]:
        positions[member["day"] or ""].add((member["sequence"], member["ordinal"]))
    rows = []
    with closing(_connect(store, readonly=True)) as conn:
        for day, members in positions.items():
            rows.extend(row for row in _existing_rows(store, conn, day)
                        if (row["sequence"], row["ordinal"]) in members)
    if len(rows) != len(receipt["members"]):
        raise SnapshotTamperedError("daily receipt members could not be verified")
    return rows


def _record_content(row):
    return _json({key: value for key, value in row.items() if key not in {"sequence", "ordinal"}})


def _registration(row):
    return row["table_name"], row["day"], row["code"], row["product_id"]


def _extends_registration(prior, current):
    prior, current = decode_row(prior), decode_row(current)
    if any(key not in current["values"] or value != current["values"][key]
           for key, value in prior.pop("values").items()):
        return False
    current.pop("values")
    if (original := prior.pop("original")) and original != current["original"]:
        return False
    current.pop("original")
    old_rights, new_rights = prior.pop("authority"), current.pop("authority")
    for restriction in ("allowed_uses", "allowed_operations"):
        if not set(old_rights.pop(restriction)) <= set(new_rights.pop(restriction)):
            return False
    return old_rights == new_rights and all(
        value == current.get(key) for key, value in prior.items() if key not in {"sequence", "ordinal"}
    )


def _replace_legacy_operation(conn, alias_key, previous_id, new_id):
    conn.execute("UPDATE daily_legacy SET operation_id=? WHERE original_root=? AND kind='snapshot' AND identifier=?",
                 (new_id, *alias_key))
    if previous_id is None or previous_id == new_id:
        return
    # A migrated library's backup membership must follow the same compatibility mapping as its reader.
    for library in conn.execute(
        "SELECT * FROM daily_libraries WHERE EXISTS ("
        "SELECT 1 FROM json_each(manifest, '$._migration_operations') WHERE value=?)", (previous_id,),
    ).fetchall():
        manifest = json.loads(library["manifest"])
        manifest["_migration_operations"] = [
            new_id if operation == previous_id else operation for operation in manifest["_migration_operations"]
        ]
        conn.execute("UPDATE daily_libraries SET manifest=? WHERE original_root=? AND library_id=?",
                     (_json(manifest), library["original_root"], library["library_id"]))


def migrate_snapshot(destination, old: SnapshotRef):
    """Register the original root and exact snapshot separately from the destination's current view."""
    ref, _ = _migrate_snapshot(destination, old, reconcile=False)
    return ref


def _migrate_snapshot(destination, old: SnapshotRef, *, reconcile):
    from hetu_data.library import _LEGACY_CLOSE_FIELDS, _close_matches

    if not daily_state(destination) or destination.root.resolve() == old.root.resolve():
        raise ValueError("migration requires a separately initialized daily destination")
    if Path(old.snapshot_id).name != old.snapshot_id or old.snapshot_id.startswith("."):
        raise ValueError("invalid legacy snapshot id")
    with worker_lock(destination.root, reentrant=True):
        existing = legacy_operation(destination, old)
        previous = None
        if existing:
            try:
                previous = operation_receipt(destination, existing)
                if previous["status"] == "complete" and not reconcile:
                    return existing, None
            except FileNotFoundError:
                pass
        if not old.root.is_dir():
            raise FileNotFoundError(f"legacy source unavailable: {old.root}")
        owner = DataStore(old.root, providers={})
        target = destination.current_daily_permissions()
        manifest = owner.load_manifest(old)
        source_directory = owner._snapshot_dir(old.snapshot_id).resolve()
        records, excluded = [], set()
        for row in _source_records(owner, old, manifest):
            product = row["values"]["product_id"]
            try:
                target.check_access(row["mode"], target.product(product), operation="import")
                fields, scope = _migrate_scope(owner, target, row)
            except AccessDenied:
                fields = set()
            if not fields or any(key in row["values"] and key not in fields for key in ("code", "date")):
                excluded.add((product, row["table"]))
                continue
            retained = None
            for purpose in scope["allowed_uses"]:
                if ("evidence" in scope["allowed_operations"]
                        and permitted_local_original(owner, row, purpose, "migrate", retained=False)
                        and permitted_local_original(target, row, purpose, "evidence", retained=False)):
                    raw = row["original"]
                    path = (source_directory / raw["path"]).resolve()
                    if not path.is_relative_to(source_directory):
                        raise SnapshotTamperedError("legacy original escapes its snapshot")
                    retained = {**raw, "daily_path": _retain_original(target, path, raw["sha256"])}
                    break
            row["original"] = retained or {}
            row["values"] = {
                field: value for field, value in row["values"].items()
                if field in fields or field == "product_id"
            }
            row["authority"] = {**row["authority"], **scope}
            records.append(row)

        # Keep a verified clock binding only for a price and registration both licensed for migration.
        if any("legacy_close_claims" in row for row in records):
            quotes = defaultdict(list)
            for row in records:
                values = row["values"]
                if row["table"] == "daily_bars" and "close_raw" in values:
                    quotes[f"{values['code']}|{values['date']}|close_raw"].append(values)
            for row in records:
                claims = row.pop("legacy_close_claims", ())
                values = row["values"]
                if claims and _LEGACY_CLOSE_FIELDS <= values.keys():
                    matched = [claim for claim in claims
                               if any(_close_matches(quote, claim) for quote in quotes[values["record_key"]])]
                    if matched:
                        row["legacy_close_claims"] = matched

        coverage = []
        for entry in manifest_coverage(manifest):
            values = {key: value for key, value in entry.items() if key != "_publication"}
            publication = {"authority": {}, **entry["_publication"]}
            row = {"table": "_coverage", "values": values, **publication}
            product = entry["product_id"]
            try:
                target.check_access(row["mode"], target.product(product), operation="import")
                fields, scope = _migrate_scope(owner, target, row)
            except AccessDenied:
                fields = set()
            if not fields:
                excluded.add((product, entry["table"]))
                continue
            coverage.append({**{key: values[key] for key in fields},
                             "_publication": {**publication, "authority": {**publication["authority"], **scope}}})

        if reconcile and excluded:
            raise AccessDenied("legacy migration has outstanding rows or permissions")
        verified = None
        if reconcile:
            expected_rows = [row for day in _batch_rows(records, coverage).values() for row in day.values()]
            expected = {_record_content(row) for row in expected_rows}
            if previous:
                prior = _receipt_rows(destination, previous)
                complete = previous["status"] == "complete"
                if (complete and not previous["originals"]["exclusions"]
                        and {_record_content(row) for row in prior} == expected):
                    return existing, prior
                # A replacement can add rights and fields. Previously published rows
                # remain addressable, so a narrowing must leave the legacy writer active.
                candidates = defaultdict(list)
                for row in expected_rows:
                    candidates[_registration(row)].append(row)
                if any(not any(_extends_registration(row, candidate) for candidate in candidates[_registration(row)])
                       for row in prior):
                    raise AccessDenied("legacy migration has previously stored facts outside the current grant")
                if complete:
                    existing = None

        destination_id = existing.snapshot_id if existing else _new_id("legacy")
        alias_key = str(old.root.resolve()), old.snapshot_id
        with closing(_connect(destination)) as conn, conn:
            conn.execute("INSERT OR IGNORE INTO daily_legacy VALUES (?, 'snapshot', ?, ?)",
                         (*alias_key, destination_id))
        frozen = {
            "snapshot_id": destination_id, "mode": manifest.get("mode", "free"), "kind": "migration",
            "table_files": [], "items": [], "exclusions": [
                {"product_id": product, "table": table, "reason": "迁入字段或对象未获准"}
                for product, table in sorted(excluded)
            ],
        }
        mapped = publish_batch(destination, operation_id=destination_id, records=records, originals=frozen,
                               coverage=coverage)
        if reconcile:
            receipt = operation_receipt(destination, mapped)
            verified = _receipt_rows(destination, receipt)
            if (receipt["status"] != "complete" or receipt["originals"]["exclusions"]
                    or {_record_content(row) for row in verified} != expected):
                raise SnapshotTamperedError("legacy migration differs from the current authorized facts")
            with closing(_connect(destination)) as conn, conn:
                _replace_legacy_operation(conn, alias_key, previous["snapshot_id"] if previous else None,
                                          mapped.snapshot_id)
        return mapped, verified


def migrated_library(store, ref):
    if not daily_state(store):
        return None
    with closing(_connect(store, readonly=True)) as conn:
        if not conn.execute("SELECT 1 FROM sqlite_master WHERE name='daily_libraries'").fetchone():
            return None
        row = conn.execute("SELECT manifest FROM daily_libraries WHERE original_root=? AND library_id=?",
                           (str(ref.root.resolve()), ref.library_id)).fetchone()
    return json.loads(row["manifest"]) if row else None


def migrate_library(destination, old):
    """Register the original member and rule selection without rebinding it to the current daily view."""
    from hetu_data.library import _locked_asset, _validated_revision, archive_source_policy, load_library

    with worker_lock(destination.root, reentrant=True):
        if migrated_library(destination, old) is not None:
            return old
        if not daily_state(destination) or old.root.resolve() == destination.root.resolve():
            raise ValueError("library migration requires a separate initialized daily root")
        source = DataStore(old.root, providers={})
        manifest = load_library(source, old)
        assets = {(asset["root"], asset["snapshot_id"]): asset for asset in manifest["asset_snapshots"]}
        for rule in manifest["revision_selections"]:
            if _validated_revision(source, rule, assets) is None:
                raise SnapshotTamperedError("legacy library revision evidence could not be verified")
        policy = archive_source_policy(manifest)
        if manifest["source_policy"].get("basis_ref") and policy is None:
            raise SnapshotTamperedError("legacy archive policy could not be verified")
        operations = []
        for asset in assets.values():
            _, ref, _ = _locked_asset(source, asset)
            migrated = migrate_snapshot(destination, ref)
            if operation_receipt(destination, migrated)["status"] != "complete":
                raise SnapshotTamperedError("legacy library member migration is incomplete")
            operations.append(migrated.snapshot_id)
        saved = dict(manifest, _migrated_daily=True, _migration_operations=operations, _migrated_archive_policy=policy)
        with closing(_connect(destination)) as conn, conn:
            conn.execute("CREATE TABLE IF NOT EXISTS daily_libraries (original_root TEXT, library_id TEXT, "
                         "manifest TEXT NOT NULL, PRIMARY KEY (original_root, library_id))")
            conn.execute("INSERT INTO daily_libraries VALUES (?, ?, ?)",
                         (str(old.root.resolve()), old.library_id, _json(saved)))
        return old
