"""Preserve the independent scope and clock of a coverage assertion."""

from collections import defaultdict
from datetime import datetime
from pathlib import Path

from hetu_data.access import AccessDenied
from hetu_data.daily_read import _known_at, permitted_fields, validate_ref
from hetu_data.daily_store import period_day, scan_rows
from hetu_data.store import TABLE_SCHEMAS

_PARTITION_FIELDS = ("partition", "coverage", "query_basis", "query_coverage", "cross_section_codes", "observed_ranges")
_REFERENCE_FIELDS = {"source_ref", "evidence_ref", "evidence_refs", "sha256", "snapshot_id"}
_PROOF_RIGHTS = ("allowed_uses", "allowed_fields", "allowed_operations")


def manifest_coverage(manifest):
    """Extract registered coverage regardless of how many rows a partition contains."""
    acquired, restrictions = defaultdict(list), defaultdict(list)
    for item in manifest.get("items", ()):
        product = item["product_id"]
        source = item.get("source") or {}
        if stamp := source.get("obtained_at"):
            acquired[product].append(stamp)
        restrictions[product].append(source)
    partitions = [
        {"table": entry["table"], "product_id": entry["product_id"],
         **{key: entry[key] for key in _PARTITION_FIELDS if key in entry}}
        for entry in manifest.get("table_files", ())
        if entry.get("coverage") or entry.get("query_coverage") or entry.get("observed_ranges")
    ]
    for entry in (*partitions, *manifest.get("object_coverage", ())):
        publication = {**entry.get("_publication", {}), "mode": manifest.get("mode", "free")}
        product = entry["product_id"]
        authority = dict(publication.get("authority") or {})
        for key in _PROOF_RIGHTS:
            scopes = [item[key] for item in (*restrictions[product], authority) if key in item]
            if scopes:
                authority[key] = sorted(set.intersection(*(
                    set(scope) if isinstance(scope, (list, tuple)) else set() for scope in scopes
                )))
        if authority:
            publication["authority"] = authority
        queries = entry.get("query_coverage", ())
        stamps = [item["obtained_at"] for item in queries if item.get("obtained_at")]
        if not queries or len(stamps) < len(queries):
            stamps.extend(acquired[product])
        if "obtained_at" not in publication:
            if stamp := _latest_timestamp(stamps) or manifest.get("created_at"):
                publication["obtained_at"] = stamp
        span = entry.get("coverage")
        for result, clock in _assertions(entry):
            if span and len(span) == 2 and span[0] == span[1] and result.get("coverage") == span:
                result = {**result, "date": span[0]}
            yield {**result, "_publication": publication if clock is None else {**publication, **clock}}


def _assertions(entry):
    """An independently dated query proves only its own interval."""
    timed, remaining = [], []
    for proof in entry.get("query_coverage", ()):
        if proof.get("start") and proof.get("end") and "obtained_at" in proof:
            timed.append(proof)
        else:
            remaining.append(proof)
    if not timed:
        yield entry, None
        return
    coordinates = {"coverage", "date", "start", "end", "observed_ranges", "query_basis", "query_coverage"}
    shared = {key: value for key, value in entry.items() if key not in coordinates}
    for proof in timed:
        segment = {**shared, "coverage": [proof["start"], proof["end"]], "query_coverage": [proof]}
        if entry.get("query_basis") and proof.get("basis"):
            segment["query_basis"] = proof["basis"]
        yield segment, {"obtained_at": _latest_timestamp((proof["obtained_at"],))}
    if remaining:
        rest = {**shared, "query_coverage": remaining}
        spans = [(proof["start"], proof["end"]) for proof in remaining if proof.get("start") and proof.get("end")]
        if spans:
            rest["coverage"] = [min(left for left, _ in spans), max(right for _, right in spans)]
        yield rest, None


def _latest_timestamp(stamps):
    parsed = []
    for stamp in stamps:
        try:
            instant = datetime.fromisoformat(stamp)
        except (TypeError, ValueError):
            continue
        if instant.tzinfo is not None:
            parsed.append((instant, stamp))
    return max(parsed)[1] if parsed else None


def _covers_assertion(_store, row, product, grant):
    values = row["values"]
    queries = values.get("query_coverage", ())
    coordinates = [values.get(key) for key in ("date", "start", "end") if values.get(key)]
    coordinates.extend(values.get("coverage", ()))
    coordinates.extend(day for span in values.get("observed_ranges", ()) for day in span)
    coordinates.extend(query[key] for query in queries for key in ("start", "end") if query.get(key))
    dates = [period_day(point) for point in coordinates]
    if not dates or not all(point and grant.get("start", "~") <= point <= grant.get("end", "") for point in dates):
        return False
    codes = set(values.get("cross_section_codes", ()))
    codes.update(query["code"] for query in queries if query.get("code"))
    codes.update(part.removeprefix("code=") for part in values.get("partition", "").split("|")
                 if part.startswith("code="))
    if values.get("code"):
        codes.add(values["code"])
    if not codes and "code" in TABLE_SCHEMAS[row["table"]]["columns"]:
        return False
    markets = {code.rsplit(".", 1)[-1] for code in codes}
    if market := values.get("market") or product.get("fixed_market"):
        markets.add(market)
    return bool(markets) and codes <= set(grant.get("codes", ())) and markets <= set(grant.get("markets", ()))


def coverage_fields(store, row, purpose, operation):
    """Check the asserted business table and every object and endpoint in the assertion."""
    values = row["values"]
    table = values.get("table")
    if table not in TABLE_SCHEMAS:
        return set()
    try:
        tables = store.product(values.get("product_id")).get("tables")
    except AccessDenied:
        return set()
    if tables and table not in tables:
        return set()
    fields = permitted_fields(store, {**row, "table": table}, purpose, operation, paid_scope=_covers_assertion)
    # A partial assertion could lose a bound or object and pronounce an unproved interval empty.
    return fields if set(values) - _REFERENCE_FIELDS <= fields else set()


def backup_coverage_values(values):
    retained = {key: value for key, value in values.items() if key not in _REFERENCE_FIELDS}
    if "query_coverage" in retained:
        retained["query_coverage"] = [
            {key: val for key, val in query.items() if key not in _REFERENCE_FIELDS}
            for query in retained["query_coverage"]
        ]
    return retained


def _read_coverage(store, rows, table, purpose, cutoff):
    result = []
    for row in rows:
        values = row["values"]
        if values.get("table") != table or not _known_at(row, cutoff):
            continue
        if fields := coverage_fields(store, row, purpose, "read"):
            result.append({key: value for key, value in values.items() if key in fields})
    return result


def read_snapshot_coverage(store, ref, table, purpose, cutoff):
    """Read the known assertions of a fixed pre-migration snapshot."""
    if Path(ref.root).resolve() != store.root.resolve():
        raise ValueError("snapshot belongs to a different data root")
    store = store.current_daily_permissions()
    manifest = store.load_manifest(ref)
    rows = ({**entry["_publication"], "table": "_coverage",
             "values": {key: value for key, value in entry.items() if key != "_publication"}}
            for entry in manifest_coverage(manifest))
    result = _read_coverage(store, rows, table, purpose, cutoff)
    partitions = {(entry["product_id"], entry.get("partition")) for entry in result}
    store._verify_hashes(ref, {"table_files": [
        entry for entry in manifest.get("table_files", ()) if entry["table"] == table
        and (entry["product_id"], entry.get("partition")) in partitions
    ]})
    return result


def read_daily_coverage(store, ref, table, purpose, cutoff):
    validate_ref(store, ref)
    store = store.current_daily_permissions()
    return _read_coverage(store, scan_rows(store, ref.sequence, "_coverage"), table, purpose, cutoff)
