import json
import os
from dataclasses import replace
from datetime import date, datetime, time
from pathlib import Path
from threading import Event, current_thread

import pytest
from streamlit.testing.v1 import AppTest

from hetu_quant.ui import app, factor_page


def open_factors(monkeypatch, tmp_path, evidence=None):
    monkeypatch.setenv("HETU_QUANT_ROOT", str(evidence or tmp_path / "research"))
    monkeypatch.setenv("HETU_DATA_ROOT", str(tmp_path / "data"))
    page = AppTest.from_file(str(Path(app.__file__)), default_timeout=15).run()
    page.sidebar.radio(key="page_nav").set_value("因子库").run()
    assert not page.exception
    return page



def compute_button(page):
    return next(button for button in page.button if button.label in ("计算因子", "复算示例"))


def run_trial(page):
    compute_button(page).click().run()
    runs = page.session_state["factor_runs"]
    if runs.future is not None:
        runs.future.result(timeout=5)
        page.run()
    return page


def test_compute_button_belongs_to_selected_factor(monkeypatch, tmp_path):
    page = open_factors(monkeypatch, tmp_path)
    choose_factor(page, "sma")
    sma_button_id = compute_button(page).id
    choose_factor(page, "price_momentum")
    assert compute_button(page).id != sma_button_id
    assert not page.session_state["factor_attempts"]


def shown_reading(page):
    """从结果摘要读回页面显示的读数文本；当前没有结果时返回 None。"""
    import re

    try:
        summary = page.get_by_key("factor_result_summary")
        bodies = [item.proto.body for item in summary.get("html")]
    except (KeyError, IndexError, AttributeError):
        return None
    for body in bodies:
        found = re.search(r'factor-result-value">([^<]+)<', body)
        if found:
            return found.group(1)
    return None


def load_teaching(page):
    """显式进入教学样例；研究草稿默认不再带教学身份与样例日期。"""
    page.button(key="factor_load_teaching").click().run()
    return page


def select_teaching(page, factor_id):
    choose_factor(page, factor_id)
    return load_teaching(page)


@pytest.mark.parametrize("transition", ["enter", "exit"])
def test_example_transition_with_pending_window_edit(monkeypatch, tmp_path, transition):
    """点击示例按钮时，窗口失焦提交可以与按钮进入同一次重绘。"""
    page = open_factors(monkeypatch, tmp_path)
    window = "factor_param_up_amount_share_window"
    enter = "factor_load_teaching"
    exit_example = "factor_example_exit_up_amount_share"
    if transition == "enter":
        page.number_input(key=window).set_value(10)
        page.button(key=enter).click().run()
        assert not page.exception
        assert page.number_input(key=window).value == 60
        page.button(key=exit_example).click().run()
    else:
        page.number_input(key=window).set_value(10).run()
        page.button(key=enter).click().run()
        page.number_input(key=window).set_value(3)
        page.button(key=exit_example).click().run()
    assert not page.exception
    assert page.number_input(key=window).value == 10
    assert not page.session_state["factor_attempts"]


@pytest.mark.parametrize("raw", ["{", "[]"])
def test_invalid_advanced_input_keeps_the_editor_available(monkeypatch, tmp_path, raw):
    page = open_factors(monkeypatch, tmp_path)
    raw_key = "factor_parameters_up_amount_share_默认"
    window = "factor_param_up_amount_share_window"
    page.text_area(key=raw_key).set_value(raw)
    page.number_input(key=window).set_value(10).run()
    assert not page.exception
    assert page.text_area(key=raw_key).value == raw
    assert compute_button(page).disabled
    page.text_area(key=raw_key).set_value('{"window": 12}').run()
    page.number_input(key=window).set_value(10).run()
    assert json.loads(page.text_area(key=raw_key).value)["window"] == 10
    assert not page.session_state["factor_attempts"]


@pytest.mark.parametrize(("components", "field"), [
    ([], "components"),
    ({"unknown_factor": {"weight": 1}}, "components.unknown_factor"),
    ({"price_momentum": 3}, "components.price_momentum"),
    ({"price_momentum": {"parameters": []}}, "components.price_momentum.parameters"),
])
def test_invalid_component_structure_is_reported_without_a_page_error(monkeypatch, tmp_path, components, field):
    page = open_factors(monkeypatch, tmp_path)
    choose_factor(page, "weighted_factor_score")
    raw_key = "factor_parameters_weighted_factor_score_默认"
    raw = json.dumps({"components": components})
    page.text_area(key=raw_key).set_value(raw).run()
    assert not page.exception
    assert any(field in item.value for item in page.error)
    assert json.loads(page.text_area(key=raw_key).value) == json.loads(raw)
    assert compute_button(page).disabled
    assert not page.session_state["factor_attempts"]


def test_removed_component_ignores_its_pending_widget_edit(monkeypatch, tmp_path):
    page = open_factors(monkeypatch, tmp_path)
    factor_id = "weighted_factor_score"
    choose_factor(page, factor_id)
    raw_key = f"factor_parameters_{factor_id}_默认"
    raw = json.loads(page.text_area(key=raw_key).value)
    del raw["components"]["price_momentum"]
    page.text_area(key=raw_key).set_value(json.dumps(raw))
    page.number_input(key=f"factor_param_{factor_id}_components.price_momentum.weight").set_value(.5).run()
    assert not page.exception
    assert json.loads(page.text_area(key=raw_key).value) == raw
    assert not page.session_state["factor_attempts"]


def test_reset_wins_over_a_pending_window_edit(monkeypatch, tmp_path):
    page = open_factors(monkeypatch, tmp_path)
    window = "factor_param_up_amount_share_window"
    page.number_input(key=window).set_value(10)
    page.button(key="factor_reset_up_amount_share").click().run()
    assert not page.exception
    assert page.number_input(key=window).value == 60
    assert json.loads(page.text_area(key="factor_parameters_up_amount_share_默认").value)["window"] == 60
    assert not page.session_state["factor_attempts"]


@pytest.mark.parametrize("destination", ["sidebar", "evidence", "factor", "zero-search"])
def test_navigation_keeps_window_edit_from_the_same_rerun(monkeypatch, tmp_path, destination):
    page = open_factors(monkeypatch, tmp_path)
    window = "factor_param_up_amount_share_window"
    # 先建立一个不同的已保存草稿，防止切换时误恢复旧值。
    page.number_input(key=window).set_value(8).run()
    if destination == "evidence":
        load_teaching(page)
        run_trial(page)
        assert shown_reading(page) == "40%"
    page.number_input(key=window).set_value(10)
    if destination == "sidebar":
        page.sidebar.radio(key="page_nav").set_value("任务列表").run()
        page.sidebar.radio(key="page_nav").set_value("因子库").run()
    elif destination == "evidence":
        page.button(key="factor_evidence_row_0").click().run()
        page.button(key="factor_return_to_draft").click().run()
    elif destination == "factor":
        page.button(key="factor_catalog_choice_price_momentum").click().run()
        page.button(key="factor_catalog_choice_up_amount_share").click().run()
    else:
        page.text_input(key="factor_search").set_value("no-matching-factor-zzz").run()
        page.text_input(key="factor_search").set_value("").run()
    assert not page.exception
    assert page.number_input(key=window).value == 10
    assert len(page.session_state["factor_attempts"]) == int(destination == "evidence")
    if destination == "evidence":
        attempt, = page.session_state["factor_attempts"].values()
        assert attempt.trial.request.parameters["window"] == 60
        page.button(key="factor_example_exit_up_amount_share").click().run()
        assert page.number_input(key=window).value == 8


def choose_factor(page, factor_id):
    """测试辅助：把当前因子切到 factor_id；目录翻页与点选由目录节点单独验证。"""
    page.session_state["factor_id"] = factor_id
    return page.run()

def test_catalog_navigation(monkeypatch, tmp_path):
    page = open_factors(monkeypatch, tmp_path)
    assert page.header[0].value == "因子试验工作台"
    assert any("def up_amount_share" in code.value for code in page.code)
    page.text_input(key="factor_search").set_value("ETF 成交额").run()
    assert any(button.key == "factor_catalog_choice_traded_amount" for button in page.button)
    page.button(key="factor_catalog_choice_traded_amount").click().run()
    assert page.session_state["factor_id"] == "traded_amount"
    page.text_input(key="factor_search").set_value("未来收益标签").run()
    assert any("未来收益标签" in element.value for element in page.markdown)


@pytest.mark.parametrize(("factor_id", "terms"), [
    ("max_drawdown", ("峰值", "后续", "跌幅")),
    ("realized_volatility", ("日收益", "样本标准差", "年化")),
    ("leverage", ("最新", "总负债", "总资产")),
    ("absolute_momentum", ("价格收益", "门槛")),
    ("pair_hedge_beta", ("第一腿对数价格对第二腿对数价格", "含截距", "斜率")),
    ("earnings_yield", ("扣非净利", "总市值")),
    ("trend_vol_weight", ("趋势", "目标波动", "上限")),
])
def test_factor_intro_explains_selected_formula(monkeypatch, tmp_path, factor_id, terms):
    import re
    from html import unescape

    from hetu_quant.factors.catalog import get_factor

    page = open_factors(monkeypatch, tmp_path)
    choose_factor(page, factor_id)
    profile = next(item.proto.body for item in page.get("html") if 'class="factor-intro"' in item.proto.body)
    description = unescape(re.search(r'<p class="factor-intro">(.*?)</p>', profile)[1])
    # 五列一览已按计划合并为单份名单；用途移到选中项简介，简介仍是公式说明的唯一直达入口。
    title = unescape(re.search(r'<h2 id="selected-factor-title">(.*?)</h2>', profile)[1])
    assert title == get_factor(factor_id).name
    assert page.button(key=f"factor_catalog_choice_{factor_id}").help == description
    assert all(term in description for term in terms), description


def test_teaching_preview_leaves_coverage_pending(monkeypatch, tmp_path):
    from hetu_quant.ui import factor_page

    page = open_factors(monkeypatch, tmp_path)
    select_teaching(page, "earnings_yield")

    def teaching_caption():
        return [item.value for item in page.caption if "教学" in item.value]

    first = teaching_caption()
    assert not page.session_state["factor_attempts"]
    # 算前覆盖待核；示例对象按随包声明显示，不能更换。
    assert any("待计算核对" in item.value for item in page.markdown)
    assert not [widget for widget in page.text_input if widget.key == "factor_subjects_earnings_yield"]
    assert any("A" in item.value for item in page.caption if "示例对象" in item.value)
    run_trial(page)
    assert page.dataframe[0].value.iloc[0]["读数"] == pytest.approx(.06)
    # 原来手填 B 并按 B 复算的步骤改验不能更换对象：越界对象由校验入口拒绝，不新增尝试。
    with pytest.raises(ValueError):
        factor_page._check_example(replace(_example_trial("earnings_yield"), subjects=("B",)))
    second = teaching_caption()
    assert len(page.session_state["factor_attempts"]) == 1
    for captions in (first, second, teaching_caption()):
        assert "教学输入可用" not in captions
        assert "教学样例已载入，所选对象及期间待计算核对" in captions


def test_first_mobile_directory_label_uses_current_default(monkeypatch, tmp_path):
    page = open_factors(monkeypatch, tmp_path)
    toggle = page.button(key="factor_directory_toggle")
    assert toggle.label == "因子目录 · 上涨日成交额占比"
    toggle.click().run()
    page.text_input(key="factor_search").set_value("price_momentum").run()
    page.button(key="factor_catalog_choice_price_momentum").click().run()
    # 选中后窄屏目录自动收起，收起态的标签继续显示当前因子。
    assert page.button(key="factor_directory_toggle").label == "因子目录 · 价格动量"
    assert page.session_state["factor_id"] == "price_momentum"
    assert not page.session_state["factor_attempts"]


def _local_momentum_page(monkeypatch, tmp_path, table, quotes, *, coverage=()):
    from factor_cases import local_fact_source

    store, ref = local_fact_source(tmp_path / "quotes", {
        table: quotes,
        "calendar": [dict(date=row["date"], is_trading_day=True, available_at=f"{row['date']}T12:00:00+08:00")
                     for row in quotes],
        "action_coverage": coverage,
    })
    page = open_factors(monkeypatch, tmp_path)
    monkeypatch.setenv("HETU_DATA_ROOT", str(store.root))
    page.run()
    choose_factor(page, "price_momentum")
    page.selectbox(key="factor_source_price_momentum").set_value(ref.snapshot_id).run()
    page.text_input(key="factor_subjects_price_momentum").set_value("A.SH").run()
    page.date_input(key="factor_date_price_momentum").set_value(date.fromisoformat(quotes[-1]["date"])).run()
    run_trial(page)
    assert not page.exception
    return page


@pytest.mark.parametrize("table", ["daily_bars", "index_bars"])
def test_visible_momentum_quotes_use_kind_and_precision(monkeypatch, tmp_path, table):
    days = ["2024-01-29", "2024-01-30", "2024-01-31"]
    quotes = [
        dict(code="A.SH", date=day, close=value, available_at=f"{day}T14:55:00+08:00",
             return_basis="price")
        for day, value in zip(days, (12000.01, 12000.02, 30), strict=True)
    ]
    if table == "daily_bars":
        for quote in quotes:
            quote["close_unit"] = "元/股"
    page = _local_momentum_page(monkeypatch, tmp_path, table, quotes)
    prices = next(item.value for item in page.table if "用途" in item.value.columns and len(item.value.columns) == 3)
    formula = next(item.value for item in page.caption if " ÷ " in item.value)
    heading = "可比收盘价" if table == "daily_bars" else "可比指数点位"
    assert list(prices.columns) == ["用途", "数据日期", heading], (prices.to_dict("records"), formula)
    assert list(prices.itertuples(index=False, name=None)) == [
        ("起点", "2024-01-29", "12000.01"), ("终点", "2024-01-30", "12000.02"),
    ]
    arithmetic, percent = formula.split(" − 1 = ")
    end, start = map(float, arithmetic.split(" ÷ "))
    assert (start, end) == (12000.01, 12000.02), formula
    assert float(percent.split("%")[0]) == pytest.approx((end / start - 1) * 100, rel=1e-7)
    unit = "元/股" if table == "daily_bars" else "点"
    assert formula.endswith(f"取价单位 {unit}")
    assert page.dataframe[0].value.iloc[0]["对象"] == "A.SH"


@pytest.mark.parametrize(("close_unit_field", "heading", "unit"), [
    pytest.param(None, "可比报价", "待证", id="independent-unit-missing"),
    pytest.param("close_unit", "可比收盘价", "元/股", id="independent-field-unit"),
    pytest.param("unit", "可比收盘价", "元/股", id="independent-row-unit"),
])
def test_momentum_page_uses_unit_of_selected_close(monkeypatch, tmp_path, close_unit_field, heading, unit):
    days = ["2024-01-29", "2024-01-30", "2024-01-31"]
    quotes = [
        dict(code="A.SH", date=day, close=value, close_raw=value * 100, close_raw_unit="分/股",
             available_at=f"{day}T14:55:00+08:00", return_basis="price")
        for day, value in zip(days, (10, 12, 30), strict=True)
    ]
    if close_unit_field:
        for quote in quotes:
            quote[close_unit_field] = "元/股"
    page = _local_momentum_page(monkeypatch, tmp_path, "daily_bars", quotes)
    formula = next(item.value for item in page.caption if " ÷ " in item.value)
    assert formula == f"12 ÷ 10 − 1 = 20% · 取价单位 {unit}"
    prices = next(item.value for item in page.table if "数据日期" in item.value.columns)
    assert prices.to_dict("records") == [
        {"用途": "起点", "数据日期": "2024-01-29", heading: "10"},
        {"用途": "终点", "数据日期": "2024-01-30", heading: "12"},
    ]
    assert page.dataframe[0].value.iloc[0]["读数"] == pytest.approx(.20)


def test_momentum_page_preserves_unit_when_close_is_derived_from_raw(monkeypatch, tmp_path):
    days = ["2024-01-29", "2024-01-30", "2024-01-31"]
    quotes = [
        dict(code="A.SH", date=day, close_raw=value, close_raw_unit="分/股", available_at=f"{day}T14:55:00+08:00")
        for day, value in zip(days, (1000, 1200, 3000), strict=True)
    ]
    coverage = [dict(code="A.SH", start=days[0], end=days[-1], available_at="2024-01-29T12:00:00+08:00")]
    page = _local_momentum_page(monkeypatch, tmp_path, "daily_bars", quotes, coverage=coverage)
    prices = next(item.value for item in page.table if "数据日期" in item.value.columns)
    assert list(prices["可比收盘价"]) == ["1000", "1200"]
    assert "1200 ÷ 1000 − 1 = 20% · 取价单位 分/股" in [item.value for item in page.caption]


@pytest.mark.parametrize(("end_price", "end_unit"), [(12, "元/股"), (1200, "分/股")], ids=["yuan", "fen"])
def test_momentum_converts_proven_equivalent_units(monkeypatch, tmp_path, end_price, end_unit):
    from hetu_quant.data import DataStore
    from hetu_quant.factors import compute_factor

    quotes = [
        dict(code="A.SH", date=f"2024-01-{day}", close=value, close_unit=unit, close_currency="CNY",
             available_at=f"2024-01-{day}T14:55:00+08:00", source_ref=f"原件-{day}")
        for day, value, unit in ((29, 10, "元/股"), (30, end_price, end_unit), (31, 30, "元/股"))
    ]
    page = _local_momentum_page(monkeypatch, tmp_path, "daily_bars", quotes)
    attempt, = page.session_state["factor_attempts"].values()
    trial = attempt.trial
    direct = compute_factor(DataStore(trial.source.root), trial.source, trial.request)
    formula = next(item.value for item in page.caption if " ÷ " in item.value)
    print("同尺度价格动量", end_price, end_unit, direct.rows[0]["value"], formula)
    assert direct.rows[0]["value"] == pytest.approx(.20), formula
    assert page.dataframe[0].value.iloc[0]["读数"] == pytest.approx(.20)
    assert formula == "12 ÷ 10 − 1 = 20% · 取价单位 元/股"
    prices = next(item.value for item in page.table if "数据日期" in item.value.columns)
    assert list(prices["可比收盘价"]) == ["10", "12"]
    if end_unit == "分/股":
        assert direct.rows[0]["components"]["normalized_close"] == {"start": 10, "end": 12, "unit": "元/股"}
        assert any("1200 分/股 = 12 元/股" in item.value for item in page.caption)
    page.button(key="factor_evidence_row_0").click().run()
    detail = next(json.loads(item.value) for item in page.json if '"inputs"' in item.value)
    end = next(quote for quote in detail["inputs"] if quote.get("date") == "2024-01-30")
    assert (end["close"], end["close_unit"], end["source_ref"]) == (end_price, end_unit, "原件-30")


def test_risk_adjusted_momentum_uses_equivalent_units_in_volatility_window(tmp_path):
    from math import sqrt
    from statistics import stdev

    from factor_cases import local_fact_source
    from hetu_quant.factors import FactorRequest, close_cutoff, compute_factor

    days = ["2024-01-29", "2024-01-30", "2024-01-31"]
    trade_date = date.fromisoformat(days[-1])
    calendar = [dict(date=day, is_trading_day=True, available_at=f"{day}T12:00:00+08:00") for day in days]
    request = FactorRequest("risk_adjusted_momentum", ("A.SH",), trade_date, close_cutoff(trade_date), {})
    expected = 0.50 / (stdev((0.20, 0.25)) * sqrt(252) + 0.001)
    for price, unit in ((12, "元/股"), (1200, "分/股")):
        quotes = [dict(code="A.SH", date=day, close=value, close_unit=label, close_currency="CNY",
                       available_at=f"{day}T14:55:00+08:00")
                  for day, (value, label) in zip(days, ((10, "元/股"), (price, unit), (15, "元/股")), strict=True)]
        store, ref = local_fact_source(tmp_path / str(price), {"daily_bars": quotes, "calendar": calendar})
        result = compute_factor(store, ref, request)
        assert not result.gaps
        assert result.rows[0]["value"] == pytest.approx(expected)


def test_search_empty_state_restores_edited_factor_draft(monkeypatch, tmp_path):
    page = open_factors(monkeypatch, tmp_path)
    page.text_input(key="factor_search").set_value("price_momentum").run()
    subjects = "factor_subjects_price_momentum"
    skip = "factor_param_price_momentum_skip"
    page.text_input(key=subjects).set_value("OWN").run()
    page.number_input(key=skip).set_value(0).run()
    page.text_input(key="factor_search").set_value("price_momentumxxx").run()
    assert any("没有匹配的计算项" in item.value for item in page.info)
    page.text_input(key="factor_search").set_value("price_momentum").run()
    assert page.session_state["factor_id"] == "price_momentum"
    draft = page.text_input(key=subjects).value, page.number_input(key=skip).value
    print("搜索空态返回后的对象及跳期", draft, "尝试", len(page.session_state["factor_attempts"]))
    assert draft == ("OWN", 0)
    page.button(key="factor_reset_price_momentum").click().run()
    assert (page.text_input(key=subjects).value, page.number_input(key=skip).value) == ("OWN", 1)
    page.button(key="factor_load_teaching").click().run()
    # 示例内对象按随包声明显示，不再提供可编辑的对象框；跳期取示例默认值。
    assert not [widget for widget in page.text_input if widget.key == subjects]
    assert any("A" in item.value for item in page.caption if "示例对象" in item.value)
    assert page.number_input(key=skip).value == 1
    assert not page.session_state["factor_attempts"]


def test_daily_financial_and_breadth_examples(monkeypatch, tmp_path):
    page = open_factors(monkeypatch, tmp_path)
    outputs = {}
    for factor_id, expected in (
        ("up_amount_share", 0.4),
        ("earnings_yield", 0.06),
        ("breadth_above_ma_share", 0.6),
    ):
        select_teaching(page, factor_id)
        run_trial(page)
        assert not page.exception
        outputs[factor_id] = page.dataframe[0].value.to_dict("records")
        assert outputs[factor_id][0]["读数"] == expected
    choose_factor(page, "earnings_yield")
    load_teaching(page)  # 示例上下文与其它因子草稿已分开，教学读数用例须显式进入示例。
    page.date_input(key="factor_date_earnings_yield").set_value(date(2024, 2, 1)).run()
    run_trial(page)
    assert page.dataframe[0].value.iloc[0]["读数"] == pytest.approx(0.08)
    outputs["earnings_yield_revised"] = page.dataframe[0].value.to_dict("records")
    print(outputs)


def test_financial_cutoff_can_change_within_observation_day(monkeypatch, tmp_path):
    page = open_factors(monkeypatch, tmp_path)
    select_teaching(page, "earnings_yield")
    day = page.date_input(key="factor_date_earnings_yield")
    assert day.value == date(2024, 1, 31)
    run_trial(page)
    assert page.dataframe[0].value.iloc[0]["读数"] == pytest.approx(0.06)
    assert any("2024-01-31 15:00:00+08:00" in item.value for item in page.caption)

    cutoff = page.time_input(key="factor_cutoff_earnings_yield")
    assert cutoff.value == time(15)
    cutoff.set_value(time(19)).run()
    assert not page.dataframe
    run_trial(page)
    assert not page.exception
    assert page.date_input(key="factor_date_earnings_yield").value == date(2024, 1, 31)
    assert page.dataframe[0].value.iloc[0]["读数"] == pytest.approx(0.08)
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
    select_teaching(page, "earnings_yield")
    run_trial(page)
    assert page.dataframe[0].value.iloc[0]["读数"] == pytest.approx(0.06)
    # 示例与本地草稿分开；本地使用显式提供来源、对象和日期。
    page.button(key="factor_example_exit_earnings_yield").click().run()
    page.selectbox(key="factor_source_earnings_yield").set_value(ref.snapshot_id).run()
    page.text_input(key="factor_subjects_earnings_yield").set_value("A").run()
    page.date_input(key="factor_date_earnings_yield").set_value(date(2024, 1, 31)).run()
    for source in (ref.snapshot_id, library.library_id):
        page.selectbox(key="factor_source_earnings_yield").set_value(source).run()
        assert not page.dataframe
        run_trial(page)
        assert not page.exception
        row = page.dataframe[0].value.iloc[0]
        assert row["subject"] == "A" and row["field"] == "net_profit_ex"
        assert "原公告" in row["reason"]
        print(source, row.to_dict())
    assert inventory() == before
    assert calls == {"backtests": 0, "jobs": 0}


def test_workbench_dividend_gap_hides_future_table_observation(monkeypatch, tmp_path):
    from factor_cases import native_dividend_correction

    store, ref, query = native_dividend_correction(tmp_path / "source", observed_at="2024-01-31T10:00:00+00:00")
    page = open_factors(monkeypatch, tmp_path)
    monkeypatch.setenv("HETU_DATA_ROOT", str(store.root))
    page.run()
    choose_factor(page, "dividend_yield")
    page.selectbox(key="factor_source_dividend_yield").set_value(ref.snapshot_id).run()
    page.text_input(key="factor_subjects_dividend_yield").set_value(query.subjects[0]).run()
    page.date_input(key="factor_date_dividend_yield").set_value(query.trade_date).run()
    run_trial(page)
    expander = next(item for item in page.expander if item.label == "缺口与冲突原件")
    payload = expander.json[0].value
    gap, = json.loads(payload)
    assert "缺少" in gap["reason"]
    proof, = gap["evidence"]
    assert proof["value"] == .3 and proof["announcement_ref"] == "october.pdf"
    assert "2024-01-31T10:00:00+00:00" not in payload and "18:00:00" not in payload and "0.4" not in payload
    print("15:00 visible gap", payload)
    page.time_input(key="factor_cutoff_dividend_yield").set_value(time(19)).run()
    run_trial(page)
    assert not page.exception and page.dataframe[0].value.iloc[0]["读数"] == pytest.approx(0.06)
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
        page.run()
        choose_factor(page, "dividend_yield")
        page.selectbox(key="factor_source_dividend_yield").set_value(ref.snapshot_id).run()
        page.text_input(key="factor_subjects_dividend_yield").set_value(query.subjects[0]).run()
        page.date_input(key="factor_date_dividend_yield").set_value(query.trade_date).run()
        for hour in (15, 19):
            page.time_input(key="factor_cutoff_dividend_yield").set_value(time(hour)).run()
            run_trial(page)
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
    select_teaching(page, "up_amount_share")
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
    select_teaching(page, "weighted_factor_score")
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
    choose_factor(page, "pair_half_life")
    assert not page.exception
    assert any("test_formula_discriminator[pair_half_life]" in item.value for item in page.json)
    assert any(str(tmp_path) in item.value for item in page.caption)


def test_catalog_filter_to_typed_trial(monkeypatch, tmp_path):
    page = open_factors(monkeypatch, tmp_path)
    page.text_input(key="factor_search").set_value("中期动量").run()
    assert page.session_state["factor_id"] == "price_momentum"
    assert "单值" in page.selectbox(key="factor_output_kind").options
    page.text_input(key="factor_search").set_value("无匹配因子").run()
    assert any("没有匹配" in item.value for item in page.info)
    page.button(key="factor_clear_filters").click().run()
    page.text_input(key="factor_search").set_value("price_momentum").run()
    page.button(key="factor_load_teaching").click().run()
    assert page.number_input(key="factor_param_price_momentum_skip").value == 1
    page.number_input(key="factor_param_price_momentum_skip").set_value(0).run()
    run_trial(page)
    assert page.dataframe[0].value.iloc[0]["读数"] == 1.5
    assert not page.exception


def test_typed_roles_and_invalid_draft(monkeypatch, tmp_path):
    from hetu_quant.ui import factor_page

    page = open_factors(monkeypatch, tmp_path)
    select_teaching(page, "weighted_factor_score")
    key = "factor_parameters_weighted_factor_score_默认"
    page.text_area(key=key).set_value("{}").run()
    weight = "factor_param_weighted_factor_score_components.price_momentum.weight"
    page.number_input(key=weight).set_value(0.5).run()
    assert not page.exception
    parameters = json.loads(page.text_area(key=key).value)
    assert parameters["components"]["price_momentum"]["weight"] == 0.5
    assert parameters["components"]["turnover_rate"]["weight"] == 0.25
    parameters["components"]["price_momentum"]["parameters"] = {"skip": True}
    page.text_area(key=key).set_value(json.dumps(parameters)).run()
    assert any("components.price_momentum.parameters.skip" in err.value for err in page.error)
    assert not [button for button in page.button if button.label in ("计算因子", "复算示例") and not button.disabled]
    # 配对示例：两腿与顺序取随包声明，没有可编辑的身份框；越界换序由校验入口拒绝。
    select_teaching(page, "pair_hedge_beta")
    pair = _example_trial("pair_hedge_beta")
    shown_pair = tuple(
        item.value.rsplit(" · ", 1)[-1] for item in page.caption if "腿" in item.value and " · " in item.value
    )
    editable_example_roles = [
        widget for widget in page.text_input if widget.key.startswith("factor_role_pair_hedge_beta")
    ]
    assert shown_pair == pair.subjects and not editable_example_roles
    with pytest.raises(ValueError):
        factor_page._check_example(replace(pair, subjects=tuple(reversed(pair.subjects))))
    assert not page.exception


def test_attempt_view_is_bound_to_trial(monkeypatch, tmp_path):
    from threading import Event

    from hetu_quant.ui import factor_page

    started, release = Event(), Event()
    real_compute = factor_page.compute_factor
    calls = []

    def delayed(store, source, request):
        calls.append(request.parameters["skip"])
        if request.parameters["skip"] == 1:
            started.set()
            if not release.wait(5):
                raise TimeoutError("test did not release first trial")
        return real_compute(store, source, request)

    monkeypatch.setattr(factor_page, "compute_factor", delayed)
    page = open_factors(monkeypatch, tmp_path)
    page.text_input(key="factor_search").set_value("price_momentum").run()
    load_teaching(page)
    compute_button(page).click().run()
    try:
        assert started.wait(3)
        runs = page.session_state["factor_runs"]
        first_id = runs.active_id
        assert compute_button(page).disabled
        assert any("进行中" in item.value for item in page.info)
        page.number_input(key="factor_param_price_momentum_skip").set_value(0).run()
        assert compute_button(page).disabled and calls == [1]
        assert any("待复算" in item.value for item in page.caption)
        assert any("待计算" in item.value for item in page.caption)
    finally:
        release.set()
    runs.future.result(timeout=5)
    page.run()
    assert not page.dataframe
    page.button(key="factor_open_previous").click().run()
    assert page.selectbox(key="factor_archived_attempt").value == first_id and calls == [1]
    page.button(key=f"factor_evidence_row_0_{first_id}").click().run()
    assert any("2024-01-29" in item.value and "2024-01-30" in item.value for item in page.json)
    page.button(key="factor_return_to_draft").click().run()
    assert page.number_input(key="factor_param_price_momentum_skip").value == 0
    assert calls == [1]
    run_trial(page)
    assert page.dataframe[0].value.iloc[0]["读数"] == 1.5
    first = page.session_state["factor_attempts"][first_id]
    assert first.result.rows[0]["value"] == pytest.approx(.2)
    assert first.result.rows[0]["components"] == {"anchor": "2024-01-29", "end": "2024-01-30"}
    page.button(key="factor_evidence_row_0").click().run()
    assert calls == [1, 0]
    assert any("2024-01-30" in item.value and "2024-01-31" in item.value for item in page.json)


def test_momentum_anchor_preview_and_units(monkeypatch, tmp_path):
    """动量按有据日历预告取价日；自然月收起日间隔；参数标签给出动作与单位。"""
    from datetime import datetime

    from factor_cases import WORKBENCH_CODE, usability_momentum_case
    from hetu_quant.factors.core import CN

    now = datetime(2024, 1, 31, 16, tzinfo=CN)
    monkeypatch.setattr(factor_page, "workbench_now", lambda: now)
    ref = usability_momentum_case(tmp_path / "momentum")
    page = open_factors(monkeypatch, tmp_path)
    monkeypatch.setenv("HETU_DATA_ROOT", str(ref.root))
    choose_factor(page, "price_momentum")
    page.text_input(key="factor_subjects_price_momentum").set_value(WORKBENCH_CODE).run()

    def captions():
        return " ".join(item.value for item in page.caption)

    def price_anchors():
        columns = ["用途", "数据日期", "可比报价"]
        return [
            [tuple(row) for row in table.value[columns].itertuples(index=False, name=None)]
            for table in page.table
            if set(columns).issubset(table.value.columns)
        ]

    labels = [widget.label for widget in page.number_input]
    assert any("比较相隔多少个交易日" in label and "交易日" in label for label in labels)
    assert any("跳过最近多少个交易日" in label and "交易日" in label for label in labels)
    assert "预计取价 2024-01-29 至 2024-01-30" in captions()
    assert not page.session_state["factor_attempts"]

    page.number_input(key="factor_param_price_momentum_skip").set_value(0).run()
    assert "预计取价 2024-01-30 至 2024-01-31" in captions()
    assert not page.session_state["factor_attempts"]
    run_trial(page)
    newer = list(page.session_state["factor_attempts"].values())[-1]
    assert newer.result.rows[0]["value"] == pytest.approx(1.50)
    assert newer.result.rows[0]["components"] == {"anchor": "2024-01-30", "end": "2024-01-31"}
    assert [(row["date"], row["close"]) for row in newer.result.rows[0]["inputs"]] == [
        ("2024-01-30", 12), ("2024-01-31", 30),
    ]
    assert price_anchors() == [[("起点", "2024-01-30", "12"), ("终点", "2024-01-31", "30")]]

    page.number_input(key="factor_param_price_momentum_skip").set_value(1).run()
    run_trial(page)
    older = list(page.session_state["factor_attempts"].values())[-1]
    assert older.result.rows[0]["value"] == pytest.approx(0.20)
    assert older.result.rows[0]["components"] == {"anchor": "2024-01-29", "end": "2024-01-30"}
    assert price_anchors() == [[("起点", "2024-01-29", "10"), ("终点", "2024-01-30", "12")]]

    attempts = tuple(page.session_state["factor_attempts"])
    page.selectbox(key="factor_preset_price_momentum").set_value("3自然月").run()
    assert not [widget for widget in page.number_input if widget.key == "factor_param_price_momentum_skip"]
    print("预设摘要", [item.value for item in page.caption if "自然月" in item.value or "预设改动" in item.value])
    assert "比较最近 3 个自然月的价格变化，终点使用观察日收盘价。" in captions()
    assert "预设改动" not in captions()
    assert "预计起 2023-10-31" in captions() and "至观察日 2024-01-31" in captions()
    advanced = next(item for item in page.expander if item.label == "高级参数 · 查看有效配置")
    effective = json.loads(advanced.code[0].value)
    assert (effective["months"], effective["skip"]) == (3, 0)
    assert tuple(page.session_state["factor_attempts"]) == attempts
    page.selectbox(key="factor_preset_price_momentum").set_value("6自然月").run()
    assert "比较最近 6 个自然月的价格变化，终点使用观察日收盘价。" in captions()
    assert "自然月锚点无证" in captions()

    page.button(key="factor_reset_price_momentum").click().run()
    assert page.selectbox(key="factor_preset_price_momentum").value == "默认"
    assert page.number_input(key="factor_param_price_momentum_window").value == 1
    assert page.number_input(key="factor_param_price_momentum_skip").value == 1
    assert page.text_input(key="factor_subjects_price_momentum").value == WORKBENCH_CODE
    assert page.selectbox(key="factor_source_price_momentum").value == ref.snapshot_id
    assert page.date_input(key="factor_date_price_momentum").value == date(2024, 1, 31)
    assert "预计取价 2024-01-29 至 2024-01-30" in captions()
    assert tuple(page.session_state["factor_attempts"]) == attempts
    assert not page.exception

    choose_factor(page, "up_amount_share")
    labels = [widget.label for widget in page.number_input]
    assert any("统计最近多少个交易日" in label and "交易日" in label for label in labels)
    assert "60 次涨跌需要 61 个可比收盘" in captions()
    assert "平盘成交额计入分母" in captions()


@pytest.mark.parametrize(("subject", "benchmark", "expected", "submittable"), [
    ("OTHER", "NAME", "CODE", True),
    ("CODE", "未知基准", None, False),
    ("CODE", "000999.SZ", None, False),
    ("CODE", "OTHER", "OTHER", True),
], ids=["name-to-code", "unknown", "unknown-code", "code-recheck"])
def test_benchmark_role_binds_confirmed_local_object(monkeypatch, tmp_path, subject, benchmark, expected, submittable):
    """基准角色与单对象一样按本地对象确认；唯一名称写回规范代码，未知则禁止提交。"""
    from datetime import datetime

    from factor_cases import (
        WORKBENCH_CODE,
        WORKBENCH_NAME,
        WORKBENCH_OTHER,
        usability_local_case,
    )
    from hetu_quant.factors.core import CN
    from hetu_quant.ui import factor_page

    mapping = {"CODE": WORKBENCH_CODE, "OTHER": WORKBENCH_OTHER, "NAME": WORKBENCH_NAME}
    subject = mapping.get(subject, subject)
    benchmark = mapping.get(benchmark, benchmark)
    if expected is not None:
        expected = mapping.get(expected, expected)
    now = datetime(2024, 1, 29, 16, tzinfo=CN)
    monkeypatch.setattr(factor_page, "workbench_now", lambda: now)
    ref = usability_local_case(tmp_path / "bench", scenario="source_competition")
    page = open_factors(monkeypatch, tmp_path)
    monkeypatch.setenv("HETU_DATA_ROOT", str(ref.root))
    choose_factor(page, "relative_strength")
    page.selectbox(key="factor_source_relative_strength").set_value(ref.snapshot_id).run()
    page.text_input(key="factor_subjects_relative_strength").set_value(subject).run()
    page.text_input(key="factor_imported_benchmark_relative_strength").set_value(benchmark).run()
    if not submittable:
        assert "基准未找到可核对的对象" in " ".join(item.value for item in page.caption)
        assert compute_button(page).disabled
        assert not page.session_state["factor_attempts"]
        return
    assert page.text_input(key="factor_imported_benchmark_relative_strength").value == expected
    run_trial(page)
    attempt = list(page.session_state["factor_attempts"].values())[-1]
    assert attempt.trial.request.parameters["benchmark"] == expected


@pytest.mark.parametrize("calendar_published", [
    "2024-01-29T14:00:00+08:00", "2024-01-31T16:00:00+08:00",
], ids=["early", "late"])
def test_momentum_preview_uses_manual_cutoff_calendar(monkeypatch, tmp_path, calendar_published):
    """预告按手选截止核对日历；截止前不可证时只给原因，不显示预计取价。"""
    from datetime import date, datetime, time

    from factor_cases import local_fact_source
    from hetu_quant.factors.core import CN
    from hetu_quant.ui import factor_page

    now = datetime(2024, 1, 31, 16, tzinfo=CN)
    monkeypatch.setattr(factor_page, "workbench_now", lambda: now)
    days = ["2024-01-29", "2024-01-30", "2024-01-31"]
    quotes = [
        dict(code="A.SH", date=day, close=value, available_at=f"{day}T14:00:00+08:00", source_ref="合成行情")
        for day, value in zip(days, (10, 12, 30), strict=True)
    ]
    calendar = [
        dict(date=day, is_trading_day=True, available_at=calendar_published) for day in days
    ]
    store, ref = local_fact_source(tmp_path / calendar_published[:10], {"daily_bars": quotes, "calendar": calendar})
    page = open_factors(monkeypatch, tmp_path)
    monkeypatch.setenv("HETU_DATA_ROOT", str(store.root))
    choose_factor(page, "price_momentum")
    page.selectbox(key="factor_source_price_momentum").set_value(ref.snapshot_id).run()
    page.text_input(key="factor_subjects_price_momentum").set_value("A.SH").run()
    page.date_input(key="factor_date_price_momentum").set_value(date(2024, 1, 31)).run()
    page.time_input(key="factor_cutoff_price_momentum").set_value(time(15)).run()
    captions = " ".join(item.value for item in page.caption)
    if "T16:00" in calendar_published:
        assert "预计取价 " not in captions
        assert "交易日历待证" in captions
    else:
        assert "预计取价 2024-01-29 至 2024-01-30" in captions


def test_natural_month_forces_skip_zero(monkeypatch, tmp_path):
    """自然月模式把高级 JSON 留下的 skip≠0 强制写回 0，并冻结为 0。"""
    from datetime import datetime

    from factor_cases import WORKBENCH_CODE, usability_momentum_case
    from hetu_quant.factors.core import CN
    from hetu_quant.ui import factor_page

    now = datetime(2024, 1, 31, 16, tzinfo=CN)
    monkeypatch.setattr(factor_page, "workbench_now", lambda: now)
    ref = usability_momentum_case(tmp_path / "months")
    page = open_factors(monkeypatch, tmp_path)
    monkeypatch.setenv("HETU_DATA_ROOT", str(ref.root))
    choose_factor(page, "price_momentum")
    page.text_input(key="factor_subjects_price_momentum").set_value(WORKBENCH_CODE).run()
    page.selectbox(key="factor_preset_price_momentum").set_value("3自然月").run()
    raw_key = "factor_parameters_price_momentum_3自然月"
    raw = json.loads(page.text_area(key=raw_key).value)
    page.text_area(key=raw_key).set_value(json.dumps(dict(raw, skip=5))).run()
    assert json.loads(page.text_area(key=raw_key).value)["skip"] == 0
    assert not [widget for widget in page.number_input if widget.key == "factor_param_price_momentum_skip"]
    run_trial(page)
    attempt = list(page.session_state["factor_attempts"].values())[-1]
    assert attempt.trial.request.parameters["skip"] == 0


def test_momentum_attempt_shows_price_anchors(monkeypatch, tmp_path):
    def price_anchors(page):
        columns = ["用途", "数据日期", "可比报价"]
        return [
            [tuple(row) for row in table.value[columns].itertuples(index=False, name=None)]
            for table in page.table
            if set(columns).issubset(table.value.columns)
        ]

    page = open_factors(monkeypatch, tmp_path)
    page.text_input(key="factor_search").set_value("price_momentum").run()
    page.button(key="factor_load_teaching").click().run()
    run_trial(page)
    tables = price_anchors(page)
    assert len(tables) == 1
    (first_prices,) = tables
    assert first_prices == [("起点", "2024-01-29", "10"), ("终点", "2024-01-30", "12")]
    assert "12 ÷ 10 − 1 = 20% · 取价单位 待证" in [item.value for item in page.caption]
    assert any("价格在本次取价区间上涨 20%" in item.value for item in page.markdown)

    attempts_before = tuple(page.session_state["factor_attempts"])
    page.number_input(key="factor_param_price_momentum_skip").set_value(0).run()
    # 只改跳期不自动复算：当前取价表撤下，提示待复算，尝试数不变。
    assert any("待复算" in item.value for item in page.caption)
    assert not price_anchors(page)
    assert tuple(page.session_state["factor_attempts"]) == attempts_before
    runs = page.session_state["factor_runs"]
    (first_id,) = runs.attempts
    history = next(item for item in page.selectbox if item.label == "查看已提交的尝试")
    history.set_value(first_id).run()
    assert price_anchors(page) == [first_prices]
    assert "12 ÷ 10 − 1 = 20% · 取价单位 待证" in [item.value for item in page.caption]
    assert any("价格在本次取价区间上涨 20%" in item.value for item in page.markdown)
    history.set_value(None).run()
    # 返回当前草稿仍是跳期 0；显式复算才按 1 月 30、31 日 12、30 元得 +150%。
    assert page.number_input(key="factor_param_price_momentum_skip").value == 0
    assert tuple(page.session_state["factor_attempts"]) == attempts_before

    run_trial(page)
    assert not page.exception
    (second_prices,) = price_anchors(page)
    assert second_prices == [("起点", "2024-01-30", "12"), ("终点", "2024-01-31", "30")]
    assert "30 ÷ 12 − 1 = 150% · 取价单位 待证" in [item.value for item in page.caption]
    assert any("价格在本次取价区间上涨 150%" in item.value for item in page.markdown)
    assert len(page.session_state["factor_attempts"]) == 2


def test_attempt_view_distinguishes_zero_gaps_and_series(monkeypatch, tmp_path):
    from hetu_quant.factors import TeachingSource
    from hetu_quant.factors.sources import teaching_document
    from hetu_quant.ui import factor_page

    real_compute = factor_page.compute_factor
    source = TeachingSource("up_amount_share_60d", tmp_path)
    document = teaching_document(TeachingSource("up_amount_share_60d"))
    original = teaching_document(TeachingSource("up_amount_share_60d"))

    def run_modified(store, teaching, request):
        if request.factor_id != "up_amount_share":
            return real_compute(store, teaching, request)
        (tmp_path / "up_amount_share_60d.json").write_text(json.dumps(document), encoding="utf-8")
        result = real_compute(store, source, request)
        result._source_ref = teaching
        return result

    monkeypatch.setattr(factor_page, "compute_factor", run_modified)
    page = open_factors(monkeypatch, tmp_path)
    load_teaching(page)
    run_trial(page)
    assert page.dataframe[0].value.iloc[0]["读数"] == 0.4
    row = next(iter(page.session_state["factor_attempts"].values())).result.rows[0]
    assert len(row["inputs"]) == 61 and len(row["components"]["observations"]) == 60
    assert row["components"]["up_amount"] == 400_000_000
    assert row["components"]["total_amount"] == 1_000_000_000
    for bar in document["tables"]["daily_bars"]:
        for field in ("close_raw", "close"):
            if field in bar:
                bar[field] = 100
    run_trial(page)
    assert page.dataframe[0].value.iloc[0]["读数"] == 0.0
    summary = page.get_by_key("factor_result_summary")
    assert any("真实零" in item.proto.body for item in summary.get("html"))
    assert any("每成交 100 元，有 0 元" in item.value for item in summary.markdown)
    document["tables"]["daily_bars"] = [dict(bar, amount_cny=0) for bar in original["tables"]["daily_bars"]]
    run_trial(page)
    assert page.dataframe[0].value.iloc[0]["field"] == "amount_cny"
    summary = page.get_by_key("factor_result_summary")
    reason = page.dataframe[0].value.iloc[0]["reason"]
    assert any("本次没有读数" in item.value for item in summary.markdown)
    assert any("成交额" in item.value and reason in item.value for item in summary.caption)
    assert not any("每成交 100 元" in item.value for item in summary.markdown)
    select_teaching(page, "pair_extreme_spread")
    run_trial(page)
    assert any({"date", "z"}.issubset(table.value.columns) for table in page.dataframe)


def test_trend_signal_explains_the_actual_comparison(monkeypatch, tmp_path):
    page = open_factors(monkeypatch, tmp_path)
    select_teaching(page, "sma_filter")
    run_trial(page)
    summary = page.get_by_key("factor_result_summary")
    assert shown_reading(page) == "通过（1）"
    assert any("本次可比收盘价 12 高于 3 日均线 10" in item.value for item in summary.markdown)
    assert page.dataframe[0].value.iloc[0]["读数"] == 1


def test_momentum_rank_explains_the_comparison_sample(monkeypatch, tmp_path):
    page = open_factors(monkeypatch, tmp_path)
    select_teaching(page, "momentum_rank")
    run_trial(page)
    summary = page.get_by_key("factor_result_summary")
    assert any("分位" in item.value and "同分" in item.value for item in summary.markdown)
    assert any("本次有 3 个对象参与比较" in item.value for item in summary.caption)
    assert page.dataframe[0].value["读数"].tolist() == [25, 25, 100]
    assert page.dataframe[0].value["单位"].tolist() == ["分位（0–100）"] * 3


def test_every_catalog_factor_has_its_own_reading_explanation():
    from hetu_quant.factors.catalog import list_factors
    from hetu_quant.ui.factor_summaries import FACTOR_EXPLANATIONS

    assert set(FACTOR_EXPLANATIONS) == {factor.factor_id for factor in list_factors()}
    assert len(set(FACTOR_EXPLANATIONS.values())) == len(FACTOR_EXPLANATIONS)
    assert all(measure.strip() and reading.strip() for measure, reading in FACTOR_EXPLANATIONS.values())


@pytest.mark.parametrize(
    ("factor_id", "expected", "description"),
    [
        ("buyback_plan", "已通过", "状态"),
        ("limit_streak_distribution", "连续涨停 2 天，1 家", "收盘"),
        ("index_rebalance_change", "1.5 个百分点", "权重增加"),
    ],
)
def test_category_and_distribution_are_readable(monkeypatch, tmp_path, factor_id, expected, description):
    page = open_factors(monkeypatch, tmp_path)
    select_teaching(page, factor_id)
    run_trial(page)
    assert shown_reading(page) == expected
    summary = page.get_by_key("factor_result_summary")
    assert any("怎么读" in item.value and description in item.value for item in summary.markdown)


def test_navigation_and_polling_have_no_research_side_effects(monkeypatch, tmp_path):
    from hetu_quant import backtest
    from hetu_quant.data import DataStore
    from hetu_quant.ui import factor_page

    calls = []
    calculate = factor_page.compute_factor

    def traced(*args, **kwargs):
        calls.append("formula")
        return calculate(*args, **kwargs)

    def forbidden(*args, **kwargs):
        pytest.fail("navigation or trial started external data or engine work")

    monkeypatch.setattr(factor_page, "compute_factor", traced)
    monkeypatch.setattr(DataStore, "_provider", forbidden)
    monkeypatch.setattr(backtest, "run_backtest", forbidden)
    page = open_factors(monkeypatch, tmp_path)
    inventory = {path.relative_to(tmp_path): path.read_bytes()
                 for path in tmp_path.rglob("*") if path.is_file()}
    page.text_input(key="factor_search").set_value("price_momentum").run()
    load_teaching(page)
    page.sidebar.radio(key="page_nav").set_value("数据").run()
    page.radio(key="factor_data_mode").set_value("因子输入").run()
    page.sidebar.radio(key="page_nav").set_value("因子库").run()
    assert calls == []
    run_trial(page)
    page.button(key="factor_evidence_row_0").click().run()
    page.button(key="factor_return_to_draft").click().run()
    assert calls == ["formula"]
    assert {path.relative_to(tmp_path): path.read_bytes()
            for path in tmp_path.rglob("*") if path.is_file()} == inventory


def _page_captions(page):
    return " ".join(item.value for item in page.caption)


def test_filtered_catalog_restores_page_and_edits(monkeypatch, tmp_path):
    """D：单份分页名单；翻页只浏览；零命中保留草稿，清除后回到选中页与编辑值。"""
    from hetu_quant.factors.catalog import get_factor

    page = open_factors(monkeypatch, tmp_path)
    assert not page.session_state["factor_attempts"]
    assert page.session_state["factor_id"] == "up_amount_share"
    assert "第 1–8 项，共 103 项" in _page_captions(page)
    search = page.text_input(key="factor_search")
    assert search.label == "搜索因子"
    assert search.proto.placeholder == "输入因子名称或关键词，如价格动量、换手率"
    assert page.button(key="factor_catalog_prev").disabled is True

    # 路径 1：翻至末页选中一项，搜“价格动量”成唯一命中并编辑参数，再叠加筛选至零。
    for _ in range(12):
        page.button(key="factor_catalog_next").click().run()
    assert "第 97–103 项，共 103 项" in _page_captions(page)
    assert page.button(key="factor_catalog_next").disabled is True
    page.button(key="factor_catalog_choice_average_true_range").click().run()
    assert page.session_state["factor_id"] == "average_true_range"
    assert not page.session_state["factor_attempts"]

    page.text_input(key="factor_search").set_value("价格动量").run()
    assert "第 1–1 项，共 1 项" in _page_captions(page)
    assert page.session_state["factor_id"] == "price_momentum"
    page.number_input(key="factor_param_price_momentum_skip").set_value(0).run()
    assert not page.session_state["factor_attempts"]
    category = get_factor("price_momentum").category
    other = next(
        item for item in page.selectbox(key="factor_category").options if item not in ("全部", category)
    )
    page.selectbox(key="factor_category").set_value(other).run()
    assert any("没有匹配的计算项" in item.value for item in page.info)
    assert "找到 0 个因子" in _page_captions(page)
    assert not [button for button in page.button if button.label in ("计算因子", "复算示例")]
    assert not [widget for widget in page.text_input if widget.key == "factor_subjects_price_momentum"]
    assert page.button(key="factor_clear_filters").label == "清除筛选"
    page.button(key="factor_clear_filters").click().run()
    assert "第 1–8 项，共 103 项" in _page_captions(page)
    assert page.session_state["factor_id"] == "price_momentum"
    assert page.number_input(key="factor_param_price_momentum_skip").value == 0
    assert not page.session_state["factor_attempts"]

    # 名称、别名、标识与调研章节仍在同一检索；多项命中须点选。
    page.text_input(key="factor_search").set_value("上涨成交占比").run()
    assert "第 1–1 项，共 1 项" in _page_captions(page)
    assert page.session_state["factor_id"] == "up_amount_share"
    page.text_input(key="factor_search").set_value("§4.5").run()
    assert page.session_state["factor_id"] == "up_amount_share"
    page.text_input(key="factor_search").set_value("rolling_return_correlation").run()
    assert page.session_state["factor_id"] == "rolling_return_correlation"
    page.text_input(key="factor_search").set_value("动量").run()
    assert any("当前因子已被筛选条件排除" in item.value for item in page.info)
    assert not [button for button in page.button if button.label in ("计算因子", "复算示例")]
    page.button(key="factor_catalog_choice_price_momentum").click().run()
    assert page.session_state["factor_id"] == "price_momentum"
    assert not page.session_state["factor_attempts"]

    # 路径 2：第 13 页选“滚动收益相关”，窗口 3→4；零命中后清除回到第 13 页与窗口 4。
    page.text_input(key="factor_search").set_value("").run()
    assert "第 1–8 项，共 103 项" in _page_captions(page)
    for _ in range(12):
        page.button(key="factor_catalog_next").click().run()
    assert "第 97–103 项，共 103 项" in _page_captions(page)
    page.button(key="factor_catalog_choice_rolling_return_correlation").click().run()
    assert page.session_state["factor_id"] == "rolling_return_correlation"
    page.number_input(key="factor_param_rolling_return_correlation_window").set_value(4).run()
    page.text_input(key="factor_search").set_value("无匹配因子").run()
    assert any("没有匹配的计算项" in item.value for item in page.info)
    assert not [button for button in page.button if button.label in ("计算因子", "复算示例")]
    assert not [widget for widget in page.number_input
                if widget.key == "factor_param_rolling_return_correlation_window"]
    assert not [widget for widget in page.selectbox
                if widget.key == "factor_source_rolling_return_correlation"]
    assert not [widget for widget in page.text_input
                if widget.key == "factor_subjects_rolling_return_correlation"]
    page.button(key="factor_clear_filters").click().run()
    assert "第 97–103 项，共 103 项" in _page_captions(page)
    assert page.session_state["factor_id"] == "rolling_return_correlation"
    assert page.number_input(key="factor_param_rolling_return_correlation_window").value == 4
    assert not page.session_state["factor_attempts"]


def test_example_context_and_original_bytes(monkeypatch, tmp_path):
    """F：示例在独立教学上下文；下载为包内原字节；退出恢复研究草稿与历史结果。"""
    from datetime import datetime
    from importlib.resources import files

    from factor_cases import local_fact_source
    from hetu_quant.factors import TeachingSource
    from hetu_quant.factors.core import CN
    from hetu_quant.factors.sources import teaching_document
    from hetu_quant.ui import factor_page

    now = datetime(2024, 4, 1, 16, tzinfo=CN)
    monkeypatch.setattr(factor_page, "workbench_now", lambda: now)
    # 研究对象、日期与示例不同，退出后才能证明真的恢复研究草稿。
    tables = teaching_document(TeachingSource("up_amount_share_60d"))["tables"]
    for row in tables["daily_bars"]:
        row["code"] = "A.SH"
    for row in tables["action_coverage"]:
        row["code"] = "A.SH"
        row["available_at"] = "2023-12-31T09:00:00+08:00"
    store, ref = local_fact_source(tmp_path / "local", tables)
    downloads = []
    original_download = factor_page.st.download_button

    def capture(label, data, *args, **kwargs):
        downloads.append((label, data))
        return original_download(label, data, *args, **kwargs)

    monkeypatch.setattr(factor_page.st, "download_button", capture)

    page = open_factors(monkeypatch, tmp_path)
    assert page.selectbox(key="factor_source_up_amount_share").options == ["自动选择适用版本"]
    assert page.text_input(key="factor_subjects_up_amount_share").value == ""
    assert page.date_input(key="factor_date_up_amount_share").value is None
    assert page.button(key="factor_open_data_page").label == "去数据页"
    assert page.button(key="factor_load_teaching").label == "用合成数据演示公式"
    assert compute_button(page).disabled and not page.session_state["factor_attempts"]
    assert not page.dataframe
    monkeypatch.setenv("HETU_DATA_ROOT", str(store.root))
    page.run()
    assert "教学样例" not in page.selectbox(key="factor_source_up_amount_share").options
    assert page.number_input(key="factor_param_up_amount_share_window").label == "统计最近多少个交易日"
    page.selectbox(key="factor_source_up_amount_share").set_value(ref.snapshot_id).run()
    page.text_input(key="factor_subjects_up_amount_share").set_value("A.SH").run()
    page.date_input(key="factor_date_up_amount_share").set_value(date(2024, 3, 29)).run()
    page.number_input(key="factor_param_up_amount_share_window").set_value(10).run()
    run_trial(page)
    assert not page.exception
    research, = page.session_state["factor_attempts"].values()
    research_reading = research.result.rows[0]["value"]
    assert research_reading != pytest.approx(0.4)

    page.button(key="factor_load_teaching").click().run()
    assert not page.exception
    example = page.get_by_key("factor_example_up_amount_share")
    caption = " ".join(item.value for item in example.caption)
    markdown = " ".join(item.value for item in example.markdown)
    assert "示例问题" in markdown
    assert "SYN_A" in caption and "2024-04-01" in caption and "比例" in caption
    assert "4 亿元" in markdown and "10 亿元" in markdown and "40%" in markdown
    assert "`subjects`" in caption and "`trade_date`" in caption and "`tables.daily_bars`" in caption
    payloads = [data for label, data in downloads if label == "下载本示例输入（JSON）"]
    original_bytes = files("hetu_quant.factors").joinpath("examples/up_amount_share_60d.json").read_bytes()
    downloaded_bytes = payloads[-1] if payloads else None
    rejected_attempt_delta = len(page.session_state["factor_attempts"]) - 1
    assert payloads and downloaded_bytes == original_bytes
    assert page.button(key="factor_example_exit_up_amount_share").label == "返回本地数据试算"
    # 示例载入不覆盖研究草稿：表单切到随包示例的原始输入，且不提供对象与来源编辑。
    assert any("离线合成示例" in item.value for item in page.caption)
    assert not [widget for widget in page.text_input if widget.key == "factor_subjects_up_amount_share"]
    assert not [widget for widget in page.selectbox if widget.key == "factor_source_up_amount_share"]
    assert any("SYN_A" in item.value for item in page.caption if "示例对象" in item.value)
    assert page.date_input(key="factor_date_up_amount_share").value == date(2024, 4, 1)
    assert page.number_input(key="factor_param_up_amount_share_window").value == 60

    # 示例内的显式复算只登记教学来源。
    run_trial(page)
    assert not page.exception
    attempts = list(page.session_state["factor_attempts"].values())
    assert len(attempts) == 2
    example = attempts[-1]
    assert isinstance(example.trial.source, TeachingSource)
    assert example.trial.source.case_id == "up_amount_share_60d"
    assert (example.trial.subjects, str(example.trial.trade_date)) == (("SYN_A",), "2024-04-01")
    assert example.trial.request.parameters["window"] == 60 and example.trial.cutoff.hour == 15
    components = example.result.rows[0]["components"]
    up_amount_cny, total_amount_cny = components["up_amount"], components["total_amount"]
    assert (up_amount_cny, total_amount_cny) == (400_000_000, 1_000_000_000)
    assert example.result.rows[0]["value"] == pytest.approx(.4)
    assert downloaded_bytes == original_bytes and rejected_attempt_delta == 0

    # 退出示例：研究来源、日期、参数与历史结果都回来，且不再新增尝试。
    page.button(key="factor_example_exit_up_amount_share").click().run()
    assert not page.exception
    assert not [button for button in page.button if button.key == "factor_example_exit_up_amount_share"]
    assert page.button(key="factor_load_teaching").label == "用合成数据演示公式"
    assert page.selectbox(key="factor_source_up_amount_share").value == ref.snapshot_id
    assert page.text_input(key="factor_subjects_up_amount_share").value == "A.SH"
    assert page.date_input(key="factor_date_up_amount_share").value == date(2024, 3, 29)
    assert page.number_input(key="factor_param_up_amount_share_window").value == 10
    assert len(page.session_state["factor_attempts"]) == 2
    assert page.session_state["factor_attempts"][research.id].result.rows[0]["value"] == pytest.approx(research_reading)
    assert page.dataframe[0].value.iloc[0]["读数"] == pytest.approx(research_reading)


def test_local_up_amount_result_explains_window(monkeypatch, tmp_path):
    """E：本地占比结果卡先给对象/观察日/实际数据日/单位，再给分子分母与依据入口。"""
    from datetime import datetime

    from factor_cases import local_volume_source
    from hetu_quant.factors.core import CN
    from hetu_quant.ui import factor_page

    now = datetime(2024, 4, 1, 16, tzinfo=CN)
    monkeypatch.setattr(factor_page, "workbench_now", lambda: now)
    store, ref = local_volume_source(tmp_path / "volume")
    page = open_factors(monkeypatch, tmp_path)
    monkeypatch.setenv("HETU_DATA_ROOT", str(store.root))
    page.run()
    page.selectbox(key="factor_source_up_amount_share").set_value(ref.snapshot_id).run()
    page.text_input(key="factor_subjects_up_amount_share").set_value("SYN_A").run()
    page.date_input(key="factor_date_up_amount_share").set_value(date(2024, 4, 1)).run()
    run_trial(page)
    assert not page.exception

    attempt, = page.session_state["factor_attempts"].values()
    row = attempt.result.rows[0]
    assert (row["components"]["up_amount"], row["components"]["total_amount"]) == (400_000_000, 1_000_000_000)
    observations = row["components"]["observations"]
    assert len(observations) == 60
    assert (observations[0]["date"], observations[-1]["date"]) == ("2024-01-09", "2024-04-01")
    assert page.dataframe[0].value.iloc[0]["读数"] == pytest.approx(0.4)

    summary = page.get_by_key("factor_result_summary")
    context = " ".join(item.value for item in summary.caption)
    assert "对象 SYN_A" in " ".join(item.proto.body for item in summary.get("html"))
    assert "观察日 2024-04-01" in context
    assert "实际数据日 2024-01-08 至 2024-04-01" in context
    assert "单位 比例" in context
    explanation = " ".join(item.value for item in summary.markdown)
    assert "这 60 个交易日内，每成交 100 元，有 40 元发生在收盘上涨的日子" in explanation
    assert "平盘日计入总成交额" in explanation
    assert "净买入" in explanation
    composition = page.get_by_key("factor_result_composition")
    reading = " ".join(item.value for item in composition.caption)
    assert "2024-01-09 至 2024-04-01" in reading
    assert "60 个交易日" in reading
    assert "上涨日成交额 4 亿元" in reading
    assert "全部成交额 10 亿元" in reading
    assert "400,000,000 元 ÷ 1,000,000,000 元 ≈ 40%" in reading
    assert "2024-01-08 的可比收盘价 100" in reading
    assert any(button.label == "查看本次计算依据" for button in page.button)

    # 计算依据：01-08 的前一收盘只用于第一次涨跌比较，不计入 60 个成交额交易日。
    page.button(key="factor_evidence_row_0").click().run()
    detail = next(json.loads(item.value) for item in page.json if '"inputs"' in item.value)
    inputs = detail["inputs"]
    assert len(inputs) == 61
    assert inputs[0]["date"] == "2024-01-08" and inputs[0]["close"] == 100
    assert detail["components"]["observations"][0]["previous_close"] == 100
    assert [item["date"] for item in detail["components"]["observations"]][0] == "2024-01-09"
    page.button(key="factor_return_to_draft").click().run()
    assert page.number_input(key="factor_param_up_amount_share_window").value == 60
    assert len(page.session_state["factor_attempts"]) == 1


def test_example_button_restores_research_draft(monkeypatch, tmp_path):
    """从计算示例进入教学，退出后回到原研究来源、日期与参数。"""
    from datetime import datetime

    from factor_cases import local_volume_source
    from hetu_quant.factors.core import CN
    from hetu_quant.ui import factor_page

    now = datetime(2024, 4, 1, 16, tzinfo=CN)
    monkeypatch.setattr(factor_page, "workbench_now", lambda: now)
    store, ref = local_volume_source(tmp_path / "local", code="A.SH")
    page = open_factors(monkeypatch, tmp_path)
    monkeypatch.setenv("HETU_DATA_ROOT", str(store.root))
    page.run()
    page.selectbox(key="factor_source_up_amount_share").set_value(ref.snapshot_id).run()
    page.text_input(key="factor_subjects_up_amount_share").set_value("A.SH").run()
    page.date_input(key="factor_date_up_amount_share").set_value(date(2024, 4, 1)).run()
    page.number_input(key="factor_param_up_amount_share_window").set_value(10).run()
    run_trial(page)
    research, = page.session_state["factor_attempts"].values()

    load_teaching(page)
    assert page.button(key="factor_example_exit_up_amount_share").label == "返回本地数据试算"
    assert any("离线合成示例" in item.value for item in page.caption)
    assert page.number_input(key="factor_param_up_amount_share_window").value == 60

    page.button(key="factor_example_exit_up_amount_share").click().run()
    assert not page.exception
    assert page.selectbox(key="factor_source_up_amount_share").value == ref.snapshot_id
    assert page.text_input(key="factor_subjects_up_amount_share").value == "A.SH"
    assert page.date_input(key="factor_date_up_amount_share").value == date(2024, 4, 1)
    assert page.number_input(key="factor_param_up_amount_share_window").value == 10
    assert len(page.session_state["factor_attempts"]) == 1
    assert page.session_state["factor_attempts"][research.id].result == research.result
    assert "未找到可核对的对象" not in _page_captions(page)


def test_example_exit_then_local_source_restores_research_parameters(monkeypatch, tmp_path):
    """Important 2：退出示例后再选本地来源，教学参数不写入研究草稿。"""
    from datetime import datetime

    from factor_cases import local_volume_source
    from hetu_quant.factors.core import CN
    from hetu_quant.ui import factor_page

    now = datetime(2024, 4, 1, 16, tzinfo=CN)
    monkeypatch.setattr(factor_page, "workbench_now", lambda: now)
    store, ref = local_volume_source(tmp_path / "local", code="A.SH")
    page = open_factors(monkeypatch, tmp_path)
    monkeypatch.setenv("HETU_DATA_ROOT", str(store.root))
    page.run()
    page.selectbox(key="factor_source_up_amount_share").set_value(ref.snapshot_id).run()
    page.text_input(key="factor_subjects_up_amount_share").set_value("A.SH").run()
    page.date_input(key="factor_date_up_amount_share").set_value(date(2024, 4, 1)).run()
    page.number_input(key="factor_param_up_amount_share_window").set_value(10).run()
    run_trial(page)
    assert page.session_state["factor_drafts"]["up_amount_share"]

    page.button(key="factor_load_teaching").click().run()
    assert page.number_input(key="factor_param_up_amount_share_window").value == 60
    page.button(key="factor_example_exit_up_amount_share").click().run()
    page.selectbox(key="factor_source_up_amount_share").set_value(ref.snapshot_id).run()
    assert not [button for button in page.button if button.key == "factor_example_exit_up_amount_share"]
    assert page.selectbox(key="factor_source_up_amount_share").value == ref.snapshot_id
    assert page.text_input(key="factor_subjects_up_amount_share").value == "A.SH"
    assert page.date_input(key="factor_date_up_amount_share").value == date(2024, 4, 1)
    assert page.number_input(key="factor_param_up_amount_share_window").value == 10
    draft = page.session_state["factor_drafts"]["up_amount_share"]
    assert draft["factor_source_up_amount_share"] == ref.snapshot_id
    assert json.loads(draft["factor_parameters_up_amount_share_默认"])["window"] == 10
    run_trial(page)
    frozen = list(page.session_state["factor_attempts"].values())[-1].trial
    assert frozen.request.parameters["window"] == 10


def test_momentum_example_shows_teaching_calculation(monkeypatch, tmp_path):
    """Important 3：非 up_amount 因子也展示「教学演算与易误读之处」。"""
    page = open_factors(monkeypatch, tmp_path)
    choose_factor(page, "price_momentum")
    page.button(key="factor_load_teaching").click().run()
    example = page.get_by_key("factor_example_price_momentum")
    markdown = " ".join(item.value for item in example.markdown)
    assert "示例演算" in markdown
    assert "10、12、30" in markdown and ".2" in markdown


def test_pair_bring_in_keeps_confirmed_identity(monkeypatch, tmp_path):
    """Important 5：配对带入只比较非空角色前缀，不再丢掉截止身份豁免。"""
    from factor_cases import local_volume_source

    store, ref = local_volume_source(tmp_path / "pair", code="A.SH")
    page = open_factors(monkeypatch, tmp_path)
    monkeypatch.setenv("HETU_DATA_ROOT", str(store.root))
    page.run()
    choose_factor(page, "pair_hedge_beta")
    page.session_state["factor_browse_incoming"] = dict(
        source=ref,
        subjects=("A.SH",),
        trade_date=date(2024, 4, 1),
        context=dict(
            table="daily_bars", axis="date", coordinate="2024-04-01", record_key=None,
            start="2024-04-01", end="2024-04-01",
        ),
    )
    page.run()
    assert page.session_state.get("factor_incoming_codes_pair_hedge_beta") == ("A.SH",)
    assert page.text_input(key="factor_role_pair_hedge_beta_0").value == "A.SH"
    captions = _page_captions(page)
    assert "A.SH" in captions and "未找到可核对的对象" not in captions
    assert compute_button(page).disabled
    assert not page.session_state["factor_attempts"]
    # 缺腿在本地单腿草稿核对：明确缺第二腿，第一腿保留，不能提交，尝试数不变。
    local_gap = " ".join(item.value for item in page.error)
    local_first_leg = page.text_input(key="factor_role_pair_hedge_beta_0").value
    local_second_leg = page.text_input(key="factor_role_pair_hedge_beta_1").value
    local_can_submit = not compute_button(page).disabled
    local_attempt_delta = len(page.session_state["factor_attempts"])
    assert "第二腿" in local_gap and local_first_leg == "A.SH" and not local_can_submit
    assert local_second_leg == "" and local_attempt_delta == 0
    # 手选日期后不再沿用带入行的截止身份豁免。
    page.date_input(key="factor_date_pair_hedge_beta").set_value(date(2024, 3, 29)).run()
    assert page.session_state.get("factor_incoming_codes_pair_hedge_beta") is None


def test_evidence_return_restores_catalog_page_and_focus(monkeypatch, tmp_path):
    """Minor 8：证据返回恢复原页码，并渲染一次性焦点钩子。"""
    page = open_factors(monkeypatch, tmp_path)
    select_teaching(page, "traded_amount")
    assert "第 41–48 项，共 103 项" in _page_captions(page)
    run_trial(page)
    page.button(key="factor_evidence_row_0").click().run()
    trigger = page.session_state["factor_return_trigger"]
    assert trigger and trigger["key"] == "factor_evidence_row_0"
    page.button(key="factor_return_to_draft").click().run()
    assert page.sidebar.radio(key="page_nav").value == "因子库"
    assert "第 41–48 项，共 103 项" in _page_captions(page)
    assert page.session_state.get("factor_return_focus") is None
    hook = page.get("iframe")[0].proto.srcdoc
    assert "factor_evidence_row_0" in hook and "focus" in hook



def test_narrow_scroll_hook_targets_intro_and_result(monkeypatch, tmp_path):
    """Important 6：窄屏选中与计算完成各渲染一次性定位钩子。"""
    page = open_factors(monkeypatch, tmp_path)
    page.button(key="factor_catalog_choice_price_momentum").click().run()
    assert page.session_state["factor_id"] == "price_momentum"
    intro_hook = page.get("iframe")[0].proto.srcdoc
    assert "selected-factor-title" in intro_hook and "matchMedia" in intro_hook
    page.button(key="factor_load_teaching").click().run()
    run_trial(page)
    result_hook = page.get("iframe")[0].proto.srcdoc
    assert "factor_result_summary" in result_hook


def test_daily_ref_trial_keeps_amount_window_and_evidence(monkeypatch, tmp_path):
    from datetime import timedelta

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
    choose_factor(page, "traded_amount")
    page.selectbox(key="factor_source_traded_amount").set_value("按日数据").run()
    page.text_input(key="factor_subjects_traded_amount").set_value("A.SH B.SH C.SH")
    page.date_input(key="factor_date_traded_amount").set_value(sessions[-1])
    for window, expected in ((60, 22250), (252, 12650)):
        parameters = page.text_area(key="factor_parameters_traded_amount_默认")
        parameters.set_value(json.dumps({"mode": "mean", "window": window})).run()
        assert not compute_button(page).disabled
        run_trial(page)
        assert not page.exception
        attempt = list(page.session_state["factor_attempts"].values())[-1]
        result = attempt.result
        assert result is not None
        assert result.rows[0]["value"] == expected
        assert len(result.rows[0]["inputs"]) == window
        assert result.rows[0]["inputs"][-1]["field_evidence"]["amount_cny"]["unit"] == "元"
        expected_subjects = ["A.SH", "B.SH", "C.SH"] if window == 60 else ["A.SH", "C.SH"]
        assert [row["subject"] for row in result.rows] == expected_subjects
        assert result.rows[-1]["value"] == pytest.approx(expected - 25200 / window)
        if window == 252:
            assert any(gap["subject"] == "B.SH" and gap["period"] == str(sessions[191]) for gap in result.gaps)
    previous = attempt
    page.button(key="factor_evidence_row_1").click().run()
    assert not page.exception
    items = [json.loads(node.value) for node in page.json]
    detail = next(item for item in items if isinstance(item, dict) and item.get("subject") == "C.SH")
    assert detail["inputs"][-1]["amount_cny"] == 0
    assert detail["inputs"][-1]["field_evidence"]["amount_cny"]["sources"][0]["product_id"] == "bars"
    page.button(key="factor_return_to_draft").click().run()
    revision = {"table": "daily_bars", "source": "additional-original", "values": {
        "product_id": "bars", "date": str(sessions[-1]), "available_at": f"{sessions[-1]}T14:59:00+08:00",
        "code": "A.SH", "amount_cny": 50000, "amount_cny_unit": "元", "amount_cny_currency": "CNY",
    }}
    publish_batch(store, operation_id="late-intake", records=[revision], originals=(), coverage=())
    attempts_before_switch = tuple(page.session_state["factor_attempts"])
    page.run()
    # 旧日库节点不再自动换版：新序号须明确确认后才改用草稿，且不新增尝试。
    assert tuple(page.session_state["factor_attempts"]) == attempts_before_switch
    page.button(key="factor_daily_switch_traded_amount").click().run()
    assert tuple(page.session_state["factor_attempts"]) == attempts_before_switch
    page.button(key="factor_open_previous").click().run()
    assert any(12650 in frame.value["读数"].astype(float).tolist() for frame in page.dataframe if "读数" in frame.value)
    assert page.session_state["factor_attempts"][previous.id] == previous
    policy["allowed_fields"] = ["code", "date", "is_trading_day"]
    (root / "data-products.json").write_text(json.dumps({"products": {"bars": product, "calendar": product}}))
    page.run()
    values = [value for frame in page.dataframe if "读数" in frame.value for value in frame.value["读数"].astype(float)]
    assert 12650 not in values
    assert page.session_state["factor_attempts"][previous.id] == previous


def test_daily_ref_momentum_uses_declared_native_quotes(monkeypatch, tmp_path):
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
    page.sidebar.radio(key="page_nav").set_value("数据").run()
    assert page.selectbox(key="library_version").value == "按日数据"
    page.radio(key="factor_data_mode").set_value("因子输入").run()
    page.selectbox(key="factor_browser_table").set_value("daily_bars").run()
    page.text_input(key="factor_browser_codes").set_value("A.SH")
    page.date_input(key="factor_browser_dates").set_value((date(2024, 1, 30), date(2024, 1, 31)))
    page.button(key="factor_browser_query_submit").click().run()
    quotes = page.dataframe[0].value
    assert quotes["close_raw"].tolist() == [10, 12]
    assert page.session_state["daily_input_selection"].source.sequence > 0
    page.sidebar.radio(key="page_nav").set_value("因子库").run()
    choose_factor(page, "price_momentum")
    page.selectbox(key="factor_source_price_momentum").set_value("按日数据").run()
    page.text_input(key="factor_subjects_price_momentum").set_value("A.SH")
    page.date_input(key="factor_date_price_momentum").set_value(date(2024, 1, 31))
    parameters = page.text_area(key="factor_parameters_price_momentum_默认")
    parameters.set_value(json.dumps({"window": 1, "skip": 0})).run()
    assert not compute_button(page).disabled
    run_trial(page)
    assert not page.exception
    assert any("12 ÷ 10 − 1 = 20%" in item.value for item in page.caption)
    attempt, = page.session_state["factor_attempts"].values()
    result = attempt.result
    assert [row["value"] for row in result.rows] == [pytest.approx(0.2)]
    assert [row["date"] for row in result.rows[0]["inputs"]] == ["2024-01-30", "2024-01-31"]

    products = {"bars": product, "calendar": product, "cn_sz_archive_calendar": product}
    (root / "data-products.json").write_text(json.dumps({"products": products}))
    publish_batch(store, operation_id="shenzhen-closed", originals=(), coverage=(), records=[{
        "table": "calendar", "values": {"date": "2024-01-31", "product_id": "cn_sz_archive_calendar",
                                        "is_trading_day": False, "available_at": "2024-01-29T12:00:00+08:00"},
    }])
    page.run()
    # 旧日库节点不再自动换版：新序号须明确确认后才改用草稿，确认本身不新增尝试。
    attempts_before_switch = tuple(page.session_state["factor_attempts"])
    page.button(key="factor_daily_switch_price_momentum").click().run()
    assert tuple(page.session_state["factor_attempts"]) == attempts_before_switch
    run_trial(page)
    assert not page.exception
    assert any("12 ÷ 10 − 1 = 20%" in item.value for item in page.caption)
    revised = list(page.session_state["factor_attempts"].values())[-1]
    assert revised.trial.source.sequence > attempt.trial.source.sequence
    products["calendar"] = {**product, "permission": {**policy, "allowed_fields": ["date"]}}
    (root / "data-products.json").write_text(json.dumps({"products": products}))
    page.run()
    assert not page.exception
    assert all("读数" not in frame.value for frame in page.dataframe)
    assert any("许可" in frame.value.get("field", ()).tolist()
               for frame in page.dataframe if "field" in frame.value)


def _two_day_amount_store(path: Path):
    """01B、01C 共用：按日库内 1 月 30、31 日两天成交额，均在当日 14:59 已知。"""
    from hetu_data import DataStore
    from hetu_data.daily_store import initialize_daily, publish_batch

    root = path / "data"
    root.mkdir(parents=True, exist_ok=True)
    products = {
        name: {"fee_class": "free", "permission": {"status": "declared_free",
                "allowed_uses": ["factor_calculation"]}}
        for name in ("calendar", "bars")
    }
    (root / "data-products.json").write_text(json.dumps({"products": products}))
    store = DataStore(root)
    initialize_daily(store)

    def quote(day, amount, code="A.SH"):
        return {"table": "daily_bars", "values": {
            "code": code, "date": day, "product_id": "bars", "close_raw": 10, "amount_cny": amount,
            "amount_cny_unit": "元", "amount_cny_currency": "CNY", "available_at": f"{day}T14:59:00+08:00",
        }}

    def calendar(day):
        return {"table": "calendar", "values": {
            "date": day, "product_id": "calendar", "is_trading_day": True,
            "available_at": "2024-01-29T12:00:00+08:00",
        }}

    publish_batch(store, operation_id="initial", originals=(), coverage=(), records=[
        calendar("2024-01-30"), calendar("2024-01-31"), quote("2024-01-30", 100), quote("2024-01-31", 200),
    ])
    return store


@pytest.mark.parametrize("factor_id", ["up_amount_share", "sma", "price_momentum", "max_drawdown"])
def test_archive_replay_keeps_observation_day_and_later_cutoff_in_frozen_request(tmp_path, factor_id):
    from factor_cases import WORKBENCH_CODE, _workbench_local_store
    from hetu_quant.factors import FactorRequest, close_cutoff
    from hetu_quant.factors.catalog import get_factor
    from hetu_quant.factors.workbench import build_trial

    _, _, _, source = _workbench_local_store(tmp_path / "sources")
    day = date(2024, 1, 25)
    cutoff = close_cutoff(date(2024, 1, 29))
    query = FactorRequest(factor_id, (WORKBENCH_CODE,), day, cutoff, {}, archive_replay=True)
    trial = build_trial(source, query)
    assert trial.request.archive_replay
    assert (trial.source, trial.request.trade_date, trial.request.cutoff) == (source, day, cutoff)
    assert trial.request.parameters == get_factor(factor_id).defaults
    with pytest.raises(ValueError, match="观察日收盘"):
        build_trial(source, replace(query, cutoff=close_cutoff(date(2024, 1, 24))))


def test_archive_replay_toggle_starts_with_the_displayed_value(monkeypatch, tmp_path):
    from factor_cases import _workbench_local_store

    _, _, _, source = _workbench_local_store(tmp_path / "sources")
    source_choices = factor_page._source_choices

    def choices(store):
        local, labels, published, _ = source_choices(store)
        return local, labels, published, {source.library_id} & local.keys()

    monkeypatch.setattr(factor_page, "_source_choices", choices)
    page = open_factors(monkeypatch, tmp_path)
    monkeypatch.setenv("HETU_DATA_ROOT", str(source.root))
    for factor_id in ("sma", "absolute_momentum", "grid_linear_level"):
        choose_factor(page, factor_id)
        toggle, = page.toggle
        assert toggle.value is True and toggle.proto.default is True

    toggle.set_value(False).run()
    choose_factor(page, "sma")
    assert page.toggle[0].value is True
    choose_factor(page, "grid_linear_level")
    assert not page.toggle[0].value
    assert not page.session_state["factor_attempts"]


def test_archive_auto_day_uses_authorized_rows_and_preserves_manual_choice(monkeypatch, tmp_path):
    from hetu_data import library

    from factor_cases import WORKBENCH_CODE, WORKBENCH_NAME, _workbench_local_store, _workbench_products
    from hetu_quant.factors import archive_inputs
    from test_factor_workbench_review import _calendar_source, _library

    store, alpha, _, _ = _workbench_local_store(tmp_path / "sources")
    friday = date(2024, 1, 26)
    other, ref = _calendar_source(tmp_path / "other", "other_markets", str(friday))
    config = other.root / "data-products.json"
    data = json.loads(config.read_text())
    data["products"]["other_markets"]["markets"] = ["SH", "BJ"]
    config.write_text(json.dumps(data))
    source = _library(store, (store, alpha), (other, ref))
    monkeypatch.setattr(library, "_RANGE_INDEX_MIN", 1)
    monkeypatch.setattr(archive_inputs, "_IDENTITY_INDEX_MIN", 1)
    page = open_factors(monkeypatch, tmp_path)
    monkeypatch.setenv("HETU_DATA_ROOT", str(store.root))
    choose_factor(page, "traded_amount")
    page.selectbox(key="factor_source_traded_amount").set_value(source.library_id).run()
    page.toggle(key="factor_archive_toggle_traded_amount").set_value(True).run()
    identity, = (store.root / "snapshots" / alpha.snapshot_id / "tables/securities").glob("*.parquet")
    identity_reads = []
    reads = []
    opened = Path.open

    def watch(path, *args, **kwargs):
        if path.name == "manifest.json":
            reads.append(path)
        if path == identity:
            identity_reads.append(path)
        return opened(path, *args, **kwargs)

    monkeypatch.setattr(Path, "open", watch)
    page.text_input(key="factor_subjects_traded_amount").set_value(WORKBENCH_NAME).run()
    # The next session contains a different stock and an unlicensed row for this one.
    assert page.date_input(key="factor_date_traded_amount").value == friday
    assert not compute_button(page).disabled
    assert list((tmp_path / "research/member-index").glob("*.ranges"))
    assert identity_reads
    identity_reads.clear()
    reads.clear()
    thursday = date(2024, 1, 25)
    page.date_input(key="factor_date_traded_amount").set_value(thursday).run()
    assert not identity_reads
    page.text_input(key="factor_subjects_traded_amount").set_value(WORKBENCH_CODE).run()
    assert page.date_input(key="factor_date_traded_amount").value == thursday
    page.text_input(key="factor_subjects_traded_amount").set_value(WORKBENCH_NAME).run()
    identity_reads.clear()
    page.button(key="factor_latest_date_traded_amount").click().run()
    assert page.date_input(key="factor_date_traded_amount").value == friday
    assert not page.session_state["factor_attempts"]
    run_trial(page)
    attempt, = page.session_state["factor_attempts"].values()
    assert (attempt.trial.source, attempt.trial.trade_date, attempt.trial.archive_replay) == (source, friday, True)
    assert shown_reading(page) == "1,000,000 人民币元"
    assert not page.exception and not reads, reads
    assert not identity_reads
    print("自动与手选", attempt.trial.trade_date, shown_reading(page),
          "重读清单", len(reads), "重读身份表", len(identity_reads))

    # Without in-memory matches, the on-disk index only narrows the candidate files.
    terms, = (tmp_path / "research/member-index").glob("*.terms")
    directory = terms.read_bytes()
    assert WORKBENCH_CODE.encode() not in directory and WORKBENCH_NAME.encode() not in directory
    archive_inputs._identity_matches.cache_clear()
    page.text_input(key="factor_subjects_traded_amount").set_value("不存在的证券").run()
    assert not page.exception and compute_button(page).disabled
    assert not identity_reads
    page.text_input(key="factor_subjects_traded_amount").set_value(WORKBENCH_NAME).run()
    assert not page.exception and not compute_button(page).disabled
    assert identity_reads

    # A damaged directory falls back to the verified identity table.
    terms.write_bytes(directory[:8])
    identity_reads.clear()
    archive_inputs._identity_matches.cache_clear()
    page.run()
    assert not page.exception and not compute_button(page).disabled
    assert identity_reads
    assert any(f"{WORKBENCH_NAME} · {WORKBENCH_CODE}" in caption.value for caption in page.caption)

    # An equal-length replacement with its mtime restored must not reuse verified matches.
    original = identity.read_bytes()
    stat = identity.stat()
    identity.write_bytes(b"!" + original[1:])
    os.utime(identity, ns=(stat.st_atime_ns, stat.st_mtime_ns))
    page.run()
    assert not page.exception and compute_button(page).disabled
    assert any("无法核对该版本的对象登记" in caption.value for caption in page.caption)
    identity.write_bytes(original)
    page.run()
    assert not page.exception and not compute_button(page).disabled

    config = store.root / "data-products.json"
    data = json.loads(config.read_text())
    data["products"]["wb_names"] = _workbench_products(masked_names=True)["wb_names"]
    config.write_text(json.dumps(data))
    page.run()
    assert not page.exception and compute_button(page).disabled
    assert any("未找到可核对的对象" in caption.value for caption in page.caption)
    page.text_input(key="factor_subjects_traded_amount").set_value(WORKBENCH_CODE).run()
    assert not compute_button(page).disabled
    assert any(f"名称受限 · {WORKBENCH_CODE}" in caption.value for caption in page.caption)
    assert len(page.session_state["factor_attempts"]) == 1


@pytest.mark.parametrize("archive_replay", [False, True])
@pytest.mark.parametrize("closure", ["weekend", "weekday"], ids=["weekend", "confirmed-holiday"])
def test_workbench_closed_day_uses_preceding_proven_session(monkeypatch, tmp_path, archive_replay, closure):
    import factor_cases
    from factor_cases import WORKBENCH_CODE, _workbench_library, _workbench_local_store

    requested, effective = date(2024, 1, 27), date(2024, 1, 26)
    if closure == "weekday":
        requested, effective = date(2024, 1, 26), date(2024, 1, 25)
        monkeypatch.setattr(factor_cases, "WORKBENCH_CALENDAR", tuple(
            (day, flag and day != requested.isoformat()) for day, flag in factor_cases.WORKBENCH_CALENDAR
        ))

    store, alpha, _, _ = _workbench_local_store(tmp_path / "sources")
    source = _workbench_library(store, alpha)
    page = open_factors(monkeypatch, tmp_path)
    monkeypatch.setenv("HETU_DATA_ROOT", str(store.root))
    choose_factor(page, "traded_amount")
    page.selectbox(key="factor_source_traded_amount").set_value(source.library_id).run()
    page.toggle(key="factor_archive_toggle_traded_amount").set_value(archive_replay).run()
    page.text_input(key="factor_subjects_traded_amount").set_value(WORKBENCH_CODE)
    page.date_input(key="factor_date_traded_amount").set_value(requested).run()
    assert not page.session_state["factor_attempts"]
    run_trial(page)
    attempt, = page.session_state["factor_attempts"].values()
    assert attempt.trial.trade_date == requested and attempt.trial.source == source
    assert attempt.result.trade_date == effective
    assert attempt.result.rows[0]["value"] == 1_000_000
    assert f"请求日 {requested} · 实际计算日 {effective}" in _page_captions(page)
    assert f"请求日 {effective}" not in _page_captions(page)
    page.button(key="factor_evidence_row_0").click().run()
    assert not page.exception
    assert any(str(effective) in item.value and '"inputs"' in item.value for item in page.json)
    header = _page_captions(page)
    assert f"请求日 {requested} · 实际计算日 {effective}" in header
    assert f"请求日 {effective}" not in header and "LibraryRef(" not in header
    assert "（北京时间）" in header and source.library_id in header
    page.button(key="factor_return_to_draft").click().run()
    assert page.date_input(key="factor_date_traded_amount").value == requested
    assert len(page.session_state["factor_attempts"]) == 1


def test_factor_setup_leaves_fact_reads_until_an_object_is_entered(monkeypatch, tmp_path):
    """有已发布库和快照时，初次进页及先手选条件均只需要枚举来源。"""
    from factor_cases import WORKBENCH_CODE, WORKBENCH_FRIDAY, usability_late_monday_case

    source = usability_late_monday_case(tmp_path / "sources")
    monkeypatch.setenv("HETU_DATA_ROOT", str(source.root))
    monkeypatch.setenv("HETU_QUANT_ROOT", str(tmp_path / "research"))
    manifests = []
    read_text = Path.read_text

    def record(path, *args, **kwargs):
        if path.name == "manifest.json" and path.is_relative_to(source.root):
            manifests.append(path)
        return read_text(path, *args, **kwargs)

    monkeypatch.setattr(Path, "read_text", record)
    page = AppTest.from_file(str(Path(app.__file__)), default_timeout=15).run()
    page.sidebar.radio(key="page_nav").set_value("因子库").run()
    assert not page.exception
    assert not manifests, manifests
    snapshot_time = datetime.strptime(source.snapshot_id.split("-")[1], "%Y%m%dT%H%M%S")
    source_options = page.selectbox(key="factor_source_up_amount_share").options
    assert any(f"{snapshot_time:%Y-%m-%d %H:%M:%S} · 独立快照" in option for option in source_options)
    assert all(source.snapshot_id not in option and "尾号" not in option for option in source_options)
    assert page.date_input(key="factor_date_up_amount_share").value is None
    assert compute_button(page).disabled

    choose_factor(page, "price_momentum")
    page.selectbox(key="factor_source_price_momentum").set_value(source.snapshot_id).run()
    friday = date.fromisoformat(WORKBENCH_FRIDAY)
    page.date_input(key="factor_date_price_momentum").set_value(friday).run()
    assert not page.exception
    assert not manifests, manifests
    assert page.date_input(key="factor_date_price_momentum").value == friday
    assert compute_button(page).disabled

    page.text_input(key="factor_subjects_price_momentum").set_value(WORKBENCH_CODE).run()
    assert not page.exception
    assert manifests
    assert page.date_input(key="factor_date_price_momentum").value == friday
    assert not compute_button(page).disabled
    assert not page.session_state["factor_attempts"]


@pytest.mark.parametrize("manual", [True, False])
def test_large_library_access_check_keeps_form_available_and_explains_denial(monkeypatch, tmp_path, manual):
    from factor_cases import WORKBENCH_CODE, _workbench_local_store

    store, _, member, library = _workbench_local_store(tmp_path / "sources")
    config_path = store.root / "data-products.json"
    granted_config = config_path.read_text()
    config = json.loads(granted_config)
    for product in config["products"].values():
        product["permission"]["allowed_uses"] = ["daily_archive"]
    config_path.write_text(json.dumps(config))

    page = open_factors(monkeypatch, tmp_path)
    monkeypatch.setenv("HETU_DATA_ROOT", str(store.root))
    monkeypatch.setattr(factor_page, "_BACKGROUND_LIBRARY_BYTES", 0, raising=False)
    manifest = store.root / "libraries" / library.library_id / "manifest.json"
    member_manifest = store.root / "snapshots" / member.snapshot_id / "manifest.json"
    read_text, started, release = Path.read_text, Event(), Event()
    reads = []

    def record(path, *args, **kwargs):
        if path == manifest:
            reads.append(path)
        if path == member_manifest and current_thread().name.startswith("hetu-source"):
            started.set()
            assert release.wait(timeout=10)
        return read_text(path, *args, **kwargs)

    monkeypatch.setattr(Path, "read_text", record)
    choose_factor(page, "sma")
    source_key = "factor_source_sma"
    if manual:
        page.selectbox(key=source_key).set_value(library.library_id).run()
    requested = date(2024, 1, 25)
    page.date_input(key="factor_date_sma").set_value(requested).run()
    try:
        page.text_input(key="factor_subjects_sma").set_value(WORKBENCH_CODE).run()
        assert not page.exception
        assert any("正在查找本次试算可用的数据" in item.value for item in page.info)
        assert started.wait(timeout=3)
        assert page.number_input(key="factor_param_sma_window").value == 3
        assert compute_button(page).disabled
    finally:
        release.set()
    page.session_state["factor_source_access"][1].result(timeout=5)
    page.run()
    assert not page.exception
    assert not reads, reads
    detail = page.get_by_key("factor_result_idle")
    assert any("本次试算" in item.value and "数据" in item.value for item in detail.get("warning"))
    if not manual:
        assert any("已检查 3 个本地版本" in item.value for item in detail.get("warning"))
    assert not any("待计算核对" in item.value for item in page.caption)
    assert not any("输入证券后自动查找" in item.value for item in page.caption)
    assert page.selectbox(key=source_key).value == (library.library_id if manual else "请选择来源")
    assert page.date_input(key="factor_date_sma").value == requested
    assert page.button(key="factor_latest_date_sma").disabled
    assert not page.session_state["factor_attempts"]

    config_path.write_text(granted_config)
    if not manual:
        page.selectbox(key=source_key).set_value(library.library_id).run()
        page.session_state["factor_source_access"][1].result(timeout=5)
        page.run()
        assert not compute_button(page).disabled
        return
    page.button(key="factor_refresh_source_access").click().run()
    page.session_state["factor_source_access"][1].result(timeout=5)
    page.run()
    assert not page.exception
    assert page.selectbox(key=source_key).value == library.library_id
    assert page.date_input(key="factor_date_sma").value == date(2024, 1, 25)
    assert not compute_button(page).disabled
    assert not page.session_state["factor_attempts"]
    page.number_input(key="factor_param_sma_window").set_value(1).run()
    run_trial(page)
    attempt, = page.session_state["factor_attempts"].values()
    assert attempt.trial.source == library
    assert attempt.result.rows[0]["value"] == 10


def test_auto_day_combines_each_candidate_with_manual_time(monkeypatch, tmp_path):
    """需求 3：自动选日时，每个候选日与手选时分组合成各自的完整截止。"""
    from datetime import datetime

    from factor_cases import WORKBENCH_CODE, usability_late_monday_case
    from hetu_quant.factors.core import CN
    from hetu_quant.ui import factor_page

    now = datetime(2024, 1, 30, 20, tzinfo=CN)
    monkeypatch.setattr(factor_page, "workbench_now", lambda: now)
    ref = usability_late_monday_case(tmp_path / "late")
    page = open_factors(monkeypatch, tmp_path)
    monkeypatch.setenv("HETU_DATA_ROOT", str(ref.root))
    choose_factor(page, "price_momentum")
    page.selectbox(key="factor_source_price_momentum").set_value(ref.snapshot_id).run()
    page.text_input(key="factor_subjects_price_momentum").set_value(WORKBENCH_CODE).run()
    page.number_input(key="factor_param_price_momentum_skip").set_value(0).run()

    previews = []
    real_preview = factor_page.preview_inputs

    def record(store, trial):
        previews.append(trial)
        return real_preview(store, trial)

    monkeypatch.setattr(factor_page, "preview_inputs", record)
    first_days, redrawn_days, preview_days, frozen_times, trials = [], [], [], [], []
    preview_attempt_delta = 0
    # 先改一次时刻，让后续每次设置都成为用户手选截止。
    page.time_input(key="factor_cutoff_price_momentum").set_value(time(16)).run()
    for hour in (15, 19):
        page.time_input(key="factor_cutoff_price_momentum").set_value(time(hour)).run()
        assert page.session_state["factor_cutoff_manual_price_momentum"]
        page.button(key="factor_latest_date_price_momentum").click().run()
        first_days.append(str(page.date_input(key="factor_date_price_momentum").value))
        page.run()
        redrawn_days.append(str(page.date_input(key="factor_date_price_momentum").value))
        before = len(page.session_state["factor_attempts"])
        previews.clear()
        page.run()
        preview_days.append(str(previews[-1].trade_date) if previews else None)
        preview_attempt_delta += len(page.session_state["factor_attempts"]) - before
        run_trial(page)
        attempt = list(page.session_state["factor_attempts"].values())[-1]
        trials.append(attempt.trial)
        frozen_times.append(attempt.trial.cutoff.isoformat())
    print("自动选日", first_days, redrawn_days, preview_days, frozen_times)
    assert first_days == redrawn_days == preview_days == ["2024-01-26", "2024-01-29"]
    assert frozen_times == ["2024-01-26T15:00:00+08:00", "2024-01-29T19:00:00+08:00"]
    assert preview_attempt_delta == 0 and all(t.source == ref for t in trials)
    assert not page.exception


def test_daily_day_stays_manual(monkeypatch, tmp_path):
    """需求 3：按日数据继续手选观察日，不提供会清空日期的自动选日动作。"""
    from datetime import datetime

    from hetu_quant.factors.core import CN
    from hetu_quant.ui import factor_page

    now = datetime(2024, 1, 31, 16, tzinfo=CN)
    monkeypatch.setattr(factor_page, "workbench_now", lambda: now)
    store = _two_day_amount_store(tmp_path)
    page = open_factors(monkeypatch, tmp_path)
    monkeypatch.setenv("HETU_DATA_ROOT", str(store.root))
    page.run()
    choose_factor(page, "traded_amount")
    page.selectbox(key="factor_source_traded_amount").set_value("按日数据").run()
    page.text_input(key="factor_subjects_traded_amount").set_value("A.SH").run()
    page.date_input(key="factor_date_traded_amount").set_value(date(2024, 1, 30)).run()
    page.run()
    daily_day = page.date_input(key="factor_date_traded_amount").value
    daily_latest_buttons = [
        button for button in page.button if button.key == "factor_latest_date_traded_amount"
    ]
    assert daily_day == date(2024, 1, 30) and not daily_latest_buttons
    # 清空后要求手选，不把空值标成自动选日成功。
    page.date_input(key="factor_date_traded_amount").set_value(None).run()
    assert not page.exception
    assert any("待手选" in item.value for item in page.caption)
    assert compute_button(page).disabled
    assert not page.session_state["factor_attempts"]


def test_auto_day_branches_keep_first_page_and_frozen_value(monkeypatch, tmp_path):
    """需求 3 的三个对照分支：手选缺行、有行缺字段、仅周五可证；首次页面与冻结值一致。"""
    from datetime import datetime

    from factor_cases import (
        WORKBENCH_CODE,
        usability_late_close_case,
        usability_late_monday_case,
        usability_local_case,
    )
    from hetu_quant.factors.core import CN
    from hetu_quant.ui import factor_page

    now = datetime(2024, 1, 30, 20, tzinfo=CN)
    monkeypatch.setattr(factor_page, "workbench_now", lambda: now)

    def open_page(ref, root):
        page = open_factors(monkeypatch, root)
        monkeypatch.setenv("HETU_DATA_ROOT", str(ref.root))
        choose_factor(page, "price_momentum")
        page.selectbox(key="factor_source_price_momentum").set_value(ref.snapshot_id).run()
        page.text_input(key="factor_subjects_price_momentum").set_value(WORKBENCH_CODE).run()
        page.number_input(key="factor_param_price_momentum_skip").set_value(0).run()
        return page

    # 手选 29 日 15:00：保留请求日并说明当时缺行。
    page = open_page(usability_late_monday_case(tmp_path / "late"), tmp_path / "manual")
    page.date_input(key="factor_date_price_momentum").set_value(date(2024, 1, 29)).run()
    manual_day = page.date_input(key="factor_date_price_momentum").value
    captions = " ".join(item.value for item in page.caption)
    run_trial(page)
    manual_trial = list(page.session_state["factor_attempts"].values())[-1].trial
    print("手选缺行", manual_day, manual_trial.trade_date, manual_trial.cutoff, captions)
    assert manual_day == manual_trial.trade_date == date(2024, 1, 29)
    assert manual_trial.cutoff.isoformat() == "2024-01-29T15:00:00+08:00"
    assert "2024-01-29" in captions and ("缺" in captions or "未据此" in captions)

    # 有行缺字段：收盘价凭据 18:00 才首见，29 日仍保留并报字段缺口。
    page = open_page(usability_late_close_case(tmp_path / "close"), tmp_path / "field")
    field_day = page.date_input(key="factor_date_price_momentum").value
    field_captions = " ".join(item.value for item in page.caption)
    run_trial(page)
    field_trial = list(page.session_state["factor_attempts"].values())[-1].trial
    print("有行缺字段", field_day, field_trial.trade_date, field_captions)
    assert field_day == field_trial.trade_date == date(2024, 1, 29)
    assert field_trial.cutoff.isoformat() == "2024-01-29T15:00:00+08:00"
    assert "close_raw" in field_captions or "收盘价" in field_captions

    # 仅周五可证：周一已收盘但该股无获准行情行，仍选周五。
    page = open_page(usability_local_case(tmp_path / "friday", scenario="source_competition"), tmp_path / "only")
    friday_day = page.date_input(key="factor_date_price_momentum").value
    run_trial(page)
    friday_trial = list(page.session_state["factor_attempts"].values())[-1].trial
    print("仅周五可证", friday_day, friday_trial.trade_date)
    assert friday_day == friday_trial.trade_date == date(2024, 1, 26)
    assert friday_trial.cutoff.isoformat() == "2024-01-26T15:00:00+08:00"
    assert not page.exception


def test_daily_click_uses_displayed_release(monkeypatch, tmp_path):
    """需求 5：点击按已显示的按日序号计算；换版须先说明并由用户明确确认。"""
    import re
    from datetime import datetime

    from hetu_data.daily_store import publish_batch

    from hetu_quant.factors.core import CN
    from hetu_quant.ui import factor_page

    now = datetime(2024, 1, 31, 16, tzinfo=CN)
    monkeypatch.setattr(factor_page, "workbench_now", lambda: now)
    store = _two_day_amount_store(tmp_path)

    def prepare(page):
        page.run()
        choose_factor(page, "traded_amount")
        page.selectbox(key="factor_source_traded_amount").set_value("按日数据").run()
        page.text_input(key="factor_subjects_traded_amount").set_value("A.SH").run()
        page.date_input(key="factor_date_traded_amount").set_value(date(2024, 1, 31)).run()
        return page

    def conflict():
        publish_batch(store, operation_id="conflict", originals=(), coverage=(), records=[{
            "table": "daily_bars", "values": {
                "code": "A.SH", "date": "2024-01-31", "product_id": "bars", "close_raw": 10,
                "amount_cny": 900, "amount_cny_unit": "元", "amount_cny_currency": "CNY",
                "available_at": "2024-01-31T14:59:00+08:00",
            }}])

    # 独立会话先按同一旧版构造一次可重试失败。
    retry_page = prepare(open_factors(monkeypatch, tmp_path))
    production = factor_page._compute_trial
    calls = []

    def fail_once(trial, root):
        calls.append(trial)
        if len(calls) == 1:
            raise OSError("synthetic transient failure")
        return production(trial, root)

    with monkeypatch.context() as failure:
        failure.setattr(factor_page, "_compute_trial", fail_once)
        run_trial(retry_page)
    retry_page.run()
    failed = next(iter(retry_page.session_state["factor_attempts"].values()))
    assert failed.state == "failed" and failed.trial.source.sequence == 2

    page = prepare(open_factors(monkeypatch, tmp_path))
    visible = next(item.value for item in page.caption if "固定数据序号" in item.value)
    shown_sequence = int(re.search(r"序号 (\d+)", visible).group(1))
    assert shown_sequence == 2
    # 点击前追加同一 31 日、同一时点的 900 元冲突资料；中间不调用页面重绘。
    conflict()
    run_trial(page)
    first = list(page.session_state["factor_attempts"].values())[-1]
    assert (shown_sequence, first.trial.source.sequence, first.result.rows[0]["value"]) == (2, 2, 200)

    # 页面并列新版；取消与确认都只更新草稿，不新增尝试。
    page.button(key="factor_daily_cancel_traded_amount").click().run()
    attempts_after_cancel = len(page.session_state["factor_attempts"])
    page.button(key="factor_daily_switch_traded_amount").click().run()
    attempts_after_switch = len(page.session_state["factor_attempts"])
    assert attempts_after_cancel == attempts_after_switch == 1
    run_trial(page)
    second = list(page.session_state["factor_attempts"].values())[-1]
    assert second.trial.source.sequence == 3 and any(g["field"] == "amount_cny" for g in second.result.gaps)

    # 证据仍指向原发布：从历史尝试打开第一次尝试的依据。
    history = next(item for item in page.selectbox if item.label == "查看已提交的尝试")
    history.set_value(first.id).run()
    page.button(key=f"factor_evidence_row_0_{first.id}").click().run()
    attempt_id, *_rest = page.session_state["factor_evidence_location"]
    evidence_source = page.session_state["factor_attempts"][attempt_id].trial.source
    assert evidence_source == first.trial.source
    assert str(first.trial.source) in " ".join(item.value for item in page.caption)

    # 新版出现后，独立会话按原配置重试仍用原发布。
    retry_page.run()
    retry = next(button for button in retry_page.button if button.label == "按原配置重试")
    retry.click().run()
    runs = retry_page.session_state["factor_runs"]
    if runs.future is not None:
        runs.future.result(timeout=5)
        retry_page.run()
    old_retry_source = list(retry_page.session_state["factor_attempts"].values())[-1].trial.source
    assert old_retry_source == first.trial.source
    assert not retry_page.exception


def test_daily_click_stops_when_confirmed_release_is_unusable(monkeypatch, tmp_path):
    """需求 5：原版失权时停止本次提交，不偷换到新序号，也不登记尝试；同序号异根不可互换。"""
    import re
    from datetime import datetime

    from hetu_data.daily_read import pin_daily, validate_ref
    from hetu_data.daily_store import publish_batch
    from hetu_data.models import DailyRef

    from hetu_quant.factors.core import CN
    from hetu_quant.ui import factor_page

    now = datetime(2024, 1, 31, 16, tzinfo=CN)
    monkeypatch.setattr(factor_page, "workbench_now", lambda: now)
    store = _two_day_amount_store(tmp_path)
    other = _two_day_amount_store(tmp_path / "other")
    foreign = DailyRef(other.root.resolve(), pin_daily(other).root_id, pin_daily(other).sequence)
    with pytest.raises(ValueError):
        validate_ref(store, foreign)

    page = open_factors(monkeypatch, tmp_path)
    page.run()
    choose_factor(page, "traded_amount")
    page.selectbox(key="factor_source_traded_amount").set_value("按日数据").run()
    page.text_input(key="factor_subjects_traded_amount").set_value("A.SH").run()
    page.date_input(key="factor_date_traded_amount").set_value(date(2024, 1, 31)).run()
    run_trial(page)
    first = list(page.session_state["factor_attempts"].values())[-1]
    assert first.trial.source.sequence == 2

    # 原版失去本次用途许可，同时已有新序号：点击不得偷换，也不得登记尝试。
    config = store.root / "data-products.json"
    payload = json.loads(config.read_text())
    payload["products"]["bars"]["permission"]["allowed_uses"] = ["daily_archive"]
    config.write_text(json.dumps(payload))
    publish_batch(store, operation_id="newer", originals=(), coverage=(), records=[{
        "table": "daily_bars", "values": {
            "code": "A.SH", "date": "2024-01-31", "product_id": "bars", "close_raw": 10, "amount_cny": 900,
            "amount_cny_unit": "元", "amount_cny_currency": "CNY", "available_at": "2024-01-31T14:59:00+08:00",
        }}])
    page.run()
    attempts_before = len(page.session_state["factor_attempts"])
    button = compute_button(page)
    if not button.disabled:
        button.click().run()
    shown = next(item.value for item in page.caption if "固定数据序号" in item.value)
    print("失权后的页面", shown, [item.value for item in page.warning])
    assert len(page.session_state["factor_attempts"]) == attempts_before
    assert int(re.search(r"序号 (\d+)", shown).group(1)) == 2
    assert any("许可" in item.value for item in page.warning) or button.disabled
    assert not page.exception


def test_daily_same_sequence_in_different_roots_is_distinguishable(monkeypatch, tmp_path):
    """需求 5：不同数据根可能重号；序号旁须显示可区分的根身份，同号引用仍不可互换。"""
    import re
    from datetime import datetime

    from hetu_data.daily_read import pin_daily, validate_ref
    from hetu_data.models import DailyRef

    from hetu_quant.factors.core import CN
    from hetu_quant.ui import factor_page

    now = datetime(2024, 1, 31, 16, tzinfo=CN)
    monkeypatch.setattr(factor_page, "workbench_now", lambda: now)
    store = _two_day_amount_store(tmp_path)
    other = _two_day_amount_store(tmp_path / "other")

    def shown_source(root):
        page = open_factors(monkeypatch, root)
        page.run()
        choose_factor(page, "traded_amount")
        page.selectbox(key="factor_source_traded_amount").set_value("按日数据").run()
        page.text_input(key="factor_subjects_traded_amount").set_value("A.SH").run()
        page.date_input(key="factor_date_traded_amount").set_value(date(2024, 1, 31)).run()
        return next(item.value for item in page.caption if "固定数据序号" in item.value)

    shown, other_shown = shown_source(tmp_path), shown_source(tmp_path / "other")
    print("两个数据根的来源标注", shown, other_shown)
    assert [int(re.search(r"序号 (\d+)", text).group(1)) for text in (shown, other_shown)] == [2, 2]
    assert shown != other_shown
    assert pin_daily(store).root_id[:8] in shown
    assert pin_daily(other).root_id[:8] in other_shown
    # 同序号异根仍不可互换。
    foreign = DailyRef(other.root.resolve(), pin_daily(other).root_id, pin_daily(other).sequence)
    with pytest.raises(ValueError):
        validate_ref(store, foreign)


def test_retry_binding_cannot_survive_an_unrendered_button(monkeypatch, tmp_path):
    """设计 §2.1：绑定点击每次重绘在页面边界取走；按钮不再渲染时不得留下可补交的残留值。"""
    from datetime import datetime

    from factor_cases import local_volume_source
    from hetu_quant.factors.core import CN
    from hetu_quant.ui import factor_page

    now = datetime(2024, 4, 1, 16, tzinfo=CN)
    monkeypatch.setattr(factor_page, "workbench_now", lambda: now)
    store, ref = local_volume_source(tmp_path / "quotes", code="A.SH")
    calls = []
    production = factor_page._compute_trial

    def fail_once(trial, root):
        calls.append(trial)
        if len(calls) == 1:
            raise OSError("synthetic transient failure")
        return production(trial, root)

    monkeypatch.setattr(factor_page, "_compute_trial", fail_once)
    page = open_factors(monkeypatch, tmp_path)
    monkeypatch.setenv("HETU_DATA_ROOT", str(store.root))
    choose_factor(page, "price_momentum")
    page.selectbox(key="factor_source_price_momentum").set_value(ref.snapshot_id).run()
    page.text_input(key="factor_subjects_price_momentum").set_value("A.SH").run()
    page.date_input(key="factor_date_price_momentum").set_value(date(2024, 4, 1)).run()
    run_trial(page)
    page.run()
    failed = next(iter(page.session_state["factor_attempts"].values()))
    assert failed.state == "failed"
    assert [button for button in page.button if button.key == "factor_retry"]

    # 同一次重绘里既点了重试又改了草稿：重试按钮不再渲染，绑定值不得残留。
    page.number_input(key="factor_param_price_momentum_skip").set_value(0)
    page.button(key="factor_retry").click().run()
    assert not [button for button in page.button if button.key == "factor_retry"]
    # 草稿改回原配置后重试按钮重新渲染；残留值不得补交。
    page.number_input(key="factor_param_price_momentum_skip").set_value(1).run()
    print("残留绑定后的尝试与生产调用", len(page.session_state["factor_attempts"]), len(calls))
    assert len(page.session_state["factor_attempts"]) == 1
    assert len(calls) == 1
    assert [button for button in page.button if button.key == "factor_retry"]


def _example_trial(factor_id):
    """按随包声明构造该因子示例的冻结请求；只用于校验入口的对照。"""
    from hetu_quant.factors import FactorRequest, TeachingSource, close_cutoff
    from hetu_quant.factors.catalog import get_factor
    from hetu_quant.factors.sources import teaching_document
    from hetu_quant.factors.workbench import build_trial

    source = TeachingSource(get_factor(factor_id).example_id)
    document = teaching_document(source)
    day = date.fromisoformat(document["trade_date"])
    return build_trial(
        source, FactorRequest(factor_id, tuple(document["subjects"]), day, close_cutoff(day), {})
    )


def test_example_subjects_and_missing_clock(monkeypatch, tmp_path):
    """需求 1、4：示例只复算随包对象；日期或截止缺失时不组合时刻、不预告、不新增尝试。"""
    from datetime import datetime

    from hetu_quant.factors.core import CN
    from hetu_quant.ui import factor_page
    from hetu_quant.ui.factor_attempts import Attempt

    page = open_factors(monkeypatch, tmp_path)
    # 空库首次打开：无对象、无日期、不能计算，可去数据页或查看计算示例。
    assert page.text_input(key="factor_subjects_up_amount_share").value == ""
    assert page.date_input(key="factor_date_up_amount_share").value is None
    assert compute_button(page).disabled
    assert page.button(key="factor_open_data_page").label == "去数据页"
    assert page.button(key="factor_load_teaching").label == "用合成数据演示公式"
    assert not page.session_state["factor_attempts"] and not page.exception

    page.button(key="factor_load_teaching").click().run()
    assert not page.exception
    captions = " ".join(item.value for item in page.caption)
    assert "离线合成示例" in captions
    assert compute_button(page).label == "复算示例"
    assert page.button(key="factor_example_exit_up_amount_share").label == "返回本地数据试算"
    # 示例内没有真实名称检索、本地选源、本地最新日期动作，也没有可编辑的对象与身份框。
    assert not [widget for widget in page.text_input if widget.key == "factor_subjects_up_amount_share"]
    assert not [widget for widget in page.selectbox if widget.key == "factor_source_up_amount_share"]
    assert not [button for button in page.button if button.key == "factor_latest_date_up_amount_share"]
    assert not page.session_state["factor_attempts"]

    # 窗口可编辑；日期或截止清空后保留其余编辑、无预告、无异常、无尝试。
    page.number_input(key="factor_param_up_amount_share_window").set_value(5).run()
    attempts_before = len(page.session_state["factor_attempts"])
    page.date_input(key="factor_date_up_amount_share").set_value(None).run()
    assert not page.exception
    incomplete_attempt_delta = len(page.session_state["factor_attempts"]) - attempts_before
    assert not page.exception and incomplete_attempt_delta == 0
    assert page.number_input(key="factor_param_up_amount_share_window").value == 5
    assert not [item for item in page.caption if "预计取价" in item.value]
    assert compute_button(page).disabled
    assert any("补齐" in item.value for item in page.error)
    page.date_input(key="factor_date_up_amount_share").set_value(date(2024, 4, 1)).run()
    assert not page.exception and not compute_button(page).disabled
    page.time_input(key="factor_cutoff_up_amount_share").set_value(None).run()
    assert not page.exception
    assert len(page.session_state["factor_attempts"]) == attempts_before
    assert page.number_input(key="factor_param_up_amount_share_window").value == 5
    assert not [item for item in page.caption if "预计取价" in item.value]
    assert compute_button(page).disabled
    # 截止缺失时也能直接退出示例，回到空的本地草稿且不新增尝试。
    page.button(key="factor_example_exit_up_amount_share").click().run()
    assert not page.exception
    assert page.text_input(key="factor_subjects_up_amount_share").value == ""
    assert page.date_input(key="factor_date_up_amount_share").value is None
    assert len(page.session_state["factor_attempts"]) == attempts_before

    # 动量示例：日期齐全时有取价预告；清空日期后无预告、无异常、无尝试。
    choose_factor(page, "price_momentum")
    page.button(key="factor_load_teaching").click().run()
    assert any("预计取价" in item.value for item in page.caption)
    attempts_before_momentum = len(page.session_state["factor_attempts"])
    page.date_input(key="factor_date_price_momentum").set_value(None).run()
    assert not page.exception
    assert not [item for item in page.caption if "预计取价" in item.value]
    assert len(page.session_state["factor_attempts"]) == attempts_before_momentum
    assert compute_button(page).disabled
    page.date_input(key="factor_date_price_momentum").set_value(date(2024, 1, 31)).run()
    assert any("预计取价" in item.value for item in page.caption)

    # 校验入口：随包示例可复算；真实证券、配对换序、越界基准与嵌套身份参数都被拒绝。
    example = _example_trial("up_amount_share")
    factor_page._check_example(example)
    pair = _example_trial("pair_hedge_beta")
    declared_pair = pair.subjects
    benchmark_trial = _example_trial("relative_strength")
    nested_trial = _example_trial("weighted_factor_score")
    rejected = {
        "真实证券": replace(example, subjects=("北方华创",)),
        "配对换序": replace(pair, subjects=tuple(reversed(declared_pair))),
        "越界基准": replace(
            benchmark_trial, parameter_key=json.dumps({"window": 1, "benchmark": "000001.SZ"})
        ),
        "嵌套身份参数": replace(
            nested_trial,
            parameter_key=json.dumps(
                {"components": {"price_momentum": {"weight": 1, "direction": 1,
                                                  "parameters": {"group": "北方华创"}}}}
            ),
        ),
    }
    for label, trial in rejected.items():
        with pytest.raises(ValueError):
            factor_page._check_example(trial)
        print("校验入口拒绝", label)

    # 旧越界记录只能回看：按原配置重试不新增尝试。
    stale = Attempt("stale", rejected["真实证券"], datetime(2024, 4, 1, 16, tzinfo=CN), state="failed",
                    error="旧记录")
    page.session_state["factor_attempts"]["stale"] = stale
    page.run()
    history = next(item for item in page.selectbox if item.label == "查看已提交的尝试")
    history.set_value("stale").run()
    rejected_attempt_delta = 0
    retry = next(button for button in page.button if button.label == "按原配置重试")
    retry.click().run()
    rejected_attempt_delta = len(page.session_state["factor_attempts"]) - attempts_before - 1
    assert rejected_attempt_delta == 0
    assert not page.exception
