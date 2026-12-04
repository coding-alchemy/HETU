"""Project a fixed daily recovery point before passing it to the existing T7 packer."""

from __future__ import annotations

import json
from collections import defaultdict
from contextlib import closing
from itertools import chain
from pathlib import Path
from types import SimpleNamespace

import pyarrow as pa
import pyarrow.parquet as pq

from hetu_data.daily_coverage import backup_coverage_values, coverage_fields
from hetu_data.daily_read import _coordinates, permitted_fields, permitted_local_original
from hetu_data.daily_store import (
    _DDL,
    _INTERVAL_BOUNDS,
    _SCHEMA,
    _connect,
    _encode,
    _json,
    _register_tables,
    _retain_original,
    _sha256,
    business_identity,
    daily_state,
    date_role_entries,
    day_path,
    decode_row,
)
from hetu_data.store import TABLE_SCHEMAS, SnapshotTamperedError

_AUTHORITY_FIELDS = {"allowed_uses", "allowed_fields", "allowed_operations", "fee_class"}


def _backup_purposes(permissions, row):
    product_id = row["values"].get("product_id")
    if not product_id or product_id not in permissions.config["products"]:
        return set()
    product = permissions.product(product_id)
    purpose_options = {"daily_archive"}
    for scope in (permissions._grant(product_id), product.get("permission"), row.get("authority")):
        if isinstance(scope, dict) and isinstance(scope.get("allowed_uses"), (list, tuple)):
            purpose_options.update(scope["allowed_uses"])
    return purpose_options


def _projection_scope(permissions, row):
    allow = coverage_fields if row["table"] == "_coverage" else permitted_fields
    by_purpose = {purpose: fields for purpose in _backup_purposes(permissions, row)
                  if (fields := allow(permissions, row, purpose, "backup"))}
    return set().union(*by_purpose.values()), sorted(by_purpose)


def _may_retain_coordinates(row, fields):
    values = row["values"]
    return ("code" not in values or ("code" in fields and values.get("code"))) and (
        not row["day"] or "date" not in values or "date" in fields
    )


def _revision_keys(row):
    values, table = row["values"], row["table"]
    coordinate = _coordinates(row)
    revision = row.get("revision_id") or values.get("revision_id")
    successor_of = row.get("supersedes") or values.get("supersedes")
    if coordinate and revision:
        identity = (table, business_identity(row, table, revision_scope=True), coordinate)
        return (*identity, revision), (*identity, successor_of) if successor_of else None
    return None, None


def _replacement_fields(row):
    values = row["values"]
    candidates = {key for key in TABLE_SCHEMAS[row["table"]]["columns"] if values.get(key) is not None}
    candidates.update(values.get("withdrawn_fields", ()))
    candidates.update(row.get("withheld_replacement_fields", ()))
    return candidates - {"code", "date", "product_id", "source_ref", "evidence_ref", "sha256"}


def _omit_unrepresentable_ancestors(raw_rows, permissions, coordinates):
    parents, omit = defaultdict(set), defaultdict(set)
    for raw in raw_rows:
        if raw["table_name"] not in TABLE_SCHEMAS:
            continue
        row = decode_row(raw)
        if coordinate := _coordinates(row):
            position = row["sequence"], row["ordinal"]
            coordinates[coordinate] = min(position, coordinates.get(coordinate, position))
        revision, parent = _revision_keys(row)
        if parent is not None:
            parents[revision].add(parent)
            fields, _ = _projection_scope(permissions, row)
            if not _may_retain_coordinates(row, fields):
                omit[parent].update(_replacement_fields(row))
    for revision, fields in tuple(omit.items()):
        pending, seen = list(parents[revision]), {revision}
        while pending:
            predecessor = pending.pop()
            if predecessor not in seen:
                seen.add(predecessor)
                omit[predecessor].update(fields)
                pending.extend(parents[predecessor])
    return omit


def _write_projection(source, permissions, output, fixed, *, include_originals=True, read_day=None, reuse_day=None):
    identity, sequence = fixed
    included = {}
    coordinates = {}
    output.mkdir(parents=True, exist_ok=False)

    def project(raw):
        row = decode_row(raw)
        product_id = row["values"].get("product_id")
        fields, uses = _projection_scope(permissions, row)
        authority = {key: value for key, value in (row.get("authority") or {}).items() if key in _AUTHORITY_FIELDS}
        authority["allowed_uses"] = uses
        if row["table"] == "_coverage":
            if not fields:
                return None
            values = backup_coverage_values({key: row["values"][key] for key in fields})
            metadata = {key: row[key] for key in ("mode", "obtained_at") if key in row}
            metadata["authority"] = authority
            encoded = _encode({"table": "_coverage", "values": values, **metadata})
            encoded.update(day=row["day"], sequence=row["sequence"], ordinal=row["ordinal"])
            included[row["day"], row["sequence"], row["ordinal"]] = fields
            return encoded
        revision, parent = _revision_keys(row)
        hidden_predecessor_fields = omitted.get(revision, ())
        fields.difference_update(hidden_predecessor_fields)
        keep = fields - {"source_ref", "evidence_ref", "sha256"}
        values = row["values"]
        # Product ID and date are also physical coordinates; do not regenerate either from a denied input.
        if not _may_retain_coordinates(row, fields):
            return None
        metadata = {"mode": row["mode"]} if row.get("mode") is not None else {}
        if revision:
            metadata["revision_id"] = revision[-1]
        if parent:
            metadata["supersedes"] = parent[-1]
        withheld = set(row.get("withheld_replacement_fields", ()))
        # A suppressed interval boundary cannot be reconstructed as an open interval.
        withheld.update(set(_INTERVAL_BOUNDS.get(row["table"], ())).intersection(hidden_predecessor_fields))
        if parent is not None:
            # Keep the fact of an explicit replacement without retaining the denied payload.
            withheld.update(_replacement_fields(row) - fields)
        if not fields - {"code", "date", "product_id", "source_ref"} and not withheld:
            return None
        if withheld:
            metadata["withheld_replacement_fields"] = sorted(withheld)
        metadata["authority"] = authority
        if identity_key := _coordinates(row):
            metadata["source"] = "retained-registration"
            if row["source"] == "retained-registration":
                # An execution-time reprojection keeps the original alias assigned at plan time.
                metadata["coordinate"] = identity_key[-1]
            else:
                registered, ordinal = coordinates[identity_key]
                metadata["coordinate"] = f"registration-{registered}-{ordinal}"
        if include_originals and "source_ref" in fields:
            for purpose in sorted(_backup_purposes(permissions, row)):
                if original := permitted_local_original(permissions, row, purpose, "backup"):
                    physical = source.root.resolve() / original["daily_path"]
                    if physical.resolve() != physical:
                        raise SnapshotTamperedError("registered original path changed")
                    relative = _retain_original(target, physical, original["sha256"])
                    metadata["original"] = {"kind": original["kind"], "sha256": original["sha256"],
                                            "daily_path": relative}
                    keep.add("source_ref")
                    break
        data = {key: values[key] for key in keep}
        data["product_id"] = product_id
        encoded = _encode({"table": row["table"], "values": data, **metadata})
        encoded.update(day=row["day"], sequence=row["sequence"], ordinal=row["ordinal"])
        included[row["day"], row["sequence"], row["ordinal"]] = keep
        return encoded

    target = SimpleNamespace(root=output)
    with closing(_connect(source, readonly=True)) as src, closing(_connect(target)) as dst:
        dst.executescript(_DDL)
        dst.execute("INSERT INTO daily_root VALUES (1, ?, ?)", (identity, sequence))
        days = [row["day"] for row in src.execute(
            "SELECT day FROM daily_days WHERE first_sequence<=? ORDER BY day", (sequence,),
        )]

        def dated_rows(day):
            relative = day_path(Path("."), day)
            physical = read_day(relative) if read_day else source.root / relative
            for batch in pq.ParquetFile(physical).iter_batches(batch_size=8192):
                yield from (row for row in batch.to_pylist() if row["sequence"] <= sequence)

        def undated_rows():
            return (json.loads(item["record"])
                    for item in src.execute("SELECT record FROM daily_undated WHERE sequence<=?", (sequence,)))

        # If storing a new row would disclose a denied coordinate, suppress only the explicit ancestors it replaced.
        raw_revisions = (row for day in days for row in dated_rows(day))
        omitted = _omit_unrepresentable_ancestors(chain(raw_revisions, undated_rows()), permissions, coordinates)
        for day in days:
            rows = [project(row) for row in dated_rows(day)]
            rows = [row for row in rows if row is not None]
            if not rows:
                continue
            relative = day_path(Path("."), day)
            digest = reuse_day(relative, rows) if reuse_day else None
            if digest is None:
                path = output / relative
                path.parent.mkdir(parents=True, exist_ok=True)
                pq.write_table(pa.Table.from_pylist(rows, schema=_SCHEMA), path,
                               compression="zstd", row_group_size=8192)
                digest = _sha256(path)
            _register_tables(dst, rows)
            roles, members = date_role_entries(rows)
            dst.executemany("INSERT INTO daily_roles VALUES (?, ?, ?, ?, ?)", roles)
            dst.executemany("INSERT INTO daily_role_members VALUES (?, ?, ?, ?, ?)", members)
            actual = [row["sequence"] for row in rows]
            dst.execute("INSERT INTO daily_days VALUES (?, ?, ?, ?)", (day, min(actual), max(actual), digest))
        for original in undated_rows():
            if (state := project(original)) is not None:
                _register_tables(dst, [state])
                dst.execute("INSERT INTO daily_undated VALUES (?, ?, ?)",
                            (state["sequence"], state["ordinal"], _json(state)))
        for operation in src.execute("SELECT operation_id, metadata FROM daily_operations"):
            kept = defaultdict(list)
            identifier = operation["operation_id"]
            for step in src.execute("SELECT * FROM daily_steps WHERE operation_id=? AND sequence<=?",
                                    (identifier, sequence)):
                kept[step["day"]] = [
                    member for member in json.loads(step["members"])
                    if (member["day"], member["sequence"], member["ordinal"]) in included
                ]
            kept = {day: values for day, values in kept.items() if values}
            if not kept:
                continue
            old = json.loads(operation["metadata"])
            metadata = {"snapshot_id": identifier, "kind": "recovered", "mode": "free", "table_files": [], "items": []}
            if isinstance(old, dict):
                metadata["mode"] = old.get("mode", "free")
            dst.execute("INSERT INTO daily_operations VALUES (?, ?, ?)",
                        (identifier, _json({d: len(m) for d, m in kept.items()}), _json(metadata)))
            for day, members in kept.items():
                dst.execute("INSERT INTO daily_steps VALUES (?, ?, ?, 0, ?)", (
                    identifier, day, max(member["sequence"] for member in members), _json(members),
                ))
        for item in src.execute("SELECT * FROM daily_legacy"):
            if dst.execute("SELECT 1 FROM daily_operations WHERE operation_id=?", (item["operation_id"],)).fetchone():
                dst.execute("INSERT INTO daily_legacy VALUES (?, ?, ?, ?)", tuple(item))
        if src.execute("SELECT 1 FROM sqlite_master WHERE name='daily_libraries'").fetchone():
            for item in src.execute("SELECT * FROM daily_libraries"):
                document = json.loads(item["manifest"])
                if all(dst.execute("SELECT 1 FROM daily_operations WHERE operation_id=?", (operation,)).fetchone()
                       for operation in document["_migration_operations"]):
                    dst.execute("INSERT INTO daily_libraries VALUES (?, ?, ?)", tuple(item))
        dst.commit()
    return included


def snapshot_daily(source, output: Path, *, include_originals=True, reuse_day=None):
    fixed = daily_state(source)
    if not fixed:
        raise ValueError("no daily release to back up")
    return fixed, _write_projection(source, source.current_daily_permissions(), output, fixed,
                                    include_originals=include_originals, reuse_day=reuse_day)


def project_for_execution(source, frozen, output, *, read_day=None, reuse_day=None):
    frozen_store = SimpleNamespace(root=frozen)
    fixed = daily_state(frozen_store)
    return _write_projection(frozen_store, source.current_daily_permissions(), output, fixed,
                             read_day=read_day, reuse_day=reuse_day)
