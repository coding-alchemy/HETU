"""Formal regression tests for quant workbench fixes (issues 01-06, 08, 10, 12, 14, 16)."""

from __future__ import annotations

import builtins
import json
import math
from collections import Counter
from datetime import date, datetime
from importlib.resources import files
from pathlib import Path
from unittest.mock import Mock, patch

import pytest
from hetu_data import DataStore
from hetu_data.browse import BrowseSelection, browse_page
from hetu_data.library import publish_library
from hetu_data.ui.data_page import InputBrowserLocation
from streamlit.testing.v1 import AppTest

from after_close_cases import JAN, make_after_close_source
from backtest_cases import build_case_store
from factor_cases import (
    WORKBENCH_CODE,
    _workbench_bar,
    _workbench_calendar_item,
    _workbench_csv,
    _workbench_import,
    _workbench_library,
    _workbench_names_item,
    _workbench_products,
    _workbench_store,
    local_fact_source,
)
from hetu_quant.after_close import generate_after_close, read_after_close
from hetu_quant.factors import FactorRequest, close_cutoff, compute_factor, list_factors
from hetu_quant.factors.workbench_inputs import visible_evidence
from hetu_quant.reporting import deferred_result_download
from hetu_quant.ui import app as workbench_app
from hetu_quant.ui.factor_navigation import _scopes, _trial_records
from test_factor_workbench import (
    choose_factor,
    compute_button,
    open_factors,
    run_trial,
    shown_reading,
)


def test_01_price_unit_unification_and_edge_cases(tmp_path):
    """Issue 01: yuan vs fen quotes produce identical readings across price factors; preserves gaps & edge cases."""
    day = date(2024, 1, 31)
    results = {}
    for label, day2_price, day2_unit in (("yuan", 12, "元/股"), ("fen", 1200, "分/股")):
        quotes = [
            dict(
                code="A.SH", date=f"2024-01-{d}",
                open=val, open_unit=u, open_currency="CNY",
                high=val, high_unit=u, high_currency="CNY",
                low=val, low_unit=u, low_currency="CNY",
                close=val, close_unit=u, close_currency="CNY",
                amount_cny=100, amount_cny_currency="CNY", amount_cny_unit="元",
                available_at=f"2024-01-{d}T14:55:00+08:00", source_ref=f"orig-{d}",
            )
            for d, val, u in ((29, 10, "元/股"), (30, day2_price, day2_unit), (31, 15, "元/股"))
        ]
        cal = [dict(date=r["date"], is_trading_day=True, available_at=f"{r['date']}T12:00:00+08:00") for r in quotes]
        store, ref = local_fact_source(tmp_path / label, {"daily_bars": quotes, "calendar": cal})
        per_factor = {}
        for fid, params in (
            ("sma", {"window": 3}),
            ("sma_filter", {"window": 3}),
            ("up_amount_share", {"window": 2}),
            ("price_momentum", {"window": 1, "skip": 1}),
            ("average_true_range", {"window": 2}),
        ):
            req = FactorRequest(
                factor_id=fid, subjects=("A.SH",), trade_date=day,
                cutoff=close_cutoff(day), parameters=params,
            )
            out = compute_factor(store, ref, req)
            assert not out.gaps, (label, fid, out.gaps)
            per_factor[fid] = out.rows[0]["value"]
        results[label] = per_factor

    assert math.isclose(results["yuan"]["sma"], 37 / 3, rel_tol=1e-6)
    assert math.isclose(results["fen"]["sma"], results["yuan"]["sma"], rel_tol=1e-6)
    assert results["yuan"]["sma_filter"] == results["fen"]["sma_filter"] == 1
    assert math.isclose(results["yuan"]["up_amount_share"], 1.0, rel_tol=1e-9)
    assert math.isclose(results["fen"]["up_amount_share"], 1.0, rel_tol=1e-9)
    assert math.isclose(results["yuan"]["price_momentum"], 0.2, rel_tol=1e-9)
    assert math.isclose(results["fen"]["price_momentum"], 0.2, rel_tol=1e-9)
    assert math.isclose(results["yuan"]["average_true_range"], results["fen"]["average_true_range"], rel_tol=1e-6)

    # Independent `close` must NOT inherit `close_raw_unit`
    indep_quotes = [
        dict(
            code="A.SH", date=f"2024-01-{d}",
            close=val, close_raw=val * 100, close_raw_unit="分/股", close_raw_currency="CNY",
            available_at=f"2024-01-{d}T14:55:00+08:00", source_ref=f"ind-{d}",
        )
        for d, val in ((29, 10), (30, 12), (31, 15))
    ]
    cal = [dict(date=r["date"], is_trading_day=True, available_at=f"{r['date']}T12:00:00+08:00") for r in indep_quotes]
    store_i, ref_i = local_fact_source(tmp_path / "indep", {"daily_bars": indep_quotes, "calendar": cal})
    out_i = compute_factor(store_i, ref_i, FactorRequest(
        factor_id="sma", subjects=("A.SH",), trade_date=day, cutoff=close_cutoff(day), parameters={"window": 3},
    ))
    assert out_i.rows and math.isclose(out_i.rows[0]["value"], 37 / 3, rel_tol=1e-6)
    assert out_i.rows[0]["unit"] != "分/股"

    # Uncomparable currency (USD vs CNY) must yield a gap instead of silently averaging
    bad_quotes = [
        dict(code="A.SH", date="2024-01-29", close=10, close_unit="元/股", close_currency="CNY",
             available_at="2024-01-29T14:55:00+08:00"),
        dict(code="A.SH", date="2024-01-30", close=12, close_unit="美元/股", close_currency="USD",
             available_at="2024-01-30T14:55:00+08:00"),
        dict(code="A.SH", date="2024-01-31", close=15, close_unit="元/股", close_currency="CNY",
             available_at="2024-01-31T14:55:00+08:00"),
    ]
    store_b, ref_b = local_fact_source(tmp_path / "mixed_ccy", {"daily_bars": bad_quotes, "calendar": cal})
    out_b = compute_factor(store_b, ref_b, FactorRequest(
        factor_id="sma", subjects=("A.SH",), trade_date=day, cutoff=close_cutoff(day), parameters={"window": 3},
    ))
    assert not out_b.rows and out_b.gaps


@pytest.mark.parametrize(("drop_on", "atr", "donchian"), [(0, 2, None), (2, None, 0)])
def test_01_price_range_requires_only_formula_cells(tmp_path, drop_on, atr, donchian):
    day = date(2024, 1, 31)
    bars = [
        dict(code="A.SH", date=f"2024-01-{n}", close=close, high=high, low=low,
             unit="元/股", currency="CNY", available_at=f"2024-01-{n}T14:55:00+08:00")
        for n, close, high, low in ((29, 9, 9.5, 8.5), (30, 11, 12, 10), (31, 11, 11.5, 10.5))
    ]
    del bars[drop_on]["high"], bars[drop_on]["low"]
    calendar = [dict(date=row["date"], is_trading_day=True, available_at=row["available_at"]) for row in bars]
    store, ref = local_fact_source(tmp_path, {"daily_bars": bars, "calendar": calendar})
    for fid, parameters, expected in (
        ("average_true_range", {"window": 2}, atr),
        ("donchian_breakout", {"upper_window": 2, "lower_window": 2}, donchian),
    ):
        result = compute_factor(store, ref, FactorRequest(fid, ("A.SH",), day, close_cutoff(day), parameters))
        if expected is None:
            assert not result.rows and result.gaps[0]["field"] == "high"
        else:
            assert result.rows[0]["value"] == expected and not result.gaps


@pytest.mark.parametrize(("raw", "unit"), [(12, "元/股"), (1_200, "分/股")])
def test_01_cap_and_grid_use_yuan_but_keep_original_quote(tmp_path, raw, unit):
    day = date(2024, 1, 31)
    common = dict(code="A.SH", date=str(day), available_at="2024-01-31T14:55:00+08:00")
    store, ref = local_fact_source(tmp_path, {
        "daily_bars": [dict(common, close_raw=raw, close_raw_unit=unit, close_raw_currency="CNY", source_ref="行情")],
        "shares": [dict(common, total_shares=100, total_shares_unit="股", free_float_shares=100,
                        free_float_shares_unit="股", free_float_definition="合成测试自由流通口径")],
        "calendar": [dict(date=str(day), is_trading_day=True, available_at=common["available_at"])],
    })
    for fid in ("total_market_cap", "free_float_market_cap"):
        result = compute_factor(store, ref, FactorRequest(fid, ("A.SH",), day, close_cutoff(day), {}))
        row, = result.rows
        assert row["value"] == 1_200
        quote = next(item for item in row["inputs"] if "close_raw" in item)
        assert quote["close_raw"] == raw and quote["close_raw_unit"] == unit
    parameters = {"base": 10, "step": 1, "level": 2, "max_levels": 5}
    for fid, params, position, neighbors in (
        ("grid_linear_level", parameters, 2, [12, 13]),
        ("grid_geometric_level", dict(parameters, step=0.1), 1, [11, 12.1]),
    ):
        result = compute_factor(store, ref, FactorRequest(fid, ("A.SH",), day, close_cutoff(day), params))
        detail = result.rows[0]["components"]
        assert detail["position"] == position and not detail["out_of_bounds"]
        assert detail["neighbors"] == pytest.approx(neighbors)


@pytest.mark.parametrize(("friday_product", "thursday_product"), [
    ("ts_a_daily_day", "ts_a_daily_day"), ("cn_a_daily", "ts_a_daily_day"), ("ts_a_daily_day", "cn_a_daily"),
])
def test_02_auto_source_selects_newer_business_date_and_unrelated_latest_library(
    tmp_path, monkeypatch, friday_product, thursday_product,
):
    """Issue 02: auto mode picks library with newer business date even if published earlier or latest is unrelated."""
    products = _workbench_products()
    products["ts_a_daily_day"] = products["wb_daily"]
    products["cn_a_daily"] = products["wb_daily"]
    products["ts_a_daily_day"]["source_api"] = "daily"
    store = _workbench_store(tmp_path, products)
    code = WORKBENCH_CODE
    other = "000999.SZ"

    def make_snap(tag, rows, extra=(), *, product="ts_a_daily_day"):
        return _workbench_import(store, tmp_path / tag, [
            dict(product_id=product, table="daily_bars",
                 obtained_at=rows[-1]["date"] + "T14:55:00+08:00",
                 csv=_workbench_csv(rows, list(rows[0]))),
            *extra,
        ])

    fri = make_snap("fri", [dict(_workbench_bar(code, "2024-01-26", 12), amount_cny=1234)], [
        _workbench_calendar_item(), _workbench_names_item(obtained_at="2024-01-25T09:00:00+08:00"),
    ], product=friday_product)
    thu = make_snap("thu", [dict(_workbench_bar(code, "2024-01-25", 10), amount_cny=456)], [
        _workbench_calendar_item(), _workbench_names_item(obtained_at="2024-01-25T09:00:00+08:00"),
    ], product=thursday_product)
    unrelated = make_snap("other", [dict(_workbench_bar(other, "2024-01-29", 30), amount_cny=999)], [
        _workbench_calendar_item(),
    ])
    pub_a = _workbench_library(store, fri)
    pub_b = _workbench_library(store, thu)
    pub_c = _workbench_library(store, unrelated)
    assert pub_a.library_id != pub_b.library_id != pub_c.library_id

    page = open_factors(monkeypatch, tmp_path)
    monkeypatch.setenv("HETU_DATA_ROOT", str(store.root))
    page.run()
    fid = "traded_amount"
    choose_factor(page, fid)
    page.text_input(key=f"factor_subjects_{fid}").set_value(code).run()
    # Editing must NOT auto-run a trial
    assert not page.session_state.get("factor_attempts")
    assert not compute_button(page).disabled
    run_trial(page)
    attempt = next(iter(page.session_state["factor_attempts"].values()))
    assert attempt.trial.source.library_id == pub_a.library_id
    assert attempt.trial.trade_date == date(2024, 1, 26)
    assert attempt.result.rows[0]["value"] == 1234.0
    assert "1,234" in shown_reading(page)

    # Manual lock to Pub B continues to return Thu 456
    page.selectbox(key=f"factor_source_{fid}").set_value(pub_b.library_id).run()
    run_trial(page)
    latest = list(page.session_state["factor_attempts"].values())[-1]
    assert latest.trial.source.library_id == pub_b.library_id
    assert latest.trial.trade_date == date(2024, 1, 25)
    assert latest.result.rows[0]["value"] == 456.0


def test_03_gap_evidence_revoke_and_restore_without_mutating_frozen_trial(tmp_path, monkeypatch):
    """Issue 03: independently revoke and restore download and prior-close field permission."""
    from hetu_quant.ui import factor_page

    products = _workbench_products()
    products["ts_a_daily_day"] = products["wb_daily"]
    products["ts_a_daily_day"]["source_api"] = "daily"
    products["ts_a_daily_day"]["permission"].update(
        allowed_fields=["code", "date", "close_raw", "source_ref", "provider_pre_close"], allow_export=True,
        allowed_operations=["import", "read", "download"],
    )
    products["wb_calendar"]["permission"]["allow_export"] = True
    store = _workbench_store(tmp_path, products)
    code = WORKBENCH_CODE

    def snap(tag, quotes, extra=()):
        rows = [
            dict(_workbench_bar(code, d, p, open_price=p or 15), provider_pre_close=prior)
            for d, p, prior in quotes
        ]
        return _workbench_import(store, tmp_path / tag, [
            dict(product_id="ts_a_daily_day", table="daily_bars",
                 obtained_at=quotes[-1][0] + "T14:55:00+08:00",
                 csv=_workbench_csv(rows, list(rows[0]))),
            *extra,
        ])

    fri = snap("old", [("2024-01-25", 10, 9), ("2024-01-26", 12, 10)], [
        _workbench_calendar_item(), _workbench_names_item(obtained_at="2024-01-25T09:00:00+08:00"),
    ])
    mon = snap("new", [("2024-01-29", None, 12)])
    _workbench_library(store, fri, mon)

    import streamlit as st
    emit = st.download_button
    payloads = []

    def watch(label, data, *args, **kw):
        if label == "下载该项获准证据":
            payloads.append(data)
        return emit(label, data, *args, **kw)

    monkeypatch.setattr(st, "download_button", watch)
    page = open_factors(monkeypatch, tmp_path)
    monkeypatch.setenv("HETU_DATA_ROOT", str(store.root))
    page.run()
    fid = "price_momentum"
    choose_factor(page, fid)
    page.text_input(key=f"factor_subjects_{fid}").set_value(code).run()
    page.number_input(key=f"factor_param_{fid}_skip").set_value(0).run()
    run_trial(page)
    attempt, = page.session_state["factor_attempts"].values()
    compute = Mock(wraps=factor_page._compute_trial)
    monkeypatch.setattr(factor_page, "_compute_trial", compute)
    frozen_before = json.dumps([attempt.result.rows, attempt.result.gaps], sort_keys=True, default=str)
    originals = {
        path: path.read_bytes() for ref in (fri, mon)
        for path in (store.root / "snapshots" / ref.snapshot_id / "raw").rglob("*.csv")
    }
    assert originals
    page.button(key="factor_evidence_gap_0").click().run()

    # Granted: provider_pre_close == 12 visible everywhere
    vis_ok = visible_evidence(DataStore(store.root), attempt.trial, attempt.result, gap_index=0)
    assert str(vis_ok["item"]["evidence"][0]["provider_pre_close"]) == "12"
    old_download = payloads[-1]
    assert str(json.loads(old_download())["evidence"][0]["provider_pre_close"]) == "12"

    # Revoke provider_pre_close only
    conf = store.root / "data-products.json"
    original_cfg = conf.read_text(encoding="utf-8")
    cfg = json.loads(original_cfg)
    old_store = DataStore(store.root)
    locator = dict(gap_index=0)
    initial_bytes = old_download()
    initial_page, = [item.value for item in page.json if "provider_pre_close" in item.value]
    initial_view = visible_evidence(store, attempt.trial, attempt.result, **locator)
    initial_download = visible_evidence(store, attempt.trial, attempt.result, operation="download", **locator)
    assert initial_view["permitted"] and initial_download == initial_view
    assert json.loads(initial_page) == json.loads(initial_bytes)
    origin = json.loads(initial_bytes)["evidence"][0]
    assert origin["code"] == code and origin["date"] == "2024-01-29"
    assert origin["snapshot_id"] == mon.snapshot_id and origin["source_ref"]
    print("A 初始授权", initial_page, initial_download, initial_bytes.decode("utf-8"))

    cfg["products"]["ts_a_daily_day"]["permission"]["allowed_operations"].remove("download")
    conf.write_text(json.dumps(cfg), encoding="utf-8")
    for reader in (store, old_store):
        assert visible_evidence(reader, attempt.trial, attempt.result, **locator) == initial_view
        denied = visible_evidence(reader, attempt.trial, attempt.result, operation="download", **locator)
        assert not denied["permitted"] and "item" not in denied
    with pytest.raises(PermissionError, match="下载许可") as refused:
        old_download()
    payloads.clear()
    page.run()
    assert not page.exception and not payloads
    assert initial_page in [item.value for item in page.json]
    assert any("下载许可" in item.value for item in page.caption)
    print("B 仅撤下载", initial_page, denied, repr(refused.value))

    conf.write_text(original_cfg, encoding="utf-8")
    cfg = json.loads(original_cfg)
    page.run()
    assert not page.exception
    assert initial_page in [item.value for item in page.json]
    restored_download = visible_evidence(store, attempt.trial, attempt.result, operation="download", **locator)
    assert restored_download == initial_download
    assert payloads[-1]() == initial_bytes == old_download()
    assert list(page.session_state["factor_attempts"].values()) == [attempt]
    print("C 恢复下载", initial_page, restored_download, payloads[-1]().decode("utf-8"))

    allowed = ["code", "date", "close_raw", "source_ref"]
    full = [*allowed, "provider_pre_close"]
    for label, changes in (
        ("初始完整许可", {}),
        ("export_fields", {"export_fields": allowed}),
        ("allowed_export_fields", {"allowed_export_fields": allowed}),
        ("两份白名单交集", {"export_fields": full, "allowed_export_fields": allowed}),
        ("恢复完整许可", {}),
    ):
        cfg = json.loads(original_cfg)
        cfg["products"]["ts_a_daily_day"]["permission"].update(changes)
        conf.write_text(json.dumps(cfg), encoding="utf-8")
        payloads.clear()
        page.run()
        assert not page.exception and initial_page in [item.value for item in page.json]
        assert visible_evidence(old_store, attempt.trial, attempt.result, **locator) == initial_view
        api = visible_evidence(old_store, attempt.trial, attempt.result, operation="download", **locator)
        old_bytes, new_bytes = old_download(), payloads[-1]()
        assert api["permitted"] and old_bytes == new_bytes and json.loads(old_bytes) == api["item"]
        quote = api["item"]["evidence"][0]
        assert {field: quote[field] for field in allowed} == {field: origin[field] for field in allowed}
        if changes:
            assert "provider_pre_close" not in old_bytes.decode() and "provider_pre_close" not in new_bytes.decode()
        else:
            assert old_bytes == new_bytes == initial_bytes
        print(json.dumps({
            "stage": label, "page": json.loads(initial_page), "download_api": api,
            "old_callback": json.loads(old_bytes), "new_callback": json.loads(new_bytes),
        }, ensure_ascii=False))

    cfg["products"]["ts_a_daily_day"]["permission"]["export_fields"] = []
    conf.write_text(json.dumps(cfg), encoding="utf-8")
    assert visible_evidence(store, attempt.trial, attempt.result, **locator) == initial_view
    with pytest.raises(PermissionError, match="下载许可"):
        old_download()

    # Revoke provider_pre_close only.
    cfg = json.loads(original_cfg)
    cfg["products"]["ts_a_daily_day"]["permission"]["allowed_fields"] = allowed
    conf.write_text(json.dumps(cfg), encoding="utf-8")
    assert "provider_pre_close" not in json.loads(old_download())["evidence"][0]
    payloads.clear()
    page.run()

    for reader in (store, old_store, DataStore(store.root)):
        for operation in ("view", "download"):
            projected = visible_evidence(reader, attempt.trial, attempt.result, gap_index=0, operation=operation)
            assert "provider_pre_close" not in projected["item"]["evidence"][0]
            assert projected["item"]["evidence"][0]["code"] == code
    assert all("provider_pre_close" not in item.value for item in page.json)
    dl_revoked = json.loads(payloads[-1]())
    assert "provider_pre_close" not in dl_revoked["evidence"][0]
    assert dl_revoked["evidence"][0]["code"] == code

    # Restore permission: 12 reappears on same frozen trial; frozen trial never mutated
    conf.write_text(original_cfg, encoding="utf-8")
    payloads.clear()
    page.run()
    vis_restored = visible_evidence(DataStore(store.root), attempt.trial, attempt.result, gap_index=0)
    assert str(vis_restored["item"]["evidence"][0]["provider_pre_close"]) == "12"
    assert str(json.loads(payloads[-1]())["evidence"][0]["provider_pre_close"]) == "12"
    assert str(json.loads(old_download())["evidence"][0]["provider_pre_close"]) == "12"
    old_store.config["products"]["ts_a_daily_day"]["permission"]["allowed_fields"] = allowed
    limited = visible_evidence(old_store, attempt.trial, attempt.result, gap_index=0)["item"]
    restored = visible_evidence(store, attempt.trial, attempt.result, gap_index=0)["item"]
    assert "provider_pre_close" not in limited["evidence"][0]
    assert str(restored["evidence"][0]["provider_pre_close"]) == "12"
    assert json.dumps([attempt.result.rows, attempt.result.gaps], sort_keys=True, default=str) == frozen_before
    assert all(path.read_bytes() == content for path, content in originals.items())
    compute.assert_not_called()
    print("独立字段撤权和恢复、内存收窄、冻结缺口和原件字节均通过，重新计算 0 次")


def test_03_daily_evidence_applies_export_scope_to_inputs_and_reading(tmp_path, monkeypatch):
    import streamlit as st

    from test_factor_workbench import _two_day_amount_store

    store = _two_day_amount_store(tmp_path)
    config_path = store.root / "data-products.json"
    config = json.loads(config_path.read_text())
    for product in config["products"].values():
        product["permission"]["allowed_operations"] = ["read", "download"]
    config_path.write_text(json.dumps(config))
    callbacks = []
    emit = st.download_button

    def watch(label, data, *args, **kwargs):
        if label == "下载该项获准证据":
            callbacks.append(data)
        return emit(label, data, *args, **kwargs)

    monkeypatch.setattr(st, "download_button", watch)
    page = open_factors(monkeypatch, tmp_path)
    choose_factor(page, "traded_amount")
    page.selectbox(key="factor_source_traded_amount").set_value("按日数据").run()
    page.text_input(key="factor_subjects_traded_amount").set_value("A.SH")
    page.date_input(key="factor_date_traded_amount").set_value(date(2024, 1, 31)).run()
    run_trial(page)
    attempt, = page.session_state["factor_attempts"].values()
    page.button(key="factor_evidence_row_0").click().run()
    assert not page.exception
    old = callbacks[-1]
    initial = old()
    assert json.loads(initial)["value"] == 200

    permission = config["products"]["bars"]["permission"]
    permission["export_fields"] = ["code", "date"]
    config_path.write_text(json.dumps(config))
    callbacks.clear()
    page.run()
    assert not page.exception
    assert any(json.loads(item.value).get("value") == 200 for item in page.json)
    download = old()
    assert callbacks[-1]() == download and "amount_cny" not in download.decode()
    projected = json.loads(download)
    assert "value" not in projected and "components" not in projected
    quote, = projected["inputs"]
    assert (quote["code"], quote["date"]) == ("A.SH", "2024-01-31")
    print("按日字段级导出", projected)
    permission.pop("export_fields")
    config_path.write_text(json.dumps(config))
    assert old() == initial
    assert list(page.session_state["factor_attempts"].values()) == [attempt]


@pytest.mark.parametrize("obtained", ["14:55:00", "18:00:00"])
def test_04_archive_missing_close_shows_recent_computable_reference(tmp_path, monkeypatch, obtained):
    """Issue 04: archive replay missing close on Jan 29 keeps primary gap and shows Jan 26 +20% reference."""
    products = _workbench_products()
    products["ts_a_daily_day"] = products["wb_daily"]
    products["ts_a_daily_day"]["source_api"] = "daily"
    store = _workbench_store(tmp_path, products)
    code = WORKBENCH_CODE

    def snap(tag, quotes, extra=()):
        rows = [
            dict(_workbench_bar(code, d, p, open_price=p or 15), provider_pre_close=prior)
            for d, p, prior in quotes
        ]
        return _workbench_import(store, tmp_path / tag, [
            dict(product_id="ts_a_daily_day", table="daily_bars",
                 obtained_at=quotes[-1][0] + f"T{obtained if tag == 'old' else '14:55:00'}+08:00",
                 csv=_workbench_csv(rows, list(rows[0]))),
            *extra,
        ])

    fri = snap("old", [("2024-01-25", 10, 9), ("2024-01-26", 12, 10)], [
        _workbench_calendar_item(), _workbench_names_item(obtained_at="2024-01-25T09:00:00+08:00"),
    ])
    mon = snap("new", [("2024-01-29", None, 12)])
    ref = _workbench_library(store, fri, mon)

    page = open_factors(monkeypatch, tmp_path)
    monkeypatch.setenv("HETU_DATA_ROOT", str(store.root))
    page.run()
    fid = "price_momentum"
    choose_factor(page, fid)
    page.text_input(key=f"factor_subjects_{fid}").set_value(code).run()
    page.number_input(key=f"factor_param_{fid}_skip").set_value(0).run()
    # window=2 hits missing_value on Jan 29 with no computable prior day -> reports checked range
    page.number_input(key=f"factor_param_{fid}_window").set_value(2).run()
    run_trial(page)
    att_none = list(page.session_state["factor_attempts"].values())[-1]
    assert att_none.reference is None and "已核查" in (att_none.reference_note or "")

    # window=1 makes 2024-01-26 computable (+20%) while keeping 2024-01-29 primary missing-close gap
    page.number_input(key=f"factor_param_{fid}_window").set_value(1).run()
    run_trial(page)
    attempt = list(page.session_state["factor_attempts"].values())[-1]
    assert attempt.trial.trade_date == date(2024, 1, 29)
    assert not attempt.result.rows and attempt.result.gaps
    friday = date(2024, 1, 26)
    direct = compute_factor(store, ref, FactorRequest(
        fid, (code,), friday, close_cutoff(friday), {"window": 1, "skip": 0}, archive_replay=True,
    ))
    if obtained == "18:00:00":
        assert not direct.rows
        assert attempt.reference is None and "已核查" in attempt.reference_note
        assert not any("+20%" in item.value for item in page.markdown)
        return
    assert attempt.reference is not None
    ref_trial, ref_result = attempt.reference
    assert ref_trial.trade_date == friday and ref_trial.cutoff == close_cutoff(friday)
    assert ref_result.rows == direct.rows
    assert math.isclose(ref_result.rows[0]["value"], 0.2, rel_tol=1e-9)
    captions = "\n".join(c.value for c in page.caption)
    assert "最近可算" in captions and "2024-01-26" in captions


def test_05_and_08_missing_directory_and_historical_effective_name(tmp_path, monkeypatch):
    """Issues 05 & 08: authorized canonical code works without directory; historical day rejects future name."""
    # Issue 05: missing security directory
    products = _workbench_products()
    products["ts_a_daily_day"] = products["wb_daily"]
    products["ts_a_daily_day"]["source_api"] = "daily"
    store5 = _workbench_store(tmp_path / "i05", products)
    code = "000123.SZ"
    snap5 = _workbench_import(store5, tmp_path / "i05-raw", [
        dict(product_id="ts_a_daily_day", table="daily_bars", obtained_at="2024-01-26T14:55:00+08:00",
             csv=_workbench_csv([dict(_workbench_bar(code, "2024-01-26", 15), amount_cny=15_000_000)],
                                list(_workbench_bar(code, "2024-01-26", 15)))),
        _workbench_calendar_item(),
    ])
    _workbench_library(store5, snap5)

    page = open_factors(monkeypatch, tmp_path / "i05-app")
    monkeypatch.setenv("HETU_DATA_ROOT", str(store5.root))
    page.run()
    choose_factor(page, "traded_amount")
    # Unrelated canonical code without authorized rows must remain disabled
    page.text_input(key="factor_subjects_traded_amount").set_value("000999.SZ").run()
    assert compute_button(page).disabled
    # Authorized canonical code confirms as 名称待证 and computes 15,000,000
    page.text_input(key="factor_subjects_traded_amount").set_value(code).run()
    assert not compute_button(page).disabled
    assert any("名称待证" in c.value for c in page.caption)
    run_trial(page)
    att, = page.session_state["factor_attempts"].values()
    assert att.result.rows[0]["value"] == 15_000_000.0

    # Issue 08: historical observation date 2024-04-02 must use 前名 and reject 后名
    store8, snap8 = build_case_store(tmp_path / "i08", dict(
        root_config=True,
        obtained_at="2024-04-03T16:00:00+08:00",
        csvs={
            "daily_bars": (
                "code,date,open_raw,high_raw,low_raw,close_raw,volume_shares,amount_cny\n"
                "000123.SZ,2024-04-02,10,11,9,10,50,501\n"
                "000123.SZ,2024-04-03,10,11,9,10,50,502\n"
            ),
            "calendar": "date,is_trading_day\n2024-04-02,true\n2024-04-03,true\n",
            "security_observations": (
                "code,date,name,market,status\n"
                "000123.SZ,2024-04-02,前名,SZ,normal\n"
                "000123.SZ,2024-04-03,后名,SZ,normal\n"
            ),
        },
        table_products={
            "daily_bars": ("ts_a_daily_day", "daily"),
            "calendar": ("cal", "calendar"),
            "security_observations": ("obs", "obs"),
        },
        permissions={
            t: dict(allowed_uses=["daily_archive", "factor_calculation"], allowed_operations=["import", "read"])
            for t in ("daily_bars", "calendar", "security_observations")
        },
    ))
    publish_library(store8, asset_snapshots=[
        dict(root=str(store8.root), snapshot_id=snap8.snapshot_id,
             tables=["daily_bars", "calendar", "security_observations"]),
    ])
    p8 = open_factors(monkeypatch, tmp_path / "i08-app")
    monkeypatch.setenv("HETU_DATA_ROOT", str(store8.root))
    p8.run()
    choose_factor(p8, "traded_amount")
    p8.date_input(key="factor_date_traded_amount").set_value(date(2024, 4, 2)).run()
    # Canonical code on 2024-04-02 shows 前名 (not 后名)
    p8.text_input(key="factor_subjects_traded_amount").set_value("000123.SZ").run()
    caps = "\n".join(c.value for c in p8.caption)
    assert "前名 · 000123.SZ" in caps and "后名 · 000123.SZ" not in caps
    # Future name 后名 on 2024-04-02 must be rejected
    p8.text_input(key="factor_subjects_traded_amount").set_value("后名").run()
    assert compute_button(p8).disabled
    # Effective name 前名 on 2024-04-02 succeeds
    p8.text_input(key="factor_subjects_traded_amount").set_value("前名").run()
    assert not compute_button(p8).disabled
    run_trial(p8)
    att8 = list(p8.session_state["factor_attempts"].values())[-1]
    assert att8.result.rows[0]["value"] == 501.0


def test_06_all_103_factor_cards_updated_and_example_flow_isolated(tmp_path, monkeypatch):
    """Issue 06: zero outdated teaching-dropdown instructions across all 103 cards; real example flow works."""
    folder = files("hetu_quant.factors")
    defs = list_factors()
    assert len(defs) == 103
    for definition in defs:
        text = folder.joinpath("cards", f"{definition.factor_id}.md").read_text(encoding="utf-8")
        assert "工作台选择「教学样例」" not in text, definition.factor_id
        assert "完整档案 · 公式与示例" in text and "下载本示例输入（JSON）" in text, definition.factor_id
        assert f"`{definition.example_id}.json`" in text, definition.factor_id

    # Spot-check real workbench example entry, download payload, and draft isolation on 3 factor types
    import streamlit as st
    emit = st.download_button
    captured: dict[str, bytes] = {}

    def spy_dl(label, data, *args, **kw):
        if label == "下载本示例输入（JSON）":
            captured[kw.get("key", label)] = data
        return emit(label, data, *args, **kw)

    monkeypatch.setattr(st, "download_button", spy_dl)
    page = open_factors(monkeypatch, tmp_path)
    page.run()
    for fid in ("sma", "up_amount_share", "roe"):
        choose_factor(page, fid)
        page.text_input(key=f"factor_subjects_{fid}").set_value("DRAFT.SH").run()
        page.button(key="factor_load_teaching").click().run()
        assert not page.exception
        expected_example = next(d.example_id for d in defs if d.factor_id == fid)
        expected_bytes = folder.joinpath("examples", f"{expected_example}.json").read_bytes()
        assert captured[f"factor_example_download_{fid}"] == expected_bytes
        page.button(key=f"factor_example_exit_{fid}").click().run()
        assert not page.exception
        assert page.text_input(key=f"factor_subjects_{fid}").value == "DRAFT.SH"


def test_10_archive_requery_preserves_complementary_provenance_and_product_filter(tmp_path):
    """Issue 10: archive requery preserves equal-value quote provenance, product filter, order independence & revoke."""
    day = date(2024, 4, 1)
    bar_csv = (
        "code,date,open_raw,high_raw,low_raw,close_raw,volume_shares,amount_cny\n"
        "000123.SZ,2024-04-01,100,102,99,101,10,1010\n"
    )
    store_a, snap_a = build_case_store(tmp_path / "a", dict(
        root_config=True, obtained_at="2024-04-01T14:50:00+08:00",
        csvs={"daily_bars": bar_csv},
        table_products={"daily_bars": ("quotes", "daily")},
        permissions={"daily_bars": dict(
            allowed_uses=["daily_archive", "factor_calculation"], allowed_operations=["import", "read"],
            allowed_fields=["close_raw", "source_ref"],
        )},
    ))
    store_b, snap_b = build_case_store(tmp_path / "b", dict(
        root_config=True, obtained_at="2024-04-01T14:55:00+08:00",
        csvs={"daily_bars": bar_csv},
        table_products={"daily_bars": ("mirror", "daily")},
        permissions={"daily_bars": dict(
            allowed_uses=["daily_archive", "factor_calculation"], allowed_operations=["import", "read"],
            allowed_fields=["code", "date", "close_raw"],
        )},
    ))
    for order_name, assets in (
        ("ab", [
            dict(root=str(store_a.root), snapshot_id=snap_a.snapshot_id, tables=["daily_bars"]),
            dict(root=str(store_b.root), snapshot_id=snap_b.snapshot_id, tables=["daily_bars"]),
        ]),
        ("ba", [
            dict(root=str(store_b.root), snapshot_id=snap_b.snapshot_id, tables=["daily_bars"]),
            dict(root=str(store_a.root), snapshot_id=snap_a.snapshot_id, tables=["daily_bars"]),
        ]),
    ):
        lib = publish_library(store_a, asset_snapshots=assets)
        sel = BrowseSelection(
            source=lib, purpose="factor_calculation", table="daily_bars",
            columns=("code", "date", "close_raw", "source_ref"), subjects=("000123.SZ",),
            start=day, end=day, cutoff=close_cutoff(day), archive_replay=True,
        )
        page = browse_page(
            store_a, sel, scopes=tuple(_scopes(store_a, sel)), page=1, page_size=25,
            evidence_reader=lambda s, sc: _trial_records(store_a, s, sc),
        )
        assert len(page.rows) == 1, order_name
        row = page.rows.iloc[0]
        assert row["close_raw"] == 101.0 and "quotes" in str(row["source_ref"])
        assert row["source_ref_origin"]["snapshot_id"] == snap_a.snapshot_id
        assert row["snapshot_id"] == snap_b.snapshot_id

        # Explicit product filter `quotes` must keep its authorized row (not drop to 0)
        sel_prod = BrowseSelection(
            source=lib, purpose="factor_calculation", table="daily_bars",
            columns=("code", "date", "close_raw", "source_ref"), subjects=("000123.SZ",),
            start=day, end=day, product_id="quotes", cutoff=close_cutoff(day), archive_replay=True,
        )
        page_prod = browse_page(
            store_a, sel_prod, scopes=tuple(_scopes(store_a, sel_prod)), page=1, page_size=25,
            evidence_reader=lambda s, sc: _trial_records(store_a, s, sc),
        )
        assert len(page_prod.rows) == 1 and "quotes" in str(page_prod.rows.iloc[0]["source_ref"])

    # Revoking source_ref hides ONLY provenance, keeping the 101.0 row
    cfg_path = store_a.root / "data-products.json"
    cfg = json.loads(cfg_path.read_text(encoding="utf-8"))
    cfg["products"]["quotes"]["permission"]["allowed_fields"] = ["close_raw"]
    cfg_path.write_text(json.dumps(cfg), encoding="utf-8")
    revoked_page = browse_page(
        DataStore(store_a.root), sel, scopes=tuple(_scopes(DataStore(store_a.root), sel)), page=1, page_size=25,
        evidence_reader=lambda s, sc: _trial_records(DataStore(store_a.root), s, sc),
    )
    assert len(revoked_page.rows) == 1 and revoked_page.rows.iloc[0]["close_raw"] == 101.0
    assert not revoked_page.rows.iloc[0]["source_ref"]


@pytest.mark.parametrize("variant", ["ref_first", "code_first", "different_price"])
def test_10_archive_adjudication_keeps_only_supported_reference_and_bring_in(tmp_path, monkeypatch, variant):
    from test_factor_workbench_review import _browse_quote_asset

    day = date(2024, 4, 2)
    fields = ["date", "open_raw", "high_raw", "low_raw", "close_raw", "volume_shares", "amount_cny"]
    different = variant == "different_price"
    a, receipt_a = _browse_quote_asset(
        tmp_path / "a", "quotes", [(day, 999 if different else 101, 830)],
        ["date", "source_ref"] if different else [*fields, "source_ref"],
    )
    b, receipt_b = _browse_quote_asset(tmp_path / "b", "quotes", [(day, 101, 830)], ["code", *fields])
    assets = [
        dict(root=str(owner.root), snapshot_id=ref.snapshot_id, tables=["daily_bars"])
        for owner, ref in ((a, receipt_a), (b, receipt_b))
    ]
    if variant == "code_first":
        assets.reverse()
    if not different:
        c, receipt_c = _browse_quote_asset(
            tmp_path / "c", "comparison", [(day, 101, 831)], ["code", *fields, "source_ref"],
        )
        basis = "evidence/quote-policy.json"
        (a.root / basis).write_text(json.dumps(dict(
            purpose="daily_archive", primary_product_id="quotes", compared_product_ids=["comparison"],
            fields=["amount_cny"], basis="合成报价对照", codes=["A.SH"], start=str(day), end=str(day),
            object_days={f"A.SH/{day}": {}},
        )), encoding="utf-8")
        next(asset for asset in assets if asset["root"] == str(a.root))["source_policy"] = dict(
            primary_product_id="quotes", basis_ref=basis,
        )
        assets.append(dict(root=str(c.root), snapshot_id=receipt_c.snapshot_id, tables=["daily_bars"]))
    library = publish_library(a, asset_snapshots=assets)
    page = open_factors(monkeypatch, tmp_path)
    monkeypatch.setenv("HETU_DATA_ROOT", str(a.root))
    location = InputBrowserLocation(
        library, "daily_bars", ("A.SH",), (day, day), "SH",
        datetime.fromisoformat("2024-04-04T15:00:00+08:00"), True,
    )

    def query():
        page.session_state["next_page"] = "数据"
        page.session_state["factor_data_mode"] = "因子输入"
        page.session_state["factor_browser_location"] = location
        page.run()
        page.multiselect(key="factor_browser_fields_daily_bars").set_value(
            ["date", "close_raw", "amount_cny", "source_ref"],
        )
        page.selectbox(key="factor_browser_order_daily_bars").set_value("close_raw")
        page.button(key="factor_browser_query_submit").click().run()
        assert not page.exception
        frame = next(table.value for table in page.dataframe if "close_raw" in table.value)
        assert frame.close_raw.tolist() == [101] and frame.amount_cny.tolist() == [830]
        page.button(key="factor_browser_to_trial").click().run()
        return page.session_state["factor_browse_context_up_amount_share"]

    context = query()
    assert context["snapshot_id"] == receipt_b.snapshot_id
    assert context["coordinate"] == str(day)
    if different:
        assert "source_ref_origin" not in context
    else:
        origin = context["source_ref_origin"]
        assert (origin["source_root"], origin["snapshot_id"], origin["product_id"]) == (
            str(a.root), receipt_a.snapshot_id, "quotes",
        )
        config = a.root / "data-products.json"
        latest = json.loads(config.read_bytes())
        latest["products"]["quotes"]["permission"]["allowed_fields"].remove("source_ref")
        config.write_text(json.dumps(latest), encoding="utf-8")
        context = query()
        assert context["snapshot_id"] == receipt_b.snapshot_id and "source_ref_origin" not in context


@pytest.mark.parametrize("malformed", [
    '{"snapshot_id": "bad", "broken": ', '{"snapshot_id":"bad","table_files":[null]}',
])
def test_12_corrupt_unselected_snapshot_isolated_across_quant_pages(tmp_path, monkeypatch, malformed):
    """Issue 12: isolated manifest damage preserves usable data, research and backtest menus."""
    store, good = build_case_store(tmp_path / "data", dict(
        root_config=True, obtained_at="2024-04-01T16:00:00+08:00",
        csvs={"daily_bars": "code,date,close_raw\nA.SH,2024-04-01,10\n"},
        table_products={"daily_bars": ("quotes", "daily")},
    ))
    bad = store.root / "snapshots" / "bad"
    bad.mkdir(parents=True, exist_ok=True)
    manifest = bad / "manifest.json"
    manifest.write_text(malformed, encoding="utf-8")
    monkeypatch.setenv("HETU_DATA_ROOT", str(store.root))
    monkeypatch.setenv("HETU_QUANT_ROOT", str(store.root))
    page = AppTest.from_file(workbench_app.__file__, default_timeout=60).run()
    for target_page in ("数据", "研究提交", "回测"):
        page.sidebar.radio(key="page_nav").set_value(target_page).run()
        assert not page.exception, (target_page, [e.value for e in page.exception])
        assert any(good.snapshot_id in s.options for s in page.selectbox), target_page
        assert all("bad" not in s.options for s in page.selectbox), target_page
    repaired = json.loads((bad.parent / good.snapshot_id / "manifest.json").read_bytes())
    manifest.write_text(json.dumps(dict(repaired, snapshot_id="bad")), encoding="utf-8")
    for target_page in ("数据", "研究提交", "回测"):
        page.sidebar.radio(key="page_nav").set_value(target_page).run()
        assert not page.exception and any("bad" in s.options for s in page.selectbox), target_page


def test_14_after_close_reopen_reuses_manifests_and_enforces_live_download_revoke(tmp_path, monkeypatch):
    """Issue 14: reopening after-close result reuses verified manifests and blocks download after revoke."""
    store, snap = make_after_close_source(tmp_path / "data")
    lib = publish_library(store, asset_snapshots=[
        dict(root=str(store.root), snapshot_id=snap.snapshot_id,
             tables=["daily_bars", "calendar", "knowledge_evidence"]),
    ])
    ref = generate_after_close(store, lib, trade_date=JAN, output_root=tmp_path / "research")
    monkeypatch.setenv("HETU_QUANT_ROOT", str(tmp_path / "research"))
    monkeypatch.setenv("HETU_DATA_ROOT", str(store.root))
    page = AppTest.from_file(workbench_app.__file__, default_timeout=60).run()

    def count_manifest_opens(action):
        counts = Counter()
        orig_open = builtins.open

        def spy_open(file, *args, **kwargs):
            p = Path(file) if isinstance(file, (str, Path)) else None
            if p is not None and p.name == "manifest.json":
                try:
                    rel = p.resolve().relative_to(store.root.resolve())
                    counts[rel.parts[0]] += 1
                except ValueError:
                    pass
            return orig_open(file, *args, **kwargs)

        with patch("builtins.open", spy_open):
            return action(), counts

    read_res, read_counts = count_manifest_opens(lambda: read_after_close(ref))
    assert next(r for r in read_res["observations"] if r["code"] == "VOL_01")["close_raw"] == 10.0
    assert read_counts["libraries"] <= 2 and read_counts["snapshots"] <= 2

    _, ui_counts = count_manifest_opens(lambda: page.sidebar.radio(key="page_nav").set_value("结果与导出").run())
    assert not page.exception
    assert ui_counts["libraries"] <= 4 and ui_counts["snapshots"] <= 6

    # Live permission revocation still blocks actual deferred download
    policy = store.root / "data-products.json"
    doc = json.loads(policy.read_text(encoding="utf-8"))
    for prod in doc["products"].values():
        prod.setdefault("permission", {})["allowed_uses"] = ["daily_archive"]
        prod["permission"]["allow_export"] = False
    policy.write_text(json.dumps(doc), encoding="utf-8")
    with pytest.raises(PermissionError):
        deferred_result_download(ref)


def test_16_data_page_lookup_caches_redraw_and_invalidates_on_permission_change(tmp_path, monkeypatch):
    """Issue 16: name lookup caches across unrelated redraws and invalidates when query or permissions change."""
    day = date(2024, 4, 2)
    store, snap = build_case_store(tmp_path / "data", dict(
        root_config=True,
        obtained_at="2024-04-02T14:00:00+08:00",
        csvs={
            "daily_bars": (
                "code,date,open_raw,high_raw,low_raw,close_raw,volume_shares,amount_cny\n"
                "000123.SZ,2024-04-02,10,11,9,10,50,501\n"
            ),
            "security_observations": "code,date,name,market,status\n000123.SZ,2024-04-02,北方示例,SZ,normal\n",
        },
        table_products={
            "daily_bars": ("quotes", "daily"),
            "security_observations": ("obs", "obs"),
        },
        permissions={
            t: dict(allowed_uses=["daily_archive", "factor_calculation"], allowed_operations=["import", "read"])
            for t in ("daily_bars", "security_observations")
        },
    ))
    lib = publish_library(store, asset_snapshots=[
        dict(root=str(store.root), snapshot_id=snap.snapshot_id, tables=["daily_bars", "security_observations"]),
    ])
    import hetu_quant.ui.factor_navigation as nav_mod
    calls = []
    orig_candidates = nav_mod.object_candidates

    def spy_candidates(*args, **kwargs):
        calls.append(args)
        return orig_candidates(*args, **kwargs)

    monkeypatch.setattr(nav_mod, "object_candidates", spy_candidates)
    monkeypatch.setenv("HETU_DATA_ROOT", str(store.root))
    monkeypatch.setenv("HETU_QUANT_ROOT", str(tmp_path / "research"))
    page = AppTest.from_file(workbench_app.__file__, default_timeout=60).run()
    page.sidebar.radio(key="page_nav").set_value("数据").run()
    page.radio(key="factor_data_mode").set_value("因子输入").run()
    page.selectbox(key="factor_browser_source").set_value(f"库 · {lib.library_id}").run()
    page.date_input(key="factor_browser_dates").set_value((day, day))
    page.text_input(key="factor_browser_codes").set_value("000123.SZ")
    page.button(key="factor_browser_query_submit").click().run()
    page.text_input(key="factor_browser_search").set_value("北方示例")
    page.button(key="factor_browser_find").click().run()
    assert not page.exception
    assert len(calls) == 1
    assert any("000123.SZ" in str(opt) for opt in page.selectbox(key="factor_browser_match").options)

    # Unrelated redraw must hit cache (0 additional lookup calls)
    page.run()
    assert len(calls) == 1

    # Revoking security_observations permission must invalidate lookup cache immediately
    cfg_path = store.root / "data-products.json"
    cfg = json.loads(cfg_path.read_text(encoding="utf-8"))
    cfg["products"]["obs"]["permission"]["allowed_uses"] = ["daily_archive"]
    cfg_path.write_text(json.dumps(cfg), encoding="utf-8")
    page.run()
    assert len(calls) == 2
    assert not any(s.key == "factor_browser_match" for s in page.selectbox)


@pytest.mark.parametrize("source_kind", ["legacy", "daily"])
def test_16_save_follows_submitted_permissions_and_actual_parquet_dependencies(tmp_path, monkeypatch, source_kind):
    from hetu_data.daily_read import pin_daily

    from test_factor_workbench import _two_day_amount_store
    from test_factor_workbench_review import _browse_quote_asset, _library

    daily = source_kind == "daily"
    fields = ["code", "date", "close_raw"]
    if daily:
        store = _two_day_amount_store(tmp_path)
        source, day, value = pin_daily(store), date(2024, 1, 31), 10
        partition, = (store.root / "days").rglob("2024-01-31.parquet")
    else:
        day, value = date(2024, 4, 2), 101
        store, alternative = _browse_quote_asset(tmp_path / "a", "other", [(day, 67, 830)], fields)
        owner, member = _browse_quote_asset(tmp_path / "b", "quotes", [(day, value, 830)], fields)
        source = _library(store, (owner, member))
        partition, = (owner.root / "snapshots" / member.snapshot_id).rglob("*.parquet")
    page = open_factors(monkeypatch, tmp_path)
    monkeypatch.setenv("HETU_DATA_ROOT", str(store.root))
    page.session_state["next_page"] = "数据"
    page.session_state["factor_data_mode"] = "因子输入"
    page.session_state["factor_browser_location"] = InputBrowserLocation(source, "daily_bars", ("A.SH",), (day, day))
    page.run()
    page.multiselect(key="factor_browser_fields_daily_bars").set_value(["close_raw"] if daily else fields)
    if not daily:
        page.selectbox(key="factor_browser_order_daily_bars").set_value("close_raw")
    page.button(key="factor_browser_query_submit").click().run()
    cache = "daily_input_cache" if daily else "factor_browser_page_cache"

    def quotes():
        assert not page.exception
        return [item for frame in page.dataframe if "close_raw" in frame.value for item in frame.value.close_raw]

    assert quotes() == [value]
    assert partition.resolve() in page.session_state[cache][2]
    cached = page.session_state[cache][1]
    page.run()
    assert page.session_state[cache][1] is cached and quotes() == [value]

    if not daily:
        page.selectbox(key="factor_browser_source").set_value(f"快照 · {alternative.snapshot_id}").run()
        assert quotes() == [value]
        config = owner.root / "data-products.json"
        original = config.read_bytes()
        restricted = json.loads(original)
        restricted["products"]["quotes"]["permission"]["allowed_fields"].remove("close_raw")
        config.write_text(json.dumps(restricted), encoding="utf-8")
        page.run()
        assert not quotes() and not any(item.key == "factor_browser_to_trial" for item in page.button)
        config.write_bytes(original)
        page.run()
        assert quotes() == [value]

    detached = partition.rename(partition.with_suffix(".offline"))
    try:
        page.run()
        assert not quotes() and not any(item.key == "factor_browser_to_trial" for item in page.button)
        assert any("恢复原件" in item.value for item in page.warning)
        partition.write_bytes(b"invalid parquet")
        page.run()
        assert not quotes() and any("恢复原件" in item.value for item in page.warning)
    finally:
        detached.rename(partition)
    page.run()
    assert quotes() == [value]
