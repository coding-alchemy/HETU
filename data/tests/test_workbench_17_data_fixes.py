"""Regression tests for data-layer workbench fixes (issues 07, 09, 11, 12, 13, 15, 16, 17)."""

from __future__ import annotations

import io
import json
import sys
from datetime import date, datetime
from pathlib import Path
from unittest.mock import patch

import pandas as pd
import pytest
from streamlit.testing.v1 import AppTest

from hetu_data import DataStore
from hetu_data.archive import open_archive_view, query_archive
from hetu_data.browse import BrowseSelection, browse_page, lookup_objects
from hetu_data.catalog import CN
from hetu_data.cli import main as cli_main
from hetu_data.daily_read import pin_daily
from hetu_data.daily_store import initialize_daily, publish_batch
from hetu_data.library import (
    LibraryRef,
    list_libraries,
    publish_library,
    query_library,
    query_library_sql,
    read_library_range,
)
from hetu_data.store import SnapshotTamperedError
from hetu_data.ui import app as data_app


def _write_products(root: Path, products: dict) -> None:
    root.mkdir(parents=True, exist_ok=True)
    (root / "data-products.json").write_text(json.dumps({"products": products}, ensure_ascii=False), encoding="utf-8")


def _import_csv(root: Path, store: DataStore, tag: str, items: list[tuple[str, str, str, str]]) -> object:
    """Import synthetic CSV items: (product_id, table, obtained_at, csv_text)."""
    entries = []
    paths = []
    folder = root / f"raw-{tag}"
    folder.mkdir(parents=True, exist_ok=True)
    for idx, (product_id, table, obtained_at, text) in enumerate(items):
        path = folder / f"{idx}-{product_id}-{table}.csv"
        path.write_text(text, encoding="utf-8")
        paths.append(path)
        entries.append(dict(
            product_id=product_id,
            table=table,
            files=[path.name],
            format="csv",
            source=dict(
                name=f"synthetic/{tag}/{product_id}/{table}.csv",
                obtained_at=obtained_at,
                permission_basis="synthetic-test",
                fee_class="free",
                status="verified_free",
            ),
        ))
    manifest = folder / "import-manifest.json"
    manifest.write_text(json.dumps({"mode": "free", "items": entries}, ensure_ascii=False), encoding="utf-8")
    return store.import_files(manifest, tuple(paths))


def _free_product(product_id: str, table: str, permission: dict, **extra) -> dict:
    return dict(
        product_id=product_id,
        provider="local_file",
        fee_class="free",
        tables=[table],
        permission=dict(status="verified_free", **permission),
        **extra,
    )


def test_07_legacy_query_ui_and_cli_enforce_view_export_and_deferred_revoke(tmp_path, monkeypatch):
    """Issue 07: covers all 5 scenarios (view-only, partial export, full export, deferred revoke, multi-product)."""
    root = tmp_path / "store"
    day = date(2024, 4, 1)
    bar_csv = (
        "code,date,open_raw,high_raw,low_raw,close_raw,volume_shares,amount_cny\n"
        "A.SH,2024-04-01,10,11,9,10,123,1230\n"
    )
    bar_b_csv = (
        "code,date,open_raw,high_raw,low_raw,close_raw,volume_shares,amount_cny\n"
        "B.SZ,2024-04-01,20,21,19,20,456,9120\n"
    )

    def set_rights(rights_a: dict, rights_b: dict | None = None):
        products = {"quotes_a": _free_product("quotes_a", "daily_bars", rights_a)}
        if rights_b is not None:
            products["quotes_b"] = _free_product("quotes_b", "daily_bars", rights_b)
        _write_products(root, products)

    # Scenario 1: view only 3 fields, export forbidden
    set_rights(dict(
        allowed_uses=["daily_archive", "factor_calculation"],
        allowed_operations=["import", "read"],
        allowed_fields=["code", "date", "close_raw"],
        allow_export=False,
    ))
    store = DataStore(root)
    snap_a = _import_csv(tmp_path, store, "a", [("quotes_a", "daily_bars", "2024-04-01T16:00:00+08:00", bar_csv)])
    lib_a = publish_library(
        store, asset_snapshots=[dict(root=str(root), snapshot_id=snap_a.snapshot_id, tables=["daily_bars"])],
    )

    arch_view = query_archive(store, snap_a, codes=("A.SH",), start=day, end=day, operation="read")
    assert list(arch_view["bars"].columns) == ["code", "date", "close_raw"]
    assert arch_view["bars"].to_dict("records") == [{"code": "A.SH", "date": "2024-04-01", "close_raw": 10.0}]
    arch_exp = query_archive(store, snap_a, codes=("A.SH",), start=day, end=day, operation="download")
    assert arch_exp["export_allowed"] is False and arch_exp["bars"].empty

    lib_view = query_library(store, lib_a, codes=("A.SH",), start=day, end=day, operation="read")
    assert list(lib_view["bars"].columns) == ["code", "date", "close_raw"]
    assert lib_view["bars"].to_dict("records") == [{"code": "A.SH", "date": "2024-04-01", "close_raw": 10.0}]
    only_close = dict(allowed_operations=["import", "read"], allowed_fields=["close_raw"])
    set_rights(only_close)
    assert read_library_range(
        store, lib_a, "daily_bars", codes=("A.SH",), start=day, end=day,
        columns=("code", "date", "product_id", "close_raw", "source_root", "snapshot_id"),
    ).to_dict("records") == [{"close_raw": 10.0}]
    with pytest.raises(PermissionError, match="field permission"):
        open_archive_view(store, snap_a)
    set_rights(dict(
        allowed_uses=["daily_archive", "factor_calculation"], allowed_operations=["import", "read"],
        allowed_fields=["code", "date", "close_raw"], allow_export=False,
    ))
    lib_exp = query_library(store, lib_a, codes=("A.SH",), start=day, end=day, operation="download")
    assert lib_exp["export_allowed"] is False and lib_exp["bars"].empty

    # CLI must refuse export and not create output file
    cli_lib_out = tmp_path / "cli_lib_denied.csv"
    cli_arch_out = tmp_path / "cli_arch_denied.csv"
    assert cli_main([
        "query", "--root", str(root), "--library", lib_a.library_id,
        "--codes", "A.SH", "--start", str(day), "--end", str(day),
        "--columns", "code,date,close_raw,volume_shares,source_ref", "--output", str(cli_lib_out),
    ]) == 1
    assert not cli_lib_out.exists()
    assert cli_main([
        "query", "--root", str(root), "--snapshot", snap_a.snapshot_id,
        "--codes", "A.SH", "--start", str(day), "--end", str(day),
        "--columns", "code,date,close_raw,volume_shares,source_ref", "--output", str(cli_arch_out),
    ]) == 1
    assert not cli_arch_out.exists()

    # UI must show only 3 columns and register no CSV download button
    downloads: dict[str, object] = {}

    def capture(label, data, *args, **kwargs):
        downloads[kwargs["key"]] = data
        return False

    monkeypatch.setattr(sys, "argv", ["app.py", "--root", str(root)])
    with patch("streamlit.download_button", capture):
        app = AppTest.from_file(data_app.__file__, default_timeout=30).run()
        app.selectbox(key="library_version").set_value(lib_a.library_id)
        app.text_input(key="library_codes").set_value("A.SH")
        app.date_input(key="library_start").set_value(day)
        app.date_input(key="library_end").set_value(day)
        app.button(key="library_query").click().run()
        assert not app.exception
        lib_table = next(d.value for d in app.dataframe if "close_raw" in d.value.columns)
        assert list(lib_table.columns) == ["code", "date", "close_raw"]
        assert "library_csv" not in downloads

        app.text_input(key="archive_codes").set_value("A.SH")
        app.date_input(key="archive_start").set_value(day)
        app.date_input(key="archive_end").set_value(day)
        app.button(key="archive_query").click().run()
        assert not app.exception
        arch_table = next(d.value for d in app.dataframe if list(d.value.columns) == ["code", "date", "close_raw"])
        assert arch_table.to_dict("records") == [{"code": "A.SH", "date": "2024-04-01", "close_raw": 10.0}]
        assert "archive_csv" not in downloads

    # Scenario 2: partial-field export (view 5 fields, export only code/date/close_raw)
    set_rights(dict(
        allowed_uses=["daily_archive", "factor_calculation"],
        allowed_operations=["import", "read", "download"],
        allowed_fields=["code", "date", "close_raw", "volume_shares", "amount_cny"],
        allow_export=True,
        export_fields=["code", "date", "close_raw"],
    ))
    cli_partial = tmp_path / "cli_partial.csv"
    assert cli_main([
        "query", "--root", str(root), "--library", lib_a.library_id,
        "--codes", "A.SH", "--start", str(day), "--end", str(day),
        "--columns", "code,date,close_raw,volume_shares,amount_cny", "--output", str(cli_partial),
    ]) == 0
    assert list(pd.read_csv(cli_partial).columns) == ["code", "date", "close_raw"]

    # Scenario 3 + Scenario 4: full export allowed -> generate download callback -> revoke -> trigger download
    set_rights(dict(
        allowed_uses=["daily_archive", "factor_calculation"],
        allowed_operations=["import", "read", "download"],
        allowed_fields=[
            "code", "date", "open_raw", "high_raw", "low_raw",
            "close_raw", "volume_shares", "amount_cny", "source_ref",
        ],
        allow_export=True,
    ))
    downloads.clear()
    with patch("streamlit.download_button", capture):
        app = AppTest.from_file(data_app.__file__, default_timeout=30).run()
        app.selectbox(key="library_version").set_value(lib_a.library_id)
        app.text_input(key="library_codes").set_value("A.SH")
        app.date_input(key="library_start").set_value(day)
        app.date_input(key="library_end").set_value(day)
        app.button(key="library_query").click().run()
        app.text_input(key="archive_codes").set_value("A.SH")
        app.date_input(key="archive_start").set_value(day)
        app.date_input(key="archive_end").set_value(day)
        app.button(key="archive_query").click().run()
        assert callable(downloads["library_csv"]) and callable(downloads["archive_csv"])
        full_df = pd.read_csv(io.BytesIO(downloads["library_csv"]()))
        assert {"volume_shares", "amount_cny", "source_ref"} <= set(full_df.columns)
        assert full_df.volume_shares.tolist() == [123]

        # Revoke each control independently after registering the real callbacks.
        config_file = root / "data-products.json"
        original = config_file.read_bytes()
        callbacks = {key: downloads[key] for key in ("library_csv", "archive_csv")}
        for revoked in ({"allowed_operations": ["import", "read"]}, {"allow_export": False}):
            config = json.loads(original)
            config["products"]["quotes_a"]["permission"].update(revoked)
            config_file.write_text(json.dumps(config), encoding="utf-8")
            for callback in callbacks.values():
                with pytest.raises(PermissionError):
                    callback()
            for selector, version in (("--library", lib_a.library_id), ("--snapshot", snap_a.snapshot_id)):
                denied = tmp_path / f"denied-{selector}.csv"
                assert cli_main([
                    "query", "--root", str(root), selector, version, "--codes", "A.SH",
                    "--start", str(day), "--end", str(day), "--columns", "close_raw", "--output", str(denied),
                ]) == 1
                assert not denied.exists()
            downloads.clear()
            app.run()
            assert not app.exception and "archive_csv" not in downloads and "library_csv" not in downloads
            assert any("close_raw" in frame.value.columns for frame in app.dataframe)
        config_file.write_bytes(original)
        for callback in callbacks.values():
            assert pd.read_csv(io.BytesIO(callback())).close_raw.tolist() == [10]

    # Scenario 5: multi-product library with differing view and export rights
    set_rights(
        dict(
            allowed_uses=["daily_archive"], allowed_operations=["import", "read", "download"],
            allowed_fields=["code", "date", "close_raw", "volume_shares"], allow_export=True,
            export_fields=["code", "date", "close_raw"],
        ),
        dict(
            allowed_uses=["daily_archive"], allowed_operations=["import", "read"],
            allowed_fields=["code", "date", "close_raw", "amount_cny"], allow_export=False,
        ),
    )
    store = DataStore(root)
    snap_b = _import_csv(tmp_path, store, "b", [("quotes_b", "daily_bars", "2024-04-01T16:00:00+08:00", bar_b_csv)])
    lib_ab = publish_library(store, asset_snapshots=[
        dict(root=str(root), snapshot_id=snap_a.snapshot_id, tables=["daily_bars"]),
        dict(root=str(root), snapshot_id=snap_b.snapshot_id, tables=["daily_bars"]),
    ])
    view_ab = query_library(store, lib_ab, codes=("A.SH", "B.SZ"), start=day, end=day, operation="read")["bars"]
    assert set(view_ab.code) == {"A.SH", "B.SZ"}
    row_a = view_ab.loc[view_ab.code.eq("A.SH")].iloc[0]
    row_b = view_ab.loc[view_ab.code.eq("B.SZ")].iloc[0]
    assert row_a["volume_shares"] == 123 and pd.isna(row_a["amount_cny"])
    assert row_b["amount_cny"] == 9120 and pd.isna(row_b["volume_shares"])
    exp_ab = query_library(store, lib_ab, codes=("A.SH", "B.SZ"), start=day, end=day, operation="download")["bars"]
    assert exp_ab.code.tolist() == ["A.SH"]
    assert list(exp_ab.columns) == ["code", "date", "close_raw"]


def test_07_readable_replacement_controls_download_even_after_export_revocation(tmp_path, monkeypatch):
    root = tmp_path / "data"
    product = "quotes"
    permission = dict(allowed_operations=["import", "read", "download"], allow_export=True)
    _write_products(root, {product: _free_product(product, "daily_bars", permission)})
    store = DataStore(root)
    first, revised = date(2024, 4, 1), date(2024, 4, 2)
    header = "code,date,open_raw,high_raw,low_raw,close_raw,volume_shares,amount_cny\n"
    previous = _import_csv(tmp_path, store, "old", [
        (product, "daily_bars", "2024-04-02T16:00:00+08:00",
         header + "A.SH,2024-04-01,100,100,100,100,1,700\nA.SH,2024-04-02,101,101,101,101,1,830\n"),
    ])
    replacement = _import_csv(tmp_path, store, "new", [
        (product, "daily_bars", "2024-04-03T16:00:00+08:00",
         header + "A.SH,2024-04-02,102,102,102,102,1,825\n"),
    ])
    revised_config = root / "revised-products.json"
    original = (root / "data-products.json").read_bytes()
    revised_config.write_bytes(original)
    evidence = root / "evidence" / "revised.json"
    evidence.parent.mkdir(exist_ok=True)
    rule = dict(root=str(root), product_id=product, table="daily_bars", codes=["A.SH"],
                start=str(revised), end=str(revised), superseded_snapshot_id=previous.snapshot_id,
                selected_snapshot_id=replacement.snapshot_id, evidence_ref=str(evidence.relative_to(root)))
    evidence.write_text(json.dumps(rule), encoding="utf-8")
    library = publish_library(store, asset_snapshots=[
        dict(root=str(root), snapshot_id=previous.snapshot_id, tables=["daily_bars"]),
        dict(root=str(root), snapshot_id=replacement.snapshot_id, tables=["daily_bars"],
             config_path=str(revised_config), revision_selections=[rule]),
    ])
    options = dict(codes=("A.SH",), start=first, end=revised, columns=("code", "date", "close_raw", "amount_cny"))
    expected = [(100.0, 700.0), (102.0, 825.0)]
    downloads = {}

    def record_download(_label, data, **kwargs):
        downloads[kwargs["key"]] = data
        return False

    monkeypatch.setattr(sys, "argv", ["app.py", "--root", str(root)])
    monkeypatch.setattr("streamlit.download_button", record_download)
    page = AppTest.from_file(data_app.__file__, default_timeout=30).run()
    page.selectbox(key="library_version").set_value(library.library_id)
    page.text_input(key="library_codes").set_value("A.SH")
    page.date_input(key="library_start").set_value(first)
    page.date_input(key="library_end").set_value(revised)
    page.multiselect(key="library_columns").set_value(list(options["columns"]))
    page.button(key="library_query").click().run()
    callback = downloads["library_csv"]
    for restricted in (False, True, False):
        config = json.loads(original)
        if restricted:
            config["products"][product]["permission"]["allowed_operations"].remove("download")
        revised_config.write_text(json.dumps(config), encoding="utf-8")
        actual = query_library(store, library, **options)["bars"]
        assert list(zip(actual.close_raw, actual.amount_cny, strict=True)) == expected
        page.run()
        assert not page.exception
        shown = next(frame.value for frame in page.dataframe if {"close_raw", "amount_cny"} <= set(frame.value))
        assert list(zip(shown.close_raw, shown.amount_cny, strict=True)) == expected
        exported = pd.read_csv(io.BytesIO(callback()))
        target = expected[:1] if restricted else expected
        assert list(zip(exported.close_raw, exported.amount_cny, strict=True)) == target
        output = tmp_path / "result.csv"
        assert cli_main([
            "query", "--root", str(root), "--library", library.library_id, "--codes", "A.SH",
            "--start", str(first), "--end", str(revised), "--columns", "code,date,close_raw,amount_cny",
            "--output", str(output),
        ]) == 0
        assert pd.read_csv(output).equals(exported)


def _allow_scope(root: Path, snapshot_id: str, table: str, product_id: str) -> dict:
    from hetu_data.store import TABLE_SCHEMAS

    return dict(
        root=str(root.resolve()),
        snapshot_id=snapshot_id,
        table=table,
        product_id=product_id,
        allowed=True,
        fields=tuple(TABLE_SCHEMAS[table]["columns"]),
        subjects=(),
        markets=(),
        start=date(1990, 1, 1),
        end=date(2099, 12, 31),
        reason="",
    )


def test_09_security_observations_lookup_consistent_with_and_without_cutoff(tmp_path):
    """Issue 09: lookup_objects finds security_observations both with and without cutoff on valid date."""
    root = tmp_path / "store"
    _write_products(root, {
        "obs": _free_product("obs", "security_observations", dict(
            allowed_uses=["daily_archive", "factor_calculation"], allowed_operations=["import", "read"],
        )),
    })
    store = DataStore(root)
    obs_csv = (
        "code,date,name,market,status\n"
        "000123.SZ,2024-04-02,前名,SZ,normal\n"
        "000123.SZ,2024-04-03,后名,SZ,normal\n"
    )
    snap = _import_csv(tmp_path, store, "obs", [("obs", "security_observations", "2024-04-03T14:00:00+08:00", obs_csv)])
    day = date(2024, 4, 2)
    sel_plain = BrowseSelection(
        source=snap, purpose="factor_calculation", table="daily_bars",
        columns=("code", "date", "close_raw"), subjects=(), start=day, end=day,
    )
    sel_cutoff = BrowseSelection(
        source=snap, purpose="factor_calculation", table="daily_bars",
        columns=("code", "date", "close_raw"), subjects=(), start=day, end=day,
        cutoff=datetime(2024, 4, 3, 15, tzinfo=CN),
    )
    scopes = (_allow_scope(root, snap.snapshot_id, "security_observations", "obs"),)
    without_cutoff = lookup_objects(store, sel_plain, scopes=scopes, needle="前名")
    with_cutoff = lookup_objects(store, sel_cutoff, scopes=scopes, needle="前名")
    assert [(c[0], c[1]) for c in without_cutoff] == [("000123.SZ", "前名")]
    assert [(c[0], c[1]) for c in with_cutoff] == [("000123.SZ", "前名")]
    # Future name on 2024-04-02 must NOT match
    assert lookup_objects(store, sel_plain, scopes=scopes, needle="后名") == []


def test_11_cross_market_calendars_do_not_interfere_and_same_market_conflict_remains(tmp_path):
    """Issue 11: BJ-only calendar keeps SH intact; exclusive market wins; same-market conflict stays pending."""
    root = tmp_path / "store"
    _write_products(root, {
        "quotes": _free_product("quotes", "daily_bars", dict(
            allowed_uses=["daily_archive", "factor_calculation"], allowed_operations=["import", "read"],
        )),
        "cal_all": _free_product("cal_all", "calendar", dict(
            allowed_uses=["daily_archive", "factor_calculation"], allowed_operations=["import", "read"],
        )),
        "cal_bj": _free_product("cal_bj", "calendar", dict(
            allowed_uses=["daily_archive", "factor_calculation"], allowed_operations=["import", "read"],
        ), markets=["BJ"]),
        "cal_sh_alt": _free_product("cal_sh_alt", "calendar", dict(
            allowed_uses=["daily_archive", "factor_calculation"], allowed_operations=["import", "read"],
        ), markets=["SH"]),
    })
    store = DataStore(root)
    day = date(2024, 1, 2)
    bars = (
        "code,date,open_raw,high_raw,low_raw,close_raw,volume_shares,amount_cny\n"
        "A.SH,2024-01-02,10,11,9,10,100,15000000\n"
    )
    snap = _import_csv(tmp_path, store, "base", [
        ("quotes", "daily_bars", "2024-01-02T16:00:00+08:00", bars),
        ("cal_all", "calendar", "2024-01-02T16:00:00+08:00", "date,is_trading_day\n2024-01-02,true\n"),
        ("cal_bj", "calendar", "2024-01-02T16:00:00+08:00", "date,is_trading_day\n2024-01-02,false\n"),
    ])
    lib = publish_library(store, asset_snapshots=[
        dict(root=str(root), snapshot_id=snap.snapshot_id, tables=["daily_bars", "calendar"]),
    ])
    # SH coverage must stay 1/1 with no calendar conflict
    base_scopes = (
        _allow_scope(root, snap.snapshot_id, "daily_bars", "quotes"),
        _allow_scope(root, snap.snapshot_id, "calendar", "cal_all"),
        _allow_scope(root, snap.snapshot_id, "calendar", "cal_bj"),
    )
    page = browse_page(store, BrowseSelection(
        source=lib, purpose="daily_archive", table="daily_bars",
        columns=("code", "date", "close_raw", "amount_cny"), subjects=("A.SH",), start=day, end=day,
    ), scopes=base_scopes, page=1, page_size=25)
    assert page.coverage["actual"] == 1 and page.coverage["denominator"] == 1
    assert not any(g["reason"] == "calendar_conflict" for g in page.gaps)

    # Exclusive SH calendar declaring closed overrides generic open for SH
    snap_sh_closed = _import_csv(tmp_path, store, "sh_conflict", [
        ("cal_sh_alt", "calendar", "2024-01-02T16:30:00+08:00", "date,is_trading_day\n2024-01-02,false\n"),
    ])
    lib_sh_closed = publish_library(store, asset_snapshots=[
        dict(root=str(root), snapshot_id=snap.snapshot_id, tables=["daily_bars", "calendar"]),
        dict(root=str(root), snapshot_id=snap_sh_closed.snapshot_id, tables=["calendar"]),
    ])
    closed_page = browse_page(store, BrowseSelection(
        source=lib_sh_closed, purpose="daily_archive", table="daily_bars",
        columns=("code", "date", "close_raw"), subjects=("A.SH",), start=day, end=day,
    ), scopes=(*base_scopes, _allow_scope(root, snap_sh_closed.snapshot_id, "calendar", "cal_sh_alt")),
        page=1, page_size=25)
    assert closed_page.coverage["actual"] == 1 and closed_page.coverage["denominator"] is None
    assert any(gap["reason"] == "conflicting_trade_evidence" for gap in closed_page.gaps)

    # Conflicting SH calendars (same market true vs false) make SH calendar unresolved
    snap_sh_open = _import_csv(tmp_path, store, "sh_open", [
        ("cal_sh_alt", "calendar", "2024-01-02T16:35:00+08:00", "date,is_trading_day\n2024-01-02,true\n"),
    ])
    lib_conflict = publish_library(store, asset_snapshots=[
        dict(root=str(root), snapshot_id=snap.snapshot_id, tables=["daily_bars", "calendar"]),
        dict(root=str(root), snapshot_id=snap_sh_closed.snapshot_id, tables=["calendar"]),
        dict(root=str(root), snapshot_id=snap_sh_open.snapshot_id, tables=["calendar"]),
    ])
    conflict_scopes = (
        *base_scopes,
        _allow_scope(root, snap_sh_closed.snapshot_id, "calendar", "cal_sh_alt"),
        _allow_scope(root, snap_sh_open.snapshot_id, "calendar", "cal_sh_alt"),
    )
    conflict_page = browse_page(store, BrowseSelection(
        source=lib_conflict, purpose="daily_archive", table="daily_bars",
        columns=("code", "date", "close_raw"), subjects=("A.SH",), start=day, end=day,
    ), scopes=conflict_scopes, page=1, page_size=25)
    assert conflict_page.coverage["denominator"] is None


def test_12_and_13_corrupt_unselected_snapshot_isolated_and_lightweight_menu(tmp_path):
    """Issues 12 & 13: corrupt snapshot is isolated; repair restores it; selecting it fails strictly."""
    root = tmp_path / "store"
    _write_products(root, {
        "quotes": _free_product("quotes", "daily_bars", dict(
            allowed_uses=["daily_archive"], allowed_operations=["import", "read"],
        )),
    })
    store = DataStore(root)
    good = _import_csv(tmp_path, store, "good", [(
        "quotes", "daily_bars", "2024-01-02T16:00:00+08:00",
        "code,date,open_raw,high_raw,low_raw,close_raw,volume_shares,amount_cny\nA.SH,2024-01-02,10,11,9,10,100,1000\n",
    )])
    bad_dir = root / "snapshots" / "bad-truncated"
    bad_dir.mkdir(parents=True, exist_ok=True)
    bad_manifest = bad_dir / "manifest.json"
    bad_manifest.write_text('{"snapshot_id": "bad-truncated", "broken": ', encoding="utf-8")

    unreadable: list[tuple[str, object]] = []
    ids = store.list_snapshot_ids(on_unreadable=lambda name, err: unreadable.append((name, err)))
    assert good.snapshot_id in ids
    assert "bad-truncated" not in ids
    assert any(item[0] == "bad-truncated" for item in unreadable)

    # Selecting the corrupt snapshot explicitly must still strictly fail
    from hetu_data.models import SnapshotRef
    with pytest.raises((ValueError, SnapshotTamperedError, OSError)):
        store.load_manifest(SnapshotRef("bad-truncated", root))

    # Repairing the corrupt manifest restores it cleanly
    good_doc = json.loads((root / "snapshots" / good.snapshot_id / "manifest.json").read_text(encoding="utf-8"))
    good_doc["snapshot_id"] = "bad-truncated"
    bad_manifest.write_text(json.dumps(good_doc), encoding="utf-8")
    repaired_unreadable: list[tuple[str, object]] = []
    repaired_ids = store.list_snapshot_ids(on_unreadable=lambda name, err: repaired_unreadable.append((name, err)))
    assert "bad-truncated" in repaired_ids and not repaired_unreadable

    # Issue 13: list_libraries(labels_only=True) uses lightweight summary without reading full manifest.json
    lib = publish_library(store, asset_snapshots=[
        dict(root=str(root), snapshot_id=good.snapshot_id, tables=["daily_bars"]),
    ])
    manifest_path = (root / "libraries" / lib.library_id / "manifest.json").resolve()
    full_reads = []
    orig_read_text = Path.read_text

    def spy_read_text(self, *args, **kwargs):
        if self.resolve() == manifest_path:
            full_reads.append(str(self))
        return orig_read_text(self, *args, **kwargs)

    with patch.object(Path, "read_text", spy_read_text):
        rows = list_libraries(store, labels_only=True)
    assert any(r["library_id"] == lib.library_id for r in rows)
    assert not full_reads


def test_15_public_api_and_cli_use_lightweight_metadata_without_streamlit_scope(tmp_path):
    """Issue 15: read_library_range, query_library_sql, and CLI avoid full manifest read on large manifests."""
    root = tmp_path / "store"
    _write_products(root, {
        "quotes": _free_product("quotes", "daily_bars", dict(
            allowed_uses=["daily_archive"], allowed_operations=["import", "read", "download"], allow_export=True,
        )),
        "cal": _free_product("cal", "calendar", dict(
            allowed_uses=["daily_archive"], allowed_operations=["import", "read"],
        )),
    })
    store = DataStore(root)
    day = date(2024, 1, 2)
    snap = _import_csv(tmp_path, store, "q", [
        ("quotes", "daily_bars", "2024-01-02T16:00:00+08:00",
         "code,date,open_raw,high_raw,low_raw,close_raw,volume_shares,amount_cny\nA.SH,2024-01-02,10,11,9,10,100,1000\n"),
        ("cal", "calendar", "2024-01-02T16:00:00+08:00", "date,is_trading_day\n2024-01-02,true\n"),
    ])
    lib = publish_library(store, asset_snapshots=[
        dict(root=str(root), snapshot_id=snap.snapshot_id, tables=["daily_bars", "calendar"]),
    ])
    # Force threshold small and isolate index dir in tmp_path so auto-index builds & reuses cleanly
    import hetu_data.library as lib_mod
    manifest_path = (root / "libraries" / lib.library_id / "manifest.json").resolve()
    full_reads = []
    orig_read_text = Path.read_text

    def spy_read_text(self, *args, **kwargs):
        if self.resolve() == manifest_path:
            full_reads.append(str(self))
        return orig_read_text(self, *args, **kwargs)

    idx_dir = tmp_path / "idx"
    with (
        patch.object(lib_mod, "_RANGE_INDEX_MIN", 16),
        patch.object(lib_mod, "default_library_index_dir", return_value=idx_dir),
        patch.object(Path, "read_text", spy_read_text),
    ):
        cal_df = read_library_range(store, LibraryRef(lib.library_id, root), "calendar",
                                    codes=("A.SH",), start=day, end=day, columns=("date", "is_trading_day"))
        assert [str(v).lower() for v in cal_df.is_trading_day.tolist()] == ["true"]
        sql_df = query_library_sql(store, dict(
            library_id=lib.library_id, root=str(root), codes=["A.SH"], markets=[],
            start=str(day), end=str(day), columns=["code", "date", "close_raw"], predicates=[],
        ), "SELECT code, date, close_raw FROM daily_bars")
        assert sql_df.close_raw.tolist() == [10.0]
        out_csv = tmp_path / "cli_out.csv"
        rc = cli_main([
            "query", "--root", str(root), "--library", lib.library_id,
            "--codes", "A.SH", "--start", str(day), "--end", str(day),
            "--columns", "code,date,close_raw", "--output", str(out_csv),
        ])
        assert rc == 0 and pd.read_csv(out_csv).close_raw.tolist() == [10.0]
    assert not full_reads


def test_17_daily_browse_avoids_full_history_scan_and_handles_missing_null_restricted_and_index(tmp_path):
    """Issue 17: same-day hit touches only target day; missing/null/restricted/index_bars find latest accurately."""
    store = DataStore(tmp_path / "daily")
    initialize_daily(store)
    _write_products(store.root, {
        "cn_a_daily": _free_product("cn_a_daily", "daily_bars", dict(
            allowed_uses=["daily_archive", "factor_calculation"], allowed_operations=["import", "read"],
            allowed_fields=["code", "date", "close_raw", "volume_shares"],
        )),
        "cn_a_calendar": _free_product("cn_a_calendar", "calendar", dict(
            allowed_uses=["daily_archive", "factor_calculation"], allowed_operations=["import", "read"],
        )),
        "cn_a_index": _free_product("cn_a_index", "index_bars", dict(
            allowed_uses=["daily_archive", "factor_calculation"], allowed_operations=["import", "read"],
        )),
    })
    store = DataStore(store.root)
    old_days = ["2021-06-01", "2022-06-01", "2023-06-01", "2024-01-25"]
    records = []
    for d in old_days:
        records.append({
            "table": "daily_bars", "source": "s", "coordinate": f"bar-{d}", "revision_id": f"r-{d}",
            "values": {
                "product_id": "cn_a_daily", "code": "A.SH", "date": d,
                "close_raw": 10.0, "volume_shares": 100.0, "amount_cny": 1000.0,
                "available_at": f"{d}T15:00:00+08:00",
            },
        })
        records.append({
            "table": "daily_bars", "source": "s", "coordinate": f"b-{d}", "revision_id": f"rb-{d}",
            "values": {
                "product_id": "cn_a_daily", "code": "B.SH", "date": d,
                "close_raw": 20.0, "volume_shares": 200.0,
                "available_at": f"{d}T15:00:00+08:00",
            },
        })
        records.append({
            "table": "index_bars", "source": "s", "coordinate": f"idx-{d}", "revision_id": f"ri-{d}",
            "values": {
                "product_id": "cn_a_index", "code": "000300.SH", "date": d,
                "close": 3500.0, "available_at": f"{d}T15:00:00+08:00",
            },
        })
    # Target day 2024-01-31: A.SH has close_raw=12 (volume_shares=None); B.SH has no row; index has 2024-01-31 row
    records.extend([
        {
            "table": "daily_bars", "source": "s", "coordinate": "bar-2024-01-31", "revision_id": "r-2024-01-31",
            "values": {
                "product_id": "cn_a_daily", "code": "A.SH", "date": "2024-01-31",
                "close_raw": 12.0, "volume_shares": None, "amount_cny": 1200.0,
                "available_at": "2024-01-31T15:00:00+08:00",
            },
        },
        {
            "table": "calendar", "source": "s", "coordinate": "cal-2024-01-31", "revision_id": "rc-2024-01-31",
            "values": {
                "product_id": "cn_a_calendar", "date": "2024-01-31", "is_open": True,
                "available_at": "2024-01-31T08:00:00+08:00",
            },
        },
        {
            "table": "index_bars", "source": "s", "coordinate": "idx-2024-01-31", "revision_id": "ri-2024-01-31",
            "values": {
                "product_id": "cn_a_index", "code": "000300.SH", "date": "2024-01-31",
                "close": 3600.0, "available_at": "2024-01-31T15:00:00+08:00",
            },
        },
    ])
    publish_batch(store, operation_id="seed", records=records, originals=(), coverage=())
    ref = pin_daily(store)
    target = date(2024, 1, 31)

    import hetu_data.daily_store as daily_store_mod
    scanned_ranges: list[tuple[str, date | None, date | None]] = []
    orig_scan = daily_store_mod.scan_rows

    def spy_scan(st, seq, table, *, start=None, end=None, **kw):
        scanned_ranges.append((table, start, end))
        return orig_scan(st, seq, table, start=start, end=end, **kw)

    with patch.object(daily_store_mod, "scan_rows", spy_scan), patch("hetu_data.daily_read.scan_rows", spy_scan):
        # 1. Same-day valid quote for A.SH: must NOT scan earlier historical days
        res1 = browse_page(store, BrowseSelection(
            source=ref, purpose="daily_archive", table="daily_bars",
            columns=("code", "date", "close_raw"), subjects=("A.SH",), start=target, end=target,
        ), scopes=(), page=1, page_size=25)
        assert res1.coverage["latest"] == {"A.SH": "2024-01-31"}
        assert all(s == target and e == target for t, s, e in scanned_ranges if t == "daily_bars")
        for sort, start in (("close_raw", target), ("amount_cny", target), ("amount_cny", date(2024, 1, 25))):
            scanned_ranges.clear()
            ordered = browse_page(store, BrowseSelection(
                ref, "daily_archive", "daily_bars", ("code", "date", "close_raw"), ("A.SH",), start, target,
                sort=sort,
            ), scopes=(), page=1, page_size=25)
            assert ordered.total == (1 if sort == "close_raw" else 0)
            assert ordered.coverage["latest"] == {"A.SH": "2024-01-31"}
            assert all(s >= start for t, s, _ in scanned_ranges if t == "daily_bars")

        # 2. Same-day missing for B.SH: finds 2024-01-25 without scanning 2021-2023
        scanned_ranges.clear()
        res2 = browse_page(store, BrowseSelection(
            source=ref, purpose="daily_archive", table="daily_bars",
            columns=("code", "date", "close_raw"), subjects=("B.SH",), start=target, end=target,
        ), scopes=(), page=1, page_size=25)
        assert res2.coverage["latest"] == {"B.SH": "2024-01-25"}
        assert not any(s is not None and s < date(2024, 1, 1) for t, s, _ in scanned_ranges if t == "daily_bars")

        # 3. Same-day null field (volume_shares) for A.SH: finds 2024-01-25 for volume_shares
        scanned_ranges.clear()
        res3 = browse_page(store, BrowseSelection(
            source=ref, purpose="daily_archive", table="daily_bars",
            columns=("code", "date", "volume_shares"), subjects=("A.SH",), start=target, end=target,
        ), scopes=(), page=1, page_size=25)
        assert res3.coverage["latest"] == {"A.SH": "2024-01-25"}

        # 4. Restricted field (amount_cny not in allowed_fields): cannot leak historical date via restricted field
        scanned_ranges.clear()
        res4 = browse_page(store, BrowseSelection(
            source=ref, purpose="daily_archive", table="daily_bars",
            columns=("code", "date", "amount_cny"), subjects=("A.SH",), start=target, end=target,
        ), scopes=(), page=1, page_size=25)
        assert res4.coverage["latest"] == {}

        # 5. index_bars same-day hit does not scan earlier history
        scanned_ranges.clear()
        res5 = browse_page(store, BrowseSelection(
            source=ref, purpose="daily_archive", table="index_bars",
            columns=("code", "date", "close"), subjects=("000300.SH",), start=target, end=target,
        ), scopes=(), page=1, page_size=25)
        assert res5.coverage["latest"] == {"000300.SH": "2024-01-31"}
        assert all(s == target and e == target for t, s, e in scanned_ranges if t == "index_bars")
