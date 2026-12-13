"""阶段 01：本地来源、对象与观察日的只读选择行为。"""

from datetime import date, datetime
from zoneinfo import ZoneInfo

import pytest
from hetu_data.library import list_libraries, load_library, publish_library
from hetu_data.models import LibraryRef

from factor_cases import (
    WORKBENCH_CODE,
    WORKBENCH_FRIDAY,
    WORKBENCH_GRANT_ONLY,
    WORKBENCH_MONDAY,
    WORKBENCH_NAME,
    WORKBENCH_OLD_NAME,
    WORKBENCH_OTHER,
    WORKBENCH_THURSDAY,
    _workbench_bar,
    _workbench_bar_proofs,
    _workbench_calendar_item,
    _workbench_csv,
    _workbench_evidence,
    _workbench_import,
    _workbench_library,
    _workbench_products,
    _workbench_store,
    usability_identity_case,
    usability_late_close_case,
    usability_late_monday_case,
    usability_local_case,
    usability_valuation_case,
)
from hetu_quant.data import DataStore
from hetu_quant.factors import FactorRequest, close_cutoff, compute_factor
from hetu_quant.factors.workbench import build_trial
from hetu_quant.factors.workbench_inputs import visible_evidence
from hetu_quant.factors.workbench_selection import match_objects, published_sources, resolve_defaults

CN = ZoneInfo("Asia/Shanghai")
FRIDAY = date(2024, 1, 26)
MONDAY = date(2024, 1, 29)
POST_MARKET = datetime(2024, 1, 29, 16, tzinfo=CN)
PRE_MARKET = datetime(2024, 1, 29, 9, tzinfo=CN)
WEEKEND = datetime(2024, 1, 27, 10, tzinfo=CN)


def _record_reads(store, monkeypatch):
    """记录本阶段通过数据层读取的表与产品，用于核对受限明细读取数。"""
    reads = []
    original_range, original_table = store.read_range, store.read_table

    def read_range(ref, name, **kwargs):
        reads.append((name, kwargs.get("product_id")))
        return original_range(ref, name, **kwargs)

    def read_table(ref, name):
        reads.append((name, None))
        return original_table(ref, name)

    monkeypatch.setattr(store, "read_range", read_range)
    monkeypatch.setattr(store, "read_table", read_table)
    return reads


def _forbid_production(monkeypatch):
    """预查与对象检索不得调用生产读取或试算。"""
    import hetu_quant.factors as factors
    from hetu_quant.factors import sources as production_sources

    def forbidden(*args, **kwargs):
        raise AssertionError("选择入口不得调用生产读取或计算")

    monkeypatch.setattr(production_sources, "read_facts", forbidden)
    monkeypatch.setattr(factors, "compute_factor", forbidden)
    # 先确认补丁确实生效，再据此断言选择入口没有调用生产读取或计算。
    with pytest.raises(AssertionError):
        factors.compute_factor(None, None, None)
    with pytest.raises(AssertionError):
        production_sources.read_facts(None, None, None, None)


def _library(store):
    return LibraryRef(list_libraries(store)[0]["library_id"], store.root)


def test_latest_authorized_source(tmp_path, monkeypatch):
    ref = usability_local_case(tmp_path / "competition", scenario="source_competition")
    store = DataStore(ref.root)
    library = _library(store)
    published = published_sources(store)
    assert {ref, library} <= set(published)
    assert len(published) == 3  # 独立快照甲、库乙的成员快照与固定库乙
    _forbid_production(monkeypatch)
    reads = _record_reads(store, monkeypatch)

    for now in (WEEKEND, PRE_MARKET, POST_MARKET):
        selection = resolve_defaults(
            store, (ref, library), "price_momentum", (WORKBENCH_CODE,), {}, now=now
        )
        assert (selection.source, selection.day) == (ref, FRIDAY)
        assert selection.cutoff == close_cutoff(FRIDAY)
        assert not selection.gaps
        record = next(entry for entry in selection.basis if entry["kind"] == "record_day")
        assert (record["subject"], record["day"]) == (WORKBENCH_CODE, FRIDAY.isoformat())

    # 仅获准作档案展示的本股周一明细不得被读取。
    assert not [entry for entry in reads if entry[1] == "wb_archive"]

    manual = resolve_defaults(
        store, (ref, library), "price_momentum", (WORKBENCH_CODE,), {}, now=POST_MARKET, day=MONDAY
    )
    assert (manual.source, manual.day) == (ref, MONDAY)
    assert any("缺获准行情行" in gap["reason"] for gap in manual.gaps)


def test_late_monday_evidence_never_advances_auto_day(tmp_path, monkeypatch):
    """整行及其全部公开凭据都始于 18:00 时，15:00 的自动定日仍为周五。"""
    ref = usability_late_monday_case(tmp_path / "late")
    store = DataStore(ref.root)
    library = _library(store)
    _forbid_production(monkeypatch)
    for now in (POST_MARKET, datetime(2024, 1, 29, 19, tzinfo=CN)):
        selection = resolve_defaults(
            store, (ref, library), "price_momentum", (WORKBENCH_CODE,), {}, now=now
        )
        assert (selection.source, selection.day) == (ref, FRIDAY)
        assert selection.cutoff == close_cutoff(FRIDAY)
        record = next(entry for entry in selection.basis if entry["kind"] == "record_day")
        assert record["day"] == FRIDAY.isoformat()
        late, = [gap for gap in selection.gaps if gap["period"] == WORKBENCH_MONDAY]
        assert "缺可核对的公开凭据" in late["reason"]
        # 不披露该行的值与修订时间。
        assert "18:00" not in late["reason"] and "开盘价" not in late["reason"]
        assert not any(entry.get("day") == WORKBENCH_MONDAY for entry in selection.basis)

    manual = resolve_defaults(
        store, (ref, library), "price_momentum", (WORKBENCH_CODE,), {},
        now=datetime(2024, 1, 29, 19, tzinfo=CN), day=MONDAY,
    )
    assert (manual.source, manual.day) == (ref, MONDAY)
    assert all("18:00" not in gap["reason"] and "开盘价" not in gap["reason"] for gap in manual.gaps)
    assert not any(entry.get("day") == WORKBENCH_MONDAY for entry in manual.basis)


def test_late_close_proof_keeps_day_and_reports_missing_proof(tmp_path):
    """行与开盘价在截止前可证、只有收盘价凭据晚到时，观察日保留并报缺凭据。"""
    ref = usability_late_close_case(tmp_path / "late-close")
    store = DataStore(ref.root)
    selection = resolve_defaults(
        store, (ref,), "price_momentum", (WORKBENCH_CODE,), {}, now=datetime(2024, 1, 29, 19, tzinfo=CN)
    )
    assert (selection.source, selection.day) == (ref, MONDAY)
    assert selection.cutoff == close_cutoff(MONDAY)
    gap, = [item for item in selection.gaps if item["field"] == "close_raw"]
    assert "收盘价缺可核对凭据" in gap["reason"]


def test_daily_field_reads_follow_product_field_grants(tmp_path, monkeypatch):
    """所需字段未获准时不得读取该列，并给出可读缺口。"""
    import pandas as pd

    products = _workbench_products()
    products["wb_daily"]["permission"]["allowed_fields"] = [
        "code", "date", "open_raw", "high_raw", "low_raw", "volume_shares", "amount_cny",
    ]
    store = _workbench_store(tmp_path / "grants", products)
    bars = [_workbench_bar(WORKBENCH_CODE, WORKBENCH_FRIDAY, 12)]
    proofs, originals = _workbench_bar_proofs(
        bars, "wb_daily", evidence_ref="wb-grants.json",
        published_at=lambda bar, field: f"{bar['date']}T14:00:00+08:00",
    )
    proofs = _workbench_evidence(store, "wb-grants.json", proofs, originals)
    ref = _workbench_import(
        store,
        tmp_path / "grants-snapshot",
        [
            dict(product_id="wb_daily", table="daily_bars", obtained_at="2024-01-26T18:00:00+08:00",
                 csv=_workbench_csv(bars, list(bars[0]))),
            _workbench_calendar_item(),
            dict(product_id="wb_proofs", table="knowledge_evidence", obtained_at="2024-01-26T18:00:00+08:00",
                 csv=pd.DataFrame(proofs).to_csv(index=False)),
        ],
    )
    columns_read = []
    original_range = store.read_range

    def read_range(reference, name, **kwargs):
        if name == "daily_bars":
            columns_read.append(kwargs["columns"])
        return original_range(reference, name, **kwargs)

    monkeypatch.setattr(store, "read_range", read_range)
    selection = resolve_defaults(
        store, (ref,), "price_momentum", (WORKBENCH_CODE,), {}, now=POST_MARKET
    )
    assert columns_read and all("close_raw" not in columns for columns in columns_read)
    denied, = [gap for gap in selection.gaps if gap["field"] == "close_raw"]
    assert denied["reason"] == "字段未获准用于本次因子计算"


def test_unregistered_proofs_cannot_be_observation_basis(tmp_path):
    """未登记知识凭据时，行情行不能作为观察日依据，也不披露行值。"""
    products = _workbench_products()
    store = _workbench_store(tmp_path / "unregistered", products)
    bars = [_workbench_bar(WORKBENCH_CODE, WORKBENCH_FRIDAY, 12)]
    ref = _workbench_import(
        store,
        tmp_path / "unregistered-snapshot",
        [
            dict(product_id="wb_daily", table="daily_bars", obtained_at="2024-01-26T18:00:00+08:00",
                 csv=_workbench_csv(bars, list(bars[0]))),
            _workbench_calendar_item(),
        ],
    )
    selection = resolve_defaults(
        store, (ref,), "price_momentum", (WORKBENCH_CODE,), {}, now=POST_MARKET
    )
    assert selection.source is None and selection.day is None
    assert any("未登记知识凭据" in gap["reason"] for gap in selection.gaps)
    assert not any("12" in gap["reason"] for gap in selection.gaps)


def test_latest_authorized_source_comparisons(tmp_path):
    # 同一成员：库与成员重复同一事实时用库。
    ref = usability_local_case(tmp_path / "member", scenario="source_competition")
    store = DataStore(ref.root)
    same = _workbench_library(store, ref)
    selection = resolve_defaults(
        store, (ref, same), "price_momentum", (WORKBENCH_CODE,), {}, now=POST_MARKET
    )
    assert (selection.source, selection.day) == (same, FRIDAY)

    # 同日较新版：资料同样新时取可核实为较新的发布版本。
    products = _workbench_products()
    versions = _workbench_store(tmp_path / "versions", products)
    bars = [_workbench_bar(WORKBENCH_CODE, WORKBENCH_FRIDAY, 12)]
    refs = []
    for tag, obtained_at in (("old", "2024-01-26T18:00:00+08:00"), ("new", "2024-01-29T18:00:00+08:00")):
        proofs, originals = _workbench_bar_proofs(
            bars, "wb_daily", evidence_ref=f"wb-{tag}.json",
            published_at=lambda bar, field: f"{bar['date']}T14:00:00+08:00",
        )
        proofs = _workbench_evidence(versions, f"wb-{tag}.json", proofs, originals)
        refs.append(
            _workbench_import(
                versions,
                tmp_path / f"versions-{tag}",
                [
                    dict(product_id="wb_daily", table="daily_bars", obtained_at=obtained_at,
                         csv=_workbench_csv(bars, list(bars[0]))),
                    _workbench_calendar_item(),
                    dict(product_id="wb_proofs", table="knowledge_evidence", obtained_at=obtained_at,
                         csv=__import__("pandas").DataFrame(proofs).to_csv(index=False)),
                ],
            )
        )
    old, new = refs
    assert resolve_defaults(
        versions, (old, new), "price_momentum", (WORKBENCH_CODE,), {}, now=POST_MARKET
    ).source == new

    # 影响读数的冲突：同一发布时点的原件分歧无法判定时列明冲突与可选来源。
    conflicting = _workbench_store(tmp_path / "conflict", products)
    refs = []
    for tag, close in (("left", 12), ("right", 13)):
        rows = [_workbench_bar(WORKBENCH_CODE, WORKBENCH_FRIDAY, close)]
        proofs, originals = _workbench_bar_proofs(
            rows, "wb_daily", evidence_ref=f"wb-{tag}.json",
            published_at=lambda bar, field: f"{bar['date']}T14:00:00+08:00",
        )
        proofs = _workbench_evidence(conflicting, f"wb-{tag}.json", proofs, originals)
        refs.append(
            _workbench_import(
                conflicting,
                tmp_path / f"conflict-{tag}",
                [
                    dict(product_id="wb_daily", table="daily_bars",
                         obtained_at="2024-01-26T18:00:00+08:00",
                         csv=_workbench_csv(rows, list(rows[0]))),
                    _workbench_calendar_item(),
                    dict(product_id="wb_proofs", table="knowledge_evidence",
                         obtained_at="2024-01-26T18:00:00+08:00",
                         csv=__import__("pandas").DataFrame(proofs).to_csv(index=False)),
                ],
            )
        )
    selection = resolve_defaults(
        conflicting, tuple(refs), "price_momentum", (WORKBENCH_CODE,), {}, now=POST_MARKET
    )
    assert selection.source is None
    conflict, = [gap for gap in selection.gaps if gap.get("conflict")]
    assert set(conflict["sources"]) == set(refs)

    # 空库：给原因与数据页入口，不产生合成对象或读数。
    empty_store = _workbench_store(tmp_path / "empty", products)
    empty = publish_library(empty_store, asset_snapshots=())
    selection = resolve_defaults(
        empty_store, (empty,), "price_momentum", (WORKBENCH_CODE,), {}, now=POST_MARKET
    )
    assert selection.source is None and selection.day is None
    assert any(gap.get("data_page") for gap in selection.gaps)

    # 日历待证：标明待核日期，仍按已证交易日取日。
    pending = _workbench_store(tmp_path / "pending", products)
    proofs, originals = _workbench_bar_proofs(
        bars, "wb_daily", evidence_ref="wb-pending.json",
        published_at=lambda bar, field: f"{bar['date']}T14:00:00+08:00",
    )
    proofs = _workbench_evidence(pending, "wb-pending.json", proofs, originals)
    calendar = dict(
        _workbench_calendar_item(),
        csv=_workbench_csv(
            [{"date": WORKBENCH_FRIDAY, "is_trading_day": True}], ["date", "is_trading_day"]
        ),
    )
    ref = _workbench_import(
        pending,
        tmp_path / "pending-snapshot",
        [
            dict(product_id="wb_daily", table="daily_bars", obtained_at="2024-01-26T18:00:00+08:00",
                 csv=_workbench_csv(bars, list(bars[0]))),
            calendar,
            dict(product_id="wb_proofs", table="knowledge_evidence", obtained_at="2024-01-26T18:00:00+08:00",
                 csv=__import__("pandas").DataFrame(proofs).to_csv(index=False)),
        ],
    )
    selection = resolve_defaults(
        pending, (ref,), "price_momentum", (WORKBENCH_CODE,), {}, now=POST_MARKET
    )
    assert (selection.source, selection.day) == (ref, FRIDAY)
    assert any(WORKBENCH_MONDAY in gap["reason"] for gap in selection.gaps)


def test_browser_case_keeps_monday_record_day(tmp_path):
    """周一行与开盘价在 15:00 前已公开：纯自动仍停在周一并报缺收盘价。"""
    ref = usability_local_case(tmp_path / "browser", scenario="browser")
    store = DataStore(ref.root)
    for now in (POST_MARKET, datetime(2024, 1, 29, 19, tzinfo=CN)):
        selection = resolve_defaults(
            store, (ref,), "price_momentum", (WORKBENCH_CODE,), {}, now=now
        )
        assert (selection.source, selection.day) == (ref, MONDAY)
        assert selection.cutoff == close_cutoff(MONDAY)
        gap, = [item for item in selection.gaps if item["field"] == "close_raw"]
        assert gap["period"] == WORKBENCH_MONDAY and "缺收盘价" in gap["reason"]
    # 缺失字段不登记凭据：只登记该行与开盘价的公开依据。
    registered = store.read_table(ref, "knowledge_evidence")
    keys = set(registered.loc[registered.table_name.eq("daily_bars"), "record_key"])
    assert f"{WORKBENCH_CODE}|{WORKBENCH_MONDAY}|open_raw" in keys
    assert f"{WORKBENCH_CODE}|{WORKBENCH_MONDAY}|close_raw" not in keys


def test_published_sources_tolerates_missing_snapshot_directory(tmp_path):
    import shutil

    store = _workbench_store(tmp_path / "bare", _workbench_products())
    shutil.rmtree(store.root / "snapshots")
    assert published_sources(store) == ()
    for build, keyword in (
        (usability_local_case, "scenario"),
        (usability_identity_case, "variant"),
        (usability_valuation_case, "variant"),
    ):
        with pytest.raises(ValueError):
            build(tmp_path / f"unknown-{keyword}", **{keyword: "未登记的取值"})


def test_library_and_snapshot_same_day_compare_without_type_error(tmp_path):
    """库与独立快照同日、成员集合不同时仍能比较，不因时点类型不同而崩溃。"""
    products = _workbench_products()
    store = _workbench_store(tmp_path / "mixed", products)
    bars = [_workbench_bar(WORKBENCH_CODE, WORKBENCH_FRIDAY, 12)]
    proofs, originals = _workbench_bar_proofs(
        bars, "wb_daily", evidence_ref="wb-mixed.json",
        published_at=lambda bar, field: f"{bar['date']}T14:00:00+08:00",
    )
    proofs = _workbench_evidence(store, "wb-mixed.json", proofs, originals)
    import pandas as pd

    member = _workbench_import(
        store,
        tmp_path / "mixed-member",
        [
            dict(product_id="wb_daily", table="daily_bars", obtained_at="2024-01-26T18:00:00+08:00",
                 csv=_workbench_csv(bars, list(bars[0]))),
            _workbench_calendar_item(),
            dict(product_id="wb_proofs", table="knowledge_evidence", obtained_at="2024-01-26T18:00:00+08:00",
                 csv=pd.DataFrame(proofs).to_csv(index=False)),
        ],
    )
    other_proofs, other_originals = _workbench_bar_proofs(
        bars, "wb_daily", evidence_ref="wb-mixed-other.json",
        published_at=lambda bar, field: f"{bar['date']}T14:00:00+08:00",
    )
    other_proofs = _workbench_evidence(store, "wb-mixed-other.json", other_proofs, other_originals)
    independent = _workbench_import(
        store,
        tmp_path / "mixed-independent",
        [
            dict(product_id="wb_daily", table="daily_bars", obtained_at="2024-01-26T18:00:00+08:00",
                 csv=_workbench_csv(bars, list(bars[0]))),
            _workbench_calendar_item(),
            dict(product_id="wb_proofs", table="knowledge_evidence", obtained_at="2024-01-26T18:00:00+08:00",
                 csv=pd.DataFrame(other_proofs).to_csv(index=False)),
        ],
    )
    library = _workbench_library(store, member)
    selection = resolve_defaults(
        store, (library, independent), "price_momentum", (WORKBENCH_CODE,), {}, now=POST_MARKET
    )
    # 成员集合不同、时点类型不同也能比较：较新的发布（库）胜出，不抛类型错误。
    assert (selection.source, selection.day) == (library, FRIDAY)


def test_valuation_observation_day(tmp_path):
    library = usability_valuation_case(tmp_path / "base", variant="base")
    store = DataStore(library.root)
    members = {asset["snapshot_id"] for asset in load_library(store, library)["asset_snapshots"]}
    selection = resolve_defaults(
        store, (library,), "earnings_yield", (WORKBENCH_CODE,), {}, now=POST_MARKET
    )
    assert (selection.source, selection.day) == (library, FRIDAY)
    assert selection.cutoff == close_cutoff(FRIDAY)
    trial = build_trial(
        library, FactorRequest("earnings_yield", (WORKBENCH_CODE,), selection.day, selection.cutoff, {})
    )
    result = compute_factor(store, library, trial.request)
    assert result.rows[0]["value"] == pytest.approx(0.06)
    visible = visible_evidence(store, trial, result, row_index=0)
    assert visible["permitted"]
    report, cap = visible["item"]["inputs"]
    assert {report["snapshot_id"], cap["snapshot_id"]} == members
    assert report["period"] == "2023Q4"
    assert cap["date"] == WORKBENCH_FRIDAY
    assert report["field_evidence"]["net_profit_ex"]["evidence_ref"] == "wb-reports.json"
    assert cap["evidence_ref"] == "wb-cap.json"

    monday = usability_valuation_case(tmp_path / "monday", variant="monday_cap")
    selection = resolve_defaults(
        DataStore(monday.root), (monday,), "earnings_yield", (WORKBENCH_CODE,), {}, now=POST_MARKET
    )
    assert selection.day == MONDAY

    missing = usability_valuation_case(tmp_path / "missing", variant="monday_cap_missing_value")
    selection = resolve_defaults(
        DataStore(missing.root), (missing,), "earnings_yield", (WORKBENCH_CODE,), {}, now=POST_MARKET
    )
    assert selection.day == MONDAY
    assert any(gap["field"] == "market_cap_cny" for gap in selection.gaps)

    without = usability_valuation_case(tmp_path / "without", variant="no_cap")
    selection = resolve_defaults(
        DataStore(without.root), (without,), "earnings_yield", (WORKBENCH_CODE,), {}, now=POST_MARKET
    )
    assert selection.day == MONDAY
    assert any(gap["field"] == "market_cap_cny" for gap in selection.gaps)
    assert any(entry["kind"] == "disclosure" for entry in selection.basis)

    late = usability_valuation_case(tmp_path / "late", variant="late_profit")
    late_store = DataStore(late.root)
    selection = resolve_defaults(
        late_store, (late,), "earnings_yield", (WORKBENCH_CODE,), {}, now=POST_MARKET
    )
    assert selection.day == FRIDAY
    assert any(gap["field"] == "net_profit_ex" for gap in selection.gaps)
    result = compute_factor(
        late_store, late,
        FactorRequest("earnings_yield", (WORKBENCH_CODE,), selection.day, selection.cutoff, {}),
    )
    assert not result.rows


def test_object_identity_at_cutoff(tmp_path, monkeypatch):
    ref = usability_identity_case(tmp_path / "rename", variant="rename")
    store = DataStore(ref.root)
    _forbid_production(monkeypatch)

    # 自动模式初查：截至当前时刻的获准历史区间内可由新名称找到规范代码。
    found = match_objects(store, (ref,), WORKBENCH_NAME, day=None, cutoff=POST_MARKET)
    assert [item["code"] for item in found] == [WORKBENCH_CODE]
    assert found[0]["exact"] and found[0]["unique"]
    # 同一身份的重复登记合并为一个候选，并保留各自出处。
    assert len(found[0]["registrations"]) >= 2

    for needle in (WORKBENCH_CODE, "000123", " 000123 ", WORKBENCH_CODE.lower()):
        assert [item["code"] for item in match_objects(store, (ref,), needle, day=None, cutoff=POST_MARKET)] == [
            WORKBENCH_CODE
        ]
    fuzzy = match_objects(store, (ref,), "示例", day=None, cutoff=POST_MARKET)
    assert [item["code"] for item in fuzzy] == [WORKBENCH_CODE]
    assert not fuzzy[0]["exact"] and not fuzzy[0]["unique"]

    # 行情只到周五：用该代码复核周五身份，展示当时有据的旧名。
    friday = match_objects(store, (ref,), WORKBENCH_CODE, day=FRIDAY, cutoff=close_cutoff(FRIDAY))
    assert [item["code"] for item in friday] == [WORKBENCH_CODE]
    assert friday[0]["name"] == WORKBENCH_OLD_NAME
    assert friday[0]["status"] == "confirmed"

    # 手选周五截止时不能用周一才公开的新名搜索。
    assert match_objects(store, (ref,), WORKBENCH_NAME, day=FRIDAY, cutoff=close_cutoff(FRIDAY)) == []

    duplicate = usability_identity_case(tmp_path / "duplicate", variant="duplicate")
    candidates = match_objects(DataStore(duplicate.root), (duplicate,), WORKBENCH_NAME, day=None, cutoff=POST_MARKET)
    assert {item["code"] for item in candidates} == {WORKBENCH_CODE, WORKBENCH_OTHER}
    assert all(item["exact"] and not item["unique"] for item in candidates)

    masked = usability_identity_case(tmp_path / "masked", variant="masked")
    masked_store = DataStore(masked.root)
    assert match_objects(masked_store, (masked,), WORKBENCH_NAME, day=None, cutoff=POST_MARKET) == []
    by_code = match_objects(masked_store, (masked,), WORKBENCH_CODE, day=None, cutoff=POST_MARKET)
    assert by_code[0]["name_restricted"] and by_code[0]["name"] == "名称受限"

    without = usability_identity_case(tmp_path / "no-registry", variant="no_registry")
    without_store = DataStore(without.root)
    evidenced = match_objects(without_store, (without,), WORKBENCH_CODE, day=None, cutoff=POST_MARKET)
    assert [item["code"] for item in evidenced] == [WORKBENCH_CODE]
    assert evidenced[0]["status"] == "business_fact"
    granted = match_objects(without_store, (without,), WORKBENCH_GRANT_ONLY, day=None, cutoff=POST_MARKET)
    assert [item["status"] for item in granted] == ["unconfirmed"]


def test_initial_search_stays_inside_registered_period(tmp_path):
    """初查也受登记期间约束：历史授权止于上周仍可匹配，始于截止之后的登记不出现。"""
    ref = usability_identity_case(tmp_path / "history", variant="history")
    store = DataStore(ref.root)
    ended = match_objects(store, (ref,), WORKBENCH_CODE, day=None, cutoff=POST_MARKET)
    assert [item["code"] for item in ended] == [WORKBENCH_CODE]
    future = match_objects(store, (ref,), WORKBENCH_OTHER, day=None, cutoff=POST_MARKET)
    assert future == []


def test_pair_beta_uses_proven_calendar_when_observation_price_missing(tmp_path):
    import pandas as pd

    products = _workbench_products()
    store = _workbench_store(tmp_path / "pair", products)
    sessions = ("2024-01-22", "2024-01-23", "2024-01-24", WORKBENCH_THURSDAY, WORKBENCH_FRIDAY, WORKBENCH_MONDAY)
    calendar = [("2024-01-22", True), ("2024-01-23", True), ("2024-01-24", True), (WORKBENCH_THURSDAY, True),
                (WORKBENCH_FRIDAY, True), ("2024-01-27", False), ("2024-01-28", False), (WORKBENCH_MONDAY, True)]
    bars = []
    for index, day in enumerate(sessions[:-1]):
        bars.append(_workbench_bar(WORKBENCH_CODE, day, 10 + index))
        bars.append(_workbench_bar(WORKBENCH_OTHER, day, 20 + index))
    proofs, originals = _workbench_bar_proofs(
        bars, "wb_daily", evidence_ref="wb-pair.json",
        published_at=lambda bar, field: f"{bar['date']}T14:00:00+08:00",
    )
    proofs = _workbench_evidence(store, "wb-pair.json", proofs, originals)
    ref = _workbench_import(
        store,
        tmp_path / "pair-snapshot",
        [
            dict(product_id="wb_daily", table="daily_bars", obtained_at="2024-01-29T18:00:00+08:00",
                 csv=_workbench_csv(bars, list(bars[0]))),
            dict(product_id="wb_calendar", table="calendar", obtained_at="2023-12-01T09:00:00+08:00",
                 source={"published_at": "2023-12-01T09:00:00+08:00"},
                 csv=_workbench_csv(
                     [{"date": day, "is_trading_day": flag} for day, flag in calendar],
                     ["date", "is_trading_day"],
                 )),
            dict(product_id="wb_proofs", table="knowledge_evidence", obtained_at="2024-01-29T18:00:00+08:00",
                 csv=pd.DataFrame(proofs).to_csv(index=False)),
        ],
    )
    selection = resolve_defaults(
        store, (ref,), "pair_hedge_beta", (WORKBENCH_CODE, WORKBENCH_OTHER), {"window": 4}, now=POST_MARKET
    )
    assert (selection.source, selection.day) == (ref, MONDAY)
    result = compute_factor(
        store, ref,
        FactorRequest(
            "pair_hedge_beta", (WORKBENCH_CODE, WORKBENCH_OTHER), selection.day, selection.cutoff, {"window": 4}
        ),
    )
    assert result.rows and not result.gaps


@pytest.mark.parametrize("variant", ["base", "no_cap"])
def test_valuation_compares_published_members_in_workbench(tmp_path, monkeypatch, variant):
    from hetu_quant.ui import factor_page
    from test_factor_workbench import choose_factor, open_factors, run_trial

    library = usability_valuation_case(tmp_path / variant, variant=variant)
    store = DataStore(library.root)
    assert len(published_sources(store)) == (3 if variant == "base" else 2)
    page = open_factors(monkeypatch, tmp_path)
    monkeypatch.setenv("HETU_DATA_ROOT", str(store.root))
    monkeypatch.setattr(factor_page, "workbench_now", lambda: POST_MARKET)
    choose_factor(page, "earnings_yield")
    page.text_input(key="factor_subjects_earnings_yield").set_value(WORKBENCH_CODE).run()
    expected_day = FRIDAY if variant == "base" else MONDAY
    assert page.selectbox(key="factor_source_earnings_yield").value == library.library_id
    assert page.date_input(key="factor_date_earnings_yield").value == expected_day
    captions = [item.value for item in page.caption]
    source_options = page.selectbox(key="factor_source_earnings_yield").options
    assert any("· 数据合集" in label and "尾号" not in label for label in source_options)
    assert any(f"本次请求 {expected_day}" in item and "· 数据合集" in item and "尾号" not in item
               for item in captions)
    assert f"完整版本编号 {library.library_id}" in captions
    assert not page.session_state["factor_attempts"]
    run_trial(page)
    attempt, = page.session_state["factor_attempts"].values()
    assert (attempt.trial.source, attempt.trial.trade_date, attempt.trial.cutoff) == (
        library, expected_day, close_cutoff(expected_day),
    )
    if variant == "base":
        row, = attempt.result.rows
        assert row["value"] == pytest.approx(.06)
        report, cap = row["inputs"]
        assert report["snapshot_id"] != cap["snapshot_id"]
        assert report["field_evidence"]["net_profit_ex"]["evidence_ref"] == "wb-reports.json"
        assert cap["evidence_ref"] == "wb-cap.json"
        print("E/P", expected_day, row["value"], report["snapshot_id"], cap["snapshot_id"])
    else:
        assert not attempt.result.rows
        assert any("分母缺项" in item.value for item in (*page.caption, *page.markdown))
        assert any("2023Q4" in item.value for item in (*page.caption, *page.markdown))
        print("E/P 无市值对照", expected_day, attempt.result.gaps)


def test_historic_native_quotes_remain_available_to_automatic_workbench(tmp_path, monkeypatch):
    from hetu_quant.ui import factor_page
    from test_factor_workbench import choose_factor, open_factors, run_trial

    ref = usability_local_case(tmp_path / "historic", scenario="browser")
    page = open_factors(monkeypatch, tmp_path)
    monkeypatch.setenv("HETU_DATA_ROOT", str(ref.root))
    monkeypatch.setattr(factor_page, "workbench_now", lambda: datetime(2026, 12, 5, 16, tzinfo=CN))
    choose_factor(page, "price_momentum")
    page.text_input(key="factor_subjects_price_momentum").set_value(WORKBENCH_CODE)
    page.number_input(key="factor_param_price_momentum_skip").set_value(0).run()
    assert page.selectbox(key="factor_source_price_momentum").value == ref.snapshot_id
    assert page.date_input(key="factor_date_price_momentum").value == MONDAY
    assert any("交易日历待证" in item.value for item in (*page.caption, *page.markdown))
    run_trial(page)
    attempt, = page.session_state["factor_attempts"].values()
    assert (attempt.trial.source, attempt.trial.trade_date) == (ref, MONDAY)
    assert not attempt.result.rows
    assert any(gap["period"] == str(MONDAY) and "缺收盘价" in gap["reason"] for gap in attempt.result.gaps)
    reference, result = attempt.reference
    assert reference.cutoff == close_cutoff(FRIDAY)
    assert [row["close"] for row in result.rows[0]["inputs"]] == [10, 12]
    assert result.rows[0]["value"] == pytest.approx(.2)
    unnamed = usability_identity_case(tmp_path / "without-registry", variant="no_registry")
    candidates = match_objects(
        DataStore(unnamed.root), (unnamed,), WORKBENCH_CODE,
        day=None, cutoff=datetime(2026, 12, 5, 16, tzinfo=CN),
    )
    assert [(item["code"], item["status"]) for item in candidates] == [(WORKBENCH_CODE, "business_fact")]
    print("跨年自动来源", ref.snapshot_id, attempt.trial.trade_date, "→", reference.trade_date, result.rows[0]["value"])


def test_historic_name_search_uses_date_even_with_automatic_cutoff(tmp_path, monkeypatch):
    from hetu_quant.ui import factor_page
    from test_factor_workbench import choose_factor, compute_button, open_factors

    ref = usability_identity_case(tmp_path / "rename", variant="rename")
    page = open_factors(monkeypatch, tmp_path)
    monkeypatch.setenv("HETU_DATA_ROOT", str(ref.root))
    monkeypatch.setattr(factor_page, "workbench_now", lambda: POST_MARKET)
    choose_factor(page, "price_momentum")
    page.date_input(key="factor_date_price_momentum").set_value(FRIDAY).run()
    field = "factor_subjects_price_momentum"
    page.text_input(key=field).set_value(WORKBENCH_NAME).run()
    assert any("未找到可核对的对象" in item.value for item in page.caption)
    assert compute_button(page).disabled
    assert not page.session_state["factor_attempts"]
    for needle in (WORKBENCH_OLD_NAME, WORKBENCH_CODE):
        page.text_input(key=field).set_value(needle).run()
        assert not compute_button(page).disabled
        assert any(f"{WORKBENCH_OLD_NAME} · {WORKBENCH_CODE}" in item.value for item in page.caption)
    page.button(key="factor_latest_date_price_momentum").click().run()
    page.text_input(key=field).set_value(WORKBENCH_NAME).run()
    assert page.date_input(key="factor_date_price_momentum").value == FRIDAY
    assert any(f"{WORKBENCH_OLD_NAME} · {WORKBENCH_CODE}" in item.value for item in page.caption)
    assert not page.session_state["factor_attempts"]
    print("手选周五拒绝周一新名；旧名、完整代码及自动新名回落周五均显示旧名")
