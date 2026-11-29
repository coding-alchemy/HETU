from dataclasses import replace
from datetime import date

import pytest

from factor_cases import example_query, local_fact_source, local_volume_source
from hetu_quant.factors import close_cutoff, compute_factor


@pytest.mark.parametrize("allowed", [True, False])
def test_preview_routes_by_rights_and_dependencies(tmp_path, allowed):
    from hetu_quant.factors.workbench import build_trial
    from hetu_quant.factors.workbench_inputs import preview_inputs

    _, document, request = example_query("earnings_yield")
    store, source = local_fact_source(tmp_path, {"market_cap": document["tables"]["market_cap"]}, allowed=allowed)
    preview = preview_inputs(store, build_trial(source, request))
    assert preview.can_submit is allowed
    assert ("pending" if allowed else "denied") in {check["state"] for check in preview.checks}


def test_evidence_obeys_cutoff_and_keeps_early_registration():
    from hetu_quant.factors.workbench import build_trial
    from hetu_quant.factors.workbench_inputs import visible_evidence

    source, _, request = example_query("earnings_yield")
    early = build_trial(source, request)
    late = build_trial(source, replace(request, cutoff=request.cutoff.replace(hour=19)))
    early_result = compute_factor(None, source, early.request)
    late_result = compute_factor(None, source, late.request)
    view = visible_evidence(None, early, early_result)
    assert view["rows"][0]["value"] == pytest.approx(0.06)
    assert "2024-01-31T18:00" not in str(view)
    assert visible_evidence(None, late, late_result)["rows"][0]["value"] == pytest.approx(0.08)
    with pytest.raises(ValueError):
        visible_evidence(None, early, late_result)


def test_evidence_rechecks_rights_and_download_scope(tmp_path):
    from hetu_quant.factors.workbench import build_trial
    from hetu_quant.factors.workbench_inputs import visible_evidence

    store, ref = local_volume_source(tmp_path, code="A.SH")
    _, _, request = example_query("traded_amount")
    day = date(2024, 4, 1)
    trial = build_trial(ref, replace(request, subjects=("A.SH",), trade_date=day, cutoff=close_cutoff(day)))
    result = compute_factor(store, ref, trial.request)
    assert visible_evidence(store, trial, result)["rows"][0]["value"] == 15_000_000
    assert not visible_evidence(store, trial, result, row_index=0, operation="download")["permitted"]
    for product in ("factor_daily", "factor_calendar", "factor_proofs"):
        store.config["products"][product]["permission"]["allow_export"] = True
    exported = visible_evidence(store, trial, result, row_index=0, operation="download")
    assert exported["permitted"] and exported["item"]["value"] == 15_000_000
    store.config["products"]["factor_daily"]["permission"]["allowed_uses"] = ["daily_archive"]
    assert not visible_evidence(store, trial, result)["rows"]
    assert result.rows[0]["value"] == 15_000_000


def test_mixed_products_keep_the_authorized_amount(tmp_path, monkeypatch):
    import json

    from hetu_quant.factors.workbench import build_trial
    from hetu_quant.factors.workbench_inputs import preview_inputs

    store, ref = local_volume_source(tmp_path, code="A.SH")
    manifest = store.load_manifest(ref)
    allowed = next(entry for entry in manifest["table_files"] if entry["table"] == "daily_bars")
    manifest["table_files"].append(dict(allowed, product_id="restricted_daily", path="should-not-open.parquet"))
    store.config["products"]["restricted_daily"] = json.loads(json.dumps(store.product("factor_daily")))
    store.config["products"]["restricted_daily"]["permission"]["allowed_uses"] = ["daily_archive"]
    manifest["items"].append({"table": "daily_bars", "product_id": "restricted_daily", "source": {}})
    real_manifest = store.load_manifest
    monkeypatch.setattr(store, "load_manifest", lambda current: manifest if current == ref else real_manifest(current))
    real_range = store.read_range
    reads = []

    def record(*args, **kwargs):
        reads.append(kwargs)
        return real_range(*args, **kwargs)

    monkeypatch.setattr(store, "read_range", record)
    _, _, request = example_query("traded_amount")
    day = date(2024, 4, 1)
    trial = build_trial(ref, replace(request, subjects=("A.SH",), trade_date=day, cutoff=close_cutoff(day)))
    assert preview_inputs(store, trial).can_submit
    result = compute_factor(store, ref, trial.request)
    assert result.rows[0]["value"] == 15_000_000
    daily = [read for read in reads if read["product_id"] == "factor_daily"]
    assert daily and all(read["start"] == read["end"] == day and "close_raw" not in read["columns"] for read in daily)
    assert not any(read["product_id"] == "restricted_daily" for read in reads)


def test_dependency_preview_uses_formula_window(tmp_path):
    from hetu_quant.factors.workbench import build_trial
    from hetu_quant.factors.workbench_inputs import preview_inputs

    store, ref = local_volume_source(tmp_path, code="A.SH")
    _, _, momentum = example_query("price_momentum")
    day = date(2024, 4, 1)
    for skip, expected_end in ((1, "2024-03-29"), (0, "2024-04-01")):
        trial = build_trial(
            ref,
            replace(
                momentum,
                subjects=("A.SH",),
                trade_date=day,
                cutoff=close_cutoff(day),
                parameters={"window": 1, "skip": skip},
            ),
        )
        coverage = preview_inputs(store, trial)
        checks = [check for check in coverage.checks if check["field"] == "行情日期"]
        assert checks and checks[0]["end"].isoformat() == expected_end


def test_revoked_asset_does_not_mask_independent_row(tmp_path):
    import json

    from hetu_data.library import publish_library

    from hetu_quant.factors.workbench import build_trial
    from hetu_quant.factors.workbench_inputs import visible_evidence

    store, left = local_volume_source(tmp_path / "left", code="A.SH")
    right_store, right = local_volume_source(tmp_path / "right", code="B.SH")
    lib = publish_library(
        store,
        asset_snapshots=tuple(
            dict(
                root=str(owner.root),
                snapshot_id=ref.snapshot_id,
                tables=sorted({entry["table"] for entry in owner.load_manifest(ref)["table_files"]}),
            )
            for owner, ref in ((store, left), (right_store, right))
        ),
    )
    _, _, request = example_query("traded_amount")
    day = date(2024, 4, 1)
    trial = build_trial(lib, replace(request, subjects=("A.SH", "B.SH"), trade_date=day, cutoff=close_cutoff(day)))
    result = compute_factor(store, lib, trial.request)
    assert [row["value"] for row in result.rows] == [15_000_000, 15_000_000]
    right_cfg = right_store.root / "data-products.json"
    doc = json.loads(right_cfg.read_text())
    doc["products"]["factor_daily"]["permission"]["allowed_uses"] = ["daily_archive"]
    right_cfg.write_text(json.dumps(doc))
    view = visible_evidence(store, trial, result)
    assert view["status"] == "partial"
    assert [(row["subject"], row["value"]) for row in view["rows"]] == [("A.SH", 15_000_000)]
    assert len(result.rows) == 2


def test_native_close_gap_has_row_coordinate(tmp_path):
    """同股原生 daily_bars：缺行、缺收盘价、缺凭据各自成立，缺口带可回查的行坐标与获准出处。"""
    import json
    from datetime import datetime

    from factor_cases import (
        WORKBENCH_CODE,
        WORKBENCH_FRIDAY,
        WORKBENCH_MONDAY,
        usability_late_close_case,
        usability_late_monday_case,
        usability_local_case,
    )
    from hetu_quant.data import DataStore
    from hetu_quant.factors import FactorRequest
    from hetu_quant.factors.core import CN
    from hetu_quant.factors.workbench import build_trial
    from hetu_quant.factors.workbench_inputs import visible_evidence

    monday = date(2024, 1, 29)

    def momentum(source, day=monday):
        return build_trial(
            source,
            FactorRequest("price_momentum", (WORKBENCH_CODE,), day, close_cutoff(day), {"window": 1, "skip": 0}),
        )

    def gap_on(result, day=WORKBENCH_MONDAY):
        return next(gap for gap in result.gaps if gap["period"] == day and gap["field"] == "close_raw")

    # 1) 手选周一而获准范围内无该日行情行：只报缺行，不披露任何行坐标。
    ref = usability_local_case(tmp_path / "no-row", scenario="source_competition")
    store = DataStore(ref.root)
    trial = momentum(ref)
    result = compute_factor(store, ref, trial.request)
    assert not result.rows
    missing = gap_on(result)
    assert missing["field"] == "close_raw"
    assert "行情缺失" in missing["reason"]
    assert not missing.get("evidence")

    # 2) 周一开盘已证、收盘为空：保留周一，报缺收盘价并带行坐标与获准出处。
    ref = usability_local_case(tmp_path / "browser", scenario="browser")
    store = DataStore(ref.root)
    trial = momentum(ref)
    result = compute_factor(store, ref, trial.request)
    assert not result.rows
    gap = gap_on(result)
    assert gap["field"] == "close_raw"
    assert "缺收盘价" in gap["reason"]
    assert "行情缺失" not in gap["reason"]
    evidence, = gap["evidence"]
    assert (evidence["code"], evidence["date"]) == (WORKBENCH_CODE, WORKBENCH_MONDAY)
    assert evidence["product_id"] == "wb_daily"
    assert evidence["snapshot_id"] == ref.snapshot_id
    assert evidence["source_root"] == str(store.root.resolve())
    assert evidence["source_ref"] == "raw/wb_daily/wb_daily.csv"
    assert evidence["available_at"] == f"{WORKBENCH_MONDAY}T14:00:00+08:00"
    assert evidence["evidence_ref"] == "wb-browser.json"
    assert "close_raw" not in evidence
    projected = visible_evidence(store, trial, result, gap_index=result.gaps.index(gap))
    assert projected["permitted"]
    assert projected["item"]["evidence"][0]["date"] == WORKBENCH_MONDAY

    # 3) 原生收盘为 15 元但其凭据 18:00 才公开：15:00 保留周一，报缺有效凭据，不带出该值与晚间时刻。
    ref = usability_late_close_case(tmp_path / "late-close")
    store = DataStore(ref.root)
    trial = momentum(ref)
    result = compute_factor(store, ref, trial.request)
    assert result.trade_date == monday
    assert not result.rows
    gap = gap_on(result)
    assert gap["field"] == "close_raw"
    assert "缺可核对凭据" in gap["reason"]
    assert not any(item.get("close_raw") == 15 for item in gap["evidence"])
    view = json.dumps(visible_evidence(store, trial, result), ensure_ascii=False, default=str)
    assert "18:00" not in view
    assert '"close_raw": 15' not in view and "close_raw: 15" not in view

    # 4) 整行及其全部公开凭据都始于 18:00：自动定日仍为周五，手选周一不得据此披露该行。
    from hetu_quant.factors.workbench_selection import published_sources, resolve_defaults

    ref = usability_late_monday_case(tmp_path / "late-monday")
    store = DataStore(ref.root)
    selection = resolve_defaults(
        store, published_sources(store), "price_momentum", (WORKBENCH_CODE,), {"window": 1, "skip": 0},
        now=datetime(2024, 1, 29, 16, 0, tzinfo=CN),
    )
    assert selection.day == date.fromisoformat(WORKBENCH_FRIDAY)
    trial = momentum(ref)
    result = compute_factor(store, ref, trial.request)
    assert not result.rows
    gap = gap_on(result)
    assert "行情缺失" in gap["reason"]
    assert not gap.get("evidence")

    # 5) 原对照：字段补证未获准仍报「补证字段未获准」。
    volume_store, volume_ref = local_volume_source(tmp_path / "denied", code="A.SH")
    config = volume_store.root / "data-products.json"
    document = json.loads(config.read_text())
    document["products"]["factor_proofs"]["permission"]["allowed_fields"] = ["amount_cny"]
    config.write_text(json.dumps(document))
    volume_store = DataStore(volume_store.root)
    day = date(2024, 4, 1)
    trial = build_trial(
        volume_ref,
        FactorRequest("price_momentum", ("A.SH",), day, close_cutoff(day), {"window": 1, "skip": 0}),
    )
    denied = compute_factor(volume_store, volume_ref, trial.request)
    assert not denied.rows
    assert any(
        gap["field"] == "close_raw" and "补证字段未获准" in gap["reason"] for gap in denied.gaps
    )

    # 6) 原对照：已证停牌仍报「已证停牌」。
    _, example, request = example_query("traded_amount")
    tables = example["tables"]
    tables["daily_bars"] = [dict(row, code="OTHER") for row in tables["daily_bars"]]
    tables["security_status"] = [
        dict(code="A", date=str(request.trade_date), is_suspended=True, available_at="2024-01-31T14:00:00+08:00")
    ]
    suspended_store, suspended_ref = local_fact_source(tmp_path / "suspended", tables)
    suspended = compute_factor(suspended_store, suspended_ref, request)
    assert not suspended.rows and suspended.gaps[0]["reason"] == "已证停牌"

    # 7) 原对照：原生 index_bars 按其收盘字段处理，分别核对无行、有行缺价和齐全。
    for close, expected_rows in ((30, 1), (None, 0), ("no-row", 0)):
        _, example, request = example_query("price_momentum")
        request = replace(request, parameters={"window": 1, "skip": 0})
        tables = example["tables"]
        tables["daily_bars"] = [
            row for row in tables["daily_bars"] if row["date"] != str(request.trade_date)
        ]
        tables["index_bars"] = [
            dict(code="A", date=str(request.trade_date), close=close, return_basis="price",
                 available_at=f"{request.trade_date}T14:00:00+08:00", source_ref="合成指数原件")
        ] if close != "no-row" else []
        index_store, index_ref = local_fact_source(tmp_path / f"index-{close}", tables)
        indexed = compute_factor(index_store, index_ref, request)
        assert len(indexed.rows) == expected_rows, (close, indexed.rows, indexed.gaps)
        if not expected_rows:
            gap = indexed.gaps[0]
            if close is None:
                assert (gap["subject"], gap["period"], gap["field"]) == ("A", str(request.trade_date), "close")
                assert "缺收盘价" in gap["reason"]
                assert gap["evidence"][0]["source_ref"] == "合成指数原件"
            else:
                assert gap["reason"] == "交易日行情缺失"

    # 8) 观察日有可证行且收盘价缺值，但该日已证停牌：保持已证停牌，且不触发最近可算。
    from factor_cases import usability_suspended_case
    from hetu_quant.factors.workbench_reference import latest_reading

    ref = usability_suspended_case(tmp_path / "suspended-row")
    store = DataStore(ref.root)
    trial = momentum(ref)
    result = compute_factor(store, ref, trial.request)
    assert not result.rows
    gap = gap_on(result)
    assert gap["reason"] == "已证停牌"
    assert "缺收盘价" not in gap["reason"]
    assert not any(
        isinstance(item, dict) and item.get("_workbench_row_state") for item in gap.get("evidence") or ()
    )
    reference, note = latest_reading(
        store, trial, result,
        compute=lambda candidate: compute_factor(store, candidate.source, candidate.request),
    )
    assert reference is None and note == ""
