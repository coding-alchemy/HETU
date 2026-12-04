import json
from dataclasses import replace
from datetime import date, time
from pathlib import Path

from streamlit.testing.v1 import AppTest

from hetu_quant.ui import app


def open_factors(monkeypatch, tmp_path, evidence=None):
    monkeypatch.setenv("HETU_QUANT_ROOT", str(evidence or tmp_path / "research"))
    monkeypatch.setenv("HETU_DATA_ROOT", str(tmp_path / "data"))
    page = AppTest.from_file(str(Path(app.__file__)), default_timeout=15).run()
    page.sidebar.radio(key="page_nav").set_value("因子库").run()
    assert not page.exception
    return page


def test_catalog_navigation(monkeypatch, tmp_path):
    page = open_factors(monkeypatch, tmp_path)
    assert page.header[0].value == "因子库"
    assert any("def up_amount_share" in code.value for code in page.code)
    page.text_input(key="factor_search").set_value("ETF 成交额").run()
    assert "traded_amount" in page.selectbox(key="factor_id").value
    page.text_input(key="factor_search").set_value("未来收益标签").run()
    assert any("未来收益标签" in element.value for element in page.markdown)


def test_daily_financial_and_breadth_examples(monkeypatch, tmp_path):
    page = open_factors(monkeypatch, tmp_path)
    outputs = {}
    for factor_id, expected in (
        ("up_amount_share", "40%"),
        ("earnings_yield", "6%"),
        ("breadth_above_ma_share", "60%"),
    ):
        page.selectbox(key="factor_id").set_value(factor_id).run()
        page.button(key="factor_compute").click().run()
        assert not page.exception
        outputs[factor_id] = page.dataframe[0].value.to_dict("records")
        assert outputs[factor_id][0]["读数"] == expected
    page.selectbox(key="factor_id").set_value("earnings_yield").run()
    page.date_input(key="factor_date_earnings_yield").set_value(date(2024, 2, 1)).run()
    page.button(key="factor_compute").click().run()
    assert page.dataframe[0].value.iloc[0]["读数"] == "8%"
    outputs["earnings_yield_revised"] = page.dataframe[0].value.to_dict("records")
    print(outputs)


def test_financial_cutoff_can_change_within_observation_day(monkeypatch, tmp_path):
    page = open_factors(monkeypatch, tmp_path)
    page.selectbox(key="factor_id").set_value("earnings_yield").run()
    day = page.date_input(key="factor_date_earnings_yield")
    assert day.value == date(2024, 1, 31)
    page.button(key="factor_compute").click().run()
    assert page.dataframe[0].value.iloc[0]["读数"] == "6%"
    assert any("2024-01-31 15:00:00+08:00" in item.value for item in page.caption)

    cutoff = page.time_input(key="factor_cutoff_earnings_yield")
    assert cutoff.value == time(15)
    cutoff.set_value(time(19)).run()
    assert not page.dataframe
    page.button(key="factor_compute").click().run()
    assert not page.exception
    assert page.date_input(key="factor_date_earnings_yield").value == date(2024, 1, 31)
    assert page.dataframe[0].value.iloc[0]["读数"] == "8%"
    assert any("2024-01-31 19:00:00+08:00" in item.value for item in page.caption)
    assert any("2024-01-31T18:00:00+08:00" in item.value for item in page.json)


def test_evidence_states(monkeypatch, tmp_path):
    import pytest

    from factor_assertions import checked

    root = tmp_path / "evidence"
    monkeypatch.setenv("HETU_FACTOR_EVIDENCE_ROOT", str(root))
    page = open_factors(monkeypatch, tmp_path)
    assert "逻辑自测 · 未测" in [item.value for item in page.subheader]
    for case in ("positive", "boundary", "local"):
        with checked(root, case, "up_amount_share", case, 0.4) as actual:
            actual["value"] = 0.4
    page.run()
    assert "逻辑自测 · 通过" in [item.value for item in page.subheader]
    with pytest.raises(AssertionError), checked(root, "boundary", "up_amount_share", "boundary", 0.4) as actual:
        actual["value"] = 0.415
        assert actual["value"] == 0.4
    page.run()
    assert "逻辑自测 · 失败" in [item.value for item in page.subheader]
    page.text_area(key="factor_parameters_up_amount_share_默认").set_value('{"window":5}').run()
    assert "逻辑自测 · 未测" in [item.value for item in page.subheader]
    assert "效果未验证" in [item.value for item in page.subheader]


def test_local_input_and_no_side_effects(monkeypatch, tmp_path):
    from hetu_data.library import publish_library

    from factor_cases import example_query, local_fact_source
    from hetu_quant import backtest, worker

    _, document, _ = example_query("earnings_yield")
    source_store, ref = local_fact_source(tmp_path / "source", {"market_cap": document["tables"]["market_cap"]})
    library = publish_library(
        source_store,
        asset_snapshots=(
            dict(root=str(source_store.root), snapshot_id=ref.snapshot_id, tables=["knowledge_evidence"]),
        ),
    )
    page = open_factors(monkeypatch, tmp_path)
    monkeypatch.setenv("HETU_DATA_ROOT", str(source_store.root))
    calls = {"backtests": 0, "jobs": 0}

    def fail(key):
        def record(*args, **kwargs):
            calls[key] += 1
            raise AssertionError(f"unexpected {key}")

        return record

    monkeypatch.setattr(backtest, "run_backtest", fail("backtests"))
    monkeypatch.setattr(worker, "process_job", fail("jobs"), raising=False)
    research = tmp_path / "research"

    def inventory():
        return {str(path.relative_to(research)): path.read_bytes() for path in research.rglob("*") if path.is_file()}

    before = inventory()
    page.selectbox(key="factor_id").set_value("earnings_yield").run()
    page.button(key="factor_compute").click().run()
    assert page.dataframe[0].value.iloc[0]["读数"] == "6%"
    for source in (ref.snapshot_id, library.library_id):
        page.selectbox(key="factor_source_earnings_yield").set_value(source).run()
        assert not page.dataframe
        page.button(key="factor_compute").click().run()
        assert not page.exception
        row = page.dataframe[0].value.iloc[0]
        assert row["subject"] == "A" and row["field"] == "net_profit_ex"
        assert "原公告" in row["reason"]
        print(source, row.to_dict())
    assert inventory() == before
    assert calls == {"backtests": 0, "jobs": 0}


def test_workbench_dividend_gap_hides_future_table_observation(monkeypatch, tmp_path):
    from factor_cases import native_dividend_correction

    store, ref, _ = native_dividend_correction(tmp_path / "source", observed_at="2024-01-31T10:00:00+00:00")
    page = open_factors(monkeypatch, tmp_path)
    monkeypatch.setenv("HETU_DATA_ROOT", str(store.root))
    page.selectbox(key="factor_id").set_value("dividend_yield").run()
    page.selectbox(key="factor_source_dividend_yield").set_value(ref.snapshot_id).run()
    page.button(key="factor_compute").click().run()
    expander = next(item for item in page.expander if item.label == "缺口与冲突原件")
    payload = expander.json[0].value
    gap, = json.loads(payload)
    assert "缺少" in gap["reason"]
    proof, = gap["evidence"]
    assert proof["value"] == .3 and proof["announcement_ref"] == "october.pdf"
    assert "2024-01-31T10:00:00+00:00" not in payload and "18:00:00" not in payload and "0.4" not in payload
    print("15:00 visible gap", payload)
    page.time_input(key="factor_cutoff_dividend_yield").set_value(time(19)).run()
    page.button(key="factor_compute").click().run()
    assert not page.exception and page.dataframe[0].value.iloc[0]["读数"] == "6%"
    print("19:00 visible readout", page.dataframe[0].value.to_dict("records"))


def test_workbench_cycle_evidence_respects_cutoff(monkeypatch, tmp_path):
    from factor_cases import native_dividend_correction
    from hetu_quant.factors import compute_factor

    for value in (.40, .90):
        root = tmp_path / str(value)
        store, ref, query = native_dividend_correction(
            root, observed_at="2024-01-31T18:00:00+08:00", cycle_value=value,
        )
        page = open_factors(monkeypatch, root)
        monkeypatch.setenv("HETU_DATA_ROOT", str(store.root))
        page.selectbox(key="factor_id").set_value("dividend_yield").run()
        page.selectbox(key="factor_source_dividend_yield").set_value(ref.snapshot_id).run()
        for hour in (15, 19):
            page.time_input(key="factor_cutoff_dividend_yield").set_value(time(hour)).run()
            page.button(key="factor_compute").click().run()
            assert not page.exception
            expander = next(item for item in page.expander if item.label == "缺口与冲突原件")
            gap, = json.loads(expander.json[0].value)
            api = compute_factor(store, ref, replace(query, cutoff=query.cutoff.replace(hour=hour)))
            assert gap == api.gaps[0] and gap["field"] == "revision_cycle"
            assert {(p["revision_id"], p["supersedes"], p["value"]) for p in gap["evidence"]} == {
                ("v1", "v2", .30), ("v2", "v1", .31),
            }
            if hour == 15:
                assert all(not {"observed_at", "observed_value", "matched"}.intersection(p) for p in gap["evidence"])
            print(f"{hour}:00", json.dumps(gap, ensure_ascii=False))


def test_window_type_cannot_inherit_saved_receipt(monkeypatch, tmp_path):
    from hetu_quant.factors.selftest import record_selftest

    for case in ("positive", "boundary", "local"):
        record_selftest(
            tmp_path,
            "up_amount_share",
            "1",
            {"window": 1},
            case,
            status="passed",
            node="historical",
            expected=1,
            actual={"value": 1},
        )
    monkeypatch.setenv("HETU_FACTOR_EVIDENCE_ROOT", str(tmp_path))
    page = open_factors(monkeypatch, tmp_path)
    widget = "factor_parameters_up_amount_share_默认"
    page.text_area(key=widget).set_value('{"window":1}').run()
    assert any("通过" in item.value for item in page.subheader)
    for invalid in ("true", "0", "1.0"):
        page.text_area(key=widget).set_value('{"window":' + invalid + "}").run()
        assert not page.exception
        assert any("window" in item.value for item in page.error)
        assert not any("通过" in item.value for item in page.subheader)
    page.text_area(key=widget).set_value('{"window":1}').run()
    assert any("通过" in item.value for item in page.subheader)


def test_nested_factor_parameter_has_coordinate_and_no_exception(monkeypatch, tmp_path):
    page = open_factors(monkeypatch, tmp_path)
    page.selectbox(key="factor_id").set_value("weighted_factor_score").run()
    page.text_area(key="factor_parameters_weighted_factor_score_默认").set_value(
        '{"components":{"traded_amount":{"weight":1,"direction":1,"parameters":{"mode":[]}}}}'
    ).run()
    assert not page.exception
    assert any("components.traded_amount.parameters.mode" in item.value for item in page.error)
    assert "效果未验证" in [item.value for item in page.subheader]


def test_workbench_reads_actual_formula_receipt(monkeypatch, tmp_path):
    from hetu_quant.factors.selftest import record_selftest

    record_selftest(
        tmp_path,
        "pair_half_life",
        "1",
        {"window": 4},
        "formula:discriminator",
        status="passed",
        node="test_formula_discriminator[pair_half_life]",
        expected={"field": "phi"},
        actual={"gaps": [{"field": "phi", "phi": -0.5}]},
        inputs={"case": "pair_half_life", "variant": "negative_phi"},
    )
    monkeypatch.setenv("HETU_FACTOR_EVIDENCE_ROOT", str(tmp_path))
    page = open_factors(monkeypatch, tmp_path)
    page.selectbox(key="factor_id").set_value("pair_half_life").run()
    assert not page.exception
    assert any("test_formula_discriminator[pair_half_life]" in item.value for item in page.json)
    assert any(str(tmp_path) in item.value for item in page.caption)


def test_daily_ref_trial_keeps_amount_window_and_evidence(monkeypatch, tmp_path):
    from datetime import timedelta

    import pytest
    from hetu_data import DataStore
    from hetu_data.daily_store import initialize_daily, publish_batch

    root = tmp_path / "data"
    root.mkdir()
    policy = {"status": "declared_free", "allowed_uses": ["factor_calculation"]}
    product = {"fee_class": "free", "permission": policy}
    (root / "data-products.json").write_text(json.dumps({"products": {"bars": product, "calendar": product}}))
    store = DataStore(root)
    initialize_daily(store)
    cursor = date(2024, 1, 1)
    sessions = []
    while len(sessions) < 252:
        if cursor.weekday() < 5:
            sessions.append(cursor)
        cursor += timedelta(days=1)
    entries = []
    for index, day in enumerate(sessions, 1):
        clock = f"{day}T14:59:00+08:00"
        entries.append({"table": "calendar", "source": "synthetic-calendar", "values": {
            "product_id": "calendar", "date": str(day), "available_at": clock, "is_trading_day": True,
        }})
        for code in ("A.SH", "B.SH", "C.SH"):
            if code == "B.SH" and index == 192:
                continue
            entries.append({"table": "daily_bars", "source": "synthetic-bars", "values": {
                "product_id": "bars", "date": str(day), "available_at": clock, "code": code,
                "amount_cny": 0 if code == "C.SH" and index == 252 else index * 100,
                "amount_cny_unit": "元", "amount_cny_currency": "CNY",
            }})
    publish_batch(store, operation_id="window", records=entries, originals=(), coverage=())
    page = open_factors(monkeypatch, tmp_path)
    page.selectbox(key="factor_id").set_value("traded_amount").run()
    page.selectbox(key="factor_source_traded_amount").set_value("按日数据").run()
    page.text_input(key="factor_subjects_traded_amount").set_value("A.SH B.SH C.SH")
    page.date_input(key="factor_date_traded_amount").set_value(sessions[-1])
    for window, expected in ((60, 22250), (252, 12650)):
        parameters = page.text_area(key="factor_parameters_traded_amount_默认")
        parameters.set_value(json.dumps({"mode": "mean", "window": window})).run()
        page.button(key="factor_compute").click().run()
        assert not page.exception
        result = page.session_state["factor_result"][1]
        assert result is not None
        assert result.rows[0]["value"] == expected
        assert len(result.rows[0]["inputs"]) == window
        assert result.rows[0]["inputs"][-1]["field_evidence"]["amount_cny"]["unit"] == "元"
        expected_subjects = ["A.SH", "B.SH", "C.SH"] if window == 60 else ["A.SH", "C.SH"]
        assert [row["subject"] for row in result.rows] == expected_subjects
        assert result.rows[-1]["value"] == pytest.approx(expected - 25200 / window)
        if window == 252:
            assert any(gap["subject"] == "B.SH" and gap["period"] == str(sessions[191]) for gap in result.gaps)
    previous = page.session_state["factor_result"][1]
    page.selectbox(key="daily_factor_input_subject").set_value(1).run()
    page.button(key="daily_factor_evidence").click().run()
    assert not page.exception
    items = [json.loads(node.value) for node in page.json]
    detail = next(item for item in items if isinstance(item, dict) and item.get("subject") == "C.SH")
    assert detail["inputs"][-1]["amount_cny"] == 0
    assert detail["inputs"][-1]["field_evidence"]["amount_cny"]["sources"][0]["product_id"] == "bars"
    revision = {"table": "daily_bars", "source": "additional-original", "values": {
        "product_id": "bars", "date": str(sessions[-1]), "available_at": f"{sessions[-1]}T14:59:00+08:00",
        "code": "A.SH", "amount_cny": 50000, "amount_cny_unit": "元", "amount_cny_currency": "CNY",
    }}
    publish_batch(store, operation_id="late-intake", records=[revision], originals=(), coverage=())
    page.run()
    assert any(12650 in frame.value["读数"].astype(float).tolist() for frame in page.dataframe if "读数" in frame.value)
    assert page.session_state["factor_result"][1] == previous
    policy["allowed_fields"] = ["code", "date", "is_trading_day"]
    (root / "data-products.json").write_text(json.dumps({"products": {"bars": product, "calendar": product}}))
    page.run()
    values = [value for frame in page.dataframe if "读数" in frame.value for value in frame.value["读数"].astype(float)]
    assert 12650 not in values
    assert page.session_state["factor_result"][1] == previous


def test_daily_ref_momentum_uses_declared_native_quotes(monkeypatch, tmp_path):
    import pytest
    from hetu_data import DataStore
    from hetu_data.daily_store import initialize_daily, publish_batch

    root = tmp_path / "data"
    root.mkdir()
    policy = {"status": "declared_free", "allowed_uses": ["factor_calculation"]}
    product = {"fee_class": "free", "permission": policy}
    (root / "data-products.json").write_text(json.dumps({"products": {"bars": product, "calendar": product}}))
    store = DataStore(root)
    initialize_daily(store)
    observations = []
    for day, close in (("2024-01-30", 10), ("2024-01-31", 12)):
        observations.append({"table": "calendar", "values": {"date": day, "product_id": "calendar",
            "is_trading_day": True, "available_at": "2024-01-29T12:00:00+08:00"}})
        observations.append({"table": "daily_bars", "values": {"code": "A.SH", "date": day, "product_id": "bars",
            "available_at": f"{day}T14:59:00+08:00", "close_raw": close, "close_price_return": close}})
    publish_batch(store, operation_id="two-quotes", records=observations, originals=(), coverage=())
    page = open_factors(monkeypatch, tmp_path)
    page.selectbox(key="factor_id").set_value("price_momentum").run()
    page.selectbox(key="factor_source_price_momentum").set_value("按日数据").run()
    page.text_input(key="factor_subjects_price_momentum").set_value("A.SH")
    page.date_input(key="factor_date_price_momentum").set_value(date(2024, 1, 31))
    parameters = page.text_area(key="factor_parameters_price_momentum_默认")
    parameters.set_value(json.dumps({"window": 1, "skip": 0})).run()
    page.button(key="factor_compute").click().run()
    assert not page.exception
    assert page.dataframe[0].value.iloc[0]["读数"] == "20%"
    result = page.session_state["factor_result"][1]
    assert [row["value"] for row in result.rows] == [pytest.approx(0.2)]
    assert [row["date"] for row in result.rows[0]["inputs"]] == ["2024-01-30", "2024-01-31"]

    products = {"bars": product, "calendar": product, "cn_sz_archive_calendar": product}
    (root / "data-products.json").write_text(json.dumps({"products": products}))
    publish_batch(store, operation_id="shenzhen-closed", originals=(), coverage=(), records=[{
        "table": "calendar", "values": {"date": "2024-01-31", "product_id": "cn_sz_archive_calendar",
                                        "is_trading_day": False, "available_at": "2024-01-29T12:00:00+08:00"},
    }])
    page.run().button(key="factor_compute").click().run()
    assert not page.exception
    assert page.dataframe[0].value.iloc[0]["读数"] == "20%"
    products["calendar"] = {**product, "permission": {**policy, "allowed_fields": ["date"]}}
    (root / "data-products.json").write_text(json.dumps({"products": products}))
    page.run()
    assert not page.exception
    assert all("读数" not in frame.value for frame in page.dataframe)
    assert any("许可" in frame.value.get("field", ()).tolist()
               for frame in page.dataframe if "field" in frame.value)
