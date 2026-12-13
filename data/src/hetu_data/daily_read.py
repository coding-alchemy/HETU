"""Read committed daily facts at a fixed intake sequence and information cutoff."""

from __future__ import annotations

from collections import defaultdict
from datetime import UTC, date, datetime, time, timedelta
from hashlib import sha256
from math import isfinite
from pathlib import Path

import pandas as pd

from hetu_data.access import EXPORT_FIELD_KEYS, AccessDenied, declared_fields
from hetu_data.catalog import CN
from hetu_data.daily_store import (
    _DISCLOSURES,
    _INTERVAL_BOUNDS,
    _INTERVALS,
    _ROLES,
    ACTION_ID_FIELDS,
    _day,
    business_identity,
    daily_state,
    pending_disclosures,
    period_day,
    review_links,
    scan_rows,
)
from hetu_data.models import DailyRef
from hetu_data.store import TABLE_SCHEMAS, SnapshotTamperedError

_VISIBLE_OPERATIONS = {"read", "evidence", "download", "backup", "migrate"}
_EARLIEST_CUTOFF = datetime.min.replace(tzinfo=UTC)
_RAW_PRICES = ("open_raw", "high_raw", "low_raw", "close_raw")


def pin_daily(store) -> DailyRef:
    state = daily_state(store)
    if state is None:
        raise ValueError("daily storage has not been initialized")
    return DailyRef(store.root.resolve(), *state)


def validate_ref(store, ref):
    state = daily_state(store)
    if state is None or state[0] != ref.root_id or ref.sequence > state[1]:
        raise ValueError("daily reference does not belong to this root or committed sequence")


def _business_date_field(table):
    return {
        "corporate_actions": "ex_date",
        "financial_reports": "report_period",
        "historical_securities": "valid_from",
        "memberships": "effective_from",
        "trading_rules": "valid_from",
        "securities": "ipo_date",
        "share_exchanges": "effective_date",
    }.get(table, "date")


def _business_day(row):
    return period_day(row["values"].get(_business_date_field(row["table"])))


def _paid_row_in_scope(store, row, product, permission):
    values = row["values"]
    point = _business_day(row)
    code = values.get("code") or values.get("from_code")
    if row["table"] == "knowledge_evidence":
        # Provider evidence registers the referenced business record, not an observation-date entitlement.
        table = values.get("table_name")
        columns = TABLE_SCHEMAS.get(table, {}).get("columns", ())
        coordinates = (values.get("record_key") or "").split("|")
        tables = product.get("tables")
        if ("code" not in columns or _business_date_field(table) not in columns or len(coordinates) < 2
                or (tables and not {table, "knowledge_evidence"}.intersection(tables))):
            return False
        code, point = coordinates[0], period_day(coordinates[1])
        if not code:
            return False
    if point is None or not permission.get("start", "~") <= point <= permission.get("end", ""):
        return False
    market = values.get("market") or (code.rsplit(".", 1)[-1] if code else product.get("fixed_market"))
    if row["table"] == "share_exchanges":
        target = values.get("to_code")
        if not target or target not in permission.get("codes", ()) or (
            target.rsplit(".", 1)[-1] not in permission.get("markets", ())
        ):
            return False
    return not (code is None and "code" in TABLE_SCHEMAS[row["table"]]["columns"]
                or code is not None and code not in permission.get("codes", ())
                or market is None or market not in permission.get("markets", ()))


def permitted_fields(store, row, purpose, operation, *, paid_scope=_paid_row_in_scope):
    if operation not in _VISIBLE_OPERATIONS:
        raise ValueError("invalid daily read operation")
    values = row["values"]
    product_id = values.get("product_id")
    if not product_id:
        return set()
    try:
        product = store.product(product_id)
        paid = product.get("fee_class") == "paid"
        store.check_access(row.get("mode", "paid" if paid else "free"), product,
                           operation="backup" if operation == "backup" else "read")
    except AccessDenied:
        return set()
    policy = product.get("permission") or {}
    permission = (store._grant(product_id) or {}) if paid else policy
    source = row.get("authority") or {}
    bounds = [permission, source] if permission is policy else [permission, policy, source]
    uses = [entry["allowed_uses"] for entry in bounds if "allowed_uses" in entry]
    if uses:
        if any(not isinstance(scope, (list, tuple)) or purpose not in scope for scope in uses):
            return set()
    elif not (purpose == "factor_calculation" and operation == "read" or not paid and purpose == "daily_archive"):
        return set()
    declared = [entry["allowed_operations"] for entry in bounds if "allowed_operations" in entry]
    if (operation != "read" and not declared) or any(
        not isinstance(ops, (tuple, list)) or operation not in ops for ops in declared
    ):
        return set()
    if operation == "download" and (
        any("read" not in ops for ops in declared) or any(entry.get("allow_export") is False for entry in bounds)
    ):
        return set()
    if paid and not paid_scope(store, row, product, permission):
        return set()
    keys = ("allowed_fields", *EXPORT_FIELD_KEYS) if operation == "download" else ("allowed_fields",)
    fields = declared_fields(bounds, keys)
    return set(values) if fields is None else fields.intersection(values)


def permitted_local_original(store, row, purpose, operation, *, retained=True):
    """Whole source bytes require a license for the whole imported original."""
    raw, authority = row.get("original") or {}, row.get("authority") or {}
    if raw.get("kind") != "local_import" or authority.get("fee_class") != "free":
        return None
    try:
        product = store.product(row["values"].get("product_id"))
    except AccessDenied:
        return None
    policy = product.get("permission") or {}
    digest = raw.get("sha256", "")
    if (product.get("provider") != "local_file" or product.get("fee_class") != "free"
            or any("allowed_fields" in scope for scope in (authority, policy))
            or "source_ref" not in permitted_fields(store, row, purpose, operation)
            or len(digest) != 64 or any(ch not in "0123456789abcdef" for ch in digest)):
        return None
    expected = Path("daily-originals") / digest[:2] / digest
    return raw if not retained or raw.get("daily_path") == str(expected) else None


def read_daily_original(store, ref, table, address, *, purpose, as_of=None):
    """Open one exact registered original after checking the current evidence grant."""
    validate_ref(store, ref)
    store = store.current_daily_permissions()
    raw_day = address["day"]
    day = date.fromisoformat(raw_day) if raw_day else None
    sequence, ordinal = address["sequence"], address["ordinal"]
    if type(sequence) is not int or not 1 <= sequence <= ref.sequence or type(ordinal) is not int or ordinal < 0:
        raise ValueError("original is outside the fixed daily reference")
    if as_of is not None and (not isinstance(as_of, datetime) or as_of.utcoffset() is None):
        raise ValueError("as_of must be a timezone-aware datetime")
    candidates = scan_rows(store, sequence, table, start=day, end=day) if day else pending_disclosures(
        store, sequence, table,
    )
    for row in candidates:
        if (row["sequence"], row["ordinal"]) != (sequence, ordinal):
            continue
        raw = permitted_local_original(store, row, purpose, "evidence")
        if raw is None or not _known_at(row, as_of):
            break
        path = store.root.resolve() / raw["daily_path"]
        if path.resolve() != path:
            raise SnapshotTamperedError("registered original path changed")
        body = path.read_bytes()
        if sha256(body).hexdigest() != raw["sha256"]:
            raise SnapshotTamperedError("registered original digest mismatch")
        return body
    raise AccessDenied("whole original is not authorized for this selection")


def _visibility_at(row, field=None):
    values = row["values"]
    evidence = (values.get("field_evidence") or {}).get(field, {}) if field else {}
    if field in row.get("withheld_replacement_fields", ()) and not any(
        values.get(name) for name in ("available_at", "published_at", "ann_date")
    ):
        # A recovery point may be allowed to retain the replacement relation but not its clock.
        # In that case there is no proof for giving the earlier value at a historical cutoff.
        return _EARLIEST_CUTOFF
    timestamp = (
        evidence.get("available_at") or values.get(f"{field}_available_at") if field else None
    ) or values.get("available_at") or values.get("published_at") or values.get("ann_date")
    if timestamp is None:
        timestamp = row.get("obtained_at")
    if timestamp is None:
        return None
    try:
        if len(str(timestamp)) == 10:
            next_day = date.fromisoformat(str(timestamp)) + timedelta(days=1)
            return datetime.combine(next_day, time.min, tzinfo=CN)
        instant = datetime.fromisoformat(str(timestamp))
    except (ValueError, OverflowError):
        return None
    return instant if instant.tzinfo is not None else None


def _known_at(row, cutoff, field=None):
    if cutoff is None:
        return True
    visible = _visibility_at(row, field)
    return visible is _EARLIEST_CUTOFF or (visible is not None and visible <= cutoff)


def _axis_value(row, axis):
    if not axis:
        return _business_day(row) or row["day"]
    value = row["values"].get(axis)
    return period_day(value) if axis == "report_period" else _day(value)


def _within(row, axis, start, end):
    if row["table"] in _INTERVALS and not axis:
        begin, finish = _INTERVAL_BOUNDS.get(row["table"], ("valid_from", "valid_to"))
        values = row["values"]
        return (not values.get(begin) or str(values[begin]) <= end) and (
            not values.get(finish) or str(values[finish]) >= start
        )
    point = _axis_value(row, axis)
    return point is not None and start <= point <= end


def _coordinates(row):
    values = row["values"]
    coordinate = row.get("coordinate") or values.get("coordinate") or values.get("announcement_ref")
    owner = row.get("source")
    product = values.get("product_id")
    return (owner, product, coordinate) if owner and product and coordinate else None


def _revision_parents(members):
    by_identity = defaultdict(list)
    for index, row in enumerate(members):
        coordinate = _coordinates(row)
        revision = row.get("revision_id") or row["values"].get("revision_id")
        if revision and coordinate:
            by_identity[coordinate, revision].append(index)
    return {
        index: by_identity.get((_coordinates(row), row.get("supersedes") or row["values"].get("supersedes")), [])
        for index, row in enumerate(members)
    }


def _ancestor_rows(members):
    parents = _revision_parents(members)
    for index, direct in parents.items():
        seen, pending = set(), list(direct)
        while pending:
            ancestor = pending.pop()
            if ancestor not in seen:
                seen.add(ancestor)
                pending.extend(parents[ancestor])
        yield index, seen


def _source(row, fields, field):
    values = row["values"]
    entry = {"product_id": values.get("product_id"), "field": field}
    if {"code", "date"} <= fields or {"from_code", "effective_date"} <= fields or "source_ref" in fields:
        entry.update(sequence=row["sequence"], ordinal=row["ordinal"])
    if "source_ref" in fields and values.get("source_ref"):
        entry["source_ref"] = values["source_ref"]
    if "code" in fields:
        entry["code"] = values.get("code")
    if "from_code" in fields:
        entry["from_code"] = values.get("from_code")
    if ("date" in fields or entry.get("source_ref")
            or any(key in fields and values.get(key) for key in _DISCLOSURES.get(row["table"], ()))):
        entry["day"] = row["day"]
    for key in ("available_at", "published_at"):
        if key in fields and values.get(key):
            entry["published_at"] = values[key]
            break
    return entry


def _conflict_source(row, fields, field, *, attest=False):
    values = row["values"]
    result = _source(row, fields, field)
    result["value"] = values.get(field)
    for key in ("unit", "currency"):
        if f"{field}_{key}" in fields and values.get(f"{field}_{key}") is not None:
            result[key] = values[f"{field}_{key}"]
    if attest:
        result["_member"] = {key: row[key] for key in ("day", "sequence", "ordinal")}
    return result


def reopen_daily_conflicts(store, ref, table, conflicts, *, purpose, operation="read"):
    """Project the frozen witnesses under current rights without selecting the fact again."""
    validate_ref(store, ref)
    store = store.current_daily_permissions()
    pending = defaultdict(dict)
    projections = []
    for conflict in conflicts:
        witnesses = conflict["sources"]
        visible = [None] * len(witnesses)
        projections.append(visible)
        for index, witness in enumerate(witnesses):
            address = witness.get("_member", witness)
            day = _day(address.get("day") or conflict.get("date"))
            sequence, ordinal = address.get("sequence"), address.get("ordinal")
            if (day and type(sequence) is int and 1 <= sequence <= ref.sequence
                    and type(ordinal) is int and ordinal >= 0):
                pending[day].setdefault((sequence, ordinal), []).append((conflict, witness, visible, index))

    for day, selections in pending.items():
        for row in scan_rows(store, max(sequence for sequence, _ in selections), table, start=day, end=day):
            attached = selections.get((row["sequence"], row["ordinal"]))
            if not attached or row["day"] != day:
                continue
            fields = permitted_fields(store, row, purpose, operation)
            for conflict, witness, visible, index in attached:
                field = conflict["field"]
                if field not in fields or any(key in conflict and conflict[key] != row["values"].get(key)
                                             for key in ("code", "date")):
                    continue
                current = _conflict_source(row, fields, field)
                if any(current[key] != witness.get(key) for key in ("value", "product_id", "field")):
                    continue
                visible[index] = {key: value for key, value in current.items()
                                  if key in witness and witness[key] == value}

    result = []
    for visible, conflict in zip(projections, conflicts, strict=True):
        frozen = [{key: value for key, value in witness.items() if key != "_member"}
                  for witness in conflict["sources"]]
        result.append(([item for item in visible if item is not None], visible != frozen))
    return result


def _selection_rows(store, ref, table, *, codes, start, end, product_id, axis):
    # Disclosures are filed on their publication day, independently of the query's business date.
    if table in _DISCLOSURES:
        if axis in _ROLES:
            return scan_rows(store, ref.sequence, table, codes=codes, product_id=product_id,
                             start=start, end=end, axis=axis)
        if not axis:
            return scan_rows(store, ref.sequence, table, codes=codes, product_id=product_id)
    if table == "market_cap" and axis in {"available_at", "published_at"}:
        return scan_rows(store, ref.sequence, table, codes=codes, product_id=product_id)
    return scan_rows(store, ref.sequence, table, start=start, end=end, codes=codes, product_id=product_id)


def _calendar_markets(store, row):
    from hetu_data.archive import _archive_calendar_market

    product = row["values"].get("product_id")
    config = store.config["products"].get(product) or {}
    fixed = config.get("fixed_market") or _archive_calendar_market(product)
    return (fixed,) if fixed else tuple(config.get("markets") or ())


def _calendar_market(store, row):
    markets = _calendar_markets(store, row)
    return markets[0] if len(markets) == 1 else None


def _market_calendar_rows(store, rows, market, as_of):
    """A shared calendar may cover only a subset of exchanges. Specific days take precedence."""
    specific, common = [], []
    for row in rows:
        markets = _calendar_markets(store, row)
        if markets and market not in markets:
            continue
        if len(markets) != 1:
            common.append(row)
        elif _known_at(row, as_of, "is_trading_day"):
            specific.append(row)
    covered = {row["day"] for row in specific}
    return specific + [row for row in common if row["day"] not in covered]


def _action_registration_events(candidates, cutoff):
    registrations = defaultdict(list)
    for index, row in enumerate(candidates):
        values = row["values"]
        if (row.get("coordinate") or values.get("coordinate")) and _known_at(row, cutoff):
            registrations[values.get("code"), values.get("action_type"), _coordinates(row)].append((index, row))

    proved = {}
    for members in registrations.values():
        if len(members) < 2:
            continue
        positions, rows = zip(*members, strict=True)
        ancestors = dict(_ancestor_rows(rows))
        named = {index: row["values"]["event_id"] for index, row in enumerate(rows)
                 if row["values"].get("event_id") and index not in ancestors[index]}
        earlier = set().union(*(ancestors[index] for index in named))
        replacements = defaultdict(set)
        for index in named.keys() - earlier:
            event = named[index]
            for predecessor in ancestors[index]:
                replacements[positions[predecessor]].add(event)
        for index, events in replacements.items():
            if len(events) == 1:
                proved[index], = events
    return proved


def _action_groups(candidates, cutoff):
    candidates = sorted(candidates, key=lambda row: (row["sequence"], row["ordinal"]))
    proved = _action_registration_events(candidates, cutoff)
    by_notice = defaultdict(set)
    for index, row in enumerate(candidates):
        values = row["values"]
        event = proved.get(index, values.get("event_id"))
        if event and values.get("announcement_ref") and _known_at(row, cutoff):
            by_notice[values.get("code"), values.get("action_type"), values["announcement_ref"]].add(event)
    grouped = defaultdict(list)
    for index, row in enumerate(candidates):
        values = row["values"]
        event, notice = proved.get(index, values.get("event_id")), values.get("announcement_ref")
        code, action = values.get("code"), values.get("action_type")
        witnesses = by_notice[code, action, notice]
        if not event and len(witnesses) == 1:
            event, = witnesses
        identity = (code, action, ("event_id", event)) if event else (
            (code, action, ("announcement_ref", notice)) if notice and not witnesses
            else (*business_identity(row, "corporate_actions"), action, "unidentified")
        )
        grouped[identity].append(row)
    return grouped


def _unproved_actions(store, groups, purpose, operation, cutoff):
    by_date, by_group = defaultdict(set), {}
    for key, rows in groups.items():
        scopes = [permitted_fields(store, row, purpose, operation) for row in rows]
        selected, _, _, _ = _select_fields(rows, scopes, ("code", "ex_date", "action_type"), cutoff)
        if selected.get("code") and selected.get("ex_date"):
            coordinate = selected["code"], selected["ex_date"], selected.get("action_type")
            by_date[coordinate].add(key)
            by_group[key] = coordinate
    return {
        key: coordinate for key, coordinate in by_group.items()
        if key[-1] == "unidentified" and len(by_date[coordinate]) > 1
    }


def _comparable_raw_price(value, evidence):
    unit, currency = evidence["unit"], evidence["currency"]
    if currency in (None, "CNY"):
        if unit == "分/股":
            return ("元/股", "CNY"), value / 100
        if unit in ("元/股", "CNY/股"):
            return ("元/股", "CNY"), value
    return (unit, currency), value


def _quality_gaps(rows, scopes, result, attestations, columns, *, attest_conflicts):
    prices = {field: result[field] for field in _RAW_PRICES if result.get(field) is not None}
    invalid = {field for field, value in prices.items() if not isfinite(value) or value <= 0}
    comparable = {
        field: _comparable_raw_price(value, attestations[field])
        for field, value in prices.items() if field not in invalid
    }
    if "low_raw" in comparable and "high_raw" in comparable:
        low_basis, low = comparable["low_raw"]
        high_basis, high = comparable["high_raw"]
        if low_basis == high_basis:
            if low > high:
                invalid.update(("high_raw", "low_raw"))
            else:
                invalid.update(
                    field for field, (basis, value) in comparable.items()
                    if field in ("open_raw", "close_raw") and basis == low_basis and not low <= value <= high
                )
    for field in ("volume_shares", "amount_cny"):
        if result.get(field) is not None and (not isfinite(result[field]) or result[field] < 0):
            invalid.add(field)
    issues = []
    for field in columns:
        if field not in invalid:
            continue
        witnesses = {(member["day"], member["sequence"], member["ordinal"])
                     for member in attestations.pop(field)["members"]}
        issues.append(dict(
            field=field, reason="invalid_ohlc" if field in _RAW_PRICES else "invalid_quantity",
            sources=[
                _conflict_source(row, scope, field, attest=attest_conflicts)
                for row, scope in zip(rows, scopes, strict=True)
                if (row["day"], row["sequence"], row["ordinal"]) in witnesses
            ],
        ))
        result.pop(field)
    return issues


def _select_fields(rows, scopes, columns, cutoff, *, attest_conflicts=False, require_all_witnesses=False):
    result, gaps, origins, attestations = {}, [], [], {}
    ancestors = dict(_ancestor_rows(rows))
    for field in columns:
        if field == "source_ref":
            continue
        relevant = {
            index for index, row in enumerate(rows)
            if _known_at(row, cutoff, field)
            and (row["values"].get(field) is not None or field in row["values"].get("withdrawn_fields", ())
                 or field in row.get("withheld_replacement_fields", ()))
        }
        cycles = {idx for idx in relevant if idx in ancestors[idx]}
        removed = set().union(*(ancestors[index] for index in relevant - cycles))
        current = relevant - removed - cycles
        allowed = {idx for idx in current if field in scopes[idx]}
        # Store numeric metadata alongside each surviving field to avoid treating units as interchangeable.
        quotes = {
            (rows[idx]["values"].get(field),
             *(rows[idx]["values"].get(key) if key in scopes[idx] else None
               for key in (f"{field}_unit", f"{field}_currency")))
            for idx in allowed
        }
        visible = [_source(rows[idx], scopes[idx], field) for idx in sorted(allowed)]
        incomplete = require_all_witnesses and current != allowed
        if len(quotes) == 1 and not cycles and not incomplete:
            value, unit, currency = next(iter(quotes))
            result[field] = value
            origins.extend(visible)
            if value is not None:
                attestations[field] = {
                    "unit": unit, "currency": currency, "sources": visible,
                    "members": [{"day": rows[i]["day"], "sequence": rows[i]["sequence"],
                                 "ordinal": rows[i]["ordinal"]} for i in sorted(allowed)],
                }
        elif len(quotes) > 1 or cycles:
            permitted = allowed | {idx for idx in cycles if field in scopes[idx]}
            gaps.append(dict(field=field, reason="revision_cycle" if cycles else "conflicting_values",
                             sources=[_conflict_source(rows[idx], scopes[idx], field, attest=attest_conflicts)
                                      for idx in sorted(permitted)]))
        elif current and (not allowed or incomplete):
            gaps.append(dict(field=field, reason="restricted"))
    if "source_ref" in columns:
        allowed_sources = [
            _source(row, fields, "source_ref") for row, fields in zip(rows, scopes, strict=True)
            if "source_ref" in fields and row["values"].get("source_ref") and _known_at(row, cutoff)
        ]
        used = {item["source_ref"] for item in origins if "source_ref" in item}
        if not used and not result and len({item["source_ref"] for item in allowed_sources}) == 1:
            used.update(item["source_ref"] for item in allowed_sources)
        if len(used) == 1:
            result["source_ref"] = used.pop()
    return result, gaps, origins, attestations


def _fact_groups(store, table, candidates, purpose, operation, cutoff):
    grouped = defaultdict(list)
    for row in candidates:
        key = business_identity(row, table, revision_scope=True)
        if table == "calendar":
            key += (_calendar_market(store, row),)
        grouped[key].append(row)
    if table not in _INTERVAL_BOUNDS:
        yield from grouped.values()
        return

    start = _INTERVAL_BOUNDS[table][0]
    for rows in grouped.values():
        # Only an explicit predecessor can move a registration to a different start bucket.
        linked = defaultdict(set)
        for child, parents in _revision_parents(rows).items():
            for parent in parents:
                linked[child].add(parent)
                linked[parent].add(child)
        seen, intervals = set(), defaultdict(list)
        for index in range(len(rows)):
            if index in seen:
                continue
            component, pending = {index}, [index]
            while pending:
                related = linked[pending.pop()] - component
                component.update(related)
                pending.extend(related)
            seen.update(component)
            members = [rows[item] for item in sorted(component)]
            starts = {row["values"].get(start) for row in members}
            if len(starts) == 1:
                intervals[starts.pop()].extend(members)
            else:
                scopes = [permitted_fields(store, row, purpose, operation) for row in members]
                decision, _, _, _ = _select_fields(members, scopes, (start,), cutoff)
                if start in decision:
                    intervals[decision[start]].extend(members)
                else:
                    yield members
        yield from intervals.values()


def project_daily_rows(store, table, candidates, columns, purpose, operation, as_of, *,
                       start=None, end=None, axis=None, product_id=None, required_fields=(), attest=False,
                       attest_conflicts=False, require_all_witnesses=False):
    output, gaps, sources, evidence_rows = [], [], [], []
    if axis is None and table in _DISCLOSURES and _business_date_field(table) in _ROLES:
        axis = _business_date_field(table)
    checked_axis = axis if start is not None and (table in _DISCLOSURES and axis in _ROLES
                            or axis in _INTERVAL_BOUNDS.get(table, ())) else None
    bounds = tuple(
        key for key in _INTERVAL_BOUNDS.get(table, ()) if key in TABLE_SCHEMAS[table]["columns"]
    ) if start is not None and not axis else ()
    quality_fields = _RAW_PRICES if table == "daily_bars" and set(columns).intersection(_RAW_PRICES) else ()
    selection = tuple(dict.fromkeys((*columns, *bounds, *((checked_axis,) if checked_axis else ()), *quality_fields)))
    action_groups = _action_groups(list(candidates), as_of) if table == "corporate_actions" else None
    if action_groups is not None:
        unproved = _unproved_actions(store, action_groups, purpose, operation, as_of)
        grouped = action_groups.items()
    else:
        unproved = {}
        grouped = enumerate(_fact_groups(store, table, candidates, purpose, operation, as_of))
    for key, rows in grouped:
        if start is not None and not any(_within(row, axis, str(start), str(end)) for row in rows):
            continue
        scopes = [permitted_fields(store, row, purpose, operation) for row in rows]
        if not any(scopes):
            gaps.append(dict(reason="restricted", product_id=product_id))
            continue
        result, issues, origins, attestations = _select_fields(
            rows, scopes, selection, as_of, attest_conflicts=attest_conflicts,
            require_all_witnesses=require_all_witnesses,
        )
        if bounds:
            uncertain = [issue for issue in issues if issue["field"] in bounds]
            if uncertain or not _within({"table": table, "values": result}, None, str(start), str(end)):
                gaps.extend(uncertain)
                continue
        if checked_axis:
            point = _axis_value({"values": result}, checked_axis)
            if point is None or not str(start) <= point <= str(end):
                gaps.extend(issue for issue in issues if issue["field"] == checked_axis)
                continue
            if checked_axis not in columns:
                result.pop(checked_axis)
        if key in unproved:
            code, day, _ = unproved[key]
            gaps.append(dict(
                code=code, date=day, reason="event_identity_unproved",
                sources=[_source(row, scope, "source_ref") for row, scope in zip(rows, scopes, strict=True)
                         if "source_ref" in scope and _known_at(row, as_of)],
            ))
            continue
        if table == "daily_bars":
            issues.extend(_quality_gaps(rows, scopes, result, attestations, columns, attest_conflicts=attest_conflicts))
            invalid = {issue["field"] for issue in issues if issue["reason"] in {"invalid_ohlc", "invalid_quantity"}}
            origins = [item for item in origins if item["field"] not in invalid]
        for field in quality_fields:
            if field not in columns:
                result.pop(field, None)
                attestations.pop(field, None)
        issues = [issue for issue in issues if issue["field"] in columns or issue["field"] in required_fields]
        origins = [origin for origin in origins if origin["field"] in columns]
        coordinates = {key: result[key] for key in ("code", "date") if result.get(key) is not None}
        if table == "calendar" and (market := _calendar_market(store, rows[0])):
            coordinates["market"] = market
        gaps.extend({**coordinates, **issue} for issue in issues)
        restricted = {issue["field"] for issue in issues if issue["reason"] == "restricted"}
        if restricted.intersection(required_fields) or any(
            not any(field in scope for scope in scopes) for field in required_fields
        ):
            gaps.append(dict(reason="restricted_query_field"))
            continue
        for bound in bounds:
            if bound not in columns:
                result.pop(bound, None)
                attestations.pop(bound, None)
        if result:
            output.append(result)
            sources.extend(origins)
            if attest:
                evidence = {**result, "field_evidence": attestations, "_daily_table": table}
                if table == "calendar":
                    evidence["_daily_market"] = _calendar_market(store, rows[0])
                    evidence["_calendar_product_markets"] = _calendar_markets(store, rows[0])
                evidence_rows.append(evidence)
    if not output and not gaps:
        gaps.append(dict(reason="no_known_rows" if as_of else "no_rows"))
    frame = pd.DataFrame(output, columns=list(columns))
    if not frame.empty:
        order = [field for field in ("code", "date", "report_period", "ex_date", "product_id") if field in columns]
        if order:
            frame = frame.sort_values(order, kind="stable", ignore_index=True)
    response = {"rows": frame, "gaps": gaps, "coverage": {"actual": len(frame)}, "sources": sources}
    if attest:
        response["attested_records"] = evidence_rows
    return response


def read_daily_facts(
    store, ref, table, *, codes, start, end, columns, purpose,
    operation="read", as_of=None, axis=None, product_id=None, required_fields=(), attest=False, declared_extras=(),
    mode=None, attest_conflicts=False, require_all_witnesses=False, calendar_market=None,
):
    """Return a bounded permission-checked projection and field-specific gaps."""
    validate_ref(store, ref)
    store = store.current_daily_permissions()
    schema = TABLE_SCHEMAS.get(table)
    action_fields = ACTION_ID_FIELDS if table == "corporate_actions" else ()
    if not schema or not columns or set(columns) - set(schema["columns"]) - set(declared_extras) - set(action_fields):
        raise ValueError("unknown daily table or field")
    if start > end or (axis and axis not in schema["columns"]):
        raise ValueError("invalid daily date range or axis")
    if as_of is not None and (not isinstance(as_of, datetime) or as_of.utcoffset() is None):
        raise ValueError("as_of must be a timezone-aware datetime")
    if axis is None and table in _DISCLOSURES and _business_date_field(table) in _ROLES:
        axis = _business_date_field(table)
    pending = []
    if table in _DISCLOSURES:
        for row in pending_disclosures(store, ref.sequence, table):
            values = row["values"]
            code = values.get("code") or values.get("from_code")
            if ((codes and code not in codes) or (product_id and values.get("product_id") != product_id)
                    or not _known_at(row, as_of) or not _within(row, axis, str(start), str(end))):
                continue
            pending.append(row)
    rows = _selection_rows(store, ref, table, codes=codes, start=start, end=end, product_id=product_id, axis=axis)
    if mode == "free":
        allowed = {pid for pid, product in store.config["products"].items() if product.get("fee_class") == "free"}
        rows = [row for row in rows if row["values"].get("product_id") in allowed]
        pending = [row for row in pending if row["values"].get("product_id") in allowed]
    if table == "calendar" and calendar_market is not None:
        rows = _market_calendar_rows(store, rows, calendar_market, as_of)
    result = project_daily_rows(
        store, table, rows, columns, purpose, operation, as_of, start=start, end=end, axis=axis,
        product_id=product_id, required_fields=required_fields, attest=attest,
        attest_conflicts=attest_conflicts, require_all_witnesses=require_all_witnesses,
    )
    if pending:
        filed = {(row["sequence"], row["ordinal"]) for row, _ in review_links(
            pending, (row for row in rows if _known_at(row, as_of)),
        )}
        unmatched = [row for row in pending if (row["sequence"], row["ordinal"]) not in filed]
        if unmatched:
            # The proof may also revise the implementation date out of the queried range.
            filed.update((row["sequence"], row["ordinal"]) for row, _ in review_links(
                unmatched, (row for row in scan_rows(store, ref.sequence, table, codes=codes)
                            if _known_at(row, as_of)),
            ))
        gaps = []
        for row in pending:
            if (row["sequence"], row["ordinal"]) in filed:
                continue
            fields = permitted_fields(store, row, purpose, operation)
            coordinates = {field: row["values"][field] for field in ("code", "ex_date") if field in fields}
            if table == "corporate_actions":
                coordinates["field"] = _DISCLOSURES[table][0]
            if "source_ref" in fields:
                gaps.append(dict(**coordinates, reason=row["pending_reason"],
                                 sources=[_source(row, fields, "source_ref")]))
            elif fields:
                gaps.append(dict(**coordinates, reason=row["pending_reason"]))
        if gaps:
            result["gaps"] = [*gaps, *(gap for gap in result["gaps"]
                                       if gap["reason"] not in {"no_rows", "no_known_rows"})]
    return result


def calendar_schedule(store, sequence, start, end, purpose, as_of=None, operation="read"):
    by_day = defaultdict(list)
    for row in scan_rows(store, sequence, "calendar", start=start, end=end):
        if _known_at(row, as_of, "is_trading_day"):
            by_day[row["day"]].append(row)
    schedules = {market: {} for market in (None, "SH", "SZ", "BJ")}
    for day, entries in by_day.items():
        # Markets relying on the same set of originals share the decision.
        decisions = {}
        for market, schedule in schedules.items():
            rows = _market_calendar_rows(store, entries, market, as_of)
            if not rows:
                continue
            key = tuple((row["sequence"], row["ordinal"]) for row in rows)
            if key not in decisions:
                scopes = [permitted_fields(store, row, purpose, operation) for row in rows]
                qualified = [fields if "date" in fields else set() for fields in scopes]
                result, _, _, _ = _select_fields(rows, qualified, ("is_trading_day",), as_of)
                decisions[key] = result.get("is_trading_day")
            schedule[day] = decisions[key]
    return schedules


def daily_quote_coverage(
    store, ref, codes, start, end, result, *, purpose="daily_archive", operation="read", as_of=None,
):
    frame = result["rows"]
    gaps = list(result["gaps"])
    fields = set(frame.columns) - {"code", "date", "product_id", "source_ref"}
    actual = frame if not fields else frame.dropna(how="all", subset=sorted(fields))
    if actual[["code", "date"]].isna().any(axis=None):
        return dict(actual=len(actual), expected=None, no_trade=0, unknown=None), gaps
    observed = set(actual.dropna(subset=["code", "date"])[["code", "date"]].itertuples(index=False, name=None))
    schedule = calendar_schedule(store.current_daily_permissions(), ref.sequence, start, end, purpose,
                                 as_of=as_of, operation=operation)
    days = pd.date_range(start, end).strftime("%Y-%m-%d")
    uncovered = {code for code in codes if any(
        (code, day) not in observed and schedule.get(code.rsplit(".", 1)[-1], schedule[None]).get(day) is not False
        for day in days
    )}
    suspended = set()
    if uncovered:
        statuses = read_daily_facts(
            store, ref, "security_status", codes=tuple(sorted(uncovered)), start=start, end=end,
            columns=("code", "date", "is_suspended"), purpose=purpose, operation=operation, as_of=as_of,
        )["rows"].dropna()
        suspended = {(row.code, row.date) for row in statuses.itertuples(index=False) if row.is_suspended is True}
    expected = closed = unknown = 0
    for code in codes:
        sessions = schedule.get(code.rsplit(".", 1)[-1], schedule[None])
        for day in days:
            state = sessions.get(day)
            if state is False and (code, day) not in observed:
                closed += 1
                continue
            if (code, day) in suspended and (code, day) not in observed:
                closed += 1
                gaps.append(dict(code=code, start=day, end=day, reason="suspended"))
                continue
            if state is True or (code, day) in observed:
                expected += 1
            else:
                unknown += 1
            if (code, day) not in observed:
                gaps.append(dict(code=code, start=day, end=day,
                                 reason="missing_row" if state else "calendar_unknown"))
    coverage = dict(actual=len(observed), expected=expected if not unknown else None, no_trade=closed, unknown=unknown)
    if coverage["expected"] == 0:
        gaps = [gap for gap in gaps if gap["reason"] not in ("no_rows", "no_known_rows")]
    return coverage, gaps
