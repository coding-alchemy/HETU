"""Read locked local archive inputs at an explicit archive replay cutoff."""

import json
import re
from collections import defaultdict
from dataclasses import replace
from datetime import date, timedelta
from functools import lru_cache
from hashlib import sha256
from math import isfinite

import duckdb
import pandas as pd
from hetu_data.access import AccessDenied
from hetu_data.archive import _BAR_FIELDS, _query_boolean
from hetu_data.browse import IDENTITY_EVIDENCE_FIELDS, _identity_rows
from hetu_data.daily_read import _calendar_market
from hetu_data.library import (
    _archive_query_primary_bars,
    _asset_owner,
    _locked_asset,
    _manifest_path,
    _product_read_scope,
    _relevant,
    _select_revisions,
    archive_source_policy,
    library_index_dir,
    library_metadata,
    library_partitions,
    load_library,
    loaded_library,
    registered_assets,
)
from hetu_data.range_index import read_directory, write_directory
from hetu_data.store import (
    TABLE_SCHEMAS,
    SnapshotTamperedError,
    _file_identity,
    _partition_entries,
    _regular_identity,
    _resolved_directory,
    _sha256,
)

from hetu_quant.backtest_data import _allows_use, _permission_sources

from .core import CN, FactorFacts, FactorRequest, close_cutoff, number, positive, require
from .sources import (
    _allows_evidence_export,
    _apply_quote,
    _attested,
    _declared_fields,
    _evidence_export_fields,
    _merge_live,
    _proof_fields,
    _public_instant,
    _resolve_group,
    _row_quote,
    calendar_market,
    calendar_witnesses,
    daily_storage_start,
    open_calendar_days,
)

_QUOTE_TABLES = ("calendar", "daily_bars", "adjustment_factors", "security_status")
_PRICE_FIELDS = ("close_raw", "high_raw", "low_raw")
_ACTION_TABLES = {"corporate_actions", "action_coverage"}
_IO_BLOCK = 1024 * 1024
_IDENTITY_INDEX_MIN = 64
_FULL_CODE = re.compile(r"^[0-9A-Za-z]+\.(SH|SZ|BJ)$")


def archive_supports(definition):
    """Decide if a factor can use the locked archive's native daily inputs."""
    return (
        {"calendar", "daily_bars"} <= definition.fields.keys()
        and set(definition.fields) <= set(_QUOTE_TABLES) | _ACTION_TABLES
        and bool({"个股", "配对"}.intersection(definition.subject_kind))
        and "事件" not in definition.subject_kind
    )


def _metadata(store, source, codes, start, end, tables):
    """Read only matching partition registrations and library metadata."""
    if document := loaded_library(store, source):
        return document
    if library_index_dir():
        document = library_metadata(store, source, table="daily_bars")
        return dict(document, table_files=list(library_partitions(store, document, tables, codes, start, end)))
    marker = ', "table_files": ['
    with _manifest_path(store, source).open(encoding="utf-8") as stream:
        header = ""
        while marker not in header and len(header) < 16 * _IO_BLOCK:
            block = stream.read(_IO_BLOCK)
            if not block:
                break
            header += block
        if marker not in header:
            return load_library(store, source)
        prefix, _, buffer = header.partition(marker)
        document = json.loads(prefix + "}")
        if document["library_id"] != source.library_id or document["root"] != str(source.root.resolve()):
            raise SnapshotTamperedError("library identity does not match its reference")
        selected = []
        position = 0
        decoder = json.JSONDecoder()
        while True:
            if position >= len(buffer):
                buffer, position = stream.read(_IO_BLOCK), 0
                if not buffer:
                    raise ValueError("unfinished library partition index")
            separator = buffer[position]
            if separator == "]":
                tail = (buffer[position + 1:] + stream.read()).lstrip()
                if not tail.startswith(","):
                    raise ValueError("missing library partition metadata")
                document.update(json.loads("{" + tail[1:]))
                break
            if separator in " ,\r\n\t":
                position += 1
                continue
            try:
                entry, position = decoder.raw_decode(buffer, position)
            except json.JSONDecodeError:
                block = stream.read(_IO_BLOCK)
                if not block:
                    raise
                buffer, position = buffer[position:] + block, 0
                continue
            if entry["table"] in tables and _relevant(entry, codes, start, end):
                selected.append(entry)
    document["table_files"] = selected
    return document


def _rights(owner, manifest, table, product):
    """Apply real operation, product and field rights without requiring a HETU purpose tag."""
    sources, permission = _permission_sources(owner, manifest, table, product)
    if not _allows_use(owner, product, "factor_calculation", sources, permission):
        return None
    policy = owner.product(product).get("permission") or {}
    declarations = (policy, permission, *sources)
    if any("read" not in entry["allowed_operations"] for entry in sources if "allowed_operations" in entry):
        return None
    grant = permission if owner.product(product).get("fee_class") == "paid" else None
    allow_export = _allows_evidence_export(declarations)
    return sources, grant, allow_export, _declared_fields(owner, product, sources, permission)


def _asset_key(asset):
    return asset["root"], asset["snapshot_id"]


def archive_current_rights(store, source, access):
    """Recheck result projection on just the exact manifested dependencies."""
    required = defaultdict(list)
    for entry in access:
        required[(entry["root"], entry["id"])].append((entry["table"], entry["product"]))
    rights = {}
    store = store.current_daily_permissions()
    calendar_only = bool(required) and all(table == "calendar" for pairs in required.values() for table, _ in pairs)
    for asset in registered_assets(store, source, table="calendar" if calendar_only else "daily_bars"):
        key = _asset_key(asset)
        if key not in required:
            continue
        owner, _, manifest = _locked_asset(store, asset, calendar_only=calendar_only, for_range=True)
        if owner is not store:
            owner = owner.current_daily_permissions()
        for table, product in required[key]:
            if table not in asset["tables"]:
                continue
            try:
                decision = _rights(owner, manifest, table, product)
            except AccessDenied:
                continue
            if decision is not None:
                sources, grant, export, fields = decision
                policy = owner.product(product).get("permission") or {}
                export_fields = _evidence_export_fields((policy, grant or {}, *sources), fields)
                rights[(*key, table, product)] = (grant, export, fields, export_fields)
    return rights


def _known_sources(sources, cutoff):
    # When several items form one locked registration, use the conservative shared time.
    times = [_public_instant(entry.get("published_at") or entry.get("obtained_at")) for entry in sources]
    return max(times) if times and all(stamp is not None and stamp <= cutoff for stamp in times) else None


def _identity_lookup(owner, ref, manifest, table, product, fields, codes, start, end, needle):
    """Search one locked identity registration without opening all of its empty partitions."""
    root = (owner.root / "snapshots" / ref.snapshot_id).resolve()
    paths = {}
    scope = set(codes)
    for entry in _partition_entries(manifest, codes, (table,)):
        if entry["table"] != table or entry["product_id"] != product:
            continue
        if not _relevant(entry, scope, start, end) or entry["sha256"] in paths:
            continue
        path = root / entry["path"]
        path = _resolved_directory(path.parent) / path.name
        identity = _regular_identity(path)
        if identity is None and path.is_symlink():
            path = path.resolve()
            identity = _regular_identity(path)
        if not path.is_relative_to(root) or identity is None:
            raise SnapshotTamperedError(f"locked asset mismatch: {ref.snapshot_id}/{entry['path']}")
        paths[entry["sha256"]] = (path, identity)
    if not paths:
        return pd.DataFrame(columns=fields)
    result = _identity_matches(tuple(paths.items()), product, fields, tuple(codes), start, end, needle,
                               library_index_dir())
    owner._check_paid_rows(product, result, table)
    return result


def _checked_identity_paths(files):
    paths = []
    for digest, (path, identity) in files:
        if _sha256(path) != digest or _file_identity(path) != identity:
            raise SnapshotTamperedError(f"locked asset mismatch: {path}")
        paths.append(str(path))
    return paths


def _identity_candidates(connection, folder, files, expressions, where, values, needle):
    """Index permitted exact terms to shards. Hits still read the original matching rows."""
    if not folder or len(files) < _IDENTITY_INDEX_MIN:
        return _checked_identity_paths(files)
    # A different file stamp, grant scope or matcher cannot reuse a negative match.
    key = sha256(repr((files, expressions, where, values)).encode()).digest()
    directory = folder / (key.hex() + ".terms")
    terms = read_directory(directory, key)
    if terms is None:
        paths = _checked_identity_paths(files)
        ordinal = {path: i for i, path in enumerate(paths)}
        rows = connection.execute(
            f"SELECT _input_path, {','.join(expressions)} FROM "
            f"read_parquet(?, filename='_input_path', union_by_name=true) WHERE {where}", [paths, *values],
        ).fetchall()
        grouped = defaultdict(set)
        for path, *words in rows:
            for word in words:
                if word:
                    grouped[sha256(key + word.encode()).hexdigest()].add(ordinal[path])
        terms = {word: sorted(entries) for word, entries in grouped.items()}
        if any(_regular_identity(path) != stamp for _, (path, stamp) in files):
            raise SnapshotTamperedError("identity partition changed during indexing")
        write_directory(directory, key, terms)
    hits = terms.get(sha256(key + needle.encode()).hexdigest(), ())
    return _checked_identity_paths(files[i] for i in hits)


@lru_cache(maxsize=32)
def _identity_matches(files, product, fields, codes, start, end, needle, folder):
    """Reuse a verified exact lookup, never a grant or a resolved workbench identity."""
    projection = ",".join(f'"{field}"' for field in fields)
    expressions = ['lower("code")', """lower(split_part("code", '.', 1))"""]
    if "name" in fields:
        expressions.append('lower("name")')
    predicates = ['"product_id" = ?']
    values = [product]
    if codes:
        predicates.append('"code" IN (SELECT unnest(?))')
        values.append(list(codes))
    if "date" in fields:
        predicates.append('"date" BETWEEN ? AND ?')
        values.extend((start.isoformat(), end.isoformat()))
    where = " AND ".join(predicates)
    match = " OR ".join(f"{expr} = ?" for expr in expressions)
    with duckdb.connect() as connection:
        paths = _identity_candidates(connection, folder, files, expressions, where, values, needle)
        if not paths:
            return pd.DataFrame(columns=fields)
        result = connection.execute(
            f"SELECT {projection} FROM read_parquet(?, union_by_name=true) WHERE {where} AND ({match})",
            [paths, *values, *([needle] * len(expressions))],
        ).df()
    return result


def _archive_business_identity(store, source, code, cutoff, *, day=None):
    """Confirm a canonical code from actual authorized business rows when no name directory matches."""
    upper = day if day is not None else cutoff.date()
    index = archive_date_index(store, source, {code}, upper)
    request = FactorRequest("traded_amount", (code,), upper, cutoff, {}, archive_replay=True)
    tables, _ = _archive_tables(
        store, index, (code,), date.min, request, {"daily_bars": ("code", "date")}, coordinates_only=True,
    )
    bars = tables.get("daily_bars")
    if bars is None or bars.empty:
        return None
    matches = bars.loc[bars.code.eq(code)]
    if matches.empty:
        return None
    row = matches.sort_values("date").iloc[-1]
    return dict(
        code=code,
        name=None,
        name_restricted=False,
        market=code.rsplit(".", 1)[-1],
        table="daily_bars",
        product_id=str(row["product_id"]),
        source_root=str(row["source_root"]),
        snapshot_id=str(row["snapshot_id"]),
        exact=True,
        unique=True,
        status="business_fact",
        public_at=str(row["available_at"]),
        basis=dict(
            table="daily_bars",
            product_id=str(row["product_id"]),
            snapshot_id=str(row["snapshot_id"]),
            source_root=str(row["source_root"]),
            public_at=str(row["available_at"]),
            valid_from=None,
            valid_to=None,
            date=str(row["date"]),
            evidence_ref=None,
        ),
    )


def archive_identity(store, source, needle, cutoff, *, day=None):
    """Resolve an exact code/name from readable local identity records before the cutoff."""
    raw = needle.strip()
    needle = raw.casefold()
    if not needle:
        return []
    identities = ("securities", "historical_securities", "security_observations")
    found = {}
    for asset in registered_assets(store, source, table="securities"):
        applicable = set(asset["tables"]).intersection(identities)
        if not applicable:
            continue
        owner, ref, manifest = _locked_asset(store, asset, for_range=True)
        for table in applicable:
            columns = TABLE_SCHEMAS[table]["columns"]
            for product in {item["product_id"] for item in manifest["table_files"] if item["table"] == table}:
                try:
                    decision = _rights(owner, manifest, table, product)
                except AccessDenied:
                    continue
                if decision is None:
                    continue
                sources, _, _, permitted = decision
                fields = set(columns) if permitted is None else permitted
                if "code" not in fields or _known_sources(sources, cutoff) is None:
                    continue
                scope = _product_read_scope(owner, product, codes=(), start=date.min, end=cutoff.date())
                if scope is None:
                    continue
                codes, start, end = scope
                fields_to_read = tuple(
                    field for field in ("code", "name", "market", *IDENTITY_EVIDENCE_FIELDS[table])
                    if field in fields
                )
                frame = _identity_lookup(owner, ref, manifest, table, product, fields_to_read,
                                         codes, start, end, needle)
                read = dict(table=table, columns=columns, code="code", permitted=fields, product=product,
                            owner=owner, ref=ref)
                for item in _identity_rows(frame, read, needle, day=day, cutoff=cutoff):
                    code = item["code"]
                    if not item["exact"]:
                        continue
                    if code not in found or str(item["public_at"]) > str(found[code]["public_at"]):
                        found[code] = item
    if not found and _FULL_CODE.fullmatch(raw.upper()):
        if business := _archive_business_identity(store, source, raw.upper(), cutoff, day=day):
            found[business["code"]] = business
    return list(found.values())


def _effective_rows(items, table, revisions, blocked):
    frame = _select_revisions(pd.concat(items, ignore_index=True), table, revisions)
    keep = ~frame["_replacement_only"]
    for rule in revisions:
        key = rule["root"], rule["selected_snapshot_id"], rule["table"], rule["product_id"]
        if rule["table"] != table or key not in blocked:
            continue
        mask = frame.source_root.eq(rule["root"]) & frame.snapshot_id.eq(rule["superseded_snapshot_id"])
        mask &= frame.product_id.eq(rule["product_id"]) & frame.date.between(rule["start"], rule["end"])
        if "code" in frame:
            mask &= frame.code.isin(rule["codes"])
        keep &= ~mask
    return frame.loc[keep].drop(columns="_replacement_only")


def _attest_archive_amounts(owner, ref, manifest, frame, request, access, *, reveal_path):
    field = "amount_cny"
    keys = tuple(dict.fromkeys(f"{row.code}|{row.date}|{field}" for row in frame.itertuples()))
    registrations = _proof_fields(
        owner, ref, manifest, "daily_bars", (field,), purpose="factor_calculation", record_keys=keys,
    )
    if not registrations:
        return
    root, snapshot = str(owner.root.resolve()), ref.snapshot_id
    amounts, products = {}, set()
    for index, row in frame.iterrows():
        coordinate = row["code"], row["date"], field
        candidates = _attested([row.to_dict()], (field,), registrations, request, replacement=True)
        known = []
        for proof in candidates.get(coordinate, ()):
            stamp = _public_instant(proof["available_at"])
            if stamp is None or stamp > request.cutoff:
                continue
            proof.update(source_root=root, snapshot_id=snapshot)
            if not reveal_path:
                proof.pop("source_ref", None)
                proof.pop("observed_source_ref", None)
            known.append(proof)
        if resolved := _resolve_group(known, quote_field=field):
            amounts[index] = resolved
            products.update(proof["registration_product_id"] for proof in known)
    if amounts:
        frame["_amount_proof"] = pd.Series(amounts, dtype=object)
    for product in products:
        _, grant, _, _ = _rights(owner, manifest, "knowledge_evidence", product)
        access[root, snapshot, "knowledge_evidence", product] = dict(
            root=root, id=snapshot, table="knowledge_evidence", product=product, grant=grant,
        )


def _read_archive_inputs(
    store, source, start, request, *, needed=None, manifest=None, coordinates_only=False,
    attest_amount_if_available=False, factor_fields=None, allow_partial_fields=False,
):
    from .catalog import get_factor

    targets = request.subjects
    if benchmark := request.parameters.get("benchmark"):
        targets = tuple(dict.fromkeys((*targets, benchmark)))
    end = request.trade_date
    # A fixed daily window can be narrowed only after applying the original
    # cutoff, market, grants and revisions to the calendar. Month anchors and
    # pair sampling can depend on observations outside a single-market window.
    fixed_window = (
        needed is None and start < end and not request.parameters.get("months")
        and not request.factor_id.startswith("pair_")
        and request.factor_id not in ("low_volatility_36m", "rolling_return_correlation")
    )
    if needed is None:
        needed = {
            "calendar": ("date", "is_trading_day"),
            "daily_bars": ("code", "date", *get_factor(request.factor_id).fields["daily_bars"]),
            "security_status": ("code", "date", "is_suspended"),
        }
        if "close_raw" in needed["daily_bars"]:
            needed["adjustment_factors"] = ("code", "date", "adj_factor")
    if manifest is None:
        # A single-table lookup (including a gap jump) needs only that table's
        # registered members. The multi-table date index is reused across windows.
        if len(needed) == 1:
            manifest = library_metadata(store, source, table=next(iter(needed)))
        else:
            manifest = _metadata(store, source, targets, start, end, needed)
    policy = archive_source_policy(manifest)
    calendars, calendar_access = {}, ()
    days = []
    window_start = start
    if fixed_window:
        calendars, calendar_access = _archive_tables(
            store, manifest, targets, start, request, {"calendar": needed.pop("calendar")},
        )
        if days := FactorFacts(calendars, {}).records("calendar"):
            for day in days:
                day["is_trading_day"] = _query_boolean(day["is_trading_day"])
            # Retain every quote between the endpoints, including days without
            # a calendar witness. The formula must still detect those gaps.
            window_start = max(start, daily_storage_start(request, days))
    # Outside the adjudication scope the formula needs its own columns and
    # the high/low witnesses for price validation, not every market field.
    full_bars = factor_fields is None or bool(
        policy and policy["start"] <= str(end) and policy["end"] >= str(window_start)
        and set(targets).intersection(policy["codes"])
    )
    adjustments = None
    if factor_fields is not None and fixed_window and len(targets) == 1:
        adjustments = needed.pop("adjustment_factors", None)
    tables, access = _archive_tables(
        store, manifest, targets, start, request, needed, coordinates_only=coordinates_only,
        attest_amount_if_available=attest_amount_if_available, calendar_only=needed.keys() == {"calendar"},
        window_start=window_start, full_bars=full_bars, allow_partial_fields=allow_partial_fields,
    )
    if factor_fields is not None:
        tables["daily_bars"] = _quote_rows(tables, policy, factor_fields)
    if adjustments:
        span = _adjustment_window(tables["daily_bars"], days, targets[0], window_start, end)
        if span:
            extra, proof = _archive_tables(
                store, manifest, targets, start, request, {"adjustment_factors": adjustments},
                window_start=span[0], window_end=span[1],
            )
            tables.update(extra)
            access = (*access, *proof)
    return {**calendars, **tables}, (*calendar_access, *access), policy


def _archive_tables(
    store, manifest, targets, start, request, needed, *, coordinates_only=False, attest_amount_if_available=False,
    calendar_only=False, window_start=None, window_end=None, full_bars=True, allow_partial_fields=False,
):
    end = request.trade_date
    first, last = window_start or start, window_end or end
    revisions = manifest.get("revision_selections", ())
    revision_targets = {
        (rule["root"], rule["selected_snapshot_id"], rule["table"], rule["product_id"])
        for rule in revisions
    }
    blocked_replacements = set()
    choices = defaultdict(set)
    for entry in library_partitions(store, manifest, needed, targets, start, end):
        # A replacement can suppress older evidence across the entire declared
        # period. Resolve its original permission scope even for an earlier shard.
        if (first > start or last < end) and not _relevant(entry, targets, first, last):
            if (*_asset_key(entry), entry["table"], entry["product_id"]) not in revision_targets:
                continue
        choices[_asset_key(entry)].add((entry["table"], entry["product_id"]))
    owners, access, frames = {}, {}, defaultdict(list)
    for asset in manifest["asset_snapshots"]:
        key = _asset_key(asset)
        if key not in choices:
            continue
        registered_owner = asset["root"], asset.get("config_path")
        if registered_owner not in owners:
            owners[registered_owner] = _asset_owner(store, asset)
        owner, ref, document = _locked_asset(
            store, asset, owner=owners[registered_owner], calendar_only=calendar_only, for_range=True,
        )
        for table, product in sorted(choices[key]):
            if table not in asset["tables"]:
                continue
            origin = (*key, table, product)
            replacement = origin in revision_targets
            sources = [item.get("source", {}) for item in document.get("items", ()) if
                       item["product_id"] == product and item.get("table", table) == table]
            stamp = _known_sources(sources, request.cutoff)
            if stamp is None:
                continue
            try:
                decision = _rights(owner, document, table, product)
            except AccessDenied:
                decision = None
            if decision is None:
                if replacement:
                    blocked_replacements.add(origin)
                continue
            _, grant, _, fields = decision
            if allow_partial_fields:
                restricted = fields is not None and not bool(set(TABLE_SCHEMAS[table]["columns"]).intersection(fields))
            else:
                restricted = fields is not None and not set(needed[table]).issubset(fields)
            if restricted and not replacement:
                continue
            codes = targets if table != "calendar" else None
            coordinates = ("code", "date") if codes is not None else ("date",)
            scope = _product_read_scope(owner, product, codes=codes, start=start, end=end)
            if scope is None or (restricted and not set(coordinates).issubset(fields)):
                if replacement:
                    blocked_replacements.add(origin)
                continue
            codes, left, right = scope
            left, right = max(left, first), min(right, last)
            if left > right:
                continue
            optional = ("source_ref",)
            if table == "daily_bars":
                if full_bars:
                    optional += tuple(_BAR_FIELDS)
                elif set(_PRICE_FIELDS).intersection(needed[table]):
                    optional += ("high_raw", "low_raw")
            if coordinates_only:
                optional = ()
            columns = tuple(dict.fromkeys((*needed[table], "product_id", *(
                column for column in optional if fields is None or column in fields
            ))))
            attest_amount = (
                not restricted and table == "daily_bars"
                and ("amount_cny" in needed[table] or attest_amount_if_available and "amount_cny" in columns)
                and "knowledge_evidence" in asset["tables"]
            )
            reveal_path = "source_ref" in columns
            if attest_amount and not reveal_path:
                columns += ("source_ref",)
            compare_quotes = allow_partial_fields and table == "daily_bars" and not restricted
            if compare_quotes:
                # Original quote values support equality only. Only authorized fields leave this read.
                columns = tuple(dict.fromkeys((*columns, *_BAR_FIELDS)))
            extras = ()
            if not restricted:
                if table == "calendar":
                    extras = tuple(column for column in ("market", "calendar_id")
                                   if fields is None or column in fields)
                elif (table == "daily_bars" and "close_raw" in needed[table] and product == "ts_a_daily_day"
                      and owner.product(product).get("source_api") == "daily"
                      and (fields is None or "provider_pre_close" in fields)):
                    extras = ("provider_pre_close",)
            frame = owner.read_range(
                ref, table, codes=codes or (), start=left, end=right,
                columns=coordinates if restricted else columns, product_id=product,
                evidence_columns=extras,
            )
            if frame.empty:
                continue
            if compare_quotes:
                for field in _BAR_FIELDS:
                    frame[f"_quote_witness_{field}"] = frame[field]
                    if fields is not None and field not in fields:
                        frame[field] = None
            if attest_amount:
                _attest_archive_amounts(owner, ref, document, frame, request, access, reveal_path=reveal_path)
                if not reveal_path:
                    frame = frame.drop(columns="source_ref")
            if table == "calendar":
                fixed = _calendar_market(owner, {"values": {"product_id": product}})
                config = owner.product(product)
                markets = ((config["fixed_market"],) if config.get("fixed_market")
                           else tuple(config.get("markets") or ()))
                frame["_calendar_product_markets"] = [markets] * len(frame)
                market = frame.get("market", pd.Series(None, index=frame.index, dtype=object))
                calendar = frame.get("calendar_id", pd.Series(None, index=frame.index, dtype=object))
                frame["_daily_market"] = market.replace("", None).fillna(fixed if fixed else "")
                frame.loc[calendar.notna() & calendar.ne(""), "_daily_market"] = ""
            frames[table].append(frame.assign(
                product_id=product, source_root=key[0], snapshot_id=key[1], available_at=stamp.isoformat(),
                _replacement_only=restricted,
            ))
            if not restricted:
                access[origin] = dict(root=key[0], id=key[1], table=table, product=product, grant=grant)
    tables = {
        table: _effective_rows(items, table, revisions, blocked_replacements)
        for table, items in frames.items()
    }
    return tables, tuple(access.values())


def archive_calendars_before(store, source, request):
    """Look beyond the formula window without reading prices or newer versions."""
    end = min(request.trade_date, request.cutoff.astimezone(CN).date())
    tables, _, _ = _read_archive_inputs(
        store, source, date.min, replace(request, trade_date=end), needed={"calendar": ("date", "is_trading_day")},
    )
    calendar = tables.get("calendar")
    if calendar is None:
        return []
    calendar["is_trading_day"] = calendar["is_trading_day"].map(_query_boolean)
    return calendar.to_dict("records")


def archive_date_index(store, source, subjects, end):
    """Read partition declarations only. No permission or data decisions are cached."""
    return _metadata(store, source, subjects, date.min, end, ("calendar", "daily_bars"))


def _asset_pairs(meta, tables):
    want = set(tables)
    return {
        (asset["root"], asset["snapshot_id"])
        for asset in meta.get("asset_snapshots", ())
        if want & set(asset.get("tables", ()))
    }


def _library_meta_light(store, source):
    if hasattr(source, "library_id"):
        return library_metadata(store, source, table=None)
    return None


def archive_identity_all(store, candidates, needle, *, day=None):
    """Resolve an exact code/name across candidate archive libraries without scanning redundant ancestors."""
    raw = needle.strip()
    if not raw or not candidates:
        return []
    ordered = sorted(candidates, key=lambda item: item[1], reverse=True)
    exact_code = raw.upper() if _FULL_CODE.fullmatch(raw.upper()) else None
    found = {}
    seen_identity_assets = set()
    seen_bar_assets = set()
    for source, cutoff in ordered:
        meta = _library_meta_light(store, source)
        id_assets = (
            _asset_pairs(meta, ("securities", "historical_securities", "security_observations"))
            if meta is not None else None
        )
        bar_assets = _asset_pairs(meta, ("daily_bars",)) if meta is not None else None
        if (
            meta is not None
            and id_assets <= seen_identity_assets
            and (bar_assets <= seen_bar_assets or not exact_code or exact_code in found)
        ):
            continue
        for item in archive_identity(store, source, raw, cutoff, day=day):
            code = item["code"]
            existing = found.get(code)
            if existing is None or (
                (existing.get("status") == "business_fact" and item.get("status") != "business_fact")
                or (
                    (existing.get("status") == "business_fact") == (item.get("status") == "business_fact")
                    and str(item.get("public_at") or "") > str(existing.get("public_at") or "")
                )
            ):
                found[code] = item
        if meta is not None:
            seen_identity_assets |= id_assets
            seen_bar_assets |= bar_assets
        if exact_code and exact_code in found and found[exact_code].get("status") != "business_fact":
            break
    return list(found.values())


def _partition_max_date(index, table="daily_bars"):
    dates = [
        entry.get("end")
        for entry in index.get("table_files", ())
        if entry.get("table") == table and entry.get("end")
    ]
    return max(dates) if dates else None


def _archive_day_has_values(store, index, subjects, day, cutoff, factor_id):
    from .catalog import get_factor

    required = tuple(get_factor(factor_id).fields.get("daily_bars", ()))
    if not required:
        return True
    request = FactorRequest(factor_id, subjects, day, cutoff, {}, archive_replay=True)
    tables, _ = _archive_tables(
        store, index, subjects, day, request, {"daily_bars": ("code", "date", *required)},
        window_start=day, window_end=day, full_bars=False,
    )
    bars = tables.get("daily_bars")
    if bars is None or bars.empty:
        return False
    for code in subjects:
        sub = bars.loc[bars.code.eq(code) & bars.date.eq(day.isoformat())]
        if sub.empty:
            return False
        for field in required:
            if field not in sub or sub[field].isna().all():
                return False
    return True


def _archive_manual_day_available(store, source, index, subjects, manual_day, cutoff, factor_id, parameters):
    from .series import effective_session

    request = FactorRequest(factor_id, subjects, manual_day, cutoff, parameters or {}, archive_replay=True)
    tables, _ = _archive_tables(
        store, index, subjects, date.min, request, {"calendar": ("date", "is_trading_day")},
        coordinates_only=True,
    )
    calendar = tables.get("calendar")
    if calendar is None or calendar.empty:
        return None, False
    calendar["is_trading_day"] = calendar["is_trading_day"].map(_query_boolean)
    rows = calendar.to_dict("records")
    markets = {calendar_market(code) for code in subjects}
    effective = effective_session(request, {market: calendar_witnesses(rows, market) for market in markets})
    if effective is None:
        return None, False
    quotes, _ = _archive_tables(
        store, index, subjects, effective, replace(request, trade_date=effective),
        {"daily_bars": ("code", "date")}, coordinates_only=True, window_start=effective, window_end=effective,
    )
    bars = quotes.get("daily_bars")
    if bars is None or bars.empty:
        return None, False
    observed = set(bars.loc[bars.date.eq(effective.isoformat()), "code"])
    if not set(subjects) <= observed:
        return None, False
    complete = _archive_day_has_values(store, index, subjects, effective, cutoff, factor_id)
    return effective, complete


def _can_skip_dominated_archive(best_meta, cand_meta, *, manual_day=None):
    """True when cand_meta has no daily_bars snapshots outside best_meta and no daily_bars revision divergence."""
    if best_meta is None or cand_meta is None:
        return False
    best_bars = _asset_pairs(best_meta, ("daily_bars",))
    cand_bars = _asset_pairs(cand_meta, ("daily_bars",))
    if not (cand_bars <= best_bars):
        return False
    best_bar_revs = [r for r in best_meta.get("revision_selections", ()) if r.get("table") == "daily_bars"]
    cand_bar_revs = [r for r in cand_meta.get("revision_selections", ()) if r.get("table") == "daily_bars"]
    if best_bar_revs != cand_bar_revs:
        return False
    if manual_day is None:
        best_cal = _asset_pairs(best_meta, ("calendar",))
        cand_cal = _asset_pairs(cand_meta, ("calendar",))
        if not (cand_cal <= best_cal):
            return False
    return True


def select_archive_source(store, candidates, factor_id, subjects, now, *, manual_day=None, parameters=None,
                          indexes=None):
    """Choose the archive library with the freshest applicable business data for the target subjects.

    Publication timestamp is only used to break ties when business dates and completeness match.
    Prunes dominated ancestor libraries using cutoff bounds and lightweight head metadata so
    large multi-version roots do not rebuild or scan every historical manifest.
    """
    if not candidates:
        return None, None, None, None
    ordered = sorted(candidates, key=lambda item: item[2], reverse=True)
    targets = set(subjects)
    best = None
    best_rank = None
    best_meta = None
    for key, source, cutoff in ordered:
        limit = min(now, cutoff).astimezone(CN)
        end = limit.date()
        if manual_day is None and limit < close_cutoff(end):
            end -= timedelta(days=1)
        if manual_day is None and best_rank is not None and best_rank[0] and best_rank[2] and end < best_rank[1]:
            continue
        cand_meta = _library_meta_light(store, source)
        if (
            best_rank is not None
            and best_rank[0]
            and best_rank[2]
            and (manual_day is None or best_rank[1] == manual_day)
            and _can_skip_dominated_archive(best_meta, cand_meta, manual_day=manual_day)
        ):
            continue
        query_end = manual_day if manual_day is not None else end
        index = (
            indexes.get(key)
            if indexes and key in indexes
            else archive_date_index(store, source, targets, query_end)
        )
        if manual_day is not None:
            day, complete = _archive_manual_day_available(
                store, source, index, subjects, manual_day, cutoff, factor_id, parameters,
            )
            rank = (day is not None, day or date.min, complete, cutoff)
        else:
            if best_rank is not None and best_rank[0] and best_rank[2]:
                max_part = _partition_max_date(index, "daily_bars")
                if max_part is not None and max_part < best_rank[1].isoformat():
                    continue
            request = FactorRequest(factor_id, subjects, end, cutoff, parameters or {}, archive_replay=True)
            day = archive_latest_day(store, source, request, index=index)
            complete = (
                _archive_day_has_values(store, index, subjects, day, cutoff, factor_id)
                if day is not None else False
            )
            rank = (day is not None, day or date.min, complete, cutoff)
        if best_rank is None or rank > best_rank:
            best_rank = rank
            best = (key, source, cutoff, day)
            best_meta = cand_meta
    return best


def archive_latest_day(store, source, request, *, index=None):
    """Find a common, closed session with actual rows. Missing prices remain visible as gaps."""
    targets = set(request.subjects)
    if not targets:
        return None
    end = request.trade_date
    read_targets = request.subjects
    if benchmark := request.parameters.get("benchmark"):
        read_targets = tuple(dict.fromkeys((*read_targets, benchmark)))
    # Select this request's partitions once. Only open older partitions if the recent slice is empty.
    if index is None:
        index = archive_date_index(store, source, targets, end)
    first = end - timedelta(days=min(31, end.toordinal() - 1))
    for start in (first, date.min):
        bounded = replace(request, trade_date=end)
        tables, _ = _archive_tables(
            store, index, read_targets, start, bounded,
            {"calendar": ("date", "is_trading_day")}, coordinates_only=True,
        )
        calendar = tables.get("calendar")
        if calendar is not None:
            calendar["is_trading_day"] = calendar["is_trading_day"].map(_query_boolean)
            rows = calendar.to_dict("records")
            sessions = set.intersection(*(
                open_calendar_days(calendar_witnesses(rows, market)) for market in {calendar_market(c) for c in targets}
            ))
            candidates = sorted((
                day for day in map(date.fromisoformat, sessions) if close_cutoff(day) <= request.cutoff
            ), reverse=True)
            # Probe the newest eligible session first. If it has no row for
            # every subject, keep looking across the entire remaining range.
            for batch in (candidates[:1], candidates[1:]):
                if not batch:
                    continue
                quotes, _ = _archive_tables(
                    store, index, read_targets, start, bounded, {"daily_bars": ("code", "date")},
                    coordinates_only=True, window_start=batch[-1], window_end=batch[0],
                )
                if (bars := quotes.get("daily_bars")) is None:
                    continue
                observed = bars.groupby("date").code.nunique()
                for day in batch:
                    if observed.get(day.isoformat()) == len(targets):
                        return day
        if start == date.min:
            break
        end = start - timedelta(days=1)
    return None


def _number(value):
    try:
        value = float(value)
    except (ValueError, TypeError):
        return None
    return value if isfinite(value) else None


def _quote_currency(code, product):
    # These native products document unadjusted A-share quotations. A B-share
    # symbol or another product needs its own quotation evidence.
    symbol, _, market = code.partition(".")
    if product in ("cn_a_daily", "ts_a_daily_day") and market in ("SH", "SZ", "BJ") and not (
        symbol.startswith(("900", "200"))
    ):
        return {"currency": "CNY", "unit": "元/股"}
    return {}


def _invalid_quote_field(row, field):
    value = _number(row.get(field))
    if value is None:
        return False
    if field in ("amount_cny", "volume_shares"):
        return value < 0
    if field not in _PRICE_FIELDS:
        return False
    low, high = _number(row.get("low_raw")), _number(row.get("high_raw"))
    if field == "close_raw":
        return value <= 0 or (low is not None and low > value) or (high is not None and value > high)
    return value <= 0 or (low is not None and high is not None and low > high)


def _amount_conflicts(candidates):
    # Source policy has already picked the eligible rows. Only compare their
    # own amount interpretations, without assigning one row another's proof.
    versions, unmatched = [], []
    for row in candidates:
        if proof := row.get("_amount_proof"):
            if not proof.get("matched", True) and not proof.get("_conflicts"):
                unmatched.append(proof)
            else:
                versions.append(proof)
        elif "amount_cny" in row:
            versions.append(dict(_row_quote(row, "amount_cny"), _workbench_fields=("code", "date", "amount_cny")))
    if unmatched:
        return unmatched
    resolved = _merge_live(versions, quote_field="amount_cny") or {}
    return [item for entries in resolved.get("_conflicts", {}).values() for item in entries]


def _quote_rows(tables, policy, fields):
    quotes = tables.get("daily_bars")
    if quotes is None or quotes.empty:
        return pd.DataFrame()
    if policy is not None and set(_BAR_FIELDS).issubset(quotes):
        quotes = _archive_query_primary_bars(quotes, pd.DataFrame(columns=("reason", "code")), policy, [])

    coordinates = ("code", "date", "product_id", "source_root", "snapshot_id", "available_at", "source_ref")
    optional = ("provider_pre_close",) if "close_raw" in fields else ()
    rows = []
    for (code, _), group in quotes.groupby(["code", "date"], sort=False):
        candidates = [
            {key: value for key, value in record.items() if pd.notna(value)}
            for record in group.to_dict("records")
        ]
        invalid = []
        for item in candidates:
            rejected = {field: item[field] for field in fields if _invalid_quote_field(item, field)}
            invalid.append(rejected)
            for field in rejected:
                del item[field]
            if "amount_cny" in rejected:
                item.pop("_amount_proof", None)
        # Keep one real row as the quote's origin. Equal copies can supply a
        # usable prior-close witness within that row's own permissions.
        chosen_index = max(range(len(candidates)), key=lambda index: (
            sum(_number(candidates[index].get(field)) is not None for field in fields),
            _number(candidates[index].get("provider_pre_close")) is not None,
            candidates[index]["available_at"],
        ))
        chosen = candidates[chosen_index]
        row = {key: chosen[key] for key in (*coordinates, *fields, *optional) if key in chosen}
        row["_workbench_fields"] = ("code", "date", *fields)
        if invalid[chosen_index]:
            row["invalid_quote_fields"] = invalid[chosen_index]
        conflicts = {}
        for field in fields:
            if len({value for item in candidates if (value := _number(item.get(field))) is not None}) > 1:
                conflicts[field] = [
                    dict({key: item[key] for key in coordinates if key in item}, value=item[field],
                         _workbench_fields=("code", "date", field))
                    for item in candidates if _number(item.get(field)) is not None
                ]
        if "amount_cny" not in conflicts and any("_amount_proof" in item for item in candidates):
            if amount_conflicts := _amount_conflicts(candidates):
                conflicts["amount_cny"] = amount_conflicts
        if conflicts:
            row["_conflicts"] = conflicts
        elif any(_number(row.get(field)) is None for field in fields):
            row["_workbench_row_state"] = "missing_value"
        currency = _quote_currency(code, row["product_id"])
        for field in _PRICE_FIELDS:
            if field in row:
                row.update({f"{field}_{key}": value for key, value in currency.items()})
        if (proof := chosen.get("_amount_proof")) and "amount_cny" not in conflicts:
            _apply_quote(row, "amount_cny", proof)
        elif "amount_cny" in row and currency.get("currency") == "CNY":
            row.update(amount_cny_currency="CNY", amount_cny_unit="元")
        rows.append(row)
    return pd.DataFrame(rows)


def _adjustment_window(quotes, calendar, code, start, end):
    """Only a proven preceding close dispenses with both adjustment witnesses."""
    sessions = open_calendar_days(calendar_witnesses(calendar, calendar_market(code)))
    expected = sorted(day for day in sessions if str(start) <= day <= str(end))
    if quotes.empty or sorted(quotes.date) != expected or "provider_pre_close" not in quotes:
        return start, end
    rows = quotes.sort_values("date").to_dict("records")
    needed = []
    for prior, current in zip(rows, rows[1:], strict=False):
        close = _number(prior.get("close_raw"))
        if close is None or _number(current.get("provider_pre_close")) != close:
            needed.extend((prior["date"], current["date"]))
    return (date.fromisoformat(needed[0]), date.fromisoformat(needed[-1])) if needed else None


class _ArchiveFacts(FactorFacts):
    def archive_continuous(self, request, code, rows):
        groups = defaultdict(list)
        for row in self.records("adjustment_factors", code):
            if (value := _number(row.get("adj_factor"))) is not None and value > 0:
                groups[row["date"]].append(row)
        factors = {
            day: dict(min(versions, key=lambda row: row["available_at"]),
                      _workbench_fields=("code", "date", "adj_factor"))
            for day, versions in groups.items()
            if len({_number(row["adj_factor"]) for row in versions}) == 1
        }
        comparable = []
        for index, row in enumerate(rows):
            close = positive(number(row, "close_raw"), "close_raw")
            quote = dict(row, close=close, close_derived_from="close_raw")
            prior_close = quote.pop("provider_pre_close", None)
            for raw, field in (("high_raw", "high"), ("low_raw", "low")):
                if raw in row:
                    quote[field] = row[raw]
                if entries := (row.get("_conflicts") or {}).get(raw):
                    quote["_conflicts"] = dict(quote["_conflicts"], **{field: entries})
            if index:
                previous = comparable[-1]
                if _number(prior_close) == previous["close"]:
                    quote.update(
                        provider_pre_close=prior_close,
                        previous_close_confirmed=True,
                        _workbench_fields=(*quote["_workbench_fields"], "provider_pre_close"),
                    )
                else:
                    before, current = factors.get(previous["date"]), factors.get(quote["date"])
                    require(
                        before and current and before["adj_factor"] == current["adj_factor"],
                        "close", "档案版本缺连续可比收盘价依据", subject=code, period=quote["date"],
                        evidence=[row],
                    )
                    quote["adjustment_basis"] = [before, current]
            comparable.append(quote)
        return comparable


def archive_factor_inputs(store, source, definition, request, label):
    """Load the native inputs required by the formula."""
    start = daily_storage_start(request, [])
    if start < request.trade_date or request.use_previous_session:
        start -= timedelta(days=31)
    tables, access, _ = _read_archive_inputs(
        store, source, start, request, factor_fields=definition.fields["daily_bars"],
    )
    for table, field in (("calendar", "is_trading_day"), ("security_status", "is_suspended")):
        if table in tables and not tables[table].empty:
            tables[table][field] = tables[table][field].map(_query_boolean)
    return _ArchiveFacts(tables, label, access=access)
