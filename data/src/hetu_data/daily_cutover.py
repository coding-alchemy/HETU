"""Coordinate an explicitly registered root handoff and replay a committed daily tail."""

import json
import os
from collections import defaultdict
from contextlib import ExitStack, closing
from dataclasses import replace
from datetime import date
from pathlib import Path
from uuid import uuid4

from hetu_data.access import AccessDenied
from hetu_data.locking import worker_lock

_ACTIVE = "active-data-root.json"
_FENCE = "daily-writer-control.json"
_CONTRACT = "maintenance-contracts.json"


def _replace_file(path, body):
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(f".{path.name}.{uuid4().hex}.tmp")
    with temporary.open("xb") as output:
        output.write(body)
        output.flush()
        os.fsync(output.fileno())
    os.replace(temporary, path)
    from hetu_data.daily_store import _fsync

    _fsync(path.parent)


def _write(path, document):
    _replace_file(path, json.dumps(document, ensure_ascii=False, sort_keys=True).encode())


def _read(control):
    return json.loads((Path(control) / _ACTIVE).read_text(encoding="utf-8"))


def resolve_active_root(root):
    root = Path(root)
    if not (root / _ACTIVE).is_file():
        return root
    document = _read(root)
    if document["status"] not in {"legacy", "daily", "paused", "rolled_back"}:
        raise ValueError("unknown active data root state")
    return Path(document["active"])


def require_active_writer(root, *, replay=None):
    root = Path(root).resolve()
    path = root / _FENCE
    if not path.is_file():
        return
    try:
        control = Path(json.loads(path.read_text(encoding="utf-8"))["control"])
        document = _read(control)
    except (OSError, ValueError, KeyError) as error:
        raise AccessDenied("data writer cannot verify the active root") from error
    if replay is not None and Path(replay) == control and document["status"] == "paused":
        if root == Path(document["fallback"]):
            return
    if document["status"] not in {"legacy", "daily", "rolled_back"} or Path(document["active"]) != root:
        raise AccessDenied("data writer root is inactive or paused")


def collection_root_id(root, current_id):
    path = root / _FENCE
    if not path.is_file():
        return current_id
    control = json.loads(path.read_text(encoding="utf-8"))["control"]
    return _read(control).get("collection_root_id", current_id)


def _attach(control, root):
    path = root / _FENCE
    owner = {"control": str(control)}
    if path.is_file() and json.loads(path.read_text(encoding="utf-8")) != owner:
        raise AccessDenied("data writer is registered to another control directory")
    _write(path, owner)


def register_cutover(control, legacy):
    control, legacy = Path(control).resolve(), Path(legacy).resolve(strict=True)
    if control == legacy:
        raise ValueError("control directory and data root must be separate")
    with worker_lock(control), worker_lock(legacy):
        if (control / _ACTIVE).exists():
            raise FileExistsError("an active data root is already registered")
        _attach(control, legacy)
        _write(control / _ACTIVE, {"status": "legacy", "active": str(legacy)})


def _sync_usage(source, destination):
    base = source / "updates/approved-usage"
    target_base = destination / "updates/approved-usage"
    if any(not (base / path.relative_to(target_base)).is_file() for path in target_base.glob("*/usage.jsonl")):
        raise ValueError("rollback target contains an unrelated usage ledger")
    changes = []
    for file in sorted(base.glob("*/usage.jsonl")):
        target = destination / file.relative_to(source)
        if file.resolve() != file or target.resolve() != target:
            raise AccessDenied("usage ledger escapes its registered root")
        body = file.read_bytes()
        for line in body.splitlines():
            json.loads(line)
        prior = target.read_bytes() if target.is_file() else b""
        if not body.startswith(prior) or (body and not body.endswith(b"\n")):
            raise ValueError("usage ledger diverged or is incomplete")
        if body != prior:
            changes.append((target, body))
    for target, body in changes:
        _replace_file(target, body)


def _maintenance_contract(root):
    path = root / _CONTRACT
    if not path.is_file():
        return None
    result = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(result, dict):
        raise ValueError(f"invalid maintenance contract: {root}")
    return result


def _verify_maintenance_contracts(source, *destinations):
    contract = _maintenance_contract(source)
    expected = json.dumps(contract, sort_keys=True)
    for destination in destinations:
        if json.dumps(_maintenance_contract(destination), sort_keys=True) != expected:
            raise AccessDenied(f"maintenance contract differs or is missing: {destination}")
    return contract or {}


def _verify_maintenance_job(source, destination, job, definition, contract):
    from hetu_data.daily_store import legacy_operation, operation_receipt
    from hetu_data.models import SnapshotRef, data_request_from_dict
    from hetu_data.updates import _read_events, _segment_identity
    from hetu_data.worker import approved_usage_ledger, maintenance_data_store

    request = data_request_from_dict(definition["request"])
    limits = definition["limits"]
    if not limits.get("approved_scope_ref") or limits != contract.get("limits"):
        raise AccessDenied(f"maintenance job has no matching current quota approval: {job}")
    events = _read_events(approved_usage_ledger(source.root, limits["approved_scope_ref"]))
    if any(event["type"] == "approval_limits" and event["limits"] != limits for event in events):
        raise AccessDenied(f"maintenance job approval differs from its usage ledger: {job}")
    completed = {json.dumps(event["segment"], sort_keys=True): event["snapshot_id"]
                 for event in events if event["type"] == "completed"}
    stored_responses = {json.dumps(event["segment"], sort_keys=True) for event in events
                        if event["type"] == "response" and event["response"].get("raw_ref")
                        and event["response"].get("failed") is False}
    owner = maintenance_data_store(destination, definition)
    owner_root = source.root / definition.get("acquisition_owner", "")
    for segment in definition["segments"]:
        product = segment["product_id"]
        identity = json.dumps(_segment_identity(segment), sort_keys=True)
        if identity in completed:
            previous = SnapshotRef(completed[identity], owner_root)
            migrated = legacy_operation(owner, previous) or SnapshotRef(previous.snapshot_id, owner.root)
            try:
                if operation_receipt(owner, migrated)["status"] == "complete":
                    continue
            except FileNotFoundError:
                pass
            # The ledger suppresses this request on both roots. Switching without
            # its published contribution would lose the only authorized result.
            raise AccessDenied(f"maintenance job success is missing its migrated receipt: {job}")
        if identity in stored_responses:
            raise AccessDenied(f"maintenance job has an uncommitted source response: {job}")
        if product not in contract.get("products", {}):
            raise AccessDenied(f"maintenance job product is absent from the current contract: {job}/{product}")
        scoped = replace(request, product_ids=(product,), codes=tuple(segment["codes"]), codes_by_product={},
                         start=date.fromisoformat(segment["start"]), end=date.fromisoformat(segment["end"]),
                         refresh_from=None,
                         market_day_codes=tuple(segment["market_day_codes"]) if "market_day_codes" in segment else None)
        owner._check_scope(scoped, product, "read" if "local_cross_section_codes" in segment else "acquire")


def _copy_job_output(source, destination, output):
    if not output:
        return None
    path = Path(output).resolve()
    if not path.is_relative_to(source / "updates"):
        raise AccessDenied("maintenance output escapes its registered root")
    location = destination / path.relative_to(source)
    for name in ("progress.json", "update.json"):
        file = path / name
        if file.is_file():
            target = location / name
            if file.resolve() != file or target.resolve() != target:
                raise AccessDenied("maintenance result escapes its registered root")
            _replace_file(target, file.read_bytes())
    return str(location)


def _sync_maintenance(source, destination, contract):
    from hetu_data.catalog import DataTaskStore
    from hetu_data.collection_windows import _ensure_pending_table
    from hetu_data.jobs import JobService

    if not (source.root / "catalog.sqlite").is_file():
        return
    origin, target = DataTaskStore(source.root), DataTaskStore(destination.root)
    jobs = [job for job in JobService(origin).list() if origin.definition_kind(job.definition_id) == "maintenance"]
    job_ids = {job.job_id for job in jobs}
    retry_parents = {job.retry_of_job_id for job in jobs}
    if any(job.job_id not in job_ids and job.state in {"queued", "running", "cancel_requested"}
           and target.definition_kind(job.definition_id) == "maintenance" for job in JobService(target).list()):
        raise AccessDenied("maintenance destination has unrelated unfinished jobs")

    for job in jobs:
        auto_recovers = (job.state == "interrupted" and not job.retry_of_job_id and job.job_id not in retry_parents
                         and job.submission_id.startswith("collection:"))
        if job.state in {"queued", "running"} or auto_recovers:
            definition = origin.read_definition(job.definition_id)
            _verify_maintenance_job(source, destination, job.job_id, definition, contract)

    with closing(origin._connect()) as origin_conn, closing(target._connect()) as target_conn, target_conn:
        for identifier in {job.definition_id for job in jobs}:
            row = origin_conn.execute("SELECT * FROM definitions WHERE definition_id=?", (identifier,)).fetchone()
            file = origin.definitions_dir / f"{identifier}.json"
            target_file = target.definitions_dir / file.name
            if file.resolve() != file or target_file.resolve() != target_file:
                raise AccessDenied("maintenance definition escapes its registered root")
            body = file.read_bytes()
            if target_file.is_file() and target_file.read_bytes() != body:
                raise AccessDenied("maintenance definition differs at the destination")
            if not target_file.is_file():
                _replace_file(target_file, body)
            target_conn.execute("INSERT OR IGNORE INTO definitions VALUES (?, ?, ?, ?)",
                                (identifier, row["kind"], str(target_file), row["created_at"]))
        for job in reversed(jobs):
            bound = target_conn.execute("SELECT definition_id FROM submissions WHERE submission_id=?",
                                        (job.submission_id,)).fetchone()
            if bound is not None and bound["definition_id"] != job.definition_id:
                raise AccessDenied("maintenance submission differs at the destination")
            target_conn.execute("INSERT OR IGNORE INTO submissions VALUES (?, ?)",
                                (job.submission_id, job.definition_id))
            existing = target_conn.execute("SELECT definition_id, submission_id FROM jobs WHERE job_id=?",
                                           (job.job_id,)).fetchone()
            if existing is not None and tuple(existing) != (job.definition_id, job.submission_id):
                raise AccessDenied("maintenance job identity differs at the destination")
            state = {"running": "queued", "cancel_requested": "cancelled"}.get(job.state, job.state)
            output = _copy_job_output(source.root, destination.root, job.output)
            timing = origin_conn.execute("SELECT created_at, updated_at FROM jobs WHERE job_id=?",
                                         (job.job_id,)).fetchone()
            target_conn.execute("INSERT INTO jobs VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?) "
                                "ON CONFLICT(job_id) DO UPDATE SET state=excluded.state, "
                                "progress=excluded.progress, reason=excluded.reason, output=excluded.output, "
                                "updated_at=excluded.updated_at",
                                (job.job_id, job.definition_id, job.submission_id, job.attempt, state,
                                 job.progress, job.reason, output, timing["created_at"], timing["updated_at"]))
            target_conn.execute("INSERT OR IGNORE INTO job_lineage VALUES (?, ?)", (job.job_id, job.retry_of_job_id))
        if origin_conn.execute("SELECT 1 FROM sqlite_master WHERE name='daily_collection_pending'").fetchone():
            _ensure_pending_table(target_conn)
            columns = {item["name"] for item in origin_conn.execute("PRAGMA table_info(daily_collection_pending)")}
            fields = ", ".join(field if field in columns else "NULL" for field in
                               ("window_id", "product_id", "reason", "start", "end", "scope"))
            pending = origin_conn.execute(f"SELECT {fields} FROM daily_collection_pending").fetchall()
            target_conn.execute("DELETE FROM daily_collection_pending")
            target_conn.executemany("INSERT INTO daily_collection_pending "
                                    "(window_id, product_id, reason, start, end, scope) VALUES (?, ?, ?, ?, ?, ?)",
                                    pending)


def _operation_ids(store, *, complete_only=False):
    from hetu_data.daily_store import _connect

    query = "SELECT op.operation_id FROM daily_operations AS op"
    if complete_only:
        query += (
            " WHERE NOT EXISTS (SELECT 1 FROM json_each(op.planned_days) AS plan"
            " WHERE NOT EXISTS (SELECT 1 FROM daily_steps AS step"
            " WHERE step.operation_id=op.operation_id AND step.day=plan.key))"
        )
    with closing(_connect(store, readonly=True)) as conn:
        return [row["operation_id"] for row in conn.execute(query + " ORDER BY op.rowid")]


def _verify_daily_projection(store, members_by_table):
    from hetu_data.daily_read import _EARLIEST_CUTOFF, _select_fields, _visibility_at, permitted_fields
    from hetu_data.daily_store import _DISCLOSURES, business_identity, daily_state, scan_rows
    from hetu_data.store import TABLE_SCHEMAS

    store = store.current_daily_permissions()
    sequence = daily_state(store)[1]
    for table, members in members_by_table.items():
        if table == "_coverage":
            continue  # Coverage scope was compared as complete migration members.
        days = {day for day, _, _ in members if day is not None}
        scope = {"start": min(days), "end": max(days)} if days and table not in _DISCLOSURES else {}
        all_rows, migrated_rows = defaultdict(list), defaultdict(list)
        for row in scan_rows(store, sequence, table, **scope):
            identity = business_identity(row, table)
            all_rows[identity].append(row)
            if (row["day"], row["sequence"], row["ordinal"]) in members:
                migrated_rows[identity].append(row)
        for identity, expected in migrated_rows.items():
            candidates = all_rows[identity]
            if len(candidates) == len(expected):
                continue
            fields = set().union(*(row["values"] for row in expected))
            columns = tuple(field for field in TABLE_SCHEMAS[table]["columns"]
                            if field in fields and field not in {"source_ref", "product_id"})
            # A later correction can agree with an earlier competing registration while
            # its historical projection disagrees. Check each change in field visibility.
            transitions = {
                visible for row in candidates for field in columns
                if (visible := _visibility_at(row, field)) is not None
            }
            cutoffs = (None, *sorted(transitions | {_EARLIEST_CUTOFF}))
            purposes = {purpose for row in expected for purpose in row["authority"]["allowed_uses"]}
            for purpose in purposes:
                projections = [
                    (rows, [permitted_fields(store, row, purpose, "read") for row in rows])
                    for rows in (expected, candidates)
                ]
                for cutoff in cutoffs:
                    decisions = []
                    for rows, allowed in projections:
                        values, gaps, _, evidence = _select_fields(rows, allowed, columns, cutoff)
                        decisions.append((
                            values,
                            {(gap["field"], gap["reason"]) for gap in gaps},
                            {field: (proof["unit"], proof["currency"]) for field, proof in evidence.items()},
                        ))
                    if decisions[0] != decisions[1]:
                        when = f" at {cutoff.isoformat()}" if cutoff is not None else ""
                        raise AccessDenied(
                            f"legacy migration differs from the daily projection in {table}: {identity}{when}"
                        )


def activate_daily(control, daily, fallback):
    """Catch the legacy tail under its writer lock before switching the control directory."""
    from hetu_data.daily_migration import _migrate_snapshot, _record_content, migrate_library
    from hetu_data.daily_store import daily_state, recover_pending
    from hetu_data.jobs import maintenance_submission_lock
    from hetu_data.library import list_libraries
    from hetu_data.models import LibraryRef, SnapshotRef
    from hetu_data.store import DataStore

    control, daily, fallback = (Path(root).resolve(strict=True) for root in (control, daily, fallback))
    with worker_lock(control):
        document = _read(control)
        legacy = Path(document["active"])
        if document["status"] != "legacy" or len({control, legacy, daily, fallback}) != 4:
            raise ValueError("activation requires distinct legacy, daily and rollback roots")
        with ExitStack() as locks:
            for root in (legacy, daily, fallback):
                locks.enter_context(worker_lock(root, reentrant=True))
                locks.enter_context(maintenance_submission_lock(root))
            contract = _verify_maintenance_contracts(legacy, daily, fallback)
            old = DataStore(legacy, providers={})
            targets = (DataStore(daily, providers={}), DataStore(fallback, providers={}))
            if not all(daily_state(target) for target in targets):
                raise ValueError("daily and rollback roots must be initialized")
            for target in targets:
                recover_pending(target)
            members = [defaultdict(set) for _ in targets]
            for identifier, _ in old._published_manifests():
                reference = SnapshotRef(identifier, legacy)
                _, active_facts = _migrate_snapshot(targets[0], reference, reconcile=True)
                _, fallback_facts = _migrate_snapshot(targets[1], reference, reconcile=True)
                if set(map(_record_content, active_facts)) != set(map(_record_content, fallback_facts)):
                    raise AccessDenied(f"legacy migration has inconsistent authorized facts: {identifier}")
                for by_table, rows in zip(members, (active_facts, fallback_facts), strict=True):
                    for row in rows:
                        by_table[row["table_name"]].add((row["day"], row["sequence"], row["ordinal"]))
            for target, by_table in zip(targets, members, strict=True):
                for library in list_libraries(old):
                    migrate_library(target, LibraryRef(library["library_id"], legacy))
                _verify_daily_projection(target, by_table)
                _sync_usage(legacy, target.root)
                _sync_maintenance(old, target, contract)
            for target in targets:
                _attach(control, target.root)
            source_state, fallback_state = (daily_state(target) for target in targets)
            legacy_state = daily_state(old)
            _write(control / _ACTIVE, dict(status="daily", active=str(daily), legacy=str(legacy),
                                          fallback=str(fallback), baseline=list(source_state),
                                          baseline_operations=_operation_ids(targets[0], complete_only=True),
                                          fallback_baseline=list(fallback_state),
                                          collection_root_id=(legacy_state or source_state)[0]))


def _replay_scope(row, paid):
    if row["table"] != "_coverage":
        return [row]

    from hetu_data.daily_read import _business_date_field
    from hetu_data.store import TABLE_SCHEMAS

    values = row["values"]
    table = values["table"]
    if table not in TABLE_SCHEMAS:
        raise ValueError("committed coverage has no registered table")
    if not paid:
        return [{**row, "table": table}]
    # Each claimed span must fit the continuous product authorization and its actual objects.
    dates = set(values.get("coverage", ()))
    dates.update(values[key] for key in ("date", "start", "end") if values.get(key))
    for span in values.get("query_coverage", ()):
        dates.update((span["start"], span["end"]))
    codes = set(values.get("cross_section_codes", ()))
    if values.get("code"):
        codes.add(values["code"])
    codes.update(part.removeprefix("code=") for part in values.get("partition", "").split("|")
                 if part.startswith("code="))
    if not dates or (not codes and "code" in TABLE_SCHEMAS[table]["columns"]):
        raise AccessDenied("committed coverage lacks a licensed date or object scope")
    return [
        {**row, "table": table, "values": {**values, _business_date_field(table): day,
                                         **({"code": code} if code is not None else {})}}
        for day in dates for code in (codes or {None})
    ]


def _replay_tail(source, destination, start, baseline_operations, control):
    from hetu_data.daily_migration import _migrate_scope, _receipt_rows, _record_content
    from hetu_data.daily_read import permitted_local_original
    from hetu_data.daily_store import (
        _connect,
        _existing_rows,
        _retain_original,
        decode_row,
        legacy_operation,
        operation_receipt,
        publish_batch,
    )
    from hetu_data.models import SnapshotRef

    known = set(baseline_operations or ())
    for identifier in _operation_ids(source):
        if identifier in known:
            continue
        original_ref = SnapshotRef(identifier, source.root)
        receipt = operation_receipt(source, original_ref)
        tail_steps = any(step["sequence"] > start for step in receipt["days"])
        if receipt["status"] != "complete":
            if tail_steps:
                raise ValueError("daily tail has an incomplete operation")
            continue
        if baseline_operations is None and not tail_steps and (
            isinstance(receipt["originals"], dict) and receipt["originals"].get("kind") == "migration"
        ):
            # Older control files did not record the initial receipts. The legacy
            # migrations without tail writes already have separate fallback aliases.
            continue

        source_rows = _receipt_rows(source, receipt)
        baseline_rows = defaultdict(set)
        with closing(_connect(destination, readonly=True)) as conn:
            for day in {row["day"] or "" for row in source_rows if row["sequence"] <= start}:
                baseline_rows[day].update(_record_content(row) for row in _existing_rows(destination, conn, day))
        records, coverage = [], []
        for raw in source_rows:
            row = decode_row(raw)
            if raw["sequence"] > start or _record_content(raw) not in baseline_rows[raw["day"] or ""]:
                product = destination.product(row["values"]["product_id"])
                destination.check_access(row.get("mode", "free"), product, operation="import")
                scoped = _replay_scope(row, product.get("fee_class") == "paid")
                for candidate in scoped:
                    fields, rights = _migrate_scope(
                        source, destination, {**candidate, "authority": row.get("authority", {})},
                    )
                    if set(row["values"]) - fields - {"product_id"}:
                        raise AccessDenied("committed tail fields cannot be replayed under the current grant")
                if original := row.get("original"):
                    if not any(permitted_local_original(source, row, purpose, "migrate")
                               and permitted_local_original(destination, row, purpose, "evidence")
                               for purpose in rights["allowed_uses"]):
                        raise AccessDenied("committed tail original cannot be replayed under the current grant")
                    _retain_original(destination, source.root / original["daily_path"], original["sha256"])
            elif original := row.get("original"):
                _retain_original(destination, destination.root / original["daily_path"], original["sha256"])
            for key in ("day", "sequence", "ordinal"):
                row.pop(key)
            if row["table"] == "_coverage":
                values = row.pop("values")
                row.pop("table")
                coverage.append({**values, "_publication": row} if row else values)
            else:
                records.append(row)
        saved = publish_batch(destination, operation_id=identifier, records=records, originals=receipt["originals"],
                              coverage=coverage, _cutover_replay=control)
        replayed = operation_receipt(destination, saved)
        if (replayed["status"] != "complete" or replayed["originals"] != receipt["originals"]
                or sorted(map(_record_content, _receipt_rows(destination, replayed)))
                != sorted(map(_record_content, source_rows))):
            raise ValueError(f"replayed daily receipt differs from the original: {identifier}")
        alias = legacy_operation(destination, original_ref)
        if alias is not None and alias != saved:
            raise ValueError(f"replayed daily receipt conflicts with a legacy alias: {identifier}")
        with closing(_connect(destination)) as conn, conn:
            conn.execute("INSERT OR IGNORE INTO daily_legacy VALUES (?, 'snapshot', ?, ?)",
                         (str(source.root.resolve()), identifier, identifier))


def rollback_daily(control):
    from hetu_data.daily_store import daily_state, recover_pending
    from hetu_data.jobs import maintenance_submission_lock
    from hetu_data.store import DataStore

    control = Path(control).resolve(strict=True)
    with worker_lock(control):
        document = _read(control)
        if document["status"] == "rolled_back":
            return
        if document["status"] not in {"daily", "paused"}:
            raise ValueError("there is no active daily cutover to roll back")
        active, fallback = Path(document["active"]), Path(document["fallback"])
        with ExitStack() as locks:
            for root in (active, fallback):
                locks.enter_context(worker_lock(root, reentrant=True))
                locks.enter_context(maintenance_submission_lock(root))
            source, destination = DataStore(active, providers={}), DataStore(fallback, providers={})
            original, start = document["baseline"]
            if daily_state(source)[0] != original or daily_state(destination)[0] != document["fallback_baseline"][0]:
                raise ValueError("cutover or rollback root identity has changed")
            recover_pending(source)
            _write(control / _ACTIVE, {**document, "status": "paused", "last_sequence": daily_state(source)[1]})
            contract = _verify_maintenance_contracts(active, fallback)
            _replay_tail(source, destination, start, document.get("baseline_operations"), control)
            _sync_usage(active, fallback)
            _sync_maintenance(source, destination, contract)
            _write(control / _ACTIVE, {"collection_root_id": original, **document,
                                      "status": "rolled_back", "active": str(fallback)})
