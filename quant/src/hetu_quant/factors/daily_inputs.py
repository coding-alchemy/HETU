"""Product-scoped daily publications for workbench factor calculations."""

from collections import defaultdict
from datetime import date, timedelta
from types import SimpleNamespace

import pandas as pd
from hetu_data.daily_read import permitted_fields, read_daily_facts, validate_ref
from hetu_data.daily_store import listed_tables, scan_rows
from hetu_data.library import _read_close_attestations
from hetu_data.store import TABLE_SCHEMAS

from .core import FactorFacts, daily_lookback_days
from .sources import (
    _business_day,
    _fields,
    _known,
    _native_records,
    _period_from_raw,
    _project_supplementary,
    _registered_supplementary_value,
    _registration_in_scope,
    _same_public_instant,
    _shape,
    _supplementary_fact,
    calendar_witnesses,
    daily_storage_start,
)

_REGISTERED_NATIVE = {"financial_reports", "market_cap"}
_SUPPLEMENTARY_PREFIX = "factor_input."


def _witness(row, field):
    return row["table"], row["day"], row["sequence"], row["ordinal"], field


def _registration_rights(store, row, purpose, operation):
    values = row["values"]
    parts = str(values.get("record_key", "")).split("|")
    if len(parts) != 3 or values.get("table_name") not in _REGISTERED_NATIVE:
        return set()
    code, coordinate, field = parts
    day = _business_day(coordinate, quarter=values["table_name"] == "financial_reports")
    if not day:
        return set()
    return permitted_fields(store, dict(row, values={field: None, **values, "code": code, "date": day}),
                            purpose, operation)


def _supplementary_key_in_scope(store, row, product, _permission):
    # The key locates the security. Business dates come from the authenticated original.
    values = row["values"]
    return _registration_in_scope(store, product["product_id"], values["table_name"], values["record_key"])


def _supplementary_rights(store, row, fields, purpose, operation):
    values = {field: None for field in fields} | row["values"]
    allowed = permitted_fields(store, dict(row, values=values), purpose, operation,
                               paid_scope=_supplementary_key_in_scope)
    return allowed.intersection(fields)


def _registrations(store, source, products, dependencies, subjects, cutoff):
    native, supplementary = defaultdict(list), []
    if not _REGISTERED_NATIVE.intersection(dependencies) or not any(
        row["table_name"] == "knowledge_evidence" for row in products
    ):
        return native, supplementary
    for row in scan_rows(store, source.sequence, "knowledge_evidence"):
        values = row["values"]
        table, parts = values.get("table_name") or "", str(values.get("record_key")).split("|", 2)
        if str(values.get("verified")).lower() not in {"true", "1"}:
            continue
        if table in _REGISTERED_NATIVE and table in dependencies and parts[0] in subjects:
            native[table].append(row)
        elif (len(parts) == 3 and table == f"{_SUPPLEMENTARY_PREFIX}{parts[0]}"
              and parts[0] in _REGISTERED_NATIVE and parts[0] in dependencies and parts[1] in subjects
              and values.get("evidence_ref") and values.get("sha256") and _known(values.get("published_at"), cutoff)):
            supplementary.append(row)
    return native, supplementary


def _registered_supplementary_rows(store, registrations, dependencies, purpose, operation):
    groups = defaultdict(list)
    for row in registrations:
        values = row["values"]
        table = values["table_name"].removeprefix(_SUPPLEMENTARY_PREFIX)
        fields = dependencies.get(table)
        candidates = (*fields, "code", "date", "source_ref") if fields and operation == "download" else fields
        if candidates and _supplementary_rights(store, row, candidates, purpose, operation):
            groups[values["evidence_ref"], values["sha256"]].append(row)
    for (name, digest), rows in groups.items():
        originals = _read_close_attestations(store, name, digest, record_versions={
            (row["values"]["record_key"], row["values"]["revision_id"]) for row in rows
        })
        for row in rows:
            proof = SimpleNamespace(**row["values"])
            table = proof.table_name.removeprefix(_SUPPLEMENTARY_PREFIX)
            for index, original in enumerate(originals.get((proof.record_key, proof.revision_id), ())):
                if not _same_public_instant(original.get("published_at"), proof.published_at):
                    continue
                raw = _registered_supplementary_value(store, table, proof, original)
                if raw is not None:
                    allowed = _supplementary_rights(store, row, raw.keys() | {"evidence_ref"}, purpose, operation)
                    yield table, row, index, proof, _project_supplementary(raw, allowed), allowed


def _registered_daily_rows(store, source, table, subjects, fields, request, purpose, registrations):
    """Match verified originals to separately authorized native report and valuation observations."""
    if not registrations:
        return []
    rights_by_key, native = defaultdict(set), []
    span = {"start": request.trade_date, "end": request.trade_date} if table == "market_cap" else {}
    coordinate_field = "report_period" if table == "financial_reports" else "date"
    identity = {"code", "available_at", coordinate_field}
    for row in scan_rows(store, source.sequence, table, codes=tuple(sorted(subjects)), **span):
        values = row["values"]
        allowed = permitted_fields(store, row, purpose, "read")
        if not identity <= allowed:
            continue
        coordinate = (
            _period_from_raw(values.get("report_period")) if table == "financial_reports" else values.get("date")
        )
        day = _business_day(coordinate, quarter=table == "financial_reports")
        if not day or day > str(request.trade_date) or not _known(values.get("available_at"), request.cutoff):
            continue
        approved = {name: values[name] for name in allowed if name in values}
        approved["product_id"] = values["product_id"]
        witnessed = {field: [_witness(row, name) for name in sorted(identity | {field})]
                     for field in fields if field in allowed}
        native.append(dict(approved, _daily_fields=witnessed))
        for field in witnessed:
            rights_by_key[f"{values['code']}|{coordinate}|{field}"].add(values["product_id"])

    grouped, proofs = defaultdict(list), defaultdict(list)
    for row in registrations:
        values = row["values"]
        key = values.get("record_key", "")
        if key not in rights_by_key or not _known(values.get("published_at"), request.cutoff):
            continue
        field = key.rsplit("|", 1)[-1]
        if field not in _registration_rights(store, row, purpose, "read"):
            continue
        if not values.get("evidence_ref") or not values.get("sha256"):
            continue
        grouped[values["evidence_ref"], values["sha256"]].append(row)
    for (name, digest), rows in grouped.items():
        versions = {(row["values"]["record_key"], row["values"]["revision_id"]) for row in rows}
        originals = _read_close_attestations(store, name, digest, record_versions=versions)
        for row in rows:
            values = row["values"]
            key = values["record_key"]
            proof = SimpleNamespace(**{field: values.get(field) for field in (
                "record_key", "revision_id", "supersedes", "published_at", "evidence_ref", "product_id",
            )})
            witness = _witness(row, key.rsplit("|", 1)[-1])
            for original in originals.get((key, proof.revision_id), ()):
                if (original.get("product_id") in rights_by_key[key] and "value" in original
                        and _same_public_instant(original.get("published_at"), proof.published_at)):
                    proofs[key].append((proof, dict(original, registration_product_id=proof.product_id,
                                                     _daily_witnesses=[witness])))
    if not proofs:
        return []
    frame = pd.DataFrame(native).reindex(columns=[*dict.fromkeys((
        *TABLE_SCHEMAS[table]["columns"], *fields, "_daily_fields",
    ))])
    return _native_records(table, frame, fields, proofs, owner=store, products=set(frame.product_id))


def describe_daily(source):
    return f"按日 {source.root_id} / {source.sequence}"


def preview_daily_scope(store, source, request, definition):
    """Check registered products; deciding exact samples requires an explicit run."""
    validate_ref(store, source)
    store = store.current_daily_permissions()
    tables = listed_tables(store, source.sequence)
    subjects = set(request.subjects)
    _, registrations = _registrations(store, source, tables, definition.fields, subjects, request.cutoff)
    supplementary = set()
    for row in registrations:
        table = row["values"]["table_name"].removeprefix(_SUPPLEMENTARY_PREFIX)
        if _supplementary_rights(store, row, definition.fields[table], definition.purpose, "read"):
            supplementary.add(table)
    scoped = {}
    for table, fields in definition.fields.items():
        if table in supplementary:
            scoped[table] = None
            continue
        schema = TABLE_SCHEMAS.get(table, {})
        needed = set(fields).union(schema.get("keys", ())) - {"available_at"}
        if table == "calendar":
            needed.update(("date", "is_trading_day"))
        candidates = [item["product_id"] for item in tables if item["table_name"] == table]
        if not candidates:
            scoped[table] = "该固定发布缺所需产品登记"
            continue
        permitted = False
        for product_id in candidates:
            product = store.config["products"].get(product_id) or {}
            grant = store._grant(product_id) if product.get("fee_class") == "paid" else None
            values = {name: None for name in needed} | {"product_id": product_id, "date": str(request.trade_date)}
            if "code" in needed:
                codes = subjects & set((grant or {}).get("codes", ())) if grant else subjects
                if grant:
                    codes = {code for code in codes if code.rsplit(".", 1)[-1] in grant.get("markets", ())}
                values["code"] = next(iter(codes), None)
            rights = permitted_fields(store, {"table": table, "values": values}, definition.purpose, "read")
            permitted |= bool(rights) and needed <= rights
        scoped[table] = None if permitted else "产品、用途或字段当前未获准"
    return scoped


class DailyFactorFacts(FactorFacts):
    def __init__(self, tables, source, gaps, historical):
        super().__init__(tables, source, gaps=gaps)
        bars = self.tables.get("daily_bars", pd.DataFrame())
        self._quotes = {key: group for key, group in bars.groupby("code")} if "code" in bars else {}
        self._calendars = {}
        self.historical = historical

    def records(self, name, subject=None):
        if name != "daily_bars" or subject is None:
            return super().records(name, subject)
        frame = self._quotes.get(subject)
        return [] if frame is None else frame.astype(object).where(frame.notna(), None).to_dict("records")

    def market_calendar(self, market, calendar_id, through):
        key = market, calendar_id, through
        if key not in self._calendars:
            rows = (row for row in self.records("calendar") if row.get("date") and row["date"] <= through)
            self._calendars[key] = calendar_witnesses(rows, market, calendar_id=calendar_id)
        return self._calendars[key]


def daily_calendar_rows(store, source, purpose, request, *, start=date.min, products=None):
    if products is None:
        products = listed_tables(store, source.sequence)
    return [
        row for product in products if product["table_name"] == "calendar"
        for row in read_daily_facts(
            store, source, "calendar", codes=(), start=start, end=request.trade_date, product_id=product["product_id"],
            columns=("date", "is_trading_day", "product_id"), purpose=purpose,
            as_of=request.cutoff, attest=True,
        )["attested_records"] if row.get("date") and "is_trading_day" in row
    ]


def daily_factor_inputs(store, source, definition, request):
    """Read declared native inputs at the identical fixed reference and public cutoff."""
    from .cross_section import component_requests

    label = {"nature": "本地按日发布", "id": describe_daily(source)}
    dependencies = _fields(definition, request)
    requests = [request, *(child for _, child in component_requests(request).values())]
    stop = request.trade_date
    start = stop - timedelta(days=max(daily_lookback_days(item) for item in requests))
    table_products = listed_tables(store, source.sequence)
    if {"daily_bars", "index_bars"} & dependencies.keys() or {"market_cap", "calendar"} <= dependencies.keys():
        calendars = daily_calendar_rows(
            store, source, definition.purpose, request, start=start, products=table_products,
        )
        start = min(daily_storage_start(item, calendars) for item in requests)
        tables = {"calendar": pd.DataFrame([
            row for row in calendars if request.use_previous_session or row["date"] >= str(start)
        ])}
    else:
        tables = {}
    if "daily_bars" in dependencies and request.factor_id != "traded_amount":
        dependencies.setdefault("index_bars", ("close", "return_basis"))

    subjects = set(request.subjects)
    for item in requests:
        subjects.update(str(value) for key in ("benchmark", "market", "group", "exposure_benchmark")
                        if (value := item.parameters.get(key)))
    registrations, supplemental_rows = _registrations(
        store, source, table_products, dependencies, subjects, request.cutoff,
    )
    permissions = store.current_daily_permissions() if registrations or supplemental_rows else store
    supplementary = defaultdict(list)
    for table, row, index, proof, raw, _ in _registered_supplementary_rows(
        permissions, supplemental_rows, dependencies, definition.purpose, "read",
    ):
        fact = _supplementary_fact(raw, proof, store, str(source.sequence))
        # A single registry key and revision can match multiple originals in the same attachment.
        fact["_daily_witnesses"] = [_witness(row, (index, field)) for field in (None, *fact["_workbench_fields"])]
        supplementary[table].append(fact)
    for table, fields in dependencies.items():
        schema = TABLE_SCHEMAS.get(table)
        if schema is None or table in tables:
            continue
        supplemental = supplementary.get(table, [])
        if not any(row["table_name"] == table for row in table_products):
            if supplemental:
                tables[table] = _shape(supplemental, table, request)
            continue
        if table == "financial_reports" or table in registrations:
            native = _registered_daily_rows(permissions, source, table, subjects, fields, request,
                                            definition.purpose, registrations.get(table, ()))
            tables[table] = _shape([*supplemental, *native], table, request)
            continue
        columns = tuple(dict.fromkeys((*schema["keys"], *fields, "product_id")))
        if not fields or table not in {"daily_bars", "index_bars"}:
            columns = tuple(dict.fromkeys((*columns, *schema["columns"])))
        if table == "daily_bars" and "close_raw" in fields:
            columns = tuple(dict.fromkeys((*columns, "close_price_return")))
        short = table in {"daily_bars", "calendar", "index_bars", "security_status", "market_cap"}
        values = read_daily_facts(
            store, source, table, codes=tuple(sorted(subjects)) if "code" in schema["columns"] else (),
            start=start if short else date.min, end=stop, columns=columns, purpose=definition.purpose,
            as_of=request.cutoff, attest=True, declared_extras=fields,
        )["attested_records"]
        if table == "daily_bars":
            for row in values:
                if "close_price_return" in row and row.get("close_price_return") is not None:
                    row["close"] = row["close_price_return"]
                    row["field_evidence"]["close"] = {
                        **row["field_evidence"]["close_price_return"], "registered_field": "close_price_return",
                    }
        tables[table] = (
            _shape([*supplemental, *values], table, request) if supplemental else pd.DataFrame(values)
        )

    def historical(table, earlier, code):
        if earlier.cutoff == request.cutoff and earlier.trade_date == request.trade_date:
            return facts.records(table, code)
        return daily_factor_inputs(store, source, definition, earlier).records(table, code)

    facts = DailyFactorFacts(tables, label, [], historical)
    return facts


def _evidence_nodes(value):
    if isinstance(value, dict):
        if value.get("_daily_table") or value.get("_daily_witnesses"):
            yield value
        for item in value.values():
            yield from _evidence_nodes(item)
    elif isinstance(value, (tuple, list)):
        for item in value:
            yield from _evidence_nodes(item)


def _make_access_cache(store, trial, rows, operation):
    validate_ref(store, trial.source)
    store = store.current_daily_permissions()
    bounds, codes, supplementary = {}, set(), []
    witnessed = set()
    for node in _evidence_nodes(rows):
        for table, day, sequence, ordinal, field in node.get("_daily_witnesses", ()):
            bounds.setdefault(table, set()).add(day)
            if isinstance(field, (tuple, list)):
                witnessed.add((table, day, sequence, ordinal))
        if "_daily_table" not in node:
            continue
        table = node["_daily_table"]
        if table == "daily_bars" and node.get("code"):
            codes.add(node["code"])
        for field in node["field_evidence"].values():
            bounds.setdefault(table, set()).update(row["day"] for row in field["members"])
    checked = defaultdict(set)
    for table, days in bounds.items():
        dated = sorted(day for day in days if day)
        own_codes = tuple(codes) if table == "daily_bars" else ()
        window = {"start": dated[0], "end": dated[-1]} if dated else {}
        for row in scan_rows(store, trial.source.sequence, table, codes=own_codes, **window):
            address = table, row["day"], row["sequence"], row["ordinal"]
            registered = row["values"].get("table_name") or ""
            if table == "knowledge_evidence" and registered.startswith(_SUPPLEMENTARY_PREFIX):
                if address in witnessed:
                    supplementary.append(row)
                continue
            scope = _registration_rights if table == "knowledge_evidence" else permitted_fields
            checked[address] = scope(store, row, trial.purpose, operation)
    if supplementary:
        from .catalog import get_factor

        dependencies = _fields(get_factor(trial.factor_id), trial.request)
        for _, row, index, _, _, allowed in _registered_supplementary_rows(
            store, supplementary, dependencies, trial.purpose, operation,
        ):
            address = row["table"], row["day"], row["sequence"], row["ordinal"]
            if allowed:
                checked[address].add((index, None))
                checked[address].update((index, field) for field in allowed)
    return checked


def project_trial(store, trial, result, *, row_index, gap_index, operation, summary_only=False):
    """Recheck exact original witnesses without re-running the formula."""
    inputs = [result.rows, result.gaps]
    for values, index in ((result.rows, row_index), (result.gaps, gap_index)):
        if index is not None:
            if type(index) is not int or not 0 <= index < len(values):
                raise ValueError("证据位置超出此次试算")
            inputs = [values[index]]
    access = _make_access_cache(store, trial, inputs, "download" if operation == "download" else "read")
    withheld_input = False

    def project(value, withheld=()):
        nonlocal withheld_input
        if isinstance(value, dict):
            hidden, references = {"_daily_witnesses"}, set(withheld)
            for table, day, sequence, ordinal, field in value.get("_daily_witnesses", ()):
                rights = access.get((table, day, sequence, ordinal), ())
                if isinstance(field, list):
                    field = tuple(field)
                if field not in rights:
                    if operation != "download" or not rights or (isinstance(field, tuple) and field[1] is None):
                        raise PermissionError
                    denied = field[1] if isinstance(field, tuple) else field
                    hidden.update((denied, f"{denied}_unit", f"{denied}_currency",
                                   "value", "observed_value", "unit", "currency", "matched"))
                    withheld_input = True
                if isinstance(field, tuple):
                    original_index = field[0]
                    if (original_index, "source_ref") not in rights:
                        references.update(("source_ref", "observed_source_ref"))
                    if (original_index, "evidence_ref") not in rights:
                        references.update(("evidence_ref", "revision_evidence_ref"))
                elif table != "knowledge_evidence" and "source_ref" not in rights:
                    hidden.update(("source_ref", "observed_source_ref"))
            if table := value.get("_daily_table"):
                evidence = {}
                for field, entry in value["field_evidence"].items():
                    confirmed, has_rights = [], False
                    registered = entry.get("registered_field", field)
                    needed = {registered, *(f"{registered}_{key}" for key in ("unit", "currency")
                                            if entry.get(key) is not None)}
                    for member, origin in zip(entry["members"], entry["sources"], strict=True):
                        coordinate = (table, member["day"], member["sequence"], member["ordinal"])
                        rights = access.get(coordinate)
                        has_rights = has_rights or bool(rights)
                        if rights is not None and needed <= rights:
                            if summary_only:
                                confirmed.append(True)
                                break
                            withheld = set()
                            if "source_ref" not in rights:
                                withheld.update(("source_ref", "original"))
                            if not {"available_at", "published_at"}.intersection(rights):
                                withheld.add("published_at")
                            if operation == "download":
                                withheld.update(key for key in ("code", "from_code") if key not in rights)
                                withheld.update(set(origin) - {"product_id", "field"} - rights
                                                if not {"code", "date"} <= rights and "source_ref" not in rights
                                                else ())
                            confirmed.append({key: val for key, val in origin.items() if key not in withheld})
                    if not confirmed:
                        if operation != "download" or not has_rights:
                            raise PermissionError
                        hidden.update((field, f"{field}_unit", f"{field}_currency"))
                        withheld_input = True
                        continue
                    if not summary_only:
                        evidence[field] = {k: v for k, v in entry.items() if k != "members"} | {"sources": confirmed}
                calendar = project(value["_workbench_calendar"]) if "_workbench_calendar" in value else None
                if summary_only:
                    return {"date": value["date"]} if "date" in value else {}
                projected = {k: v for k, v in value.items() if k not in
                             ("_daily_table", "field_evidence", "_workbench_calendar") and k not in hidden}
                if operation == "download" and not any(
                    source.get("source_ref") == projected.get("source_ref")
                    for entry in evidence.values() for source in entry["sources"]
                ):
                    projected.pop("source_ref", None)
                if calendar is not None:
                    projected["_workbench_calendar"] = calendar
                return {**projected, "field_evidence": evidence}
            hidden.update(references)
            return {key: project(item, references) for key, item in value.items() if key not in hidden}
        if isinstance(value, (list, tuple)):
            return [project(item, withheld) for item in value]
        return value

    def item(values, index, field):
        try:
            projected = project(values[index])
            if operation == "download" and withheld_input:
                for key in ("value", "unit", "components"):
                    projected.pop(key, None)
                if not any(projected.get("inputs", ())):
                    return None
            return dict(projected, **{field: index})
        except PermissionError:
            return None

    if row_index is not None or gap_index is not None:
        projected = item(result.rows, row_index, "row_index") if row_index is not None else (
            None if operation == "download" else item(result.gaps, gap_index, "gap_index")
        )
        return {"permitted": projected is not None, "item": projected,
                "reason": "" if projected else "当前许可不足，证据已遮蔽"}
    rows = [row for i in range(len(result.rows)) if (row := item(result.rows, i, "row_index")) is not None]
    gaps = [gap for i in range(len(result.gaps)) if (gap := item(result.gaps, i, "gap_index")) is not None]
    if len(rows) != len(result.rows) or len(gaps) != len(result.gaps):
        gaps.append({"field": "许可", "reason": "当前许可不足，相关读数或证据已遮蔽"})
    return {
        "status": "partial" if rows and gaps else "available" if rows else "unavailable",
        "rows": rows, "gaps": gaps, "source": result.source, "factor_id": result.factor_id,
        "trade_date": result.trade_date, "cutoff": result.cutoff, "subjects": result.subjects,
        "parameters": result.parameters,
    }
