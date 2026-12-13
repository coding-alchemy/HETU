"""Original synthetic facts shared by the factor library's offline tests."""

import hashlib
import json

import pandas as pd

from backtest_cases import build_case_store
from hetu_quant.factors import TeachingSource
from hetu_quant.factors.sources import teaching_document


def local_volume_source(path, *, missing=None, late=False, deny=False, code=None, amount_unit="CNY", bars_from=None,
                        calendar_omit=(), close_by_date=None, amount_by_date=None, amount_evidence=(),
                        source_metadata=None, request=None, daily_product="factor_daily"):
    raw = teaching_document(TeachingSource("up_amount_share_60d"))["tables"]
    if code:
        for table in ("daily_bars", "action_coverage"):
            for row in raw[table]:
                row["code"] = code
    facts, proofs, originals = [], [], []
    for row in raw["action_coverage"]:
        coordinate = f"{row['start']}|{row['end']}"
        key = f"action_coverage|{row['code']}|{coordinate}"
        published = row["available_at"]
        proofs.append(
            dict(
                table_name="factor_input.action_coverage",
                record_key=key,
                revision_id="original",
                supersedes="",
                published_at=published,
                evidence_ref="factor-original.json",
                verified=True,
            )
        )
        originals.append(
            dict(
                product_id="factor_proofs",
                record_key=key,
                revision_id="original",
                published_at=published,
                value=dict(row, coordinate=coordinate),
            )
        )
    for record in raw["daily_bars"]:
        if bars_from is not None and record["date"] < bars_from:
            continue
        code, day, close = record["code"], record["date"], record["close_raw"]
        close = (close_by_date or {}).get(day, close)
        bar = dict(
            code=code,
            date=day,
            open_raw=close,
            high_raw=close,
            low_raw=close,
            close_raw=close,
            amount_cny=(amount_by_date or {}).get(day, record["amount_cny"]),
            volume_shares=100,
        )
        facts.append(bar)
        for field in ("close_raw", "amount_cny"):
            last_amount = record is raw["daily_bars"][-1] and field == "amount_cny"
            if missing == "amount_cny" and field == missing:
                continue
            key = f"{code}|{day}|{field}"
            published = record["available_at"]
            if last_amount and missing == "late":
                published = f"{day}T18:00:00+08:00"
            if last_amount and missing == "date-only":
                published = day
            item = dict(
                table_name="daily_bars",
                record_key=key,
                revision_id="original",
                supersedes="",
                published_at=published,
                evidence_ref="factor-original.json",
                verified=True,
            )
            proofs.append(item)
            originals.append(
                dict(
                    product_id=daily_product,
                    record_key=key,
                    revision_id="original",
                    published_at=published,
                    value=bar[field],
                    unit=amount_unit if field == "amount_cny" else "CNY",
                )
            )
            if last_amount and amount_evidence:
                original = originals[-1]
                original.update(amount_evidence[0])
                for index, evidence in enumerate(amount_evidence[1:], 1):
                    revision = f"independent-{index}"
                    proofs.append(dict(item, revision_id=revision))
                    originals.append(dict(original | evidence, revision_id=revision))
            if late and last_amount:
                # The future revision is attested but has not replaced the matching raw observation.
                published = f"{day}T18:00:00+08:00"
                proofs.append(dict(item, revision_id="late", supersedes="original", published_at=published))
                originals.append(dict(originals[-1], revision_id="late", published_at=published, value=1))
    if late:
        facts.append(dict(facts[-1], date="2024-04-02", close_raw=1000))
    evidence = json.dumps(dict(records=originals)).encode()
    for proof in proofs:
        proof["sha256"] = hashlib.sha256(evidence).hexdigest()
    csvs = {
        "daily_bars": pd.DataFrame(facts).to_csv(index=False),
        "calendar": pd.DataFrame([r for r in raw["calendar"] if r["date"] not in calendar_omit])[
            ["date", "is_trading_day"]
        ].to_csv(index=False),
        "knowledge_evidence": pd.DataFrame(proofs).to_csv(index=False),
    }
    products = {
        "daily_bars": (daily_product, "daily"),
        "calendar": ("factor_calendar", "calendar"),
        "knowledge_evidence": ("factor_proofs", "catalog"),
    }
    case = dict(
        csvs=csvs,
        table_products=products,
        obtained_at="2024-04-03T18:00:00+08:00",
        root_config=True,
        permissions={name: {"allowed_uses": ["daily_archive" if deny else "factor_calculation"]} for name in products},
        source_metadata=(
            {"calendar": {"published_at": "2023-10-01T09:00:00+08:00"}}
            if source_metadata is None
            else source_metadata
        ),
    )
    if request is not None:
        case["request"] = request
    store, ref = build_case_store(path, case)
    (store.root / "evidence" / "factor-original.json").write_bytes(evidence)
    return store, ref


def run_formula_case(tmp_path, factor_evidence_root, node, factor_id, expected, mutation):
    """Exercise registered teaching facts through the public entry and retain both attempts."""
    from datetime import date

    import pytest

    from factor_assertions import checked
    from hetu_quant.factors import FactorRequest, close_cutoff, compute_factor
    from hetu_quant.factors.catalog import get_factor

    definition = get_factor(factor_id)
    source = TeachingSource(definition.example_id)
    document = teaching_document(source)
    day = date.fromisoformat(document["trade_date"])
    query = FactorRequest(factor_id, tuple(document["subjects"]), day, close_cutoff(day), {})
    with checked(factor_evidence_root, node, factor_id, "positive", expected) as actual:
        result = compute_factor(None, source, query)
        assert result.rows, result.gaps
        for row in result.rows:
            assert row["inputs"]
            assert row["components"]
        values = [row["value"] for row in result.rows]
        actual["value"] = values if isinstance(expected, list) else values[0]
        alternate = json.loads(json.dumps(document))
        for table, versions in alternate["tables"].items():
            if table != "calendar" and versions:
                future = dict(
                    versions[-1],
                    available_at="2099-01-01T18:00:00+08:00",
                    revision_id="future",
                    supersedes=versions[-1].get("revision_id", "original"),
                )
                for key, value in future.items():
                    if type(value) in (int, float):
                        future[key] = value * 2 + 7
                versions.append(future)
        file = tmp_path / f"{source.case_id}.json"
        file.write_text(json.dumps(alternate))
        later = compute_factor(None, TeachingSource(source.case_id, tmp_path), query)
        assert result.rows == later.rows
        assert result.gaps == later.gaps
        actual["future_facts_unchanged"] = True
        if isinstance(expected, (int, float, list)):
            assert actual["value"] == pytest.approx(expected)
        else:
            assert actual["value"] == expected
    table, column = mutation
    if column is None:
        document["tables"][table] = []
    else:
        for row in document["tables"][table]:
            row.pop(column, None)
    (tmp_path / f"{source.case_id}.json").write_text(json.dumps(document))
    with checked(factor_evidence_root, node, factor_id, "boundary", "missing or limited") as actual:
        result = compute_factor(None, TeachingSource(source.case_id, tmp_path), query)
        actual.update(status=result.status, gaps=result.gaps)
        assert result.status in ("partial", "unavailable")
        assert result.gaps and all(gap["field"] and gap["period"] and gap["reason"] for gap in result.gaps)


def local_fact_source(path, tables, *, allowed=True, native_actions=(), native_action_rows=None,
                      registration_times=None):
    """Import permitted, independently attested synthetic local facts via the archive manifest."""
    proofs, originals = [], []
    for table, rows in tables.items():
        if table == "calendar":
            continue
        for index, row in enumerate(rows):
            coordinate = row.get("coordinate", str(index))
            key = f"{table}|{row['code']}|{coordinate}"
            stamp = row["available_at"]
            revision = row.get("revision_id", "original")
            proofs.append(
                dict(
                    table_name=f"factor_input.{table}",
                    record_key=key,
                    revision_id=revision,
                    supersedes=row.get("supersedes", ""),
                    published_at=(registration_times or {}).get((table, coordinate), stamp),
                    evidence_ref="factor-fields.json",
                    verified=True,
                )
            )
            originals.append(
                dict(
                    product_id="factor_input",
                    record_key=key,
                    revision_id=revision,
                    published_at=stamp,
                    value=dict(row, coordinate=coordinate, source_ref=row.get("source_ref", f"离线合成 {table}")),
                )
            )
    for row in native_actions:
        stamp = row["available_at"]
        for field in ("d", "same_share_basis"):
            key = f"{row['code']}|{row['ex_date']}|{field}"
            revision = row.get("revision_id", row["coordinate"])
            proofs.append(dict(table_name="corporate_actions", record_key=key, revision_id=revision,
                               supersedes=row.get("supersedes", ""),
                               published_at=row.get("registered_at", stamp),
                               evidence_ref="factor-fields.json", verified=True))
            originals.append(dict(
                product_id="factor_actions", record_key=key, revision_id=revision, published_at=stamp,
                value=row[field], source_ref="raw/factor_actions/corporate_actions.csv",
                announcement_ref=row.get("source_ref"), coordinate=row["coordinate"],
                **row.get("field_evidence", {}).get(field, {}),
            ))
    evidence = json.dumps(dict(records=originals), ensure_ascii=False).encode()
    for row in proofs:
        row["sha256"] = hashlib.sha256(evidence).hexdigest()
    case = dict(
        csvs={"knowledge_evidence": pd.DataFrame(proofs).drop_duplicates().to_csv(index=False)},
        table_products={"knowledge_evidence": ("factor_input", "catalog")},
        obtained_at="2024-03-01T18:00:00+08:00",
        root_config=True,
        permissions={"knowledge_evidence": {"allowed_uses": ["factor_calculation" if allowed else "daily_archive"]}},
        source_metadata={"knowledge_evidence": {"data_nature": "离线合成测试快照"}},
    )
    if calendar := tables.get("calendar"):
        case["csvs"]["calendar"] = pd.DataFrame(calendar)[["date", "is_trading_day"]].to_csv(index=False)
        case["table_products"]["calendar"] = ("factor_calendar", "calendar")
        case["permissions"]["calendar"] = {"allowed_uses": ["factor_calculation"]}
        case["source_metadata"]["calendar"] = {"published_at": max(row["available_at"] for row in calendar)}
    if native_actions:
        columns = ["code", "ex_date", "action_type", "d", "same_share_basis", "available_at"]
        observed = native_actions if native_action_rows is None else native_action_rows
        case["csvs"]["corporate_actions"] = pd.DataFrame(observed)[columns].drop_duplicates().to_csv(index=False)
        case["table_products"]["corporate_actions"] = ("factor_actions", "actions")
        case["permissions"]["corporate_actions"] = {"allowed_uses": ["factor_calculation"]}
    store, ref = build_case_store(path, case)
    (store.root / "evidence" / "factor-fields.json").write_bytes(evidence)
    return store, ref


def native_dividend_correction(path, *, observed_at, registered_at=None, cycle_value=None):
    _, doc, query = example_query("dividend_yield")
    tables = doc["tables"]
    august, october, *remaining = tables["corporate_actions"]
    tables["corporate_actions"] = [august, *remaining]
    october.update(action_type="cash_dividend", coordinate="row1", source_ref="october.pdf", revision_id="v1",
                   field_evidence={"d": {"unit": "元/股", "currency": "CNY"}})
    corrected = dict(october, d=.4, revision_id="v2", supersedes="v1", available_at="2024-01-31T18:00:00+08:00")
    if cycle_value is not None:
        october["supersedes"] = "v2"
        corrected.update(d=.31, available_at="2024-01-31T14:00:00+08:00")
    if registered_at:
        corrected["registered_at"] = registered_at
    observed = october if observed_at is None else dict(corrected, available_at=observed_at)
    if cycle_value is not None:
        observed["d"] = cycle_value
    store, ref = local_fact_source(path, tables, native_actions=[october, corrected], native_action_rows=[observed])
    return store, ref, query


def example_query(factor_id, *, params=None):
    from datetime import date

    from hetu_quant.factors import FactorRequest, close_cutoff
    from hetu_quant.factors.catalog import get_factor

    source = TeachingSource(get_factor(factor_id).example_id)
    document = teaching_document(source)
    day = date.fromisoformat(document["trade_date"])
    return source, document, FactorRequest(factor_id, tuple(document["subjects"]), day, close_cutoff(day), params or {})

# ---------------------------------------------------------------------------
# 因子工作台易用性：本地来源、对象与观察日（阶段 01 构造，03、05 复用）
#
# 构造器只提供原始事实（行情行、财报、市值、身份登记、公开时点与许可），
# 不含任何预期读数；预期值只写在各测试的断言端。
# ---------------------------------------------------------------------------

WORKBENCH_CODE = "000123.SZ"
WORKBENCH_NAME = "示例甲"
WORKBENCH_OLD_NAME = "示例旧名"
WORKBENCH_OTHER = "000456.SZ"
WORKBENCH_GRANT_ONLY = "000999.SZ"
WORKBENCH_CALENDAR = (
    ("2024-01-24", True),
    ("2024-01-25", True),
    ("2024-01-26", True),
    ("2024-01-27", False),
    ("2024-01-28", False),
    ("2024-01-29", True),
)
WORKBENCH_SESSIONS = ("2024-01-24", "2024-01-25", "2024-01-26", "2024-01-29")
WORKBENCH_WEDNESDAY = "2024-01-24"
WORKBENCH_THURSDAY = "2024-01-25"
WORKBENCH_FRIDAY = "2024-01-26"
WORKBENCH_MONDAY = "2024-01-29"
WORKBENCH_BAR_FIELDS = ("close_raw", "amount_cny", "open_raw")


def _workbench_product(kind, table, uses, *, fields=None, fee_class="free"):
    permission = {
        "status": "verified_free",
        "basis": "合成测试材料，无第三方权利",
        "source_url": "",
        "allowed_uses": list(uses),
    }
    if fields is not None:
        permission["allowed_fields"] = list(fields)
    return {
        "provider": "local_file",
        "fee_class": fee_class,
        "kind": kind,
        "requires_codes": kind not in ("catalog", "calendar"),
        "tables": [table],
        "permission": permission,
        "provider_timezone": "Asia/Shanghai",
        "notes": "",
    }


def _workbench_products(*, masked_names=False):
    names_fields = ["code", "market", "ipo_date", "out_date"]
    return {
        "wb_daily": _workbench_product("daily", "daily_bars", ("factor_calculation",)),
        "wb_archive": _workbench_product("daily", "daily_bars", ("daily_archive",)),
        "wb_calendar": _workbench_product("calendar", "calendar", ("factor_calculation",)),
        "wb_proofs": _workbench_product("catalog", "knowledge_evidence", ("factor_calculation",)),
        "wb_names": _workbench_product(
            "catalog", "securities", ("factor_calculation",),
            fields=names_fields if masked_names else None,
        ),
        "wb_names_repeat": _workbench_product("catalog", "securities", ("factor_calculation",)),
        "wb_history": _workbench_product("catalog", "historical_securities", ("factor_calculation",)),
        "wb_observations": _workbench_product("catalog", "security_observations", ("factor_calculation",)),
        "wb_reports": _workbench_product("catalog", "financial_reports", ("factor_calculation",)),
        "wb_cap": _workbench_product("catalog", "market_cap", ("factor_calculation",)),
    }


def _workbench_store(path, products):
    from hetu_quant.data import DataStore

    root = path / "store"
    config = root / "data-products.json"
    config.parent.mkdir(parents=True, exist_ok=True)
    config.write_text(json.dumps({"schema_version": 1, "products": products}, ensure_ascii=False), encoding="utf-8")
    store = DataStore(root, config_path=config)
    (root / "evidence").mkdir(parents=True, exist_ok=True)
    return store


def _workbench_import(store, folder, items, *, mode="free"):
    """把一组 (产品, 表, CSV 文本, 来源时点) 落成同一数据根内的一个快照。"""
    folder.mkdir(parents=True, exist_ok=True)
    files, entries = [], []
    for item in items:
        name = f"{item['product_id']}.csv"
        target = folder / name
        target.write_text(item["csv"], encoding="utf-8")
        files.append(target)
        entries.append(
            {
                "product_id": item["product_id"],
                "table": item["table"],
                "files": [name],
                "source": {
                    "name": item.get("name", item["product_id"]),
                    "fee_class": item.get("fee_class", "free"),
                    "permission_basis": "合成测试材料，无第三方权利",
                    "source_url": "",
                    "obtained_at": item["obtained_at"],
                    **item.get("source", {}),
                },
            }
        )
    manifest = folder / "manifest.json"
    manifest.write_text(json.dumps({"mode": mode, "items": entries}, ensure_ascii=False), encoding="utf-8")
    return store.import_files(manifest, tuple(files))


def _workbench_csv(rows, columns):
    return pd.DataFrame(rows, columns=columns).to_csv(index=False)


def _workbench_bar(code, day, close, *, open_price=None, amount=1_000_000):
    price = close if open_price is None else open_price
    return {
        "code": code,
        "date": day,
        "open_raw": price,
        "high_raw": price,
        "low_raw": price,
        "close_raw": close,
        "volume_shares": 100,
        "amount_cny": amount,
    }


def _workbench_coverage(codes, *, evidence_ref, product_id="wb_proofs", published_at="2024-01-02T09:00:00+08:00",
                        start="2024-01-01", end="2024-12-31"):
    """连续可比价格所需的公司行动覆盖登记。"""
    proofs, originals = [], []
    for code in sorted(codes):
        coordinate = f"{start}|{end}"
        key = f"action_coverage|{code}|{coordinate}"
        proofs.append(
            dict(table_name="factor_input.action_coverage", record_key=key, revision_id="original", supersedes="",
                 published_at=published_at, evidence_ref=evidence_ref, verified=True)
        )
        originals.append(
            dict(product_id=product_id, record_key=key, revision_id="original", published_at=published_at,
                 value=dict(code=code, start=start, end=end, coordinate=coordinate, available_at=published_at,
                            source_ref="合成公司行动覆盖登记"))
        )
    return proofs, originals


def _workbench_bar_proofs(bars, product_id, *, evidence_ref, published_at, coverage=True):
    """每条行情行登记可核对的公开时点；值为空的字段仍登记该行的存在依据。"""
    proofs, originals = [], []
    if coverage:
        coverage_proofs, coverage_originals = _workbench_coverage(
            {bar["code"] for bar in bars}, evidence_ref=evidence_ref
        )
        proofs.extend(coverage_proofs)
        originals.extend(coverage_originals)
    for bar in bars:
        for field in WORKBENCH_BAR_FIELDS:
            if bar.get(field) is None:
                # 缺失字段不登记凭据：只登记该行与其余字段的公开依据。
                continue
            key = f"{bar['code']}|{bar['date']}|{field}"
            stamp = published_at(bar, field)
            proofs.append(
                dict(
                    table_name="daily_bars",
                    record_key=key,
                    revision_id="original",
                    supersedes="",
                    published_at=stamp,
                    evidence_ref=evidence_ref,
                    verified=True,
                )
            )
            originals.append(
                dict(
                    product_id=product_id,
                    record_key=key,
                    revision_id="original",
                    published_at=stamp,
                    value=bar.get(field),
                    unit="CNY",
                    currency="CNY",
                )
            )
    return proofs, originals


def _workbench_evidence(store, name, proofs, originals):
    payload = json.dumps(dict(records=originals), ensure_ascii=False).encode()
    digest = hashlib.sha256(payload).hexdigest()
    for proof in proofs:
        proof["sha256"] = digest
    (store.root / "evidence" / name).write_bytes(payload)
    return proofs


def _workbench_calendar_item(obtained_at="2023-12-01T09:00:00+08:00"):
    return dict(
        product_id="wb_calendar",
        table="calendar",
        obtained_at=obtained_at,
        source={"published_at": obtained_at},
        csv=_workbench_csv(
            [{"date": day, "is_trading_day": flag} for day, flag in WORKBENCH_CALENDAR],
            ["date", "is_trading_day"],
        ),
    )


def _workbench_names_item(*, obtained_at, rows=None):
    rows = rows if rows is not None else [
        {
            "code": WORKBENCH_CODE,
            "name": WORKBENCH_NAME,
            "market": "SZ",
            "ipo_date": "2020-01-02",
            "out_date": "",
            "security_type": "stock",
            "status": "1",
        }
    ]
    return dict(
        product_id="wb_names",
        table="securities",
        obtained_at=obtained_at,
        csv=_workbench_csv(
            rows, ["code", "name", "market", "ipo_date", "out_date", "security_type", "status"]
        ),
    )


def _workbench_library(store, *refs):
    from hetu_data.library import publish_library

    assets = []
    for ref in refs:
        tables = sorted({row["table"] for row in store.load_manifest(ref)["table_files"]})
        assets.append(dict(root=str(store.root), snapshot_id=ref.snapshot_id, tables=tables))
    return publish_library(store, asset_snapshots=tuple(assets))


def _workbench_local_store(path, *, monday_field_stamp=None):
    """source_competition 的原始事实；monday_field_stamp 只改本股周一行的依据公开时点。"""
    products = _workbench_products()
    store = _workbench_store(path, products)
    bars = [
        _workbench_bar(WORKBENCH_CODE, WORKBENCH_THURSDAY, 10),
        _workbench_bar(WORKBENCH_CODE, WORKBENCH_FRIDAY, 12),
        _workbench_bar(WORKBENCH_OTHER, WORKBENCH_MONDAY, 20),
    ]
    late_bars = [_workbench_bar(WORKBENCH_CODE, WORKBENCH_MONDAY, 15)]
    if monday_field_stamp is None:
        archive_bars, archive_stamp = late_bars, f"{WORKBENCH_MONDAY}T14:00:00+08:00"
        daily_bars = bars
    else:
        # 对照：周一行本股进入获准产品，按字段给定该行依据的公开时点。
        archive_bars, archive_stamp = [], None
        daily_bars = [*bars, *late_bars]

    def stamp(bar, field):
        if bar["date"] == WORKBENCH_MONDAY and bar["code"] == WORKBENCH_CODE and monday_field_stamp:
            return monday_field_stamp(field)
        return f"{bar['date']}T14:00:00+08:00"

    proofs, originals = _workbench_bar_proofs(daily_bars, "wb_daily", evidence_ref="wb-alpha.json", published_at=stamp)
    if archive_bars:
        more_proofs, more_originals = _workbench_bar_proofs(
            archive_bars, "wb_archive", evidence_ref="wb-alpha-archive.json",
            published_at=lambda bar, field: archive_stamp, coverage=False,
        )
        proofs += more_proofs
        originals += more_originals
        _workbench_evidence(store, "wb-alpha-archive.json", more_proofs, more_originals)
    proofs = _workbench_evidence(store, "wb-alpha.json", proofs, originals)
    items = [
        dict(product_id="wb_daily", table="daily_bars", obtained_at="2024-01-29T16:00:00+08:00",
             csv=_workbench_csv(daily_bars, list(daily_bars[0]))),
        _workbench_calendar_item(),
        dict(product_id="wb_proofs", table="knowledge_evidence", obtained_at="2024-01-29T16:00:00+08:00",
             csv=pd.DataFrame(proofs).to_csv(index=False)),
        _workbench_names_item(obtained_at="2024-01-29T09:00:00+08:00"),
    ]
    if archive_bars:
        items.insert(
            1,
            dict(product_id="wb_archive", table="daily_bars", obtained_at="2024-01-29T16:00:00+08:00",
                 csv=_workbench_csv(archive_bars, list(archive_bars[0]))),
        )
    alpha = _workbench_import(store, path / "alpha", items)

    beta_bars = [_workbench_bar(WORKBENCH_CODE, WORKBENCH_THURSDAY, 10)]
    beta_proofs, beta_originals = _workbench_bar_proofs(
        beta_bars, "wb_daily", evidence_ref="wb-beta.json",
        published_at=lambda bar, field: f"{bar['date']}T14:00:00+08:00",
    )
    beta_proofs = _workbench_evidence(store, "wb-beta.json", beta_proofs, beta_originals)
    beta = _workbench_import(
        store,
        path / "beta",
        [
            dict(product_id="wb_daily", table="daily_bars", obtained_at="2024-01-29T18:00:00+08:00",
                 csv=_workbench_csv(beta_bars, list(beta_bars[0]))),
            _workbench_calendar_item(),
            dict(product_id="wb_proofs", table="knowledge_evidence", obtained_at="2024-01-29T18:00:00+08:00",
                 csv=pd.DataFrame(beta_proofs).to_csv(index=False)),
        ],
    )
    library = _workbench_library(store, beta)
    return store, alpha, beta, library


def usability_local_case(path, *, scenario):
    """阶段 01、03、05 共用的本地发布事实；返回主发布引用。

    scenario 只接受 "source_competition" 与 "browser"，未知取值立即报错。
    """
    if scenario == "source_competition":
        store, alpha, _beta, _library = _workbench_local_store(path)
        return alpha
    if scenario == "browser":
        products = _workbench_products()
        store = _workbench_store(path, products)
        bars = [
            _workbench_bar(WORKBENCH_CODE, WORKBENCH_THURSDAY, 10),
            _workbench_bar(WORKBENCH_CODE, WORKBENCH_FRIDAY, 12),
            # 周一原生行只有开盘价；该行与开盘价在当日 15:00 前已有公开依据。
            _workbench_bar(WORKBENCH_CODE, WORKBENCH_MONDAY, None, open_price=15),
        ]
        proofs, originals = _workbench_bar_proofs(
            bars, "wb_daily", evidence_ref="wb-browser.json",
            published_at=lambda bar, field: f"{bar['date']}T14:00:00+08:00",
        )
        proofs = _workbench_evidence(store, "wb-browser.json", proofs, originals)
        return _workbench_import(
            store,
            path / "browser",
            [
                dict(product_id="wb_daily", table="daily_bars", obtained_at="2024-01-29T15:30:00+08:00",
                     csv=_workbench_csv(bars, list(bars[0]))),
                _workbench_calendar_item(),
                dict(product_id="wb_proofs", table="knowledge_evidence", obtained_at="2024-01-29T15:30:00+08:00",
                     csv=pd.DataFrame(proofs).to_csv(index=False)),
                _workbench_names_item(obtained_at="2024-01-29T09:00:00+08:00"),
            ],
        )
    raise ValueError(f"未知的 usability_local_case 场景：{scenario!r}")


def usability_late_monday_case(path):
    """source_competition 的对照：只把本股周一行的全部依据改为当日 18:00 首见。"""
    store, alpha, _beta, _library = _workbench_local_store(
        path, monday_field_stamp=lambda field: f"{WORKBENCH_MONDAY}T18:00:00+08:00"
    )
    return alpha


def usability_late_close_case(path):
    """对照：周一行与开盘价在 14:00 已公开，只有收盘价凭据 18:00 首见。"""
    store, alpha, _beta, _library = _workbench_local_store(
        path,
        monday_field_stamp=lambda field: (
            f"{WORKBENCH_MONDAY}T18:00:00+08:00" if field == "close_raw"
            else f"{WORKBENCH_MONDAY}T14:00:00+08:00"
        ),
    )
    return alpha


def usability_valuation_case(path, *, variant="base"):
    """同一库内两份成员原件：财报报告期与当日市值；返回库引用。"""
    variants = ("base", "monday_cap", "monday_cap_missing_value", "no_cap", "late_profit")
    if variant not in variants:
        raise ValueError(f"未知的 usability_valuation_case 变体：{variant!r}")
    store = _workbench_store(path, _workbench_products())
    report_time = (
        f"{WORKBENCH_MONDAY}T09:00:00+08:00" if variant == "late_profit" else f"{WORKBENCH_FRIDAY}T14:00:00+08:00"
    )
    report = {
        "code": WORKBENCH_CODE,
        "report_period": "2023-12-31",
        "ann_date": WORKBENCH_FRIDAY,
        "available_at": report_time,
        "net_profit_ex": 6,
        "currency": "CNY",
        "unit": "亿元",
    }
    report_proofs, report_originals = [], []
    for field in ("net_profit_ex", "currency", "unit"):
        key = f"{WORKBENCH_CODE}|2023Q4|{field}"
        report_proofs.append(
            dict(table_name="financial_reports", record_key=key, revision_id="1", supersedes="",
                 published_at=report_time, evidence_ref="wb-reports.json", verified=True)
        )
        original = dict(product_id="wb_reports", record_key=key, revision_id="1", published_at=report_time,
                        value=report[field])
        if field == "net_profit_ex":
            original.update(unit="亿元", currency="CNY")
        report_originals.append(original)
    report_proofs = _workbench_evidence(store, "wb-reports.json", report_proofs, report_originals)
    members = [
        _workbench_import(
            store,
            path / "reports",
            [
                dict(product_id="wb_reports", table="financial_reports", obtained_at="2024-01-29T18:00:00+08:00",
                     csv=_workbench_csv([report], list(report))),
                _workbench_calendar_item(),
                dict(product_id="wb_proofs", table="knowledge_evidence", obtained_at="2024-01-29T18:00:00+08:00",
                     csv=pd.DataFrame(report_proofs).to_csv(index=False)),
            ],
        )
    ]
    if variant != "no_cap":
        caps = [{"code": WORKBENCH_CODE, "date": WORKBENCH_FRIDAY, "market_cap_cny": 10_000_000_000,
                 "available_at": f"{WORKBENCH_FRIDAY}T14:00:00+08:00"}]
        if variant in ("monday_cap", "monday_cap_missing_value"):
            caps.append(
                {
                    "code": WORKBENCH_CODE,
                    "date": WORKBENCH_MONDAY,
                    "market_cap_cny": 10_000_000_000 if variant == "monday_cap" else None,
                    "available_at": f"{WORKBENCH_MONDAY}T14:00:00+08:00",
                }
            )
        cap_proofs, cap_originals = [], []
        for cap in caps:
            key = f"{WORKBENCH_CODE}|{cap['date']}|market_cap_cny"
            cap_proofs.append(
                dict(table_name="market_cap", record_key=key, revision_id="1", supersedes="",
                     published_at=cap["available_at"], evidence_ref="wb-cap.json", verified=True)
            )
            cap_originals.append(
                dict(product_id="wb_cap", record_key=key, revision_id="1", published_at=cap["available_at"],
                     value=cap["market_cap_cny"], unit="元", currency="CNY")
            )
        cap_proofs = _workbench_evidence(store, "wb-cap.json", cap_proofs, cap_originals)
        members.append(
            _workbench_import(
                store,
                path / "cap",
                [
                    dict(product_id="wb_cap", table="market_cap", obtained_at="2024-01-29T18:00:00+08:00",
                         csv=_workbench_csv(caps, ["code", "date", "market_cap_cny", "available_at"])),
                    dict(product_id="wb_proofs", table="knowledge_evidence",
                         obtained_at="2024-01-29T18:00:00+08:00",
                         csv=pd.DataFrame(cap_proofs).to_csv(index=False)),
                ],
            )
        )
    return _workbench_library(store, *members)


def usability_identity_case(path, *, variant="rename"):
    """身份用例：改名、重名、字段遮蔽、无名录；返回主发布引用。"""
    variants = ("rename", "duplicate", "masked", "no_registry", "history")
    if variant not in variants:
        raise ValueError(f"未知的 usability_identity_case 变体：{variant!r}")
    store = _workbench_store(path, _workbench_products(masked_names=variant == "masked"))
    bars = [
        _workbench_bar(WORKBENCH_CODE, WORKBENCH_THURSDAY, 10),
        _workbench_bar(WORKBENCH_CODE, WORKBENCH_FRIDAY, 12),
    ]
    proofs, originals = _workbench_bar_proofs(
        bars, "wb_daily", evidence_ref="wb-identity.json",
        published_at=lambda bar, field: f"{bar['date']}T14:00:00+08:00",
    )
    proofs = _workbench_evidence(store, "wb-identity.json", proofs, originals)
    items = [
        dict(product_id="wb_daily", table="daily_bars", obtained_at="2024-01-26T18:00:00+08:00",
             csv=_workbench_csv(bars, list(bars[0]))),
        _workbench_calendar_item(),
        dict(product_id="wb_proofs", table="knowledge_evidence", obtained_at="2024-01-26T18:00:00+08:00",
             csv=pd.DataFrame(proofs).to_csv(index=False)),
    ]
    if variant == "no_registry":
        # 没有证券名录：只有行情这一业务事实，以及一份仅含代码的授权名单。
        store.config["products"]["wb_granted"] = {
            **_workbench_product("daily", "daily_bars", ("factor_calculation",), fee_class="paid"),
        }
        (store.root / "data-products.json").write_text(
            json.dumps({"schema_version": 1, "products": store.config["products"]}, ensure_ascii=False),
            encoding="utf-8",
        )
        (store.root / "data-entitlements.json").write_text(
            json.dumps(
                {
                    "grants": [
                        {
                            "product_id": "wb_granted",
                            "approved_scope_ref": "synthetic-scope",
                            "license_ref": "synthetic-license",
                            "allowed_operations": ["read", "import"],
                            "acquire_until": "2099-12-31",
                            "read_until": "2099-12-31",
                            "retained_use": True,
                            "codes": [WORKBENCH_GRANT_ONLY],
                            "markets": ["SZ"],
                            "start": "2024-01-01",
                            "end": "2024-12-31",
                        }
                    ]
                },
                ensure_ascii=False,
            ),
            encoding="utf-8",
        )
        items.append(
            dict(
                product_id="wb_granted",
                table="daily_bars",
                fee_class="paid",
                obtained_at="2024-01-26T18:00:00+08:00",
                csv=_workbench_csv([], list(bars[0])),
            )
        )
        return _workbench_import(store, path / "no-registry", items, mode="paid")
    if variant == "history":
        # 历史授权止于上周的登记仍可首次匹配；有效期始于截止之后的登记不得进入初查。
        items.append(
            dict(
                product_id="wb_history",
                table="historical_securities",
                obtained_at="2024-01-02T09:00:00+08:00",
                csv=_workbench_csv(
                    [
                        {
                            "code": WORKBENCH_CODE,
                            "valid_from": "2024-01-02",
                            "valid_to": WORKBENCH_THURSDAY,
                            "listed": True,
                            "market": "SZ",
                            "board": "main",
                            "available_at": "2024-01-02T09:00:00+08:00",
                            "evidence_ref": "wb-history.json",
                        },
                        {
                            "code": WORKBENCH_OTHER,
                            "valid_from": "2024-02-01",
                            "valid_to": "",
                            "listed": True,
                            "market": "SZ",
                            "board": "main",
                            "available_at": "2024-01-02T09:00:00+08:00",
                            "evidence_ref": "wb-history.json",
                        },
                    ],
                    ["code", "valid_from", "valid_to", "listed", "market", "board", "available_at", "evidence_ref"],
                ),
            )
        )
        return _workbench_import(store, path / variant, items)
    if variant == "duplicate":
        rows = [
            {
                "code": WORKBENCH_CODE,
                "name": WORKBENCH_NAME,
                "market": "SZ",
                "ipo_date": "2020-01-02",
                "out_date": "",
                "security_type": "stock",
                "status": "1",
            },
            {
                "code": WORKBENCH_OTHER,
                "name": WORKBENCH_NAME,
                "market": "SZ",
                "ipo_date": "2021-01-02",
                "out_date": "",
                "security_type": "stock",
                "status": "1",
            },
        ]
        items.append(_workbench_names_item(obtained_at="2024-01-26T09:00:00+08:00", rows=rows))
        return _workbench_import(store, path / "duplicate", items)
    items.append(_workbench_names_item(obtained_at=f"{WORKBENCH_MONDAY}T09:00:00+08:00"))
    if variant == "masked":
        return _workbench_import(store, path / variant, items)
    items.append(
        dict(
            product_id="wb_names_repeat",
            table="securities",
            obtained_at=f"{WORKBENCH_MONDAY}T09:00:00+08:00",
            csv=_workbench_names_item(obtained_at="")["csv"],
        )
    )
    items.append(
        dict(
            product_id="wb_history",
            table="historical_securities",
            obtained_at="2020-01-02T09:00:00+08:00",
            csv=_workbench_csv(
                [
                    {
                        "code": WORKBENCH_CODE,
                        "valid_from": "2020-01-02",
                        "valid_to": "",
                        "listed": True,
                        "market": "SZ",
                        "board": "main",
                        "available_at": "2020-01-02T09:00:00+08:00",
                        "evidence_ref": "wb-history.json",
                    }
                ],
                ["code", "valid_from", "valid_to", "listed", "market", "board", "available_at", "evidence_ref"],
            ),
        )
    )
    items.append(
        dict(
            product_id="wb_observations",
            table="security_observations",
            obtained_at=f"{WORKBENCH_MONDAY}T09:00:00+08:00",
            csv=_workbench_csv(
                [
                    {
                        "code": WORKBENCH_CODE,
                        "date": WORKBENCH_FRIDAY,
                        "name": WORKBENCH_OLD_NAME,
                        "total_shares": 1_000_000,
                        "observed_at": f"{WORKBENCH_FRIDAY}T09:00:00+08:00",
                        "revision_id": "original",
                    },
                    {
                        "code": WORKBENCH_CODE,
                        "date": WORKBENCH_MONDAY,
                        "name": WORKBENCH_NAME,
                        "total_shares": 1_000_000,
                        "observed_at": f"{WORKBENCH_MONDAY}T09:00:00+08:00",
                        "revision_id": "original",
                    },
                ],
                ["code", "date", "name", "total_shares", "observed_at", "revision_id"],
            ),
        )
    )
    return _workbench_import(store, path / variant, items)


def usability_reference_case(path):
    """同一数据根内两份发布：周一只有开盘价（缺收盘价）与补齐周一 15 元的对照。

    日历 01-24 周三、01-25 周四、01-26 周五、01-29 周一；可比收盘 8、10、12 元。
    补齐发布另给周一 15 元及其截止前公开凭据。返回 (缺价发布, 补齐发布)。
    只提供原始事实，预期读数写在断言端。
    """
    store = _workbench_store(path, _workbench_products())
    history = [
        _workbench_bar(WORKBENCH_CODE, WORKBENCH_WEDNESDAY, 8),
        _workbench_bar(WORKBENCH_CODE, WORKBENCH_THURSDAY, 10),
        _workbench_bar(WORKBENCH_CODE, WORKBENCH_FRIDAY, 12),
    ]

    def publish(folder, monday):
        bars = [*history, monday]
        proofs, originals = _workbench_bar_proofs(
            bars, "wb_daily", evidence_ref=f"wb-{folder}.json",
            published_at=lambda bar, field: f"{bar['date']}T14:00:00+08:00",
        )
        proofs = _workbench_evidence(store, f"wb-{folder}.json", proofs, originals)
        return _workbench_import(
            store,
            path / folder,
            [
                dict(product_id="wb_daily", table="daily_bars", obtained_at="2024-01-29T15:30:00+08:00",
                     csv=_workbench_csv(bars, list(bars[0]))),
                _workbench_calendar_item(),
                dict(product_id="wb_proofs", table="knowledge_evidence", obtained_at="2024-01-29T15:30:00+08:00",
                     csv=pd.DataFrame(proofs).to_csv(index=False)),
                _workbench_names_item(obtained_at="2024-01-29T09:00:00+08:00"),
            ],
        )

    gap_ref = publish("gap", _workbench_bar(WORKBENCH_CODE, WORKBENCH_MONDAY, None, open_price=15))
    full_ref = publish("full", _workbench_bar(WORKBENCH_CODE, WORKBENCH_MONDAY, 15))
    return gap_ref, full_ref


def usability_suspended_case(path):
    """观察日有可证的原生行情行且收盘价缺值，同时该日已证停牌；返回主发布引用。

    只提供原始事实（行情行、字段凭据、停牌登记与公开时点），预期结论写在断言端。
    """
    store = _workbench_store(path, _workbench_products())
    bars = [
        _workbench_bar(WORKBENCH_CODE, WORKBENCH_THURSDAY, 10),
        _workbench_bar(WORKBENCH_CODE, WORKBENCH_FRIDAY, 12),
        _workbench_bar(WORKBENCH_CODE, WORKBENCH_MONDAY, None, open_price=15),
    ]
    proofs, originals = _workbench_bar_proofs(
        bars, "wb_daily", evidence_ref="wb-suspended.json",
        published_at=lambda bar, field: f"{bar['date']}T14:00:00+08:00",
    )
    coordinate = "suspension-1"
    suspension = dict(
        code=WORKBENCH_CODE, date=WORKBENCH_MONDAY, is_suspended=True, coordinate=coordinate,
        available_at=f"{WORKBENCH_MONDAY}T09:00:00+08:00", source_ref="合成停牌公告",
    )
    record_key = f"security_status|{WORKBENCH_CODE}|{coordinate}"
    proofs.append(dict(
        table_name="factor_input.security_status", record_key=record_key, revision_id="original",
        supersedes="", published_at=suspension["available_at"], evidence_ref="wb-suspended.json",
        verified=True,
    ))
    originals.append(dict(
        product_id="wb_proofs", record_key=record_key, revision_id="original",
        published_at=suspension["available_at"], value=suspension,
    ))
    proofs = _workbench_evidence(store, "wb-suspended.json", proofs, originals)
    return _workbench_import(
        store,
        path / "suspended",
        [
            dict(product_id="wb_daily", table="daily_bars", obtained_at="2024-01-29T15:30:00+08:00",
                 csv=_workbench_csv(bars, list(bars[0]))),
            _workbench_calendar_item(),
            dict(product_id="wb_proofs", table="knowledge_evidence", obtained_at="2024-01-29T15:30:00+08:00",
                 csv=pd.DataFrame(proofs).to_csv(index=False)),
            _workbench_names_item(obtained_at="2024-01-29T09:00:00+08:00"),
        ],
    )

WORKBENCH_MOMENTUM_DAYS = ("2024-01-29", "2024-01-30", "2024-01-31")
WORKBENCH_MOMENTUM_CLOSES = (10, 12, 30)


def usability_momentum_case(path):
    """阶段 03 动量锚点预告用例：01-29／30／31 三天原生日线，收盘价 10、12、30 元。

    附获准日历、字段与可比价格依据（公司行动覆盖登记）；只提供原始事实，预期读数写在断言端。
    """
    store = _workbench_store(path, _workbench_products())
    bars = [
        _workbench_bar(WORKBENCH_CODE, day, close)
        for day, close in zip(WORKBENCH_MOMENTUM_DAYS, WORKBENCH_MOMENTUM_CLOSES, strict=True)
    ]
    proofs, originals = _workbench_bar_proofs(
        bars, "wb_daily", evidence_ref="wb-momentum.json",
        published_at=lambda bar, field: f"{bar['date']}T14:00:00+08:00",
    )
    proofs = _workbench_evidence(store, "wb-momentum.json", proofs, originals)
    # 自然月预告需要更长的有据日历；日线仍只有 01-29／30／31 三天。
    sessions = [day.strftime("%Y-%m-%d") for day in pd.bdate_range("2023-09-01", "2024-01-31")]
    calendar = dict(
        product_id="wb_calendar",
        table="calendar",
        obtained_at="2023-08-01T09:00:00+08:00",
        source={"published_at": "2023-08-01T09:00:00+08:00"},
        csv=_workbench_csv(
            [{"date": day, "is_trading_day": True} for day in sessions],
            ["date", "is_trading_day"],
        ),
    )
    return _workbench_import(
        store,
        path / "momentum",
        [
            dict(product_id="wb_daily", table="daily_bars", obtained_at="2024-01-31T16:00:00+08:00",
                 csv=_workbench_csv(bars, list(bars[0]))),
            calendar,
            dict(product_id="wb_proofs", table="knowledge_evidence", obtained_at="2024-01-31T16:00:00+08:00",
                 csv=pd.DataFrame(proofs).to_csv(index=False)),
            _workbench_names_item(obtained_at="2024-01-29T09:00:00+08:00"),
        ],
    )
