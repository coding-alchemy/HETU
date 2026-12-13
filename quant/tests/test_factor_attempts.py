from dataclasses import replace
from threading import Event

import pytest

from factor_cases import example_query
from hetu_quant.factors import compute_factor
from hetu_quant.factors.workbench import build_trial


def test_delayed_result_belongs_to_first_attempt():
    from hetu_quant.ui.factor_attempts import SessionRuns

    source, _, request = example_query("price_momentum")
    first_trial = build_trial(source, request)
    second_trial = build_trial(source, replace(request, parameters={"skip": 0}))
    entered, release = Event(), Event()
    calls, attempts = [], {}

    def observed(trial):
        calls.append(trial)
        if trial == first_trial:
            entered.set()
            if not release.wait(3):
                raise TimeoutError("test did not release trial")
        return compute_factor(None, trial.source, trial.request)

    runs = SessionRuns(attempts)
    first = runs.start(first_trial, observed)
    try:
        assert entered.wait(3)
        assert runs.start(first_trial, observed).id == first.id
        assert runs.start(second_trial, observed).id == first.id
        runs.collect()
        assert first.result is None
        assert calls == [first_trial]
    finally:
        release.set()
    runs.future.result(timeout=3)
    runs.collect()
    second = runs.start(second_trial, observed)
    runs.future.result(timeout=3)
    runs.collect()
    assert first.result.rows[0]["value"] == pytest.approx(0.2)
    assert second.result.rows[0]["value"] == pytest.approx(1.5)
    assert first.id != second.id and calls == [first_trial, second_trial]


def test_retry_after_read_failure_keeps_failed_attempt():
    from hetu_quant.ui.factor_attempts import SessionRuns

    source, _, request = example_query("price_momentum")
    trial = build_trial(source, request)
    runs = SessionRuns({})

    def unavailable(trial):
        raise OSError("raw supplier diagnostic: this must not be visible")

    first = runs.start(trial, unavailable)
    with pytest.raises(OSError):
        runs.future.result(timeout=3)
    runs.collect()
    assert first.state == "failed" and first.result is None
    assert "raw supplier diagnostic" not in first.error
    second = runs.start(first.trial, lambda q: compute_factor(None, q.source, q.request))
    runs.future.result(timeout=3)
    runs.collect()
    assert first.id != second.id and first.state == "failed"
    assert second.result.rows[0]["value"] == pytest.approx(0.2)


@pytest.mark.parametrize("warm", [False, True], ids=["empty-session", "thursday-already-computed"])
def test_latest_reading_belongs_to_same_attempt(monkeypatch, tmp_path, warm):
    """周一显式点一次：主结果归周一缺收盘价，历史参考归周五 +20%，且不新增尝试。"""
    from datetime import date

    from factor_cases import WORKBENCH_CODE, usability_reference_case
    from hetu_quant.data import DataStore
    from hetu_quant.ui import factor_page
    from test_factor_workbench import choose_factor, open_factors, run_trial

    gap_ref, full_ref = usability_reference_case(tmp_path)
    store = DataStore(gap_ref.root)
    thursday, monday = date(2024, 1, 25), date(2024, 1, 29)

    calls = []
    compute = factor_page._compute_trial

    def traced(trial, root):
        calls.append((trial.source, trial.trade_date))
        return compute(trial, root)

    monkeypatch.setattr(factor_page, "_compute_trial", traced)
    page = open_factors(monkeypatch, tmp_path)
    monkeypatch.setenv("HETU_DATA_ROOT", str(store.root))
    choose_factor(page, "price_momentum")
    # 两份同日发布在周一原件上分歧，自动比较要求显式手选来源。
    page.selectbox(key="factor_source_price_momentum").set_value(full_ref.snapshot_id).run()
    page.selectbox(key="factor_source_price_momentum").set_value(gap_ref.snapshot_id).run()
    page.text_input(key="factor_subjects_price_momentum").set_value(WORKBENCH_CODE)
    page.number_input(key="factor_param_price_momentum_skip").set_value(0).run()
    runs = page.session_state["factor_runs"]
    if warm:
        page.date_input(key="factor_date_price_momentum").set_value(thursday).run()
        run_trial(page)
        assert len(runs.attempts) == 1
        assert next(iter(runs.attempts.values())).result.rows[0]["value"] == pytest.approx(0.25)
    page.date_input(key="factor_date_price_momentum").set_value(monday).run()
    attempts_before_click = len(runs.attempts)
    run_trial(page)

    attempt = list(runs.attempts.values())[-1]
    assert len(runs.attempts) == attempts_before_click + 1
    assert attempt.trial.trade_date == monday
    assert not attempt.result.rows
    gap = next(g for g in attempt.result.gaps if g["period"] == "2024-01-29" and g["field"] == "close_raw")
    assert "缺收盘价" in gap["reason"]
    ref_trial, ref_result = attempt.reference
    assert ref_trial.trade_date == date(2024, 1, 26)
    assert ref_result.rows[0]["value"] == pytest.approx(0.20)
    assert ref_trial.source == gap_ref
    assert ref_trial.cutoff.isoformat() == "2024-01-26T15:00:00+08:00"
    # 参考在同一次尝试内核算：来源与日期都记入同一次显式提交。
    assert (gap_ref, date(2024, 1, 26)) in calls
    assert [item.trial.trade_date for item in runs.attempts.values()] == (
        [thursday, monday] if warm else [monday]
    )

    # 再点一次：候选日已有同因子、版本、对象、参数、截止与来源皆相符的已登记结果，直接复用。
    friday_calls = calls.count((gap_ref, date(2024, 1, 26)))
    run_trial(page)
    again = list(runs.attempts.values())[-1]
    assert again.reference[0].trade_date == date(2024, 1, 26)
    assert again.reference[1].rows[0]["value"] == pytest.approx(0.20)
    assert calls.count((gap_ref, date(2024, 1, 26))) == friday_calls

    page.selectbox(key="factor_source_price_momentum").set_value(full_ref.snapshot_id).run()
    run_trial(page)
    new_attempt = list(runs.attempts.values())[-1]
    assert (new_attempt.trial.trade_date, new_attempt.result.rows[0]["value"]) == (
        date(2024, 1, 29), pytest.approx(0.25),
    )
    assert new_attempt.reference is None
    print(warm, "主请求", attempt.trial.trade_date, gap["reason"], "参考", ref_trial.trade_date,
          ref_result.rows[0]["value"], "新发布", new_attempt.result.rows[0]["value"])

    # 手选周一而获准范围内无该日行情行：只报缺行，不查参考。
    from factor_cases import usability_local_case

    no_row_ref = usability_local_case(tmp_path / "no-row", scenario="source_competition")
    no_row_store = DataStore(no_row_ref.root)
    page = open_factors(monkeypatch, tmp_path)
    monkeypatch.setenv("HETU_DATA_ROOT", str(no_row_store.root))
    choose_factor(page, "price_momentum")
    page.selectbox(key="factor_source_price_momentum").set_value(no_row_ref.snapshot_id).run()
    page.text_input(key="factor_subjects_price_momentum").set_value(WORKBENCH_CODE)
    page.number_input(key="factor_param_price_momentum_skip").set_value(0).run()
    page.date_input(key="factor_date_price_momentum").set_value(monday).run()
    run_trial(page)
    absent = list(page.session_state["factor_runs"].attempts.values())[-1]
    assert absent.reference is None
    assert absent.reference_note in (None, "")
    absent_gap = next(
        g for g in absent.result.gaps if g["period"] == "2024-01-29" and g["field"] == "close_raw"
    )
    assert "行情缺失" in absent_gap["reason"]


@pytest.mark.parametrize("valid_history", [True, False])
def test_reference_search_continues_past_twenty_candidates(monkeypatch, tmp_path, valid_history):
    from datetime import date, datetime, timedelta

    import pandas as pd

    from factor_cases import (
        _workbench_bar,
        _workbench_bar_proofs,
        _workbench_calendar_item,
        _workbench_csv,
        _workbench_evidence,
        _workbench_import,
        _workbench_products,
        _workbench_store,
    )
    from hetu_quant.factors.core import CN
    from hetu_quant.ui import factor_page
    from test_factor_workbench import choose_factor, compute_button, open_factors

    start, end = date(2024, 1, 2), date(2024, 2, 5)
    trading_days = [
        day for offset in range((end - start).days + 1)
        if (day := start + timedelta(days=offset)).weekday() < 5
    ]
    prices = {str(day): None for day in trading_days}
    prices[str(start)] = 10
    if valid_history:
        prices["2024-01-03"] = 12
    store = _workbench_store(tmp_path / "history", _workbench_products())
    bars = [_workbench_bar("A.SH", str(day), prices[str(day)], open_price=10) for day in trading_days]
    name = "reference-prices.json"
    proofs, originals = _workbench_bar_proofs(
        bars, "wb_daily", evidence_ref=name, published_at=lambda bar, _: f"{bar['date']}T14:00:00+08:00",
    )
    proofs = _workbench_evidence(store, name, proofs, originals)
    stamp = "2024-02-05T18:00:00+08:00"
    calendar = _workbench_calendar_item()
    calendar["csv"] = _workbench_csv(
        [{"date": str(day), "is_trading_day": True} for day in trading_days], ["date", "is_trading_day"],
    )
    ref = _workbench_import(store, tmp_path / "bars", [
        dict(product_id="wb_daily", table="daily_bars", obtained_at=stamp, csv=_workbench_csv(bars, list(bars[0]))),
        calendar,
        dict(product_id="wb_proofs", table="knowledge_evidence", obtained_at=stamp,
             csv=pd.DataFrame(proofs).to_csv(index=False)),
    ])
    page = open_factors(monkeypatch, tmp_path)
    monkeypatch.setenv("HETU_DATA_ROOT", str(store.root))
    monkeypatch.setattr(factor_page, "workbench_now", lambda: datetime(2024, 2, 5, 16, tzinfo=CN))
    choose_factor(page, "price_momentum")
    page.text_input(key="factor_subjects_price_momentum").set_value("A.SH")
    page.date_input(key="factor_date_price_momentum").set_value(end)
    page.number_input(key="factor_param_price_momentum_skip").set_value(0).run()
    assert not page.session_state["factor_attempts"]
    compute_button(page).click().run()
    runs = page.session_state["factor_runs"]
    if runs.future is not None:
        runs.future.result(timeout=45)
        page.run()
    attempt, = runs.attempts.values()
    assert not attempt.result.rows
    assert any(gap["period"] == str(end) and "缺收盘价" in gap["reason"] for gap in attempt.result.gaps)
    if valid_history:
        trial, result = attempt.reference
        assert trial.source == ref
        assert trial.cutoff.isoformat() == "2024-01-03T15:00:00+08:00"
        assert [item["close"] for item in result.rows[0]["inputs"]] == [10, 12]
        assert result.rows[0]["value"] == pytest.approx(.2)
        print("同次尝试", attempt.trial.trade_date, "缺价，参考", trial.trade_date, result.rows[0]["value"])
    else:
        assert attempt.reference is None
        assert "均无可算读数" in attempt.reference_note and "2024-02-02" in attempt.reference_note
        print(attempt.reference_note)
