"""工作台只读的来源、身份与观察日选择。

本模块只做本地已发布资料的只读解析：按产品许可和窄范围查询比较候选发布，
确定观察对象、实际记录日与信息截止。它不调用生产读取或因子计算。
"""

from collections import defaultdict
from dataclasses import dataclass, replace
from datetime import date, datetime, time, timedelta
from functools import cache

from hetu_data.browse import IDENTITY_NAME_TABLES, BrowseSelection, identity_candidates
from hetu_data.library import (
    _asset_owner,
    _locked_asset,
    library_metadata,
    list_libraries,
    registered_assets,
)
from hetu_data.models import LibraryRef, SnapshotRef
from hetu_data.store import TABLE_SCHEMAS, SnapshotTamperedError

from .catalog import get_factor
from .core import CN, FactorRequest, close_cutoff, resolve_request
from .series import effective_session, session_request
from .sources import (
    MOMENTUM_PRICE_FACTORS,
    _daily_window_size,
    _fields,
    _native_records,
    _period_from_raw,
    _permitted_products,
    _proof_fields,
    _public_instant,
    _supplementary,
    _table_products,
    applicable_sector_proxies,
    calendar_market,
    calendar_witnesses,
    factor_assets,
    local_calendar_rows,
    product_scope,
    select_versions,
)

LocalSource = SnapshotRef | LibraryRef
PURPOSE = "factor_calculation"
SUGGESTION_LIMIT = 10
# 没有证券名录时，可以证明对象存在的业务事实表。
BUSINESS_IDENTITY_TABLES = ("daily_bars", "market_cap", "financial_reports", "corporate_actions", "index_bars")
_FIELD_LABELS = {
    "calendar": "交易日历",
    "daily_bars": "日线行情",
    "index_bars": "指数日线",
    "financial_reports": "财务报告",
    "close": "可比收盘价",
    "close_raw": "收盘价",
    "open_raw": "开盘价",
    "high_raw": "最高价",
    "low_raw": "最低价",
    "volume_shares": "成交量",
    "amount_cny": "成交额",
    "market_cap_cny": "总市值",
    "net_profit_ex": "扣非净利润",
    "memberships": "成员名单或覆盖范围",
    "corporate_actions": "分红送转等公司行动",
    "action_coverage": "公司行动的覆盖凭据",
    "event_coverage": "事项查询的覆盖凭据",
    "security_status": "开市、停牌等状态",
    "return_interval": "收益的起止日",
    "return_basis": "收益口径",
    "currency": "币种或换算凭据",
    "unit": "计量单位",
    "benchmark": "比较基准",
    "nav": "基金净值",
    "window": "统计窗口",
}


@dataclass(frozen=True)
class Selection:
    source: LocalSource | None
    day: date | None
    cutoff: datetime | None
    basis: tuple[dict, ...]
    gaps: tuple[dict, ...]


def published_sources(store, *, libraries=None) -> tuple[LocalSource, ...]:
    """当前数据根已发布的固定库与独立快照。"""
    if libraries is None:
        libraries = list_libraries(store, on_unreadable=lambda name, error: None)
    sources = [
        LibraryRef(summary["library_id"], store.root)
        for summary in libraries
    ]
    snapshots = store.root / "snapshots"
    if snapshots.is_dir():
        for child in sorted(snapshots.iterdir()):
            if child.name.startswith(".") or not (child / "manifest.json").is_file():
                continue
            sources.append(SnapshotRef(child.name, store.root))
    return tuple(sources)


def sources_with_factor_access(store, sources, *, cancelled):
    """Check possible research access using only current permissions and locked asset metadata."""
    @cache
    def owner_for(root, config_path):
        return _asset_owner(store, {"root": root, "config_path": config_path})

    def has_access(owner, manifest, tables):
        return any(_permitted_products(owner, manifest, table, PURPOSE) for table in tables)

    @cache
    def member_allowed(root, config_path, snapshot_id, digest, tables):
        owner = owner_for(root, config_path)
        _, _, manifest = _locked_asset(store, {
            "snapshot_id": snapshot_id, "manifest_sha256": digest,
        }, owner=owner)
        return has_access(owner, manifest, tables)

    allowed, unavailable = [], []
    for source in sources:
        if cancelled():
            break
        try:
            if isinstance(source, LibraryRef):
                readable = False
                for asset in registered_assets(store, source):
                    if cancelled():
                        break
                    if member_allowed(
                        asset["root"], asset.get("config_path"), asset["snapshot_id"], asset.get("manifest_sha256"),
                        tuple(asset["tables"]),
                    ):
                        readable = True
                        break
            else:
                manifest = store.load_manifest(source)
                tables = {row["table"] for row in manifest["table_files"]}
                readable = has_access(store, manifest, tables)
        except (OSError, ValueError, KeyError, SnapshotTamperedError):
            unavailable.append(source)
            continue
        if readable:
            allowed.append(source)
    return tuple(allowed), tuple(unavailable)


def _source_id(source):
    return getattr(source, "library_id", None) or getattr(source, "snapshot_id", "")


def _asset_stamp(owner, ref, manifest, table, product):
    stamps = [
        item.get("source", {}).get("published_at") or item.get("source", {}).get("obtained_at")
        for item in manifest.get("items", ())
        if item["product_id"] == product and item.get("table", table) == table
    ]
    return next((stamp for stamp in stamps if stamp), None)


def _publication_stamp(store, source):
    """库与快照统一为可比较的带时区时间；无法解析时返回 None。"""
    if isinstance(source, LibraryRef):
        return _public_instant(library_metadata(store, source).get("created_at"))
    manifest = store.load_manifest(source)
    stamps = [
        _public_instant(item.get("source", {}).get("obtained_at")) for item in manifest.get("items", ())
    ]
    return max((stamp for stamp in stamps if stamp is not None), default=None)


def input_field_label(field):
    return _FIELD_LABELS.get(field, field)


# ---------------------------------------------------------------------------
# 观察对象
# ---------------------------------------------------------------------------


def _identity_scopes(store, source, upper):
    scopes = []
    for table in IDENTITY_NAME_TABLES:
        for owner, ref, manifest in factor_assets(store, source, table):
            for product in sorted(_table_products(manifest, table)):
                scope = product_scope(
                    owner, ref, manifest, table=table, product_id=product, purpose=PURPOSE, subjects=(),
                    start=date.min, end=upper, fields=TABLE_SCHEMAS[table]["columns"],
                )
                scopes.append(
                    dict(scope, root=str(owner.root.resolve()), snapshot_id=ref.snapshot_id, table=table,
                         product_id=product)
                )
    return scopes


def _merge_registration(found, source, entry):
    item = found.setdefault(
        entry["code"],
        dict(code=entry["code"], name=None, market=None, exact=False, unique=False, name_restricted=False,
             status="confirmed", source=source, sources=[], registrations=[], basis=[]),
    )
    if source not in item["sources"]:
        item["sources"].append(source)
    item["registrations"].append(dict(entry, source=source))
    item["basis"].append(dict(entry["basis"], source=source))
    item["exact"] = item["exact"] or entry["exact"]
    if entry["market"] and not item["market"]:
        item["market"] = entry["market"]


def _settle_names(found, *, day):
    for item in found.values():
        named = [
            entry for entry in item["registrations"]
            if entry["name"] and not entry["name_restricted"]
        ]
        if named:
            latest = max(named, key=lambda entry: _public_instant(entry["public_at"]) or datetime.min.replace(
                tzinfo=close_cutoff(date.min).tzinfo
            ))
            item["name"] = latest["name"]
            item["name_restricted"] = False
            tables = {entry["table"] for entry in named}
            # 单日观察只证明该日；没有覆盖所选日期时名称待证。
            if day is None and tables == {"security_observations"}:
                item["status"] = "name_unproven"
            continue
        if any(entry["name_restricted"] for entry in item["registrations"]):
            item["name"] = "名称受限"
            item["name_restricted"] = True


def _business_identity(store, sources, needle, *, day, cutoff, found):
    """没有名录时，用同一发布、许可期间和截止内获准的业务事实确认规范代码。"""
    upper = day or (cutoff.date() if cutoff else date.max)
    for source in sources:
        for table in BUSINESS_IDENTITY_TABLES:
            columns = TABLE_SCHEMAS[table]["columns"]
            wanted = tuple(field for field in ("code", "date", "available_at") if field in columns)
            for owner, ref, manifest in factor_assets(store, source, table):
                for product in sorted(_table_products(manifest, table)):
                    scope = product_scope(
                        owner, ref, manifest, table=table, product_id=product, purpose=PURPOSE, subjects=(),
                        start=date.min, end=upper, fields=wanted,
                    )
                    if not scope["allowed"] or set(scope["fields"]) != set(wanted):
                        continue
                    if owner.product(product).get("fee_class") != "free":
                        continue
                    canonical = needle.upper() if needle.rsplit(".", 1)[-1] in ("sh", "sz", "bj") else None
                    frame = owner.read_range(
                        ref, table, codes=(canonical,) if canonical else (), start=scope["start"],
                        end=scope["end"], columns=wanted, product_id=product, all_codes=canonical is None,
                    )
                    stamp = _asset_stamp(owner, ref, manifest, table, product)
                    for row in frame.to_dict("records"):
                        code = str(row.get("code") or "")
                        if needle not in {code.casefold(), code.rsplit(".", 1)[0].casefold()}:
                            continue
                        if code in found:
                            continue
                        public_at = row.get("available_at") or stamp
                        moment = _public_instant(public_at)
                        if cutoff is not None and (moment is None or moment > cutoff):
                            continue
                        _merge_registration(
                            found, source,
                            dict(code=code, name=None, name_restricted=False,
                                 market=code.rsplit(".", 1)[-1], table=table, product_id=product,
                                 source_root=str(owner.root.resolve()), snapshot_id=ref.snapshot_id,
                                 exact=True, public_at=public_at,
                                 basis=dict(table=table, product_id=product, snapshot_id=ref.snapshot_id,
                                            source_root=str(owner.root.resolve()), public_at=public_at,
                                            valid_from=None, valid_to=None, date=row.get("date"),
                                            evidence_ref=None)),
                        )
                        found[code]["status"] = "business_fact"


def _granted_identity(store, sources, needle, found):
    """只有授权名单而没有任何身份登记或业务事实时，保持未确认。"""
    for source in sources:
        for table in (*IDENTITY_NAME_TABLES, *BUSINESS_IDENTITY_TABLES):
            for owner, ref, manifest in factor_assets(store, source, table):
                for product in sorted(_table_products(manifest, table)):
                    if owner.product(product).get("fee_class") != "paid":
                        continue
                    grant = owner._grant(product) or {}
                    for code in grant.get("codes", ()):
                        if needle not in {code.casefold(), code.rsplit(".", 1)[0].casefold()}:
                            continue
                        if code in found:
                            continue
                        _merge_registration(
                            found, source,
                            dict(code=code, name=None, name_restricted=False,
                                 market=code.rsplit(".", 1)[-1], table=table, product_id=product,
                                 source_root=str(owner.root.resolve()), snapshot_id=ref.snapshot_id,
                                 exact=True, public_at=None,
                                 basis=dict(table=table, product_id=product, snapshot_id=ref.snapshot_id,
                                            source_root=str(owner.root.resolve()), public_at=None,
                                            valid_from=grant.get("start"), valid_to=grant.get("end"),
                                            date=None, evidence_ref=None)),
                        )
                        found[code]["status"] = "unconfirmed"


def match_objects(store, sources, needle, *, day, cutoff):
    """在候选发布序列内按代码或名称找出观察对象。

    初查允许 day=None；此时在各发布已登记且获准的期间内查找，上限为 cutoff。
    每个候选返回规范代码、可见名称及市场、精确／模糊标记、源引用与可见依据；
    同一身份合并后判唯一，再限制显示的建议数。
    """
    if not isinstance(needle, str) or not needle.strip():
        return []
    upper = day or (cutoff.date() if cutoff is not None else date.max)
    found = {}
    for source in sources:
        scopes = _identity_scopes(store, source, upper)
        if not scopes:
            continue
        selection = BrowseSelection(source, PURPOSE, "object_lookup", (), (), date.min, upper)
        for entry in identity_candidates(
            store, selection, scopes=scopes, needle=needle, day=day, cutoff=cutoff
        ):
            _merge_registration(found, source, entry)
    if not found:
        _business_identity(store, sources, needle.strip().casefold(), day=day, cutoff=cutoff, found=found)
    _granted_identity(store, sources, needle.strip().casefold(), found)
    _settle_names(found, day=day)
    items = sorted(found.values(), key=lambda item: (not item["exact"], item["code"]))
    exact = [item for item in items if item["exact"]]
    for item in items:
        item["unique"] = item["exact"] and len(exact) == 1
    return [*exact, *[item for item in items if not item["exact"]][:SUGGESTION_LIMIT]]


# ---------------------------------------------------------------------------
# 来源与观察日
# ---------------------------------------------------------------------------


def _closed_days(store, source, upper, limit, subjects, *, closed_only=True, known=None):
    """各对象已证收盘交易日，以及截止前仍待证的日期。

    手选观察日的预告不需要等到收盘：closed_only=False 保留该截止前已知开市、
    但尚未收盘的观察日；实际能否取价仍由生产计算核对。
    """
    if known is None:
        known = local_calendar_rows(store, source, PURPOSE, date.min, limit, upper)
    per_subject, classified, conflicting = {}, set(), set()
    for code in subjects:
        witnesses = calendar_witnesses(known, calendar_market(code))
        days = set()
        for day, rows in witnesses.items():
            flags = {row.get("is_trading_day") for row in rows}
            if flags == {True}:
                days.add(day)
                classified.add(day)
            elif flags == {False}:
                classified.add(day)
            else:
                conflicting.add(day)
        per_subject[code] = days
    closed = {
        code: sorted(day for day in days if not closed_only or close_cutoff(date.fromisoformat(day)) <= upper)
        for code, days in per_subject.items()
    }
    latest = max((days[-1] for days in closed.values() if days), default=None)
    start = date.fromisoformat(latest) + timedelta(days=1) if latest else limit - timedelta(days=30)
    pending = set(conflicting)
    for offset in range((limit - start).days + 1) if start <= limit else ():
        candidate = (start + timedelta(days=offset)).isoformat()
        if candidate not in classified:
            pending.add(candidate)
    return closed, sorted(pending)


def sector_proxy_versions(store, source, definition):
    return _supplementary(store, source, definition, {"sector_proxies": ()}).get("sector_proxies", ())


def sector_proxy_at(rows, request, code):
    proxies = applicable_sector_proxies(
        select_versions(rows, request.cutoff, table="sector_proxies"), request, code
    )
    if len(proxies) == 1:
        proxy = proxies[0]
        if proxy.get("kind") in ("etf", "index") and proxy.get("symbol"):
            return proxy


def _rule(definition, dependencies):
    if "daily_bars" in dependencies:
        return "pair" if definition.factor_id.startswith("pair_") else "price"
    if "market_cap" in dependencies:
        return "valuation"
    return "announcement"


def _registers_proofs(owner, manifest):
    return bool(_permitted_products(owner, manifest, "knowledge_evidence", PURPOSE))


def _proof_stamps(owner, ref, manifest, table, fields, keys):
    """每个登记键的公开时点；未登记知识凭据时返回 None。"""
    if not _registers_proofs(owner, manifest) or not fields or not keys:
        return None
    stamps = defaultdict(list)
    for key, entries in _proof_fields(
        owner, ref, manifest, table, fields, purpose=PURPOSE, record_keys=keys
    ).items():
        for proof, _original in entries:
            moment = _public_instant(proof.published_at)
            if moment is not None:
                stamps[key].append(moment)
    return stamps


def _daily_rows(store, source, subjects, required, start, end):
    """窄范围读取获准行情行、字段值与各字段公开凭据时点。

    只读取产品字段许可内的列；未获准的所需字段不读，并登记缺口。
    """
    rows, values, proofs_at = {}, {}, {}
    restricted, denied, unregistered = [], [], []
    for owner, ref, manifest in factor_assets(store, source, "daily_bars"):
        products = sorted(_table_products(manifest, "daily_bars"))
        permitted_any, read_any = False, False
        for product in products:
            all_columns = TABLE_SCHEMAS["daily_bars"]["columns"]
            scope = product_scope(
                owner, ref, manifest, table="daily_bars", product_id=product, purpose=PURPOSE,
                subjects=subjects, start=start, end=end, fields=all_columns,
            )
            if not scope["allowed"] or not {"code", "date"} <= set(scope["fields"]):
                continue
            permitted_any = True
            columns = tuple(
                field for field in ("code", "date", *required) if field in scope["fields"]
            )
            for field in sorted(set(required) - set(columns)):
                denied.append(
                    dict(subject=", ".join(subjects), field=field, period=str(end), source=ref.snapshot_id,
                         product=product, reason="字段未获准用于本次因子计算")
                )
            frame = owner.read_range(
                ref, "daily_bars", codes=scope["subjects"], start=scope["start"], end=scope["end"],
                columns=columns, product_id=product,
            )
            if frame.empty:
                continue
            read_any = True
            value_fields = tuple(field for field in columns if field not in ("code", "date"))
            # 行存在依据看该行任一获准字段的公开凭据；字段值可证另行判断。
            proof_fields = tuple(
                field for field in TABLE_SCHEMAS["daily_bars"]["columns"]
                if field in scope["fields"] and field not in ("code", "date", "product_id", "source_ref")
            )
            keys = tuple(
                f"{row.code}|{row.date}|{field}"
                for row in frame.itertuples(index=False) for field in proof_fields
            )
            stamps = _proof_stamps(owner, ref, manifest, "daily_bars", proof_fields, keys)
            if stamps is None:
                continue
            for row in frame.to_dict("records"):
                key = (str(row["code"]), str(row["date"]))
                rows.setdefault(key, set()).add((str(owner.root.resolve()), ref.snapshot_id))
                for field in value_fields:
                    value = row.get(field)
                    if value is not None and value == value:
                        values.setdefault(key, {})[field] = value
                for field in proof_fields:
                    proofs_at.setdefault(key, {})[field] = tuple(
                        stamps.get(f"{key[0]}|{key[1]}|{field}", ())
                    )
        if products and not permitted_any:
            restricted.append(ref.snapshot_id)
        elif read_any and not _registers_proofs(owner, manifest):
            unregistered.append(ref.snapshot_id)
    return rows, values, proofs_at, restricted, denied, unregistered


def _index_rows(store, source, subjects, start, end):
    """Read the native quote and its registered price-index basis together."""
    rows = []
    for owner, ref, manifest in factor_assets(store, source, "index_bars"):
        for product in sorted(_table_products(manifest, "index_bars")):
            scope = product_scope(
                owner, ref, manifest, table="index_bars", product_id=product, purpose=PURPOSE,
                subjects=subjects, start=start, end=end, fields=TABLE_SCHEMAS["index_bars"]["columns"],
            )
            if not scope["allowed"] or not {"code", "date", "return_basis"} <= set(scope["fields"]):
                continue
            fields = tuple(field for field in ("close", "return_basis") if field in scope["fields"])
            columns = ("code", "date", "product_id", "source_ref", *fields)
            if "available_at" in scope["fields"]:
                columns = (*columns, "available_at")
            frame = owner.read_range(
                ref, "index_bars", codes=scope["subjects"], start=scope["start"], end=scope["end"],
                columns=columns, product_id=product,
            )
            keys = tuple(f"{row.code}|{row.date}|{field}" for row in frame.itertuples(index=False) for field in fields)
            if keys:
                proofs = _proof_fields(
                    owner, ref, manifest, "index_bars", fields, purpose=PURPOSE, record_keys=keys,
                )
                rows.extend(dict(row, source_root=str(owner.root.resolve()), snapshot_id=ref.snapshot_id)
                            for row in _native_records("index_bars", frame, fields, proofs,
                                                       owner=owner, products={product}))
    return rows


def _cap_rows(store, source, subjects, start, end):
    rows, values, proofs_at = {}, {}, {}
    restricted, denied, unregistered = [], [], []
    for owner, ref, manifest in factor_assets(store, source, "market_cap"):
        products = sorted(_table_products(manifest, "market_cap"))
        permitted_any, read_any = False, False
        for product in products:
            wanted = ("code", "date", "market_cap_cny", "available_at")
            scope = product_scope(
                owner, ref, manifest, table="market_cap", product_id=product, purpose=PURPOSE,
                subjects=subjects, start=start, end=end, fields=wanted,
            )
            if not scope["allowed"] or not {"code", "date"} <= set(scope["fields"]):
                continue
            permitted_any = True
            columns = tuple(field for field in wanted if field in scope["fields"])
            if "market_cap_cny" not in columns:
                denied.append(
                    dict(subject=", ".join(subjects), field="market_cap_cny", period=str(end),
                         source=ref.snapshot_id, product=product, reason="字段未获准用于本次因子计算")
                )
            frame = owner.read_range(
                ref, "market_cap", codes=scope["subjects"], start=scope["start"], end=scope["end"],
                columns=columns, product_id=product,
            )
            if frame.empty:
                continue
            read_any = True
            keys = tuple(f"{row.code}|{row.date}|market_cap_cny" for row in frame.itertuples(index=False))
            stamps = _proof_stamps(owner, ref, manifest, "market_cap", ("market_cap_cny",), keys)
            if stamps is None:
                continue
            for row in frame.to_dict("records"):
                key = (str(row["code"]), str(row["date"]))
                rows.setdefault(key, set()).add((str(owner.root.resolve()), ref.snapshot_id))
                value = row.get("market_cap_cny")
                if value is not None and value == value:
                    values.setdefault(key, {})["market_cap_cny"] = value
                proofs_at.setdefault(key, {})["market_cap_cny"] = tuple(
                    stamps.get(f"{key[0]}|{key[1]}|market_cap_cny", ())
                )
        if products and not permitted_any:
            restricted.append(ref.snapshot_id)
        elif read_any and not _registers_proofs(owner, manifest):
            unregistered.append(ref.snapshot_id)
    return rows, values, proofs_at, restricted, denied, unregistered


def _row_provable(proofs_at, key, cutoff):
    """该行在给定截止前是否有任一获准字段的公开凭据。"""
    return any(
        moment <= cutoff for stamps in proofs_at.get(key, {}).values() for moment in stamps
    )


def _field_provable(proofs_at, key, field, cutoff):
    return any(moment <= cutoff for moment in proofs_at.get(key, {}).get(field, ()))


def _report_basis(store, source, subjects, cutoff, supplements):
    """截至该日截止已公开的适用财报。"""
    latest = None
    for owner, ref, manifest in factor_assets(store, source, "financial_reports"):
        for product in sorted(_table_products(manifest, "financial_reports")):
            wanted = ("code", "report_period", "available_at")
            scope = product_scope(
                owner, ref, manifest, table="financial_reports", product_id=product, purpose=PURPOSE,
                subjects=subjects, start=date.min, end=date.max, fields=wanted,
            )
            if not scope["allowed"] or not {"code", "report_period"} <= set(scope["fields"]):
                continue
            columns = tuple(field for field in wanted if field in scope["fields"])
            frame = owner.read_range(
                ref, "financial_reports", codes=scope["subjects"], start=scope["start"], end=scope["end"],
                columns=columns, product_id=product,
            )
            if frame.empty:
                continue
            for row in frame.to_dict("records"):
                moment = _public_instant(row.get("available_at"))
                if moment is None or moment > cutoff:
                    continue
                period = _period_from_raw(row.get("report_period")) or str(row.get("report_period"))
                entry = dict(
                    kind="disclosure", subject=str(row["code"]), period=period,
                    published_at=str(row["available_at"]), snapshot_id=ref.snapshot_id,
                    source_root=str(owner.root.resolve()), product_id=product,
                )
                if latest is None or (entry["period"], moment) > (latest["period"], latest["_moment"]):
                    entry["_moment"] = moment
                    latest = entry
    for row in select_versions(supplements, cutoff, table="financial_reports"):
        if row.get("code") not in subjects:
            continue
        period = _period_from_raw(row.get("period") or row.get("report_period"))
        moment = _public_instant(row.get("available_at"))
        if period and moment and (latest is None or (period, moment) > (latest["period"], latest["_moment"])):
            latest = dict(
                kind="disclosure", subject=row["code"], period=period, _moment=moment,
                published_at=str(row["available_at"]), snapshot_id=row["snapshot_id"],
                source_root=row["source_root"], product_id=row["product_id"],
            )
    if latest:
        latest.pop("_moment", None)
    return latest


def _candidate(store, source, definition, query, dependencies, limit, upper, *, manual_day, cutoff_override,
               cutoff_time=None):
    subjects = tuple(query.subjects)
    proxy_rows = (
        [row for row in sector_proxy_versions(store, source, definition) if row.get("code") in subjects]
        if definition.factor_id in MOMENTUM_PRICE_FACTORS
        else []
    )
    quote_codes = tuple(dict.fromkeys((*subjects, *(row["symbol"] for row in proxy_rows if row.get("symbol")))))
    fixed_cutoff = cutoff_override or (close_cutoff(limit) if manual_day else None)

    def day_cutoff(target):
        """候选日自己的完整截止：手选时分与该日组合，未手选用该日 15:00，且不晚于当前时点。"""
        if fixed_cutoff is not None:
            return fixed_cutoff
        day = date.fromisoformat(target)
        moment = datetime.combine(day, cutoff_time, CN) if cutoff_time is not None else close_cutoff(day)
        return min(moment, upper)

    def proxy_for(code, target):
        if proxy_rows:
            return sector_proxy_at(
                proxy_rows, replace(query, trade_date=date.fromisoformat(target), cutoff=day_cutoff(target)), code
            )

    def quote_for(code, target):
        proxy = proxy_for(code, target)
        return proxy["symbol"] if proxy else code

    basis, gaps = [], []
    for code in subjects:
        basis.append(dict(kind="object", subject=code, market=calendar_market(code)))
    rule = _rule(definition, dependencies)
    requested_day = limit
    known = local_calendar_rows(store, source, PURPOSE, date.min, limit, upper)
    if manual_day and rule != "announcement":
        codes = (*subjects, benchmark) if (benchmark := query.parameters.get("benchmark")) else subjects
        markets = {calendar_market(quote_for(code, str(limit))) for code in codes}
        manual = replace(query, trade_date=limit, cutoff=upper)
        effective = effective_session(manual, {market: calendar_witnesses(known, market) for market in markets})
        if effective and effective < limit:
            limit = effective
            fixed_cutoff = upper = session_request(manual, limit).cutoff
            basis.append(dict(kind="effective_session", day=str(limit), clock=f"{upper:%H:%M}"))
            known = local_calendar_rows(store, source, PURPOSE, date.min, limit, upper)
    closed, pending = _closed_days(
        store, source, upper, limit, quote_codes, closed_only=not manual_day, known=known,
    )
    if pending:
        gaps.append(
            dict(subject=", ".join(subjects), field="calendar", period=pending[-1],
                 source=_source_id(source), reason=f"交易日历待证：{pending[0]} 至 {pending[-1]}（{len(pending)} 日）")
        )
    open_by_code = {code: set(sessions) for code, sessions in closed.items()}
    days = sorted(
        target for target in set().union(*open_by_code.values())
        if all(target in open_by_code[quote_for(code, target)] for code in subjects)
    )
    if not days:
        gaps.append(
            dict(subject=", ".join(subjects), field="calendar", period=str(limit), source=_source_id(source),
                 reason="所选发布没有已证收盘交易日", data_page=True)
        )
        return dict(source=source, day=None, fact_day=None, basis=tuple(basis), gaps=tuple(gaps),
                    members=frozenset(), stamp=_publication_stamp(store, source), value=None)
    window_start = date.fromisoformat(min(days[0], *(sessions[0] for sessions in closed.values() if sessions)))
    day, fact_day, members, value = None, None, frozenset(), None
    if rule in ("price", "pair"):
        required = tuple(
            field for field in dependencies["daily_bars"] if field in TABLE_SCHEMAS["daily_bars"]["columns"]
        ) or ("close_raw",)
        rows, values, proofs_at, restricted, denied, unregistered = _daily_rows(
            store, source, quote_codes, required, window_start, limit
        )
        if definition.factor_id in MOMENTUM_PRICE_FACTORS:
            by_date = defaultdict(list)
            for row in _index_rows(store, source, quote_codes, window_start, limit):
                by_date[row["date"]].append(row)
            for target, index_rows in by_date.items():
                for row in select_versions(index_rows, day_cutoff(target), table="index_bars"):
                    key = row["code"], target
                    if key in rows or row.get("return_basis") not in ("price", "price_return"):
                        continue
                    rows[key] = {(row["source_root"], row["snapshot_id"])}
                    stamp = _public_instant(row["available_at"])
                    proofs_at[key] = {"return_basis": (stamp,)}
                    if row.get("close") is not None:
                        values[key] = {"close_raw": row["close"]}
                        proofs_at[key]["close_raw"] = (stamp,)
        gaps.extend(denied)
        for snapshot_id in restricted:
            gaps.append(
                dict(subject=", ".join(subjects), field="daily_bars", period=str(limit), source=snapshot_id,
                     reason="所选资产的产品未获准用于本次因子计算")
            )
        for snapshot_id in unregistered:
            gaps.append(
                dict(subject=", ".join(subjects), field="knowledge_evidence", period=str(limit),
                     source=snapshot_id, reason="所选资产未登记知识凭据，行情行不能作为观察日依据")
            )
        granted = {field for field in required if not any(gap["field"] == field for gap in denied)}

        def usable(target):
            return all(
                key in rows and _row_provable(proofs_at, key, day_cutoff(target))
                for code in subjects
                for key in (quote_coordinate(code, target),)
            )

        def quote_coordinate(code, target):
            actual = quote_for(code, target)
            skip = query.parameters.get("skip", 0) if actual != code else 0
            if skip:
                history = [session for session in closed[actual] if session <= target]
                return actual, history[-skip - 1] if len(history) > skip else ""
            return actual, target

        if rule == "pair":
            previous = definition.factor_id == "pair_hedge_beta"
            count = _daily_window_size(query)
            for candidate in reversed(days):
                window = [item for item in days if item < candidate][-count:] if previous else [
                    item for item in days if item <= candidate
                ][-count:]
                if len(window) < count:
                    continue
                if all(
                    usable(item) and all(
                        field in values.get((code, item), {}) for code in subjects for field in granted
                    )
                    for item in window
                ):
                    day = fact_day = date.fromisoformat(candidate)
                    members = frozenset().union(*(rows[(code, item)] for code in subjects for item in window))
                    basis.append(dict(kind="record_day", subject=", ".join(subjects), day=candidate,
                                      window=window, previous=previous))
                    break
            if day is None:
                gaps.append(
                    dict(subject=", ".join(subjects), field="daily_bars", period=str(limit),
                         source=_source_id(source), reason="共同交易日训练窗口不足或缺可证行情行")
                )
        else:
            provable = [target for target in days if usable(target)]
            if provable:
                best = provable[-1]
                fact_day = day = date.fromisoformat(best)
                members = frozenset().union(*(rows[quote_coordinate(code, best)] for code in subjects))
                for code in subjects:
                    actual, quote_day = quote_coordinate(code, best)
                    basis.append(dict(kind="record_day", subject=actual, day=quote_day))
                    for field in granted:
                        valued = [
                            item for item in provable
                            if field in values.get(quote_coordinate(code, item), {})
                            and _field_provable(proofs_at, quote_coordinate(code, item), field, day_cutoff(item))
                        ]
                        if valued:
                            basis.append(dict(kind="field_latest", subject=code, field=field, day=valued[-1]))
                        if field not in values.get((actual, quote_day), {}):
                            gaps.append(
                                dict(subject=code, field=field, period=best, source=_source_id(source),
                                     reason=f"{best} 缺{input_field_label(field)}")
                            )
                        elif not _field_provable(proofs_at, (actual, quote_day), field, day_cutoff(best)):
                            gaps.append(
                                dict(subject=code, field=field, period=best, source=_source_id(source),
                                     reason=f"{best} {input_field_label(field)}缺可核对凭据")
                            )
                value = tuple(values.get(quote_coordinate(code, best), {}).get(field)
                              for code in subjects for field in sorted(granted))
            else:
                gaps.append(
                    dict(subject=", ".join(subjects), field="daily_bars", period=str(limit),
                         source=_source_id(source), reason="获准范围内没有该对象可证的行情行")
                )
        # 晚于观察日、但在该日自身截止前不可证的行不得推进观察日，也不披露其值与修订时间。
        for target in days:
            if fact_day is not None and target <= fact_day.isoformat():
                continue
            if any((code, target) in rows for code in subjects) and not usable(target):
                gaps.append(
                    dict(subject=", ".join(subjects), field="daily_bars", period=target,
                         source=_source_id(source),
                         reason=(
                             f"{target} 的行情行在 {day_cutoff(target).isoformat()} 前缺可核对的公开凭据，"
                             "未据此推进观察日"
                         ))
                )
    elif rule == "valuation":
        rows, values, proofs_at, restricted, denied, unregistered = _cap_rows(
            store, source, subjects, window_start, limit
        )
        supplements = _supplementary(store, source, definition, dependencies)
        by_date = defaultdict(list)
        for row in supplements.get("market_cap", ()):
            if row.get("code") in subjects and str(window_start) <= str(row.get("date")) <= str(limit):
                by_date[row["date"]].append(row)
        for target, cap_rows in by_date.items():
            for row in select_versions(cap_rows, day_cutoff(target), table="market_cap"):
                key = row["code"], target
                rows.setdefault(key, set()).add((row["source_root"], row["snapshot_id"]))
                proofs = proofs_at.setdefault(key, {})
                stamp = _public_instant(row["available_at"])
                proofs["market_cap_cny"] = (*proofs.get("market_cap_cny", ()), stamp)
                if row.get("market_cap_cny") is not None:
                    values.setdefault(key, {})["market_cap_cny"] = row["market_cap_cny"]
        gaps.extend(denied)
        for snapshot_id in restricted:
            gaps.append(
                dict(subject=", ".join(subjects), field="market_cap", period=str(limit), source=snapshot_id,
                     reason="所选资产的产品未获准用于本次因子计算")
            )
        for snapshot_id in unregistered:
            gaps.append(
                dict(subject=", ".join(subjects), field="knowledge_evidence", period=str(limit),
                     source=snapshot_id, reason="所选资产未登记知识凭据，市值行不能作为观察日依据")
            )
        provable = [
            target for target in days
            if all(
                (code, target) in rows and _row_provable(proofs_at, (code, target), day_cutoff(target))
                for code in subjects
            )
        ]
        if provable:
            best = provable[-1]
            fact_day = day = date.fromisoformat(best)
            members = frozenset().union(*(rows[(code, best)] for code in subjects))
            basis.append(dict(kind="record_day", subject=", ".join(subjects), day=best, table="market_cap"))
            for code in subjects:
                if "market_cap_cny" not in values.get((code, best), {}):
                    gaps.append(
                        dict(subject=code, field="market_cap_cny", period=best, source=_source_id(source),
                             reason=f"{best} 有市值行但分母缺项")
                    )
                elif not _field_provable(proofs_at, (code, best), "market_cap_cny", day_cutoff(best)):
                    gaps.append(
                        dict(subject=code, field="market_cap_cny", period=best, source=_source_id(source),
                             reason=f"{best} 总市值缺可核对凭据")
                    )
            value = tuple(values.get((code, best), {}).get("market_cap_cny") for code in subjects)
            target_day = best
        else:
            day = date.fromisoformat(days[-1])
            target_day = days[-1]
            basis.append(dict(kind="record_day", subject=", ".join(subjects), day=days[-1], table="calendar"))
            gaps.append(
                dict(subject=", ".join(subjects), field="market_cap_cny", period=days[-1],
                     source=_source_id(source), reason="获准范围内没有可证的市值行，分母缺项")
            )
        report_cutoff = day_cutoff(target_day)
        report = _report_basis(store, source, subjects, report_cutoff, supplements.get("financial_reports", ()))
        field = (
            "net_profit_ex"
            if "net_profit_ex" in dependencies.get("financial_reports", ())
            else "financial_reports"
        )
        if report:
            basis.append(report)
        else:
            gaps.append(
                dict(subject=", ".join(subjects), field=field, period=target_day, source=_source_id(source),
                     reason=f"截至 {report_cutoff.isoformat()} 没有已公开的适用财报")
            )
    else:
        fact_day = day = date.fromisoformat(days[-1])
        basis.append(dict(kind="record_day", subject=", ".join(subjects), day=days[-1], table="calendar"))

    if manual_day:
        day = requested_day
        if rule in ("price", "pair"):
            target = limit.isoformat()
            if not any(quote_coordinate(code, target) in rows for code in subjects):
                gaps.append(
                    dict(subject=", ".join(subjects), field="daily_bars", period=str(limit),
                         source=_source_id(source), reason=f"{limit} 缺获准行情行")
                )
        if rule == "valuation" and not any((code, limit.isoformat()) in rows for code in subjects):
            gaps.append(
                dict(subject=", ".join(subjects), field="market_cap_cny", period=str(limit),
                     source=_source_id(source), reason=f"{limit} 缺获准市值行")
            )
    return dict(source=source, day=day, fact_day=fact_day, basis=tuple(basis), gaps=tuple(gaps), members=members,
                stamp=_publication_stamp(store, source), value=value)


def _choose(candidates):
    usable = [item for item in candidates if item["fact_day"] is not None]
    gaps = [gap for item in candidates if item["fact_day"] is None for gap in item["gaps"]]
    if not usable:
        fallback = [item for item in candidates if item["day"] is not None]
        if fallback:
            chosen = max(fallback, key=lambda item: (
                max((entry["published_at"] for entry in item["basis"] if entry["kind"] == "disclosure"), default=""),
                isinstance(item["source"], LibraryRef),
                str(item["stamp"] or ""),
            ))
            return chosen, list(chosen["gaps"])
        if not gaps:
            gaps.append(dict(field="source", period="", reason="没有可用的本地发布", data_page=True))
        return None, gaps
    best = max(item["fact_day"] for item in usable)
    top = [item for item in usable if item["fact_day"] == best]
    if complete_valuation := [
        item for item in top if any(entry.get("table") == "market_cap" for entry in item["basis"])
        and any(entry["kind"] == "disclosure" for entry in item["basis"])
    ]:
        top = complete_valuation
    if len(top) > 1:
        # 同一事实、同一版本在库与成员中重复出现时用库。
        for library in [item for item in top if isinstance(item["source"], LibraryRef)]:
            for member in [item for item in top if not isinstance(item["source"], LibraryRef)]:
                if member["members"] and member["members"] == library["members"] and member in top:
                    top.remove(member)
    if len(top) > 1:
        stamps = [item["stamp"] for item in top]
        if all(stamp is not None for stamp in stamps) and len(set(stamps)) > 1:
            newest = max(stamps)
            top = [item for item in top if item["stamp"] == newest]
    if len(top) > 1 and len({item["value"] for item in top}) > 1:
        # 缺时点或同一时点而原件分歧足以影响读数时，不静默取任一。
        return None, [
            dict(
                subject="", field="daily_bars", period=best.isoformat(), conflict=True,
                sources=[item["source"] for item in top],
                reason="无法判定较新发布且原件分歧足以影响读数",
            )
        ]
    chosen = next((item for item in top if isinstance(item["source"], LibraryRef)), top[0])
    return chosen, list(chosen["gaps"])


def resolve_defaults(store, sources, factor_id, subjects, parameters, *, now, day=None, cutoff=None,
                    cutoff_time: time | None = None):
    """只读确定默认来源、观察日与信息截止。

    自动模式按各日自身截止核对行情或市值行的存在依据，取可证的最近已收盘交易日；
    手选观察日或完整截止优先。手选截止时分（cutoff_time）在自动选日时与每个候选日分别组合，
    不得把某一时刻套给所有候选日。now 须为带时区的北京时间。
    """
    if not isinstance(now, datetime) or now.utcoffset() is None:
        raise ValueError("now 须带时区")
    definition = get_factor(factor_id)
    upper = cutoff if cutoff is not None else (min(now, close_cutoff(day)) if day is not None else now)
    limit = day or upper.date()
    query = resolve_request(
        definition, FactorRequest(factor_id, tuple(subjects), limit, upper, dict(parameters or {}))
    )
    dependencies = _fields(definition, query)
    candidates = [
        _candidate(store, source, definition, query, dependencies, limit, upper,
                   manual_day=day is not None, cutoff_override=cutoff, cutoff_time=cutoff_time)
        for source in sources
    ]
    chosen, gaps = _choose(candidates)
    if chosen is None:
        return Selection(None, None, None, tuple(), tuple(gaps))
    final_cutoff = cutoff or min(
        datetime.combine(chosen["day"], cutoff_time, CN) if cutoff_time is not None
        else close_cutoff(chosen["day"]),
        upper,
    )
    # 按最终发布、观察日和截止复核一次；此时观察日固定。
    verified = _candidate(
        store, chosen["source"], definition, query, dependencies, chosen["day"], final_cutoff,
        manual_day=True, cutoff_override=final_cutoff, cutoff_time=cutoff_time,
    )
    # 首次比较时晚于观察日的缺口仍要标明，它们解释了观察日为何没有更晚。
    seen = {(gap.get("field"), gap.get("reason")) for gap in verified["gaps"]}
    later = [
        gap for gap in chosen["gaps"]
        if str(gap.get("period") or "") > chosen["day"].isoformat()
        and (gap.get("field"), gap.get("reason")) not in seen
    ]
    return Selection(
        chosen["source"], chosen["day"], final_cutoff, tuple(verified["basis"]),
        tuple([*verified["gaps"], *later]),
    )
