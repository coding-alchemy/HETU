import json
import math
from dataclasses import replace
from datetime import date, time

import pytest

from backtest_cases import build_case_store
from factor_cases import example_query
from hetu_quant import factors
from hetu_quant.data import DataStore
from hetu_quant.factors import compute_factor, list_factors
from hetu_quant.factors.core import MissingFact, parameter_identity
from hetu_quant.factors.selftest import replay_request
from hetu_quant.factors.workbench import build_trial
from hetu_quant.ui import factor_page
from test_factor_workbench import choose_factor, compute_button, open_factors, run_trial


def _select_teaching(page, factor_id):
    choose_factor(page, factor_id)
    page.button(key="factor_load_teaching").click().run()
    return page


def test_trial_owns_parameters_and_source(tmp_path):
    from hetu_data.models import LibraryRef, SnapshotRef

    source, _, query = example_query("price_momentum")
    trial = build_trial(source, query)
    query.parameters["skip"] = 0
    trial.request.parameters["skip"] = 0
    assert trial.request.parameters == {"window": 1, "skip": 1}
    assert trial.parameter_key == parameter_identity(trial.request.parameters)
    assert trial.purpose == "factor_calculation"
    first = build_trial(SnapshotRef("same", tmp_path), query)
    other_root = build_trial(SnapshotRef("same", tmp_path / "other"), query)
    library = build_trial(LibraryRef("same", tmp_path), query)
    assert len({first, other_root, library}) == 3


@pytest.mark.parametrize(
    ("parameters", "field"),
    [({"window": True}, "window"), ({"window": 1.0}, "window"), ({"window": 0}, "window"), ({"widnow": 1}, "widnow")],
)
def test_configuration_errors_keep_field_path(parameters, field):
    source, _, query = example_query("price_momentum")
    with pytest.raises(MissingFact) as error:
        build_trial(source, replace(query, parameters=parameters))
    assert error.value.field == field


def test_invalid_benchmark_can_be_corrected_without_a_selected_source(monkeypatch, tmp_path):
    page = open_factors(monkeypatch, tmp_path)
    choose_factor(page, "relative_strength")
    raw_key = "factor_parameters_relative_strength_默认"
    benchmark_key = "factor_imported_benchmark_relative_strength"
    page.text_area(key=raw_key).set_value('{"benchmark":42,"window":3}').run()
    assert not page.exception
    errors = [item.value for item in page.error]
    assert any("benchmark" in message for message in errors)
    assert compute_button(page).disabled
    assert json.loads(page.text_area(key=raw_key).value) == {"benchmark": 42, "window": 3}
    page.text_input(key=benchmark_key).set_value("000300.SH").run()
    assert not page.exception and not page.session_state["factor_attempts"]
    restored = json.loads(page.text_area(key=raw_key).value)
    assert restored == {"benchmark": "000300.SH", "window": 3}
    page.text_area(key=raw_key).set_value('{"benchmark":[],"window":3}').run()
    assert not page.exception and any("benchmark" in item.value for item in page.error)
    page.button(key="factor_reset_relative_strength").click().run()
    assert not page.exception and not page.session_state["factor_attempts"]
    assert page.text_input(key=benchmark_key).value == "000300.SH"
    assert json.loads(page.text_area(key=raw_key).value)["benchmark"] == "000300.SH"
    print("benchmark=42", errors, "修正", restored, "新增试算 0")


@pytest.mark.parametrize("literal", ["1e999", "9" * 500], ids=["float-overflow", "int-overflow"])
def test_parameter_editor_keeps_unrepresentable_numbers_out_of_widgets(monkeypatch, tmp_path, literal):
    page = _select_teaching(open_factors(monkeypatch, tmp_path), "up_amount_share")
    raw_key = "factor_parameters_up_amount_share_默认"
    raw = '{"window":' + literal + "}"
    page.text_area(key=raw_key).set_value(raw).run()
    assert not page.exception and compute_button(page).disabled
    assert page.text_area(key=raw_key).value == raw
    errors = [item.value for item in page.error]
    assert any("参数错误 · window" in message for message in errors)
    page.text_area(key=raw_key).set_value('{"window":60}').run()
    assert not page.exception and not compute_button(page).disabled
    assert not page.session_state["factor_attempts"]
    print("无法表示的数值", literal[:12], errors, "修正后可提交，新增试算 0")


@pytest.mark.parametrize(("factor", "field", "invalid"), [
    ("up_amount_share", "window", 10**16),
    ("price_momentum", "months", 10**16),
    ("price_momentum", "skip", -200),
])
def test_unusable_date_parameters_do_not_break_the_form(monkeypatch, tmp_path, factor, field, invalid):
    from unittest.mock import Mock

    page = _select_teaching(open_factors(monkeypatch, tmp_path), factor)
    raw_key = f"factor_parameters_{factor}_默认"
    valid = json.loads(page.text_area(key=raw_key).value)
    draft = dict(valid, **{field: invalid})
    if field == "months":
        draft["skip"] = 0
    with monkeypatch.context() as guard:
        preview = Mock(wraps=factor_page.preview_inputs)
        read = Mock(wraps=factors.read_facts)
        guard.setattr(factor_page, "preview_inputs", preview)
        guard.setattr(factors, "read_facts", read)
        page.text_area(key=raw_key).set_value(json.dumps(draft)).run()
        assert not page.exception
        assert compute_button(page).disabled
        errors = [item.value for item in page.error]
        assert any(f"参数错误 · {field}" in message for message in errors)
        assert json.loads(page.text_area(key=raw_key).value) == draft
        source, _, query = example_query(factor, params=draft)
        result = compute_factor(None, source, query)
        assert not result.rows and [gap["field"] for gap in result.gaps] == [field]
        preview.assert_not_called()
        read.assert_not_called()
    if field == "window":
        page.number_input(key=f"factor_param_{factor}_{field}").set_value(valid[field]).run()
    else:
        page.text_area(key=raw_key).set_value(json.dumps(valid)).run()
    assert not page.exception and not compute_button(page).disabled
    assert json.loads(page.text_area(key=raw_key).value) == valid
    assert not page.session_state["factor_attempts"]
    print(factor, draft, errors, "修正后可提交", valid, "新增试算 0")


def test_canonical_duplicate_is_blocked_in_both_replay_modes(monkeypatch, tmp_path):
    from factor_cases import WORKBENCH_CODE, WORKBENCH_NAME, _workbench_library, _workbench_local_store

    store, snapshot, _, _ = _workbench_local_store(tmp_path / "sources")
    source = _workbench_library(store, snapshot)
    page = open_factors(monkeypatch, tmp_path)
    monkeypatch.setenv("HETU_DATA_ROOT", str(store.root))
    choose_factor(page, "traded_amount")
    page.selectbox(key="factor_source_traded_amount").set_value(source.library_id).run()
    day = date(2024, 1, 26)
    page.date_input(key="factor_date_traded_amount").set_value(day).run()
    key = "factor_subjects_traded_amount"
    for replay, alias in ((False, WORKBENCH_CODE), (True, WORKBENCH_CODE), (True, WORKBENCH_NAME)):
        page.toggle(key="factor_archive_toggle_traded_amount").set_value(replay)
        page.text_input(key=key).set_value(f"{WORKBENCH_CODE} {alias}").run()
        assert not page.exception and compute_button(page).disabled
        message = next(item.value for item in page.caption if "重复的规范代码" in item.value)
        assert WORKBENCH_CODE in message
        print("档案复算", replay, "输入", page.text_input(key=key).value, message, "新增试算 0")
    page.text_input(key=key).set_value(WORKBENCH_NAME).run()
    assert not page.session_state["factor_attempts"]
    run_trial(page)
    attempt, = page.session_state["factor_attempts"].values()
    assert attempt.trial.subjects == (WORKBENCH_CODE,)
    assert [row["value"] for row in attempt.result.rows] == [1_000_000]
    print("去重后冻结", attempt.trial.subjects, "读数", attempt.result.rows[0]["value"])
    with pytest.raises(MissingFact, match="重复"):
        build_trial(source, replace(attempt.trial.request, subjects=(WORKBENCH_CODE,) * 2))


def test_switch_source_rechecks_and_keeps_explicit_benchmark(monkeypatch, tmp_path):
    from factor_cases import WORKBENCH_CODE, WORKBENCH_OTHER, _workbench_library, _workbench_local_store

    store, snapshot, _, no_benchmark = _workbench_local_store(tmp_path / "sources")
    source = _workbench_library(store, snapshot)
    page = open_factors(monkeypatch, tmp_path)
    monkeypatch.setenv("HETU_DATA_ROOT", str(store.root))
    choose_factor(page, "relative_strength")
    source_key = "factor_source_relative_strength"
    role_key = "factor_imported_benchmark_relative_strength"
    page.selectbox(key=source_key).set_value(snapshot.snapshot_id).run()
    page.date_input(key="factor_date_relative_strength").set_value(date(2024, 1, 29))
    page.text_input(key="factor_subjects_relative_strength").set_value(WORKBENCH_CODE)
    page.text_input(key=role_key).set_value(WORKBENCH_OTHER).run()
    assert not compute_button(page).disabled
    raw_key = "factor_parameters_relative_strength_默认"
    invalid = '{"benchmark":1e999,"window":1}'
    page.text_area(key=raw_key).set_value(invalid).run()
    assert not page.exception and compute_button(page).disabled
    assert page.text_area(key=raw_key).value == invalid
    assert any("benchmark" in item.value for item in page.error)
    page.button(key="factor_reset_relative_strength").click().run()
    for library, allowed in ((source, True), (no_benchmark, False), (source, True)):
        page.selectbox(key=source_key).set_value(library.library_id).run()
        assert not page.exception and not page.session_state["factor_attempts"]
        assert page.text_input(key=role_key).value == WORKBENCH_OTHER
        assert json.loads(page.text_area(key=raw_key).value)["benchmark"] == WORKBENCH_OTHER
        assert compute_button(page).disabled is not allowed
        captions = [item.value for item in page.caption if "基准" in item.value]
        assert any((WORKBENCH_OTHER if allowed else "基准未找到") in caption for caption in captions)
        print(library.library_id, page.text_input(key=role_key).value, captions, "可提交", allowed, "新增试算 0")
    run_trial(page)
    attempt, = page.session_state["factor_attempts"].values()
    assert attempt.trial.source == source
    assert attempt.trial.request.parameters["benchmark"] == WORKBENCH_OTHER
    print("显式试算冻结", attempt.trial.source, attempt.trial.request.parameters)


def test_registered_presets_can_be_frozen():
    for definition in list_factors():
        source, _, query = example_query(definition.factor_id)
        for preset in definition.presets.values():
            trial = build_trial(source, replace(query, parameters=preset))
            assert trial.request.parameters == preset, definition.factor_id


def test_traded_amount_mode_updates_the_frozen_component(monkeypatch, tmp_path):
    factor = "robust_cross_section_z"
    page = open_factors(monkeypatch, tmp_path)
    _select_teaching(page, factor)
    raw_key = f"factor_parameters_{factor}_默认"
    mode_key = f"factor_param_{factor}_mode"
    daily = [-1 / 1.4836, 0, 98 / 1.4836]

    for index, mode in enumerate(("daily", "mean", "daily", "mean")):
        if index in (1, 2):
            page.selectbox(key=mode_key).set_value(mode).run()
            raw = json.loads(page.text_area(key=raw_key).value)
            assert raw["component_parameters"] == {"mode": mode, "window": 20}
        elif index == 3:
            page.text_area(key=raw_key).set_value(
                '{"component_parameters": {"mode": "mean", "window": 20}}'
            ).run()
            assert page.selectbox(key=mode_key).value == "mean"
        assert len(page.session_state["factor_attempts"]) == index
        run_trial(page)
        assert not page.exception
        attempt = list(page.session_state["factor_attempts"].values())[-1]
        result = attempt.result
        assert result is not None
        assert attempt.trial.request.parameters["mode"] == mode
        if index:
            assert attempt.trial.request.parameters["component_parameters"] == {"mode": mode, "window": 20}
        if mode == "daily":
            assert page.dataframe[0].value["读数"].tolist() == pytest.approx(daily)
            assert not result.gaps
        else:
            assert not result.rows
            assert any(gap["field"] == "components.traded_amount.calendar" and "20 个交易日" in gap["reason"]
                       for gap in result.gaps)
        print(mode, attempt.trial.request.parameters, [row["value"] for row in result.rows], result.gaps)

    source, document, request = example_query(factor, params={"mode": "mean"})
    result = compute_factor(None, source, build_trial(source, request).request)
    assert not result.rows and result.gaps[0]["field"] == "components.traded_amount.calendar"
    archived_request = replay_request(dict(
        factor_id=factor,
        execution_parameters=dict(factors.get_factor(factor).defaults, mode="mean"),
        replay=dict(document, cutoff=request.cutoff.isoformat()),
    ))
    archived_result = compute_factor(None, source, archived_request)
    assert "component_parameters" not in archived_result.parameters
    assert [row["value"] for row in archived_result.rows] == pytest.approx(daily)
    print("legacy replay", archived_result.parameters, [row["value"] for row in archived_result.rows])


@pytest.mark.parametrize("use_library", [False, True], ids=["snapshot", "library"])
def test_purpose_granted_source_can_run_to_discover_absent_tables(monkeypatch, tmp_path, use_library):
    from hetu_data.library import publish_library

    store, snapshot = build_case_store(
        tmp_path / "quotes",
        dict(
            csvs={"daily_bars": "code,date,open_raw,high_raw,low_raw,close_raw,volume_shares,amount_cny\n"
                               "A.SH,2024-04-01,10,10,10,10,1,230\n"},
            table_products={"daily_bars": ("allowed_daily", "daily")},
            root_config=True,
            permissions={"daily_bars": {"allowed_uses": ["factor_calculation"]}},
            obtained_at="2024-04-03T15:00:00+08:00",
        ),
    )
    source_id = snapshot.snapshot_id
    if use_library:
        source_id = publish_library(
            store, asset_snapshots=(dict(root=str(store.root), snapshot_id=source_id, tables=["daily_bars"]),)
        ).library_id
    compute = factor_page._compute_trial
    read_range = DataStore.read_range
    calls = []
    reads = []

    def record(trial, root):
        calls.append(trial)
        return compute(trial, root)

    def record_read(*args, **kwargs):
        reads.append((args, kwargs))
        return read_range(*args, **kwargs)

    monkeypatch.setattr(factor_page, "_compute_trial", record)
    monkeypatch.setattr(DataStore, "read_range", record_read)
    # 本节点核对预查与生产读取，不重复核对对象身份；身份解析单独由阶段 01 与 03 用例覆盖。
    def identified(*args, **kwargs):
        source = args[1][0]
        return [dict(
            code="A.SH", name=None, market="SH", exact=True, unique=True, name_restricted=False,
            status="business_fact", source=source, sources=[source], registrations=[], basis=[],
        )]

    monkeypatch.setattr(factor_page, "match_objects", identified)
    monkeypatch.setattr(factor_page, "_identity_evidence", lambda *args, **kwargs: identified(*args, **kwargs)[0])
    page = open_factors(monkeypatch, tmp_path)
    monkeypatch.setenv("HETU_DATA_ROOT", str(store.root))
    factor = "earnings_yield"
    choose_factor(page, factor)
    page.selectbox(key=f"factor_source_{factor}").set_value(source_id)
    page.date_input(key=f"factor_date_{factor}").set_value(date(2024, 4, 1))
    page.text_input(key=f"factor_subjects_{factor}").set_value("A.SH").run()
    page.run()
    assert not calls and not reads and not page.session_state["factor_attempts"]
    visible_checks = [item.value for item in page.markdown if "缺输入" in item.value]
    assert any("net_profit_ex" in check for check in visible_checks)
    assert any("market_cap_cny" in check for check in visible_checks)
    assert not compute_button(page).disabled
    run_trial(page)
    attempt = next(iter(page.session_state["factor_attempts"].values()))
    assert calls == [attempt.trial] and attempt.result is not None
    assert not attempt.result.rows
    assert any(gap["field"] == "net_profit_ex" for gap in attempt.result.gaps)
    assert any("net_profit_ex" in repr(table.value) for table in page.dataframe)
    print(source_id, visible_checks, attempt.result.gaps, "calls", len(calls))

    policy_path = store.root / "data-products.json"
    policy = json.loads(policy_path.read_text())
    policy["products"]["allowed_daily"]["permission"]["allowed_uses"] = ["daily_archive"]
    policy_path.write_text(json.dumps(policy))
    page.run()
    assert compute_button(page).disabled
    assert len(calls) == len(page.session_state["factor_attempts"]) == 1
    assert not reads
    print(
        "revoked", [warning.value for warning in page.warning], "formula calls", len(calls), "table reads", len(reads)
    )


@pytest.mark.parametrize("entry", ["ordinary", "json"])
@pytest.mark.parametrize(("factor", "field", "invalid"), [
    ("atr_position_size", "direction", 0),
    ("atr_position_size", "risk_amount", 0),
    ("atr_position_size", "multiple", 0),
    ("residual_volatility", "window", 2),
    ("vol_target_scale", "target_vol", 0.0),
    ("vol_target_scale", "epsilon", 0.0),
    ("risk_adjusted_momentum", "epsilon", 0.0),
    ("market_beta", "window", 1),
    ("max_drawdown", "window", 1),
    ("risk_adjusted_momentum", "vol_window", 1),
    ("etf_dual_momentum", "vol_window", 1),
    ("etf_dual_momentum", "epsilon", 0.0),
    ("robust_cross_section_z", "epsilon", 0.0),
    ("weighted_factor_score", "epsilon", 0.0),
    ("vol_target_scale", "vol_window", 1),
    ("positive_score_vol_weight", "vol_window", 1),
    ("positive_score_vol_weight", "epsilon", 0.0),
    ("risk_budget_vol_weight", "vol_window", 1),
    ("risk_budget_vol_weight", "risk_budget", 0.0),
    ("trend_vol_weight", "vol_window", 1),
    ("trend_vol_weight", "target_vol", 0.0),
    ("trend_vol_weight", "cap", 0.0),
])
def test_formula_parameter_rejected_before_preview_or_compute(monkeypatch, tmp_path, factor, field, invalid, entry):
    preview = factor_page.preview_inputs
    previews = []
    runs = []

    def record(store, trial):
        previews.append(trial)
        return preview(store, trial)

    compute = factor_page._compute_trial

    def record_run(trial, root):
        runs.append(trial)
        return compute(trial, root)

    monkeypatch.setattr(factor_page, "preview_inputs", record)
    monkeypatch.setattr(factor_page, "_compute_trial", record_run)
    page = open_factors(monkeypatch, tmp_path)
    _select_teaching(page, factor)
    raw_key = f"factor_parameters_{factor}_默认"
    widget_key = f"factor_param_{factor}_{field}"
    parameters = json.loads(page.text_area(key=raw_key).value)
    recovery = {
        ("atr_position_size", "risk_amount"): ("direction", -1, -250),
        ("atr_position_size", "multiple"): ("direction", -1, -250),
        ("vol_target_scale", "epsilon"): ("target_vol", 0.05, 0.25),
    }.get((factor, field))
    if recovery:
        other_field, other_value, _ = recovery
        parameters[other_field] = other_value
        page.text_area(key=raw_key).set_value(json.dumps(parameters)).run()
    previews.clear()
    if entry == "ordinary":
        page.number_input(key=widget_key).set_value(invalid).run()
    else:
        page.text_area(key=raw_key).set_value(json.dumps(dict(parameters, **{field: invalid}))).run()
    assert not page.exception
    assert any(f"参数错误 · {field}" in error.value for error in page.error)
    assert all(button.disabled for button in page.button if button.label in ("计算因子", "复算示例"))
    assert not previews and not runs and not page.session_state["factor_attempts"]
    print(factor, entry, [error.value for error in page.error], "preview/compute/attempt counts", 0, 0, 0)
    if entry == "json":
        with monkeypatch.context() as safe:
            def unexpected_fact_read(*args, **kwargs):
                pytest.fail("invalid request reached the production fact loader")

            safe.setattr(factors, "read_facts", unexpected_fact_read)
            source, _, request = example_query(factor, params={field: invalid})
            assert compute_factor(None, source, request).gaps[0]["field"] == field
    if recovery:
        other_field, other_value, expected = recovery
        assert json.loads(page.text_area(key=raw_key).value)[other_field] == other_value
        if entry == "ordinary":
            page.number_input(key=widget_key).set_value(parameters[field]).run()
        else:
            page.text_area(key=raw_key).set_value(json.dumps(parameters)).run()
        if field == "epsilon":
            epsilon = page.number_input(key=widget_key)
            assert float(epsilon.proto.format % epsilon.value) == parameters[field]
            print("displayed epsilon", epsilon.proto.format % epsilon.value)
        assert not runs and not page.session_state["factor_attempts"]
        assert not compute_button(page).disabled
        run_trial(page)
        attempt, = page.session_state["factor_attempts"].values()
        assert runs == [attempt.trial] and attempt.result is not None
        assert attempt.trial.request.parameters == parameters
        assert not attempt.result.gaps
        assert page.dataframe[0].value["读数"].tolist() == pytest.approx([expected])
        print(factor, field, entry, "restored", parameters, page.dataframe[0].value["读数"].tolist())
    if (factor, field) == ("risk_adjusted_momentum", "epsilon"):
        page.number_input(key=widget_key).set_value(0.001).run()
        epsilon = page.number_input(key=widget_key)
        assert float(epsilon.proto.format % epsilon.value) == 0.001
        assert not page.session_state["factor_attempts"]
        run_trial(page)
        assert page.dataframe[0].value["读数"].tolist() == pytest.approx([0.08900778619920988])
        print("epsilon", page.dataframe[0].value["读数"].tolist())


def test_invalid_component_parameter_is_reported_before_loading_facts(monkeypatch, tmp_path):
    factor = "weighted_factor_score"
    configuration = {"components": {"atr_position_size": {
        "weight": 1.0, "direction": 1, "parameters": {"risk_amount": 0},
    }}}
    field = "components.atr_position_size.parameters.risk_amount"
    page = open_factors(monkeypatch, tmp_path)
    _select_teaching(page, factor)
    raw_key = f"factor_parameters_{factor}_默认"
    page.text_area(key=raw_key).set_value(json.dumps(configuration)).run()
    assert any(f"参数错误 · {field}" in error.value for error in page.error)
    assert all(button.disabled for button in page.button if button.label in ("计算因子", "复算示例"))
    assert not page.session_state["factor_attempts"]

    def unexpected_fact_read(*args, **kwargs):
        pytest.fail("invalid component request reached the production fact loader")

    monkeypatch.setattr(factors, "read_facts", unexpected_fact_read)
    source, _, request = example_query(factor, params=configuration)
    gap, = compute_factor(None, source, request).gaps
    assert gap["field"] == field
    print("nested configuration rejected before facts", gap)


@pytest.mark.parametrize(("factor", "field", "invalid", "entry"), [
    ("rolling_return_correlation", "window", 1, "ordinary"),
    ("rolling_return_correlation", "window", 1, "json"),
    ("etf_tracking_error", "window", 1, "ordinary"),
    ("etf_tracking_error", "window", 1, "json"),
    ("sector_rotation_score", "epsilon", 0.0, "ordinary"),
    ("sector_rotation_score", "epsilon", 0.0, "json"),
    ("sector_rotation_score", "weights", [1, 1, 1], "json"),
])
def test_followup_constraints_stop_trials_before_data_reads(monkeypatch, tmp_path, factor, field, invalid, entry):
    previews, runs, reads = [], [], []
    preview, compute, read = factor_page.preview_inputs, factor_page._compute_trial, factors.read_facts

    def record_preview(store, trial):
        previews.append(trial)
        return preview(store, trial)

    def record_run(trial, root):
        runs.append(trial)
        return compute(trial, root)

    def record_read(store, source, definition, request):
        reads.append(request)
        return read(store, source, definition, request)

    monkeypatch.setattr(factor_page, "preview_inputs", record_preview)
    monkeypatch.setattr(factor_page, "_compute_trial", record_run)
    monkeypatch.setattr(factors, "read_facts", record_read)
    page = open_factors(monkeypatch, tmp_path)
    _select_teaching(page, factor)
    page.time_input(key=f"factor_cutoff_{factor}").set_value(time(15, 30)).run()
    raw_key = f"factor_parameters_{factor}_默认"
    widget_key = f"factor_param_{factor}_{field}"
    valid = json.loads(page.text_area(key=raw_key).value)
    if factor == "sector_rotation_score":
        valid.update(weights=[1, 0, 0, 0], epsilon=0.002)
        page.text_area(key=raw_key).set_value(json.dumps(valid)).run()
        # Only momentum is weighted. Its three returns are 0.10, 0.20, and 0.30.
        edge = 0.1 / (1.4826 * 0.1 + valid["epsilon"])
        expected = [-edge, 0, edge]
    elif factor == "rolling_return_correlation":
        valid["window"] = 2
        # The final two daily returns are (0.01, 0.02) and (0.02, 0.04).
        expected = [1]
    else:
        # ETF total returns exceed the flat benchmark by 0.01 and 0.03.
        expected = [0.02 * math.sqrt(126)]
    invalid_parameters = dict(valid, **{field: invalid})
    previews.clear()
    if entry == "ordinary":
        page.number_input(key=widget_key).set_value(invalid).run()
    else:
        page.text_area(key=raw_key).set_value(json.dumps(invalid_parameters)).run()

    assert not page.exception
    errors = [error.value for error in page.error]
    enabled = any(not button.disabled for button in page.button if button.label in ("计算因子", "复算示例"))
    attempts = page.session_state["factor_attempts"]
    print(factor, field, entry, errors, "submit enabled", enabled,
          "preview/read/compute/attempt", len(previews), len(reads), len(runs), len(attempts))
    assert any(f"参数错误 · {field}" in error for error in errors)
    assert not enabled and not previews and not reads and not runs and not attempts
    assert json.loads(page.text_area(key=raw_key).value) == invalid_parameters
    assert page.time_input(key=f"factor_cutoff_{factor}").value == time(15, 30)

    source, _, request = example_query(factor, params=invalid_parameters)
    result = compute_factor(None, source, request)
    assert not result.rows and [gap["field"] for gap in result.gaps] == [field]
    if field == "weights":
        negative = replace(request, parameters=dict(invalid_parameters, weights=[-1, 1, 1, 1]))
        result = compute_factor(None, source, negative)
        assert not result.rows and [gap["field"] for gap in result.gaps] == ["weights"]
    assert not reads

    if entry == "ordinary":
        page.number_input(key=widget_key).set_value(valid[field]).run()
    else:
        page.text_area(key=raw_key).set_value(json.dumps(valid)).run()
    assert json.loads(page.text_area(key=raw_key).value) == valid
    assert not reads and not runs and not page.session_state["factor_attempts"]
    assert not compute_button(page).disabled
    run_trial(page)
    attempt, = page.session_state["factor_attempts"].values()
    assert runs == [attempt.trial] and reads == [attempt.trial.request]
    assert attempt.trial.cutoff.time() == time(15, 30)
    assert attempt.trial.request.parameters == valid and not attempt.result.gaps
    actual = page.dataframe[0].value["读数"].tolist()
    assert actual == pytest.approx(expected)
    print(factor, field, entry, "restored", valid, "value", actual, "calls", len(reads), len(runs))


def test_research_preset_keeps_bound_roles(monkeypatch, tmp_path):
    """本地研究草稿不注入教学角色；显式基准遇切预设与恢复仍在。"""
    from datetime import datetime

    from factor_cases import local_fact_source, local_volume_source
    from hetu_quant.factors.core import CN
    from test_factor_workbench_review import _library

    now = datetime(2024, 4, 3, 16, tzinfo=CN)
    monkeypatch.setattr(factor_page, "workbench_now", lambda: now)
    store, asset = local_volume_source(tmp_path / "local", code="A.SH")
    index_store, index = local_volume_source(tmp_path / "index", code="000300.SH")
    ref = _library(store, (store, asset), (index_store, index))
    page = open_factors(monkeypatch, tmp_path)
    monkeypatch.setenv("HETU_DATA_ROOT", str(store.root))
    choose_factor(page, "relative_strength")

    # 本地初始无教学身份：不出现教学证券、样例日期或教学基准。
    assert page.text_input(key="factor_subjects_relative_strength").value == ""
    assert page.date_input(key="factor_date_relative_strength").value is None
    assert page.text_input(key="factor_imported_benchmark_relative_strength").value == ""

    page.selectbox(key="factor_source_relative_strength").set_value(ref.library_id).run()
    page.text_input(key="factor_subjects_relative_strength").set_value("A.SH").run()
    assert compute_button(page).disabled
    page.text_input(key="factor_imported_benchmark_relative_strength").set_value("000300.SH").run()
    for preset in ("3自然月", "默认"):
        page.selectbox(key="factor_preset_relative_strength").set_value(preset).run()
        raw = json.loads(page.text_area(key=f"factor_parameters_relative_strength_{preset}").value)
        assert raw["benchmark"] == "000300.SH", (preset, raw)
        assert page.text_input(key="factor_imported_benchmark_relative_strength").value == "000300.SH"
    page.button(key="factor_reset_relative_strength").click().run()
    raw = json.loads(page.text_area(key="factor_parameters_relative_strength_默认").value)
    assert raw["benchmark"] == "000300.SH"
    assert page.text_input(key="factor_imported_benchmark_relative_strength").value == "000300.SH"
    assert not page.session_state["factor_attempts"]
    run_trial(page)
    frozen = list(page.session_state["factor_attempts"].values())[-1].trial
    assert frozen.request.parameters["benchmark"] == "000300.SH"
    print("显式基准经预设和重置写入冻结请求", frozen.request.parameters["benchmark"])
    assert (frozen.source, frozen.trade_date) == (ref, date(2024, 4, 1))

    # 组、市场及事项不从 POOL／M／H1 自动注入。
    for factor, field, sample in (
        ("momentum_rank", "group", "POOL"),
        ("sector_amount_share_change", "market", "M"),
        ("holder_type", "event_id", "H1"),
    ):
        choose_factor(page, factor)
        raw = json.loads(page.text_area(key=f"factor_parameters_{factor}_默认").value)
        assert not raw.get(field), (factor, raw)
        assert raw.get(field) != sample, (factor, raw)

    # 未填的可选事项按原公式处理：只有公告事项的本地发布仍可提交。
    calendar = [
        {"date": day, "is_trading_day": flag, "available_at": "2024-01-02T09:00:00+08:00"}
        for day, flag in (
            ("2024-01-24", True), ("2024-01-25", True), ("2024-01-26", True),
            ("2024-01-27", False), ("2024-01-28", False), ("2024-01-29", True),
        )
    ]
    events = [dict(
        code="A.SH", event_id="EV1", kind="actual_holding", holder_type="控股股东",
        available_at="2024-01-26T18:00:00+08:00", source_ref="股东名册公告", coordinate="EV1-original",
    )]
    event_store, event_ref = local_fact_source(tmp_path / "events", {"calendar": calendar, "events": events})
    page = open_factors(monkeypatch, tmp_path / "events-page")
    monkeypatch.setenv("HETU_DATA_ROOT", str(event_store.root))
    choose_factor(page, "holder_type")
    page.selectbox(key="factor_source_holder_type").set_value(event_ref.snapshot_id).run()
    page.text_input(key="factor_subjects_holder_type").set_value("A.SH").run()
    assert not json.loads(page.text_area(key="factor_parameters_holder_type_默认").value).get("event_id")
    assert not compute_button(page).disabled
    assert not page.session_state["factor_attempts"]

    # 不可编辑的教学默认值继续供样例与原收据使用。
    choose_factor(page, "relative_strength")
    page.button(key="factor_load_teaching").click().run()
    raw = json.loads(page.text_area(key="factor_parameters_relative_strength_默认").value)
    assert raw["benchmark"] == "B"
    assert factors.get_factor("relative_strength").defaults["benchmark"] == "B"
    assert not page.session_state["factor_attempts"]


def test_valid_tracking_window_with_unavailable_samples_is_still_a_data_gap(monkeypatch):
    reads = []
    read = factors.read_facts

    def record_read(store, source, definition, request):
        reads.append(request)
        return read(store, source, definition, request)

    monkeypatch.setattr(factors, "read_facts", record_read)
    source, _, request = example_query("etf_tracking_error", params={"window": 4})
    result = compute_factor(None, source, request)
    assert len(reads) == 1
    assert not result.rows and [gap["field"] for gap in result.gaps] == ["calendar"]
    print("legal tracking window, insufficient samples", result.gaps)


def test_weighted_factor_score_default_components_need_no_benchmark(monkeypatch, tmp_path):
    from factor_cases import local_fact_source
    from test_factor_workbench import choose_factor, run_trial

    factor = "weighted_factor_score"
    _, document, request = example_query(factor)
    store, ref = local_fact_source(tmp_path / "weighted", document["tables"])
    direct = compute_factor(store, ref, request)
    expected = [-0.3159358, 0, 0.3159358]
    assert [row["value"] for row in direct.rows] == pytest.approx(expected)
    page = open_factors(monkeypatch, tmp_path)
    monkeypatch.setenv("HETU_DATA_ROOT", str(store.root))
    choose_factor(page, factor)
    page.date_input(key=f"factor_date_{factor}").set_value(request.trade_date)
    page.text_input(key=f"factor_subjects_{factor}").set_value(" ".join(request.subjects)).run()
    raw = json.loads(page.text_area(key=f"factor_parameters_{factor}_默认").value)
    assert raw["group"] == ""
    page.text_input(key=f"factor_param_{factor}_group").set_value("POOL").run()
    assert not compute_button(page).disabled
    assert not page.session_state["factor_attempts"]

    prefix = f"factor_param_{factor}_components"
    weights = [page.number_input(key=f"{prefix}.{child}.weight") for child in ("price_momentum", "turnover_rate")]
    directions = [
        page.number_input(key=f"{prefix}.{child}.direction") for child in ("price_momentum", "turnover_rate")
    ]
    print("分量控件", [(widget.label, widget.value) for widget in (*weights, *directions)])
    assert [(widget.label, widget.value) for widget in weights] == [("权重", .75), ("权重", .25)]
    assert [(widget.label, widget.value) for widget in directions] == [("方向", 1), ("方向", -1)]
    assert all("保留分量标准分" in widget.proto.help and "反转分量标准分" in widget.proto.help
               for widget in directions)

    raw_key = f"factor_parameters_{factor}_默认"
    raw = json.loads(page.text_area(key=raw_key).value)
    raw["components"]["price_momentum"]["parameters"] = {"window": 1, "skip": 0}
    page.text_area(key=raw_key).set_value(json.dumps(raw)).run()
    window = page.number_input(key=f"{prefix}.price_momentum.parameters.window")
    assert window.label == "比较相隔多少个交易日"
    window.set_value(2).run()
    page.number_input(key=f"{prefix}.price_momentum.weight").set_value(.5).run()
    raw["components"]["price_momentum"]["parameters"]["window"] = 2
    raw["components"]["price_momentum"]["weight"] = .5
    assert json.loads(page.text_area(key=raw_key).value) == raw
    assert not compute_button(page).disabled, [item.value for item in page.error]
    advanced = next(item for item in page.expander if item.label == "高级参数 · 查看有效配置")
    effective = json.loads(advanced.code[0].value)["components"]
    assert effective == raw["components"]
    assert type(effective["price_momentum"]["parameters"]["window"]) is int
    assert not page.session_state["factor_attempts"]
    choose_factor(page, "price_momentum")
    choose_factor(page, factor)
    assert json.loads(page.text_area(key=raw_key).value) == raw
    assert page.number_input(key=f"{prefix}.price_momentum.parameters.window").value == 2
    assert page.number_input(key=f"{prefix}.price_momentum.weight").value == .5
    assert not page.session_state["factor_attempts"]
    print("子因子控件", window.label, raw["components"], "尝试次数 0")
    page.button(key=f"factor_reset_{factor}").click().run()
    assert not page.session_state["factor_attempts"]
    run_trial(page)
    attempt, = page.session_state["factor_attempts"].values()
    assert "benchmark" not in attempt.trial.request.parameters
    assert attempt.trial.request.parameters["group"] == "POOL"
    assert [row["value"] for row in attempt.result.rows] == pytest.approx(expected)
    print("本地加权因子分", attempt.trial.request.parameters, [row["value"] for row in attempt.result.rows])
