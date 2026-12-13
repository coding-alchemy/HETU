"""Effective-session checks through the ordinary factor-workbench flow."""

import json
from datetime import date, datetime, time

import pytest

import factor_cases
from factor_cases import WORKBENCH_CODE, WORKBENCH_FRIDAY, _workbench_local_store, example_query, local_fact_source
from hetu_quant.factors.core import CN
from test_factor_workbench import _two_day_amount_store, choose_factor, open_factors, run_trial, shown_reading
from test_factor_workbench_review import _calendar_source, _library


def _traded_amount_page(monkeypatch, tmp_path, *, store, source_id):
    page = open_factors(monkeypatch, tmp_path)
    monkeypatch.setenv("HETU_DATA_ROOT", str(store.root))
    choose_factor(page, "traded_amount")
    page.selectbox(key="factor_source_traded_amount").set_value(source_id).run()
    page.text_input(key="factor_subjects_traded_amount").set_value(WORKBENCH_CODE)
    return page


@pytest.mark.parametrize("daily", [False, True])
def test_momentum_preview_uses_the_session_that_will_be_computed(monkeypatch, tmp_path, daily):
    if daily:
        store = _two_day_amount_store(tmp_path / "days")
        source, code, weekend = "按日数据", "A.SH", date(2024, 2, 3)
        start, end = "2024-01-30", "2024-01-31"
    else:
        store, ref, _, _ = _workbench_local_store(tmp_path / "quotes")
        source, code, weekend = ref.snapshot_id, WORKBENCH_CODE, date(2024, 1, 27)
        start, end = "2024-01-25", WORKBENCH_FRIDAY
    page = open_factors(monkeypatch, tmp_path)
    monkeypatch.setenv("HETU_DATA_ROOT", str(store.root))
    choose_factor(page, "price_momentum")
    page.selectbox(key="factor_source_price_momentum").set_value(source).run()
    page.text_input(key="factor_subjects_price_momentum").set_value(code)
    page.number_input(key="factor_param_price_momentum_skip").set_value(0)
    page.date_input(key="factor_date_price_momentum").set_value(weekend).run()
    captions = "\n".join(item.value for item in page.caption)
    assert f"预计取价 {start} 至 {end}" in captions and "预计取价待证" not in captions
    assert not any("缺输入" in item.value and "已证休市" in item.value for item in page.markdown)
    assert not page.session_state["factor_attempts"]
    run_trial(page)
    attempt, = page.session_state["factor_attempts"].values()
    assert attempt.trial.trade_date == weekend and str(attempt.result.trade_date) == end
    if daily:
        assert shown_reading(page) is None
        assert any("连续可比价格" in gap["reason"] for gap in attempt.result.gaps)
    else:
        assert shown_reading(page) == "+20%"


@pytest.mark.parametrize(("clock", "expected"), [(time(13, 30), None), (time(19), "1,000,000 人民币元")])
def test_weekend_keeps_the_selected_clock_in_the_effective_session(monkeypatch, tmp_path, clock, expected):
    store, ref, _, _ = _workbench_local_store(tmp_path / "quotes")
    page = _traded_amount_page(monkeypatch, tmp_path, store=store, source_id=ref.snapshot_id)
    weekend, friday = date(2024, 1, 27), date.fromisoformat(WORKBENCH_FRIDAY)
    page.date_input(key="factor_date_traded_amount").set_value(weekend).run()
    page.time_input(key="factor_cutoff_traded_amount").set_value(clock).run()
    run_trial(page)
    attempt, = page.session_state["factor_attempts"].values()
    assert attempt.trial.cutoff == datetime.combine(weekend, clock, CN)
    assert attempt.result.trade_date == friday
    assert attempt.result.cutoff == datetime.combine(friday, clock, CN)
    assert shown_reading(page) == expected


@pytest.mark.parametrize(("market", "effective", "reading"), [
    ("BJ", date(2024, 1, 26), None),
    ("SZ", date(2024, 1, 25), "1,000,000 人民币元"),
])
def test_ordinary_library_uses_only_applicable_market_calendar(monkeypatch, tmp_path, market, effective, reading):
    # No common calendar entry for Friday. Only the exchange-specific original can prove its status.
    calendar = tuple((day, flag) for day, flag in factor_cases.WORKBENCH_CALENDAR if day != WORKBENCH_FRIDAY)
    monkeypatch.setattr(factor_cases, "WORKBENCH_CALENDAR", calendar)
    store, quote, _, _ = _workbench_local_store(tmp_path / "quotes")
    product_id = "cn_bj_archive_calendar" if market == "BJ" else "sz_only_calendar"
    calendar_store, ref = _calendar_source(tmp_path / "closed", product_id, WORKBENCH_FRIDAY)
    path = calendar_store.root / "data-products.json"
    config = json.loads(path.read_text())
    config["products"][product_id]["markets"] = [market]
    path.write_text(json.dumps(config))
    source = _library(store, (store, quote), (calendar_store, ref))
    page = _traded_amount_page(monkeypatch, tmp_path, store=store, source_id=source.library_id)
    page.date_input(key="factor_date_traded_amount").set_value(date.fromisoformat(WORKBENCH_FRIDAY)).run()
    statuses = "\n".join(line.value for line in page.markdown if "000123.SZ" in line.value)
    run_trial(page)
    attempt, = page.session_state["factor_attempts"].values()
    assert attempt.result.trade_date == effective
    assert shown_reading(page) == reading
    assert ("已证休市" if market == "SZ" else "当日交易属性待证") in statuses


def test_daily_shared_calendar_cannot_override_unrelated_exchange(monkeypatch, tmp_path):
    from hetu_data.daily_read import calendar_schedule, read_daily_facts
    from hetu_data.daily_store import publish_batch

    store = _two_day_amount_store(tmp_path)
    path = store.root / "data-products.json"
    config = json.loads(path.read_text())
    config["products"]["local_closed"] = dict(config["products"]["calendar"], markets=["SZ", "BJ"])
    path.write_text(json.dumps(config))
    day = date(2024, 1, 31)
    publish_batch(store, operation_id="local_closed", originals=(), coverage=(), records=[
        {"table": "calendar", "values": {"date": str(day), "product_id": "local_closed",
                                          "is_trading_day": False, "available_at": "2024-01-29T12:00:00+08:00"}},
    ])
    page = open_factors(monkeypatch, tmp_path)
    choose_factor(page, "traded_amount")
    page.selectbox(key="factor_source_traded_amount").set_value("按日数据").run()
    page.text_input(key="factor_subjects_traded_amount").set_value("A.SH")
    page.date_input(key="factor_date_traded_amount").set_value(day).run()
    run_trial(page)
    attempt, = page.session_state["factor_attempts"].values()
    assert shown_reading(page) == "200 人民币元"
    assert attempt.result.trade_date == day
    trial = attempt.trial
    schedule = calendar_schedule(store.current_daily_permissions(), trial.source.sequence, day, day,
                                 trial.purpose, as_of=trial.cutoff)
    for market in ("SH", "SZ", "BJ"):
        result = read_daily_facts(
            store, trial.source, "calendar", codes=(), start=day, end=day, columns=("date", "is_trading_day"),
            purpose=trial.purpose, as_of=trial.cutoff, calendar_market=market,
        )
        if market == "SH":
            assert schedule[market][str(day)] is True
            assert result["rows"].is_trading_day.tolist() == [True]
        else:
            assert schedule[market][str(day)] is None
            assert result["gaps"][0]["reason"] == "conflicting_values"


@pytest.mark.parametrize("mode", ["archive", "daily"])
def test_weekend_looks_beyond_the_price_prefetch(monkeypatch, tmp_path, mode):
    if mode == "archive":
        calendar = tuple((day, flag) for day, flag in factor_cases.WORKBENCH_CALENDAR if day <= WORKBENCH_FRIDAY)
        monkeypatch.setattr(factor_cases, "WORKBENCH_CALENDAR", calendar)
        store, ref, _, _ = _workbench_local_store(tmp_path / "quotes")
        source = _library(store, (store, ref)).library_id
        code, latest, price = WORKBENCH_CODE, date.fromisoformat(WORKBENCH_FRIDAY), "1,000,000 人民币元"
    else:
        store = _two_day_amount_store(tmp_path / "daily")
        source = "按日数据"
        code, latest, price = "A.SH", date(2024, 1, 31), "200 人民币元"
    page = _traded_amount_page(monkeypatch, tmp_path, store=store, source_id=source)
    if mode == "archive":
        page.toggle(key="factor_archive_toggle_traded_amount").set_value(True).run()
    page.text_input(key="factor_subjects_traded_amount").set_value(code)
    weekend = date(2024, 4, 6)
    for day in (latest, weekend):
        page.date_input(key="factor_date_traded_amount").set_value(day).run()
        run_trial(page)
        assert shown_reading(page) == price
    explicit, adjusted = page.session_state["factor_attempts"].values()
    assert adjusted.trial.trade_date == weekend
    assert adjusted.trial.source == explicit.trial.source
    assert adjusted.result.trade_date == latest
    assert adjusted.result.cutoff == explicit.result.cutoff
    assert any(f"请求日 {weekend} · 实际计算日 {latest}" in row.value for row in page.caption)


def _valuation_page(monkeypatch, tmp_path, *, calendar_publication="2024-01-29T12:00:00+08:00"):
    _, document, _ = example_query("earnings_yield")
    friday, weekend, monday = date(2024, 2, 2), date(2024, 2, 3), date(2024, 2, 5)
    store, ref = local_fact_source(tmp_path / "valuation", {
        "financial_reports": [dict(document["tables"]["financial_reports"][0], code="A.SZ")],
        "market_cap": [dict(document["tables"]["market_cap"][0], code="A.SZ",
                            date=str(friday), available_at="2024-02-02T14:20:00+08:00")],
        "calendar": [
            dict(date=str(day), is_trading_day=day != weekend, available_at=calendar_publication)
            for day in (friday, weekend, monday)
        ],
    })
    page = open_factors(monkeypatch, tmp_path)
    monkeypatch.setenv("HETU_DATA_ROOT", str(store.root))
    choose_factor(page, "earnings_yield")
    page.selectbox(key="factor_source_earnings_yield").set_value(ref.snapshot_id).run()
    page.text_input(key="factor_subjects_earnings_yield").set_value("A.SZ")
    return page, friday, weekend, monday


def test_valuation_uses_the_effective_cutoff_but_never_skips_missing_weekday(monkeypatch, tmp_path):
    page, friday, weekend, monday = _valuation_page(monkeypatch, tmp_path)
    for day in (friday, weekend):
        page.date_input(key="factor_date_earnings_yield").set_value(day).run()
        preview = "\n".join(row.value for row in [*page.caption, *page.markdown])
        assert "缺获准市值行" not in preview and "没有已公开的适用财报" not in preview
        assert "未登记此原生表" not in preview
        if day == weekend:
            assert "预计按 2024-02-02 的 15:00" in preview
        run_trial(page)
        attempt = list(page.session_state["factor_attempts"].values())[-1]
        assert attempt.trial.trade_date == day
        assert attempt.result.trade_date == friday
        assert shown_reading(page) == "6%"
    page.time_input(key="factor_cutoff_earnings_yield").set_value(time(13, 30)).run()
    run_trial(page)
    early = list(page.session_state["factor_attempts"].values())[-1].result
    assert early.cutoff == datetime.combine(friday, time(13, 30), CN)
    assert not early.rows and any("市值" in gap["reason"] for gap in early.gaps)
    page.date_input(key="factor_date_earnings_yield").set_value(monday).run()
    page.time_input(key="factor_cutoff_earnings_yield").set_value(time(15)).run()
    run_trial(page)
    missing = list(page.session_state["factor_attempts"].values())[-1].result
    assert missing.trade_date == monday
    assert not missing.rows and any("市值" in gap["reason"] for gap in missing.gaps)


def test_automatic_session_must_be_proved_at_its_own_cutoff(monkeypatch, tmp_path):
    page, friday, weekend, _ = _valuation_page(
        monkeypatch, tmp_path, calendar_publication="2024-02-02T18:00:00+08:00",
    )
    page.date_input(key="factor_date_earnings_yield").set_value(weekend).run()
    preview = "\n".join(row.value for row in page.caption)
    assert "资料核对 · 交易日历待证" in preview and "可改手选" not in preview
    print([row.value for row in page.caption if "交易日历待证" in row.value])
    assert not page.session_state["factor_attempts"]
    run_trial(page)
    early, = page.session_state["factor_attempts"].values()
    assert early.result.trade_date == friday and not early.result.rows
    assert early.result.gaps[0]["field"] == "calendar"
    print(early.result.cutoff, early.result.gaps[0]["reason"])
    page.time_input(key="factor_cutoff_earnings_yield").set_value(time(18)).run()
    run_trial(page)
    assert shown_reading(page) == "6%"
    print(list(page.session_state["factor_attempts"].values())[-1].result.cutoff, shown_reading(page))
