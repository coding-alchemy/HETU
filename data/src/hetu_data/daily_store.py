"""Recoverable publication of date-partitioned facts in an explicitly initialized root."""

from __future__ import annotations

import json
import os
import shutil
import sqlite3
from collections import defaultdict
from contextlib import closing
from datetime import date, datetime
from pathlib import Path
from uuid import uuid4

import pandas as pd
import pyarrow as pa
import pyarrow.parquet as pq

from hetu_data.catalog import CN, CatalogStore
from hetu_data.locking import worker_lock
from hetu_data.models import SnapshotRef
from hetu_data.store import (
    TABLE_SCHEMAS,
    SnapshotTamperedError,
    _file_dependencies,
    _partition_digest,
    _regular_identity,
    _sha256,
)

_DISCLOSURES = {
    "financial_reports": ("available_at", "ann_date"),
    "corporate_actions": ("available_at",),
    "action_versions": ("published_at", "ann_date"),
    "knowledge_evidence": ("published_at",),
    "share_exchanges": ("available_at",),
    "terminal_disposals": ("available_at",),
}
_INTERVALS = {"boards", "theme_library", "historical_securities", "securities", "memberships", "trading_rules"}
_INTERVAL_BOUNDS = {
    "securities": ("ipo_date", "out_date"),
    "historical_securities": ("valid_from", "valid_to"),
    "trading_rules": ("valid_from", "valid_to"),
    "memberships": ("effective_from", "effective_to"),
}
_ROLES = ("report_period", "effective_date", "ex_date", "record_date", "pay_date", "stock_listing_date")
_ACTION_TABLES = {"corporate_actions", "action_versions", "share_exchanges", "terminal_disposals"}
ACTION_ID_FIELDS = ("event_id", "announcement_ref")
_NUMERIC = {
    "open_raw", "high_raw", "low_raw", "close_raw", "close", "close_price_return", "close_total_return",
    "volume_shares", "amount_cny", "market_cap_cny", "m", "d", "cash_per_share", "adj_factor",
    "reference_price", "up_limit", "down_limit", "total_shares", "min_buy_qty", "qty_step", "tick_size",
}
_BOOLS = {"is_trading_day", "is_st", "is_suspended", "is_listed", "listed", "verified"}
_STRUCTS = {
    name: pa.struct([
        (field, pa.float64() if field in _NUMERIC else pa.bool_() if field in _BOOLS else pa.string())
        for field in schema["columns"]
    ])
    for name, schema in TABLE_SCHEMAS.items()
}
_SCHEMA = pa.schema([
    ("table_name", pa.string()), ("day", pa.string()), ("code", pa.string()), ("product_id", pa.string()),
    ("sequence", pa.int64()), ("ordinal", pa.int64()), ("origin", pa.string()),
    ("fields_present", pa.list_(pa.string())), ("extras", pa.string()),
    *((name, struct) for name, struct in _STRUCTS.items()),
])
_DDL = """
CREATE TABLE IF NOT EXISTS daily_root (
    singleton INTEGER PRIMARY KEY CHECK (singleton = 1),
    root_id TEXT NOT NULL, sequence INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS daily_days (
    day TEXT PRIMARY KEY, first_sequence INTEGER NOT NULL, sequence INTEGER NOT NULL, digest TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS daily_operations (
    operation_id TEXT PRIMARY KEY, planned_days TEXT NOT NULL, metadata TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS daily_legacy (
    original_root TEXT NOT NULL, kind TEXT NOT NULL, identifier TEXT NOT NULL, operation_id TEXT NOT NULL,
    PRIMARY KEY (original_root, kind, identifier)
);
CREATE TABLE IF NOT EXISTS daily_libraries (
    original_root TEXT NOT NULL, library_id TEXT NOT NULL, manifest TEXT NOT NULL,
    PRIMARY KEY (original_root, library_id)
);
CREATE TABLE IF NOT EXISTS daily_steps (
    operation_id TEXT NOT NULL, day TEXT NOT NULL, sequence INTEGER NOT NULL,
    replaced INTEGER NOT NULL, members TEXT NOT NULL, PRIMARY KEY (operation_id, day)
);
CREATE TABLE IF NOT EXISTS daily_pending (
    singleton INTEGER PRIMARY KEY CHECK (singleton = 1),
    operation_id TEXT NOT NULL, day TEXT NOT NULL,
    prior_digest TEXT, digest TEXT NOT NULL, payload TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS daily_undated (
    sequence INTEGER NOT NULL, ordinal INTEGER NOT NULL, record TEXT NOT NULL,
    PRIMARY KEY (sequence, ordinal)
);
CREATE TABLE IF NOT EXISTS daily_table_index (
    table_name TEXT NOT NULL, product_id TEXT NOT NULL,
    first_sequence INTEGER NOT NULL, PRIMARY KEY (table_name, product_id)
);
CREATE TABLE IF NOT EXISTS daily_roles (
    role TEXT NOT NULL, target TEXT NOT NULL, day TEXT NOT NULL,
    sequence INTEGER NOT NULL, ordinal INTEGER NOT NULL,
    PRIMARY KEY (role, target, day, sequence, ordinal)
);
CREATE TABLE IF NOT EXISTS daily_role_members (
    table_name TEXT NOT NULL, identity TEXT NOT NULL, day TEXT NOT NULL,
    sequence INTEGER NOT NULL, ordinal INTEGER NOT NULL,
    PRIMARY KEY (table_name, identity, day, sequence, ordinal)
);
CREATE INDEX IF NOT EXISTS daily_role_member_location ON daily_role_members(day, sequence, ordinal);
"""


def _connect(store, *, readonly=False):
    path = (store.root / "catalog.sqlite").resolve()
    target = path.as_uri() + "?mode=ro" if readonly else path
    conn = sqlite3.connect(target, uri=readonly, timeout=30)
    conn.row_factory = sqlite3.Row
    return conn


def daily_state(store):
    """Return the opt-in root identity and committed sequence without changing the root."""
    if not (store.root / "catalog.sqlite").is_file():
        return None
    with closing(_connect(store, readonly=True)) as conn:
        if not conn.execute("SELECT 1 FROM sqlite_master WHERE name='daily_root' AND type='table'").fetchone():
            return None
        row = conn.execute("SELECT root_id, sequence FROM daily_root WHERE singleton=1").fetchone()
    return (row["root_id"], row["sequence"]) if row else None


def initialize_daily(store) -> str:
    """Initialize an empty destination; existing snapshot roots require migration."""
    with worker_lock(store.root, reentrant=True):
        existing = daily_state(store)
        if existing:
            return existing[0]
        if any((store.root / "snapshots").glob("*/manifest.json")) or any(
            (store.root / "days").glob("*/*/*.parquet")
        ) or any((store.root / "libraries").glob("*/manifest.json")):
            raise ValueError("daily initialization requires an empty storage destination")
        CatalogStore(store.root)
        identity = uuid4().hex
        with closing(_connect(store)) as conn, conn:
            conn.executescript(_DDL)
            conn.execute("INSERT INTO daily_root VALUES (1, ?, 0)", (identity,))
        return identity


def day_path(root: Path, day: str) -> Path:
    point = date.fromisoformat(day)
    return root / "days" / f"{point.year:04d}" / f"{point.month:02d}" / f"{point.isoformat()}.parquet"


def _day(value):
    if value is None:
        return None
    try:
        stamp = datetime.fromisoformat(str(value))
    except ValueError:
        return None
    return (stamp.astimezone(CN) if stamp.tzinfo is not None else stamp).date().isoformat()


def period_day(value):
    text = str(value)
    if len(text) == 6 and text[:4].isdigit() and text[4:] in {"Q1", "Q2", "Q3", "Q4"}:
        return str(pd.Period(text, freq="Q").end_time.date())
    return _day(value)


def business_identity(row, table, *, revision_scope=False):
    values = row["values"]
    if table in _ACTION_TABLES:
        identity = values.get("event_id") or values.get("announcement_ref")
        if not identity:
            identity = (row.get("source"), values.get("product_id"), row["coordinate"]) if row.get("coordinate") else (
                row["sequence"], row["ordinal"]
            )
        return values.get("code") or values.get("from_code"), identity
    start = _INTERVAL_BOUNDS.get(table, (None, None))[0]
    excluded = {"available_at", start} if revision_scope else {"available_at"}
    key = tuple(values.get(field) for field in TABLE_SCHEMAS[table]["keys"] if field not in excluded)
    if start and not revision_scope:
        key += (values.get(start),)
    if table == "index_bars":
        key += (values.get("return_basis"),)
    return key


def date_role_entries(rows):
    roles, members = [], []
    for raw in rows:
        table, day = raw["table_name"], raw["day"]
        if table not in _DISCLOSURES or not day:
            continue
        row = decode_row(raw)
        position = day, row["sequence"], row["ordinal"]
        members.append((table, _json(business_identity(row, table)), *position))
        if table == "corporate_actions" and (notice := row["values"].get("announcement_ref")):
            values = row["values"]
            members.append((table, _json((values.get("code"), values.get("action_type"), "notice", notice)), *position))
        for role in _ROLES:
            value = row["values"].get(role)
            target = period_day(value) if role == "report_period" else _day(value)
            if target:
                roles.append((role, target, *position))
    return roles, members


def _json(value):
    return json.dumps(value, sort_keys=True, ensure_ascii=False, separators=(",", ":"), allow_nan=False)


def _scalar(value):
    if pd.api.types.is_scalar(value) and pd.isna(value):
        return None
    if isinstance(value, (datetime, date)):
        return value.isoformat()
    if hasattr(value, "item"):
        return value.item()
    return value


def _typed(field, value):
    if value is None:
        return None
    if field in _NUMERIC:
        return float(value)
    if field in _BOOLS:
        if str(value).lower() in {"true", "1", "yes", "y"}:
            return True
        if str(value).lower() in {"false", "0", "no", "n"}:
            return False
        raise ValueError(f"invalid boolean {field}: {value}")
    return str(value)


def _encode(record):
    table = record["table"]
    values = {key: _scalar(val) for key, val in record["values"].items()}
    origin = {key: val for key, val in record.items() if key not in {"table", "values"}}
    if table in _INTERVALS or table == "_coverage":
        day = None
    elif table in _DISCLOSURES:
        day = next((day for key in _DISCLOSURES[table] if (day := _day(values.get(key)))), None)
    else:
        day = _day(values.get("date")) if table in _STRUCTS else None
    if day is None and table not in _INTERVALS and table != "_coverage":
        origin["pending_reason"] = "business_date_unproved"
    columns = TABLE_SCHEMAS.get(table, {}).get("columns", ())
    return {
        "table_name": table, "day": day, "code": values.get("code"), "product_id": values.get("product_id"),
        "sequence": None, "ordinal": None, "origin": _json(origin),
        "fields_present": sorted(values),
        "extras": _json({k: v for k, v in values.items() if k not in columns}),
        **{
            name: {key: _typed(key, values.get(key)) for key in columns} if name == table else None
            for name in _STRUCTS
        },
    }


def decode_row(row):
    table = row["table_name"]
    return {
        "table": table,
        "values": {
            **{key: val for key, val in (row.get(table) or {}).items() if key in row["fields_present"]},
            **json.loads(row["extras"]),
        },
        **json.loads(row["origin"]),
        "sequence": row["sequence"],
        "ordinal": row["ordinal"],
        "day": row["day"],
    }


def _fsync(path):
    fd = os.open(path, os.O_RDONLY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def _key(row):
    # Equality requires the actual business record and all of its source identity.
    identity = {key: value for key, value in row.items() if key not in {"sequence", "ordinal"}}
    registration = json.loads(row["origin"])
    registration.pop("obtained_at", None)
    for key in ("authority", "original"):
        if isinstance(registration.get(key), dict):
            registration[key].pop("obtained_at", None)
    identity["origin"] = _json(registration)
    return _json(identity)


def _members(rows):
    return [{"day": row["day"], "sequence": row["sequence"], "ordinal": row["ordinal"]} for row in rows]


def _pending_keys(row):
    values = row["values"]
    subject = values.get("code") or values.get("from_code")
    if not subject:
        return set()
    keys = set()
    identity_fields = ("event_id",) if row["table"] == "corporate_actions" else ACTION_ID_FIELDS
    for field in identity_fields:
        if value := values.get(field):
            keys.add((row["table"], subject, field, value))
    if row.get("source") and values.get("product_id") and row.get("coordinate"):
        keys.add((row["table"], subject, "coordinate", row["source"], values["product_id"], row["coordinate"]))
    return keys


def pending_disclosures(store, sequence, table=None):
    with closing(_connect(store, readonly=True)) as conn:
        valid = conn.execute("SELECT record FROM daily_undated WHERE sequence<=? ORDER BY sequence,ordinal",
                             (sequence,))
        records = (decode_row(json.loads(item["record"])) for item in valid)
        return [row for row in records if row.get("pending_reason") and (table is None or row["table"] == table)]


def review_links(pending, archived):
    by_key = defaultdict(list)
    for row in archived:
        for key in _pending_keys(row):
            by_key[key].append(row)
    for row in pending:
        event = row["values"].get("event_id")
        action = row["values"].get("action_type") if row["table"] == "corporate_actions" else None
        related = [
            candidate for key in _pending_keys(row) for candidate in by_key[key]
            if candidate["sequence"] >= row["sequence"]
            and (not event or candidate["values"].get("event_id") in (None, event))
            and (not action or candidate["values"].get("action_type") in (None, action))
        ]
        # A later filing must explicitly identify the same matter or original record.
        if related:
            yield row, min(related, key=lambda item: (item["sequence"], item["ordinal"]))


def _record_step(conn, operation, day, sequence, replaced, members):
    conn.execute("INSERT INTO daily_steps VALUES (?, ?, ?, ?, ?)",
                 (operation, day, sequence, int(replaced), _json(members)))


def _register_tables(conn, rows):
    conn.executemany(
        "INSERT INTO daily_table_index VALUES (?, ?, ?) ON CONFLICT(table_name,product_id) "
        "DO UPDATE SET first_sequence=min(daily_table_index.first_sequence, excluded.first_sequence)",
        [(row["table_name"], row["product_id"], row["sequence"]) for row in rows if row["product_id"]],
    )


def listed_tables(store, sequence):
    with closing(_connect(store, readonly=True)) as conn:
        return [dict(row) for row in conn.execute(
            "SELECT table_name, product_id FROM daily_table_index "
            "WHERE first_sequence<=? ORDER BY table_name,product_id",
            (sequence,),
        )]


def _finish_pending(store, conn):
    pending = conn.execute("SELECT * FROM daily_pending").fetchone()
    if pending is None:
        return
    path = day_path(store.root, pending["day"])
    temp = path.with_suffix(".pending")
    current = _sha256(path) if path.is_file() else None
    if current != pending["digest"]:
        if current != pending["prior_digest"] or not temp.is_file() or _sha256(temp) != pending["digest"]:
            raise SnapshotTamperedError(f"daily publication requires recovery: {pending['day']}")
        os.replace(temp, path)
    _fsync(path.parent)
    payload = json.loads(pending["payload"])
    seq = payload["sequence"]
    with conn:
        conn.execute(
            "INSERT INTO daily_days VALUES (?, ?, ?, ?) ON CONFLICT(day) "
            "DO UPDATE SET sequence=excluded.sequence, digest=excluded.digest",
            (pending["day"], seq, seq, pending["digest"]),
        )
        conn.execute("UPDATE daily_root SET sequence=? WHERE singleton=1", (seq,))
        conn.executemany("INSERT INTO daily_roles VALUES (?, ?, ?, ?, ?)", payload["roles"])
        conn.executemany("INSERT INTO daily_role_members VALUES (?, ?, ?, ?, ?)", payload["role_members"])
        _register_tables(conn, payload["tables"])
        _record_step(conn, pending["operation_id"], pending["day"], seq, True, payload["members"])
        conn.execute("DELETE FROM daily_pending WHERE singleton=1")


def recover_pending(store):
    """Complete a journaled replacement; leave unverifiable states closed to another publication."""
    if daily_state(store):
        with worker_lock(store.root, reentrant=True), closing(_connect(store)) as conn:
            _finish_pending(store, conn)


def _existing_rows(store, conn, day):
    if not day:
        return [json.loads(row["record"]) for row in conn.execute("SELECT record FROM daily_undated")]
    entry = conn.execute("SELECT digest FROM daily_days WHERE day=?", (day,)).fetchone()
    path = day_path(store.root, day)
    if entry is None:
        if path.exists():
            raise SnapshotTamperedError(f"unregistered daily file: {day}")
        return []
    if not path.is_file() or _sha256(path) != entry["digest"]:
        raise SnapshotTamperedError(f"committed daily file mismatch: {day}")
    return pq.read_table(path, schema=_SCHEMA).to_pylist()


def _publish_day(store, conn, operation, day, inputs):
    old = _existing_rows(store, conn, day)
    versions = {_key(row): row for row in old}
    before = conn.execute("SELECT sequence FROM daily_root").fetchone()[0]
    sequence = before + 1
    additions, members = [], []
    for proposed in inputs:
        key = _key(proposed)
        if key not in versions:
            row = dict(proposed, sequence=sequence, ordinal=len(additions))
            additions.append(row)
            versions[key] = row
        members.append(versions[key])
    previous = conn.execute(
        "SELECT members FROM daily_steps WHERE operation_id=? AND day=?", (operation, day),
    ).fetchone()
    if previous:
        if additions or _members(members) != json.loads(previous["members"]):
            raise ValueError(f"operation {operation!r} already records different facts for {day}")
        return
    if not additions or not day:
        with conn:
            if additions:
                conn.executemany("INSERT INTO daily_undated VALUES (?, ?, ?)",
                                 [(sequence, row["ordinal"], _json(row)) for row in additions])
                _register_tables(conn, additions)
                conn.execute("UPDATE daily_root SET sequence=? WHERE singleton=1", (sequence,))
            _record_step(conn, operation, day, sequence if additions else before, False, _members(members))
        return

    path = day_path(store.root, day)
    path.parent.mkdir(parents=True, exist_ok=True)
    temp = path.with_suffix(".pending")
    rows = sorted(old + additions, key=lambda row: (
        row["table_name"], row["code"] or "", row["product_id"] or "", row["sequence"], row["ordinal"],
    ))
    prior = _sha256(path) if path.is_file() else None
    pq.write_table(pa.Table.from_pylist(rows, schema=_SCHEMA), temp, compression="zstd", row_group_size=8192)
    _fsync(temp)
    _fsync(path.parent)
    if pq.ParquetFile(temp).metadata.num_rows != len(rows):
        raise SnapshotTamperedError(f"daily staging row count mismatch: {day}")
    roles, members_for_roles = date_role_entries(additions)
    tables = [{"table_name": table, "product_id": product, "sequence": sequence}
              for table, product in sorted({(row["table_name"], row["product_id"])
                                            for row in additions if row["product_id"]})]
    payload = {"sequence": sequence, "members": _members(members), "roles": roles,
               "role_members": members_for_roles, "tables": tables}
    with conn:
        conn.execute("INSERT INTO daily_pending VALUES (1, ?, ?, ?, ?, ?)",
                     (operation, day, prior, _sha256(temp), _json(payload)))
    _finish_pending(store, conn)


def _batch_rows(records, coverage):
    by_day = defaultdict(dict)
    for record in records:
        row = _encode(record)
        by_day[row["day"] or ""][_key(row)] = row
    for entry in coverage:
        row = _encode({"table": "_coverage", "values": {k: v for k, v in entry.items() if k != "_publication"},
                       **entry.get("_publication", {})})
        row["day"] = _day(entry.get("date"))
        by_day[row["day"] or ""][_key(row)] = row
    return by_day


def publish_batch(store, *, operation_id, records, originals, coverage, _cutover_replay=None) -> SnapshotRef:
    """Publish one operation, merging each affected date once under the existing writer lock."""
    if not operation_id or Path(operation_id).name != operation_id or operation_id.startswith("."):
        raise ValueError("invalid daily operation id")
    by_day = _batch_rows(records, coverage)
    with worker_lock(store.root, reentrant=True):
        from hetu_data.daily_cutover import require_active_writer

        require_active_writer(store.root, replay=_cutover_replay)
        if not daily_state(store):
            raise ValueError("daily storage has not been initialized")
        with closing(_connect(store)) as conn:
            _finish_pending(store, conn)
            expected = _json({day: len(rows) for day, rows in by_day.items()})
            metadata = _json(originals)
            with conn:
                conn.execute("INSERT OR IGNORE INTO daily_operations VALUES (?, ?, ?)",
                             (operation_id, expected, metadata))
            operation = conn.execute(
                "SELECT * FROM daily_operations WHERE operation_id=?", (operation_id,),
            ).fetchone()
            if operation["planned_days"] != expected or operation["metadata"] != metadata:
                raise ValueError(f"operation {operation_id!r} already records different inputs")
            for day, rows in sorted(by_day.items()):
                _publish_day(store, conn, operation_id, day, [rows[key] for key in sorted(rows)])
    return SnapshotRef(operation_id, store.root)


def legacy_operation(store, ref, *, kind="snapshot"):
    if not daily_state(store):
        return None
    identifier = ref.snapshot_id if kind == "snapshot" else ref.library_id
    with closing(_connect(store, readonly=True)) as conn:
        alias = conn.execute("SELECT operation_id FROM daily_legacy WHERE original_root=? AND kind=? AND identifier=?",
                             (str(ref.root.resolve()), kind, identifier)).fetchone()
    return SnapshotRef(alias["operation_id"], store.root) if alias else None


def operation_receipt(store, ref):
    if Path(ref.root).resolve() != store.root.resolve():
        raise ValueError("operation belongs to another data root")
    if not daily_state(store):
        raise FileNotFoundError(ref.snapshot_id)
    with closing(_connect(store, readonly=True)) as conn:
        operation = conn.execute("SELECT * FROM daily_operations WHERE operation_id=?", (ref.snapshot_id,)).fetchone()
        if operation is None:
            raise FileNotFoundError(ref.snapshot_id)
        steps = conn.execute(
            "SELECT * FROM daily_steps WHERE operation_id=? ORDER BY day", (ref.snapshot_id,),
        ).fetchall()
    completed = {step["day"] for step in steps}
    remaining = sorted(set(json.loads(operation["planned_days"])) - completed)
    members = [member for step in steps for member in json.loads(step["members"])]
    member_locations = {(member["day"], member["sequence"], member["ordinal"]) for member in members}
    pending_review, resolves_review = [], []
    sequence = daily_state(store)[1]
    pending_by_table = defaultdict(list)
    for row in pending_disclosures(store, sequence):
        pending_by_table[row["table"]].append(row)
    for table, pending in pending_by_table.items():
        addressed = [item for item in pending if (None, item["sequence"], item["ordinal"]) in member_locations]
        if table in _DISCLOSURES:
            if addressed:
                archived = scan_rows(store, sequence, table)
            else:
                days = [member["day"] for member in members if member["day"]]
                archived = (
                    row for row in scan_rows(store, sequence, table, start=min(days), end=max(days))
                    if (row["day"], row["sequence"], row["ordinal"]) in member_locations
                ) if days else ()
            linked = {(row["sequence"], row["ordinal"]): destination
                      for row, destination in review_links(pending, archived)}
        else:
            linked = {}
        for row in pending:
            destination = linked.get((row["sequence"], row["ordinal"]))
            member, = _members((row,))
            resolved_by = _members((destination,))[0] if destination else None
            entry = dict(reason=row["pending_reason"], member=member, resolved_by=resolved_by)
            if table == "corporate_actions":
                entry["field"] = _DISCLOSURES[table][0]
            if (None, row["sequence"], row["ordinal"]) in member_locations:
                pending_review.append(entry)
            if destination and (
                destination["day"], destination["sequence"], destination["ordinal"]
            ) in member_locations:
                resolves_review.append(entry)
    return {
        "snapshot_id": ref.snapshot_id,
        "status": "pending" if remaining else "complete",
        "remaining": [day or None for day in remaining],
        "days": [{"day": step["day"] or None, "sequence": step["sequence"], "replaced": bool(step["replaced"])}
                 for step in steps],
        "members": members,
        "pending_review": pending_review,
        "resolves_review": resolves_review,
        "originals": json.loads(operation["metadata"]),
    }


def _role_days(catalog, sequence, table, axis, start, end):
    matches = """
        WITH matches AS (
            SELECT DISTINCT member.identity
            FROM daily_roles role JOIN daily_role_members member USING(day,sequence,ordinal)
            WHERE member.table_name=:table AND role.role=:axis
              AND role.target BETWEEN :start AND :end AND role.sequence<=:sequence
        )
    """
    include_ex_date_peers = table == "corporate_actions" and axis != "ex_date"
    if include_ex_date_peers:
        # A query on one implementation date still needs the other claims on the same ex-date.
        matches += """
        , ex_dates AS (
            SELECT DISTINCT role.target
            FROM matches JOIN daily_role_members member USING(identity)
            JOIN daily_roles role USING(day,sequence,ordinal)
            WHERE member.table_name=:table AND role.role='ex_date' AND role.sequence<=:sequence
        ), candidates AS (
            SELECT identity FROM matches
            UNION
            SELECT member.identity FROM ex_dates JOIN daily_roles role USING(target)
            JOIN daily_role_members member USING(day,sequence,ordinal)
            WHERE member.table_name=:table AND role.role='ex_date' AND role.sequence<=:sequence
        )
        """
    groups = "candidates" if include_ex_date_peers else "matches"
    return catalog.execute(matches + f"""
        SELECT DISTINCT member.day, daily_days.digest
        FROM daily_role_members member JOIN {groups} USING(identity)
        JOIN daily_days ON daily_days.day=member.day
        WHERE member.table_name=:table AND member.sequence<=:sequence
    """, dict(table=table, axis=axis, start=str(start), end=str(end), sequence=sequence))


def scan_rows(store, sequence, table, *, start=None, end=None, codes=(), product_id=None, axis=None):
    """Project only the requested record type from committed daily files."""
    import duckdb

    if table not in TABLE_SCHEMAS and table != "_coverage":
        raise ValueError(f"unknown daily table: {table}")
    with closing(_connect(store, readonly=True)) as cat:
        if axis in _ROLES and start is not None and end is not None:
            selected = _role_days(cat, sequence, table, axis, start, end)
        else:
            date_bound = start is not None and end is not None
            selected = cat.execute(
                "SELECT day,digest FROM daily_days WHERE first_sequence<=?"
                + (" AND day BETWEEN ? AND ?" if date_bound else ""),
                (sequence, str(start), str(end)) if date_bound else (sequence,),
            )
        files = [(day_path(store.root, row["day"]), row["digest"]) for row in selected]
        paths = [str(path) for path, _ in files]
        if _file_dependencies.get() is not None:
            for path, digest in files:
                identity = _regular_identity(path)
                if identity is None or _partition_digest(path, identity) != digest:
                    raise SnapshotTamperedError(f"已登记的按日原件缺失或变动：{path.name}")
        undated = []
        if table in _INTERVALS or table == "_coverage":
            for item in cat.execute("SELECT record FROM daily_undated WHERE sequence<=?", (sequence,)):
                row = json.loads(item["record"])
                if (row["table_name"] == table and (not codes or row["code"] in codes)
                        and (product_id is None or row["product_id"] == product_id)):
                    undated.append(decode_row(row))
    if not paths:
        return undated
    columns = "table_name, day, sequence, ordinal, origin, fields_present, extras"
    if table in _STRUCTS:
        columns += f', "{table}"'
    conditions = ["sequence<=?", "table_name=?"]
    args = [paths, sequence, table]
    if codes:
        code_field = '"share_exchanges".from_code' if table == "share_exchanges" else "code"
        conditions.append(f"{code_field} IN (SELECT unnest(?))")
        args.append(list(codes))
    if product_id is not None:
        conditions.append("product_id=?")
        args.append(product_id)
    try:
        with duckdb.connect() as reader:
            result = reader.execute(
                f"SELECT {columns} FROM read_parquet(?) WHERE " + " AND ".join(conditions), args,
            ).to_arrow_table()
    except (duckdb.IOException, duckdb.InvalidInputException) as error:
        raise SnapshotTamperedError("无法读取已登记的按日原件") from error
    return [*undated, *(decode_row(row) for row in result.to_pylist())]


def operation_rows(store, receipt, table, **scope):
    members = {(row["day"], row["sequence"], row["ordinal"]) for row in receipt["members"]}
    if not members:
        return []
    return [
        row for row in scan_rows(store, max(member[1] for member in members), table, **scope)
        if (row["day"], row["sequence"], row["ordinal"]) in members
    ]


def _retain_original(store, source, expected):
    if len(expected) != 64 or any(ch not in "0123456789abcdef" for ch in expected):
        raise ValueError("invalid daily original checksum")
    target = store.root / "daily-originals" / expected[:2] / expected
    if target.is_file():
        if _sha256(target) != expected:
            raise SnapshotTamperedError("stored daily original digest mismatch")
        return str(target.relative_to(store.root))
    if not source.is_file() or _sha256(source) != expected:
        raise SnapshotTamperedError(f"daily original could not be verified: {source.name}")
    target.parent.mkdir(parents=True, exist_ok=True)
    staged = target.with_suffix(".pending")
    shutil.copyfile(source, staged)
    _fsync(staged)
    os.replace(staged, target)
    _fsync(target.parent)
    return str(target.relative_to(store.root))


def publication_originals(manifest, retain=None):
    bindings = defaultdict(dict)
    for item in manifest["items"]:
        product = item["product_id"]
        for original in item.get("raw_files", ()):
            raw = dict(original)
            if retain:
                raw["daily_path"] = retain(raw)
                original["daily_path"] = raw["daily_path"]
            if manifest.get("kind") == "import" and "query" not in item and not item.get("inherited_from"):
                raw["kind"] = "local_import"
            relative = raw["path"]
            binding = item.get("source", {}), raw
            bindings[product][relative] = binding
            parts = Path(relative).parts
            if parts[:2] == ("inherited", item.get("inherited_from")):
                while len(parts) > 2 and parts[0] == "inherited" and parts[1] not in {"", ".", ".."}:
                    parts = parts[2:]
                    name = str(Path(*parts))
                    if name in bindings[product] and bindings[product][name] != binding:
                        bindings[product][name] = ({}, {})
                    else:
                        bindings[product][name] = binding
    return bindings


def publication_record(table, values, binding, mode, *, single=False):
    source, raw = binding
    clock_field = _DISCLOSURES.get(table, ("available_at",))[0]
    if source.get("published_at") and pd.isna(values.get(clock_field)):
        values[clock_field] = source["published_at"]
    claims = {}
    if source.get("coordinate") and (single or table in {
        "daily_bars", "index_bars", "calendar", "market_cap", "security_status", "adjustment_factors",
    }):
        claims = {key: source[key] for key in ("coordinate", "revision_id", "supersedes")
                  if isinstance(source.get(key), str) and source[key]}
    return {"table": table, "values": values, "source": source.get("name"), "authority": source,
            "obtained_at": source.get("obtained_at"), "mode": mode, "original": raw, **claims}


def _staged_inputs(store, stage: Path, manifest):
    """Consume the established import/prepare standardization and source manifests."""
    def retain(raw):
        source = (stage / raw["path"]).resolve()
        if not source.is_relative_to(stage.resolve()):
            raise ValueError("daily original lies outside the staging directory")
        return _retain_original(store, source, raw["sha256"])

    by_product = publication_originals(manifest, retain)
    records = []
    for partition in manifest["table_files"]:
        product, table = partition["product_id"], partition["table"]
        frame = pd.read_parquet(stage / partition["path"])
        records.extend(publication_record(
            table, values, by_product[product].get(values.get("source_ref"), ({}, {})), manifest["mode"],
            single=len(frame) == 1,
        ) for values in frame.to_dict("records"))
    from hetu_data.daily_coverage import manifest_coverage

    return records, list(manifest_coverage(manifest)), {**manifest, "table_files": []}


def publish_staged(store, stage: Path, operation_id: str, manifest) -> SnapshotRef:
    records, coverage, metadata = _staged_inputs(store, stage, manifest)
    return publish_batch(store, operation_id=operation_id, records=records, originals=metadata, coverage=coverage)


def stage_manifest(store, operation, *, document=None):
    if not operation or Path(operation).name != operation or operation.startswith("."):
        raise ValueError("invalid daily stage id")
    stage = store.root / "snapshots" / f".tmp-{operation}"
    path = stage / "daily-stage.json"
    if document is not None:
        stage.mkdir(exist_ok=True, parents=True)
        temp = path.with_suffix(".pending")
        temp.write_text(_json(document), encoding="utf-8")
        _fsync(temp)
        os.replace(temp, path)
        _fsync(stage)
        _fsync(stage.parent)
    return stage, json.loads(path.read_text(encoding="utf-8")) if path.is_file() else None


def commit_collected(store, operations):
    stages = {}
    for operation in dict.fromkeys(operations):
        stage, manifest = stage_manifest(store, operation)
        if manifest is not None:
            stages[operation] = (stage, _staged_inputs(store, stage, manifest))
    if not stages:
        for operation in reversed(operations):
            earlier = SnapshotRef(f"{operation}-collected", store.root)
            try:
                receipt = operation_receipt(store, earlier)
            except FileNotFoundError:
                continue
            if not receipt["remaining"]:
                return earlier
        return None
    # The acquired operations are already named in the metering ledger.
    # Include the entire frozen group across process recovery.
    batch, *_ = stages
    total = publish_batch(
        store, operation_id=f"{batch}-collected",
        records=[row for _, (records, _, _) in stages.values() for row in records],
        originals={"acquisition_members": list(stages)},
        coverage=[row for _, (_, coverage, _) in stages.values() for row in coverage],
    )
    with closing(_connect(store)) as conn, conn:
        lookup = {}
        for operation, (_, (records, coverage, metadata)) in stages.items():
            per_day = _batch_rows(records, coverage)
            conn.execute("INSERT OR IGNORE INTO daily_operations VALUES (?, ?, ?)", (
                operation, _json({day: len(rows) for day, rows in per_day.items()}), _json(metadata),
            ))
            for day, rows in sorted(per_day.items()):
                present = conn.execute(
                    "SELECT 1 FROM daily_steps WHERE operation_id=? AND day=?", (operation, day),
                ).fetchone()
                if present:
                    continue
                if day not in lookup:
                    lookup[day] = {_key(row): row for row in _existing_rows(store, conn, day)}
                members = _members([lookup[day][key] for key in sorted(rows)])
                sequence = max(member["sequence"] for member in members)
                _record_step(conn, operation, day, sequence, False, members)
    # Retain the acquisition envelopes until all aliases have committed.
    for stage, _ in stages.values():
        shutil.rmtree(stage)
    return total


def local_request_records(store, request, sequence, *, as_of=None):
    from hetu_data.daily_read import calendar_schedule, project_daily_rows

    start, end = request.start.isoformat(), request.end.isoformat()
    selected = []
    for product_id in request.product_ids:
        product = store.product(product_id)
        codes = request.codes_for(product_id)
        for table in product["tables"]:
            if table not in {"daily_bars", "market_cap", "calendar", "index_bars", "security_status"}:
                return None
            rows = scan_rows(store, sequence, table, start=start, end=end, codes=codes, product_id=product_id)
            columns = TABLE_SCHEMAS[table]["columns"]
            frame = project_daily_rows(store, table, rows, columns, request.purpose, "read", as_of)["rows"]
            payload = [field for field in columns if field not in {"code", "date", "source_ref", "product_id"}]
            covered = {(row.date, getattr(row, "code", None))
                       for row in frame.dropna(subset=payload, how="all").itertuples(index=False)}
            schedule = (calendar_schedule(store, sequence, request.start, request.end, request.purpose, as_of)
                        if table != "calendar" else {})
            expected = {(point.date().isoformat(), code) for point in pd.date_range(start, end)
                        for code in (codes or (None,))}
            expected = {(day, code) for day, code in expected
                        if schedule.get(code.rsplit(".", 1)[-1] if code else None, {}).get(day) is not False}
            if expected - covered:
                return None
            selected.extend(rows)
    return selected


def prepare_local(store, request):
    """Freeze the requested local contributions; no acquisition or republishing is needed."""
    store = store.current_daily_permissions()
    sequence = daily_state(store)[1]
    selected = local_request_records(store, request, sequence, as_of=request.as_of)
    if selected is None:
        return None

    from hetu_data.catalog import _new_id
    from hetu_data.models import data_request_to_dict

    operation_id = _new_id("daily-prep")
    by_day = defaultdict(list)
    for row in selected:
        by_day[row["day"] or ""].append(row)
    metadata = {
        "snapshot_id": operation_id, "kind": "prepare", "mode": request.mode,
        "request": data_request_to_dict(request), "created_at": datetime.now(CN).isoformat(),
        "items": [], "table_files": [], "gaps": {}, "failures": [],
    }
    with closing(_connect(store)) as conn, conn:
        conn.execute("INSERT INTO daily_operations VALUES (?, ?, ?)", (
            operation_id, _json({day: len(rows) for day, rows in by_day.items()}), _json(metadata),
        ))
        for day, rows in sorted(by_day.items()):
            _record_step(conn, operation_id, day, sequence, False, _members(rows))
    return SnapshotRef(operation_id, store.root)
