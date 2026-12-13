"""Licensed buyback progress through the production and workbench entry points."""

import json
from dataclasses import replace

import pytest
from hetu_data import DataStore

from factor_cases import example_query, local_fact_source
from hetu_quant.factors import compute_factor
from hetu_quant.factors.catalog import get_factor
from hetu_quant.factors.sources import read_facts
from hetu_quant.factors.workbench import build_trial
from hetu_quant.factors.workbench_inputs import preview_inputs, visible_evidence
from hetu_quant.ui import factor_navigation, factor_page
from test_factor_workbench import choose_factor, open_factors, run_trial
from test_factor_workbench_review import _library, _revoke

ANNOUNCEMENT = "https://disclosures.example/notice/buyback-ev1"
FRIDAY_18 = "2024-01-26T18:00:00+08:00"
ANNOUNCEMENT_CALENDAR = [
    {"date": day, "is_trading_day": flag, "available_at": "2024-01-02T09:00:00+08:00"}
    for day, flag in (
        ("2024-01-24", True), ("2024-01-25", True), ("2024-01-26", True),
        ("2024-01-27", False), ("2024-01-28", False), ("2024-01-29", True),
    )
]
ANNOUNCEMENT_FIELDS = {"kind", "event_id", "state", "plan_amount_upper", "paid", "paid_currency", "paid_unit"}


def _announcement_grant(store, *, omit=(), restricted=False):
    """按字段许可投影公告原件；restricted=False 时不设字段白名单。"""
    path = store.root / "data-products.json"
    config = json.loads(path.read_text())
    permission = config["products"]["factor_input"]["permission"]
    permission["allow_export"] = True
    if restricted:
        permission["allowed_fields"] = sorted(ANNOUNCEMENT_FIELDS - set(omit))
    else:
        permission.pop("allowed_fields", None)
    path.write_text(json.dumps(config))
    return DataStore(store.root)


def _announcement(**extra):
    row = dict(
        code="A.SH",
        event_id="EV1",
        kind="buyback",
        state="已通过",
        plan_amount_upper=1_000_000,
        available_at=FRIDAY_18,
        source_ref="回购原公告",
        announcement_ref=ANNOUNCEMENT,
        revision_id="original",
        coordinate="EV1-original",
    )
    row.update(extra)
    return row


def _sections(*names):
    catalogue = {
        "事项": {"coordinate": "第 1 页第 1 段", "fields": ["event_id", "kind"]},
        "预案": {"coordinate": "第 2 页第 3 段", "fields": ["state", "plan_amount_upper"]},
        "实付金额": {"coordinate": "第 5 页第 1 段", "fields": ["paid", "paid_currency", "paid_unit"]},
    }
    return {
        "announcement_ref": ANNOUNCEMENT,
        "revision_id": "original",
        "sections": {name: catalogue[name] for name in ("事项", *names)},
    }


def _plan_request(day, cutoff):
    from hetu_quant.factors import FactorRequest, close_cutoff

    return FactorRequest("buyback_plan", ("A.SH",), day, cutoff or close_cutoff(day), {})


def test_plan_disclosure_and_coverage(tmp_path, monkeypatch):
    """单份公告的实付字段状态与回购覆盖期间。"""
    from datetime import date, datetime

    from hetu_quant.factors.core import CN

    monday, friday = date(2024, 1, 29), date(2024, 1, 26)

    def publish(name, events, coverage=()):
        tables = {"calendar": ANNOUNCEMENT_CALENDAR, "events": list(events)}
        if coverage:
            tables["event_coverage"] = list(coverage)
        return local_fact_source(tmp_path / name, tables)

    def explain(store, ref, *, day=monday, cutoff=None):
        trial = build_trial(ref, _plan_request(day, cutoff))
        result = compute_factor(store, ref, trial.request)
        view = visible_evidence(store, trial, result)
        return trial, result, view

    def paid_status(view):
        row, = view["rows"]
        return row["announcement"]["fields"]["paid"]

    # 1) 可核查的完整原件：该字段未载。
    store, ref = publish("complete", [_announcement(announcement_sections=_sections("预案", "实付金额"))])
    store = _announcement_grant(store)
    trial, result, view = explain(store, ref)
    row, = view["rows"]
    assert row["value"] == "已通过"
    assert row["announcement"]["published_at"] == FRIDAY_18
    assert row["announcement"]["announcement_ref"] == ANNOUNCEMENT
    assert row["announcement"]["source_ref"] == "回购原公告"
    status = paid_status(view)
    assert status["status"] == "本公告未披露"
    assert status["text"] == "本公告未披露"
    assert "paid" not in row["inputs"][0]

    # 2) 同表含他项金额的局部摘录：无法核实原文，资料不足；不得借用别行金额。
    other = _announcement(event_id="EV2", coordinate="EV2-original", state="实施中", paid=999_000,
                          paid_currency="CNY", paid_unit="元")
    store, ref = publish("excerpt", [
        _announcement(announcement_sections=_sections("预案")), other,
    ])
    store = _announcement_grant(store)
    trial, result, view = explain(store, ref)
    rows = {item["components"]["event_id"]: item for item in view["rows"]}
    assert rows["EV1"]["announcement"]["fields"]["paid"]["status"] == "资料不足"
    assert rows["EV2"]["announcement"]["fields"]["paid"]["status"] == "value"
    assert rows["EV2"]["announcement"]["fields"]["paid"]["text"] == "999000 元"
    assert "999000" not in json.dumps(rows["EV1"], ensure_ascii=False, default=str)

    # 3) 金额受限的原件：受限，且受限明细不进入结果、缺口出处与下载。
    store, ref = publish("restricted", [_announcement(paid=500_000, paid_currency="CNY", paid_unit="元")])
    store = _announcement_grant(store, omit=("paid",), restricted=True)
    trial, result, view = explain(store, ref)
    status = paid_status(view)
    assert status["status"] == "受限"
    assert status["text"] == "受限"
    assert "500000" not in json.dumps(view, ensure_ascii=False, default=str)
    download = visible_evidence(store, trial, result, row_index=0, operation="download")
    assert download["permitted"] and "500000" not in json.dumps(download, ensure_ascii=False, default=str)

    # 4) 已证 0 元：按原件单位显示。
    store, ref = publish("zero", [_announcement(paid=0, paid_currency="CNY", paid_unit="元")])
    store = _announcement_grant(store)
    trial, result, view = explain(store, ref)
    status = paid_status(view)
    assert status["status"] == "value" and status["value"] == 0
    assert status["text"] == "0 元"

    # 5) 仅撤单位依据：不得写「0 元」，单列原因。
    store, ref = publish("zero-unit", [_announcement(paid=0, paid_currency="CNY", paid_unit="元")])
    store = _announcement_grant(store, omit=("paid_unit",), restricted=True)
    trial, result, view = explain(store, ref)
    status = paid_status(view)
    assert status["status"] != "value" and status["text"] != "0 元"
    assert status["reasons"] and any("单位" in item["reason"] for item in status["reasons"])

    # 6) 公告明确写明未披露：字段凭据定位原句。
    statement = {
        "announcement_ref": ANNOUNCEMENT,
        "coordinate": "第 5 页第 1 段",
        "quoted": "截至本公告日，公司尚未支付回购款项，实付金额未披露",
    }
    store, ref = publish("statement", [_announcement(field_evidence={"paid": statement})])
    store = _announcement_grant(store)
    trial, result, view = explain(store, ref)
    status = paid_status(view)
    assert status["status"] == "本公告未披露"
    assert status["basis"]["coordinate"] == "第 5 页第 1 段"

    # 6b) 原件正文存在该键但不是数值（None、空串）：空键与 None 不能证明未披露。
    for name, raw in (("paid-none", None), ("paid-empty", "")):
        store, ref = publish(name, [
            _announcement(announcement_sections=_sections("预案", "实付金额"), paid=raw),
        ])
        store = _announcement_grant(store)
        trial, result, view = explain(store, ref)
        status = paid_status(view)
        assert status["status"] == "资料不足", (name, status)
        assert status["text"] == "资料不足"
        assert status["reasons"] and any("不是可核对的数值" in item["reason"] for item in status["reasons"])

    # 6c) 键存在但非数值，同时已有字段凭据能定位公告明确表述「未披露」：按明确表述给出未披露。
    for name, raw in (("stated-none", None), ("stated-text", "未披露")):
        store, ref = publish(name, [
            _announcement(paid=raw, field_evidence={"paid": statement}),
        ])
        store = _announcement_grant(store)
        trial, result, view = explain(store, ref)
        status = paid_status(view)
        assert status["status"] == "本公告未披露", (name, status)
        assert status["text"] == "本公告未披露"
        assert status["basis"]["coordinate"] == "第 5 页第 1 段"

    # 7) 周五 15:00 尚不可见的公告不得进入结果、缺口出处或下载。
    store, ref = publish("late", [_announcement(announcement_sections=_sections("预案", "实付金额"))])
    store = _announcement_grant(store)
    trial, result, view = explain(store, ref, day=friday, cutoff=datetime(2024, 1, 26, 15, tzinfo=CN))
    assert not view["rows"]
    assert ANNOUNCEMENT not in json.dumps(view, ensure_ascii=False, default=str)
    assert "18:00" not in json.dumps(view, ensure_ascii=False, default=str)
    download = visible_evidence(store, trial, result, gap_index=0, operation="download")
    assert ANNOUNCEMENT not in json.dumps(download, ensure_ascii=False, default=str)

    # 8) 同股回购覆盖证明：状态仍为已通过，显示实际起止；其他股、类型不符或晚到证明不扩大已证期间。
    coverage = [
        dict(code="A.SH", kind="buyback", start="2024-01-02", end="2024-01-29", coordinate="cov-1",
             available_at="2024-01-29T09:00:00+08:00", source_ref="回购覆盖证明"),
        dict(code="B.SH", kind="buyback", start="2023-01-01", end="2024-12-31", coordinate="cov-other",
             available_at="2024-01-29T09:00:00+08:00", source_ref="他股覆盖证明"),
        dict(code="A.SH", kind="unlock", start="2023-01-01", end="2024-12-31", coordinate="cov-kind",
             available_at="2024-01-29T09:00:00+08:00", source_ref="解禁覆盖证明"),
        dict(code="A.SH", kind="buyback", start="2023-01-01", end="2024-12-31", coordinate="cov-late",
             available_at="2024-01-29T18:00:00+08:00", source_ref="晚到覆盖证明"),
    ]
    store, ref = publish("coverage", [_announcement(announcement_sections=_sections("预案", "实付金额"))], coverage)
    store = _announcement_grant(store)
    trial, result, view = explain(store, ref)
    row, = view["rows"]
    assert row["value"] == "已通过"
    proven = row["announcement"]["coverage"]
    assert proven["status"] == "known"
    assert (proven["start"], proven["end"]) == ("2024-01-02", "2024-01-29")
    assert "他股覆盖证明" not in json.dumps(proven, ensure_ascii=False)
    assert "解禁覆盖证明" not in json.dumps(proven, ensure_ascii=False)
    assert "晚到覆盖证明" not in json.dumps(proven, ensure_ascii=False)

    # 8b) 只覆盖到周五的证明：partial，未证区间列到观察日；两段证明不给出连续起止。
    partial = [
        dict(code="A.SH", kind="buyback", start="2024-01-02", end="2024-01-26", coordinate="cov-partial",
             available_at="2024-01-26T18:00:00+08:00", source_ref="部分覆盖证明"),
    ]
    store, ref = publish("partial", [_announcement(announcement_sections=_sections("预案", "实付金额"))], partial)
    store = _announcement_grant(store)
    trial, result, view = explain(store, ref)
    proven = view["rows"][0]["announcement"]["coverage"]
    assert proven["status"] == "partial"
    assert (proven["start"], proven["end"]) == ("2024-01-02", "2024-01-26")
    assert proven["uncovered"] == [{"from": "2024-01-27", "to": "2024-01-29"}]
    split = [
        *partial,
        dict(code="A.SH", kind="buyback", start="2024-01-29", end="2024-01-29", coordinate="cov-split",
             available_at="2024-01-29T09:00:00+08:00", source_ref="补段覆盖证明"),
    ]
    store, ref = publish("split", [_announcement(announcement_sections=_sections("预案", "实付金额"))], split)
    store = _announcement_grant(store)
    trial, result, view = explain(store, ref)
    proven = view["rows"][0]["announcement"]["coverage"]
    assert proven["status"] == "partial"
    assert (proven["start"], proven["end"]) == (None, None)
    assert proven["intervals"] == [
        {"start": "2024-01-02", "end": "2024-01-26"}, {"start": "2024-01-29", "end": "2024-01-29"},
    ]
    assert proven["uncovered"] == [{"from": "2024-01-27", "to": "2024-01-28"}]

    # 9) 缺覆盖证明时只提示范围未知。
    store, ref = publish("no-coverage", [_announcement(announcement_sections=_sections("预案", "实付金额"))])
    store = _announcement_grant(store)
    trial, result, view = explain(store, ref)
    assert view["rows"][0]["announcement"]["coverage"]["status"] == "unknown"
    assert view["rows"][0]["announcement"]["coverage"]["reason"] == "资料覆盖范围未知"

    # 10) 正式页面在预案行旁读回同一说明。
    from test_factor_workbench import choose_factor, open_factors, run_trial

    store, ref = publish("page", [_announcement(announcement_sections=_sections("预案", "实付金额"))])
    store = _announcement_grant(store)
    page = open_factors(monkeypatch, tmp_path)
    monkeypatch.setenv("HETU_DATA_ROOT", str(store.root))
    choose_factor(page, "buyback_plan")
    page.selectbox(key="factor_source_buyback_plan").set_value(ref.snapshot_id).run()
    page.text_input(key="factor_subjects_buyback_plan").set_value("A.SH")
    page.date_input(key="factor_date_buyback_plan").set_value(monday).run()
    run_trial(page)
    assert not page.exception
    shown = " ".join(item.value for item in page.caption)
    assert "本公告未披露" in shown and "资料覆盖范围未知" in shown and FRIDAY_18[:10] in shown
    print("实付金额与覆盖期间在预案行旁读回", shown)


def test_plan_disclosure_on_factor_page(tmp_path, monkeypatch):
    """正式表单从公告完整代码进入，在预案行旁读回实付、出处与覆盖。"""
    from datetime import date, datetime, time

    from factor_cases import local_fact_source
    from hetu_quant.factors.core import CN

    friday = date(2024, 1, 26)
    now = datetime(2024, 1, 29, 16, tzinfo=CN)
    monkeypatch.setattr(factor_page, "workbench_now", lambda: now)

    def publish(name, events, coverage=()):
        tables = {"calendar": ANNOUNCEMENT_CALENDAR, "events": list(events)}
        if coverage:
            tables["event_coverage"] = list(coverage)
        store, ref = local_fact_source(tmp_path / name, tables)
        return _announcement_grant(store), ref

    def open_plan(store):
        page = open_factors(monkeypatch, tmp_path)
        monkeypatch.setenv("HETU_DATA_ROOT", str(store.root))
        choose_factor(page, "buyback_plan")
        page.text_input(key="factor_subjects_buyback_plan").set_value("A.SH").run()
        return page

    def shown(page):
        return " ".join(item.value for item in page.caption) + " " + " ".join(
            str(value) for table in page.dataframe for value in table.value.to_numpy().ravel()
        )

    # 1) 只有一份周五 18:00 公告：完整代码可确认，且行旁读回状态、时间、出处、实付与覆盖。
    store, ref = publish("complete", [_announcement(announcement_sections=_sections("预案", "实付金额"))])
    page = open_plan(store)
    assert "未找到可核对的对象" not in shown(page)
    run_trial(page)
    assert not page.exception
    text = shown(page)
    assert "已通过" in text
    assert f"公告时间 {FRIDAY_18}" in text and "获准出处 回购原公告" in text
    assert "实付金额 · 本公告未披露" in text
    assert "资料覆盖范围未知" in text
    print("完整公告在预案行旁", text)

    # 2) 金额字段受限、获准且为 0、只有局部摘录分别显示受限、有单位的 0、资料不足。
    restricted, restricted_ref = publish(
        "restricted", [_announcement(paid=500_000, paid_currency="CNY", paid_unit="元")],
    )
    restricted = _announcement_grant(restricted, omit=("paid",), restricted=True)
    page = open_plan(restricted)
    run_trial(page)
    text = shown(page)
    assert "实付金额 · 受限" in text and "500000" not in text
    zero, zero_ref = publish("zero", [_announcement(paid=0, paid_currency="CNY", paid_unit="元")])
    page = open_plan(zero)
    run_trial(page)
    assert "实付金额 · 0 元" in shown(page)
    excerpt, excerpt_ref = publish("excerpt", [
        _announcement(announcement_sections=_sections("预案")),
        _announcement(event_id="EV2", coordinate="EV2-original", state="实施中", paid=999_000,
                      paid_currency="CNY", paid_unit="元"),
    ])
    page = open_plan(excerpt)
    run_trial(page)
    text = shown(page)
    assert "实付金额 · 资料不足" in text and "999000" not in text.split("实付金额 · 资料不足")[0]

    # 3) 撤单位依据：不得写「0 元」。
    zero_unit, _ = publish("zero-unit", [_announcement(paid=0, paid_currency="CNY", paid_unit="元")])
    zero_unit = _announcement_grant(zero_unit, omit=("paid_unit",), restricted=True)
    page = open_plan(zero_unit)
    run_trial(page)
    text = shown(page)
    assert "实付金额 · 0 元" not in text and "单位" in text

    # 4) 补入同股同类覆盖证明：显示实际起止，预案状态相同。
    coverage = [dict(code="A.SH", kind="buyback", start="2024-01-02", end="2024-01-29", coordinate="cov-1",
                     available_at="2024-01-29T09:00:00+08:00", source_ref="回购覆盖证明")]
    covered, _ = publish(
        "covered", [_announcement(announcement_sections=_sections("预案", "实付金额"))], coverage,
    )
    page = open_plan(covered)
    run_trial(page)
    text = shown(page)
    assert "已通过" in text and "覆盖期间 2024-01-02 至 2024-01-29" in text

    # 5) 手选周五 15:00：无独立身份依据时无法确认，晚间公告不得进入结果或缺口。
    store, ref = publish("late", [_announcement(announcement_sections=_sections("预案", "实付金额"))])
    page = open_plan(store)
    page.time_input(key="factor_cutoff_buyback_plan").set_value(time(15)).run()
    page.date_input(key="factor_date_buyback_plan").set_value(friday).run()
    assert "未找到可核对的对象" in shown(page)
    assert not [button for button in page.button if button.label in ("计算因子", "复算示例") and not button.disabled]
    assert not page.session_state["factor_attempts"]

    # 6) 有独立早期身份凭据：显式试算同样不能带出晚间公告；周一旧尝试仍按原截止回看。
    store, ref = publish("late-with-name", [_announcement(announcement_sections=_sections("预案", "实付金额"))])
    from backtest_cases import build_case_store
    from test_factor_workbench_review import _library

    names_store, names_ref = build_case_store(tmp_path / "names", dict(
        csvs={"securities": "code,name,ipo_date,out_date,status\nA.SH,样本名称,2020-01-01,,1\n"},
        table_products={"securities": ("local_names", "catalog")},
        root_config=True,
        permissions={"securities": {"allowed_uses": ["factor_calculation"]}},
        obtained_at="2024-01-02T09:00:00+08:00",
    ))
    library = _library(store, (store, ref), (names_store, names_ref))
    page = open_factors(monkeypatch, tmp_path)
    monkeypatch.setenv("HETU_DATA_ROOT", str(store.root))
    choose_factor(page, "buyback_plan")
    page.selectbox(key="factor_source_buyback_plan").set_value(library.library_id).run()
    page.text_input(key="factor_subjects_buyback_plan").set_value("A.SH").run()
    run_trial(page)
    old_text = shown(page)
    assert "已通过" in old_text
    page.time_input(key="factor_cutoff_buyback_plan").set_value(time(15)).run()
    page.date_input(key="factor_date_buyback_plan").set_value(friday).run()
    assert "未找到可核对的对象" not in shown(page)
    run_trial(page)
    fresh = shown(page)
    assert "已通过" not in fresh and "18:00" not in fresh
    assert page.session_state["factor_attempts"]
    page.selectbox(key="factor_archived_attempt").set_value(
        next(iter(page.session_state["factor_attempts"]))
    ).run()
    archive_text = shown(page)
    assert "已通过" in archive_text and FRIDAY_18 in archive_text


def _grant(store, *, omit=()):
    path = store.root / "data-products.json"
    config = json.loads(path.read_text())
    permission = config["products"]["factor_input"]["permission"]
    permission["allow_export"] = True
    if omit:
        permission["allowed_fields"] = sorted({
            "kind", "event_id", "paid", "currency", "plan_amount_upper",
            "plan_amount", "plan_amount_basis", "price_cap", "price_unit",
        } - set(omit))
    else:
        permission.pop("allowed_fields", None)
    path.write_text(json.dumps(config))
    return DataStore(store.root)


def _plan(path, *, fixed=False, missing_upper=False, upper=1_000_000, paid=True,
          announcement=None, group=False, fixed_with_upper=False):
    _, document, request = example_query("buyback_progress", params={"event_id": "EV1"})
    event = document["tables"]["events"][0]
    event.update(code="A.SH", source_ref="回购原公告", plan_amount=500_000, plan_amount_upper=upper)
    if announcement:
        event["announcement_ref"] = announcement
    if (fixed and not fixed_with_upper) or missing_upper:
        del event["plan_amount_upper"]
    if not paid:
        del event["paid"]
    if fixed:
        event["plan_amount_basis"] = "fixed"
    if group:
        document["tables"]["memberships"] = [
            dict(code="POOL", member="A.SH", valid_from="2024-01-01",
                 available_at="2024-01-01T08:00:00+08:00", source_ref="合成成员公告")
        ]
    store, ref = local_fact_source(path, document["tables"])
    return store, ref, replace(request, subjects=("A.SH",))


def _progress(result, denominator, basis):
    assert not result.gaps
    row, = result.rows
    assert row["subject"] == "A.SH"
    assert row["value"] == (0.2 if denominator == 1_000_000 else 0.4)
    parts = row["components"]
    assert (parts["event_id"], parts["published_at"], parts["currency"]) == (
        "EV1", "2024-01-01T08:00:00+08:00", "CNY",
    )
    assert (parts["paid"], parts["plan_amount"], parts["basis"]) == (200_000, denominator, basis)
    assert row["inputs"][0]["source_ref"] == "回购原公告"
    return row


@pytest.mark.parametrize("scenario", ["upper-denied", "fixed", "unused-fixed", "missing-upper", "paid-denied"])
def test_buyback_uses_the_proven_denominator_and_permitted_paid_amount(tmp_path, scenario):
    store, ref, request = _plan(tmp_path, fixed=scenario == "fixed", missing_upper=scenario == "missing-upper")
    omit = {
        "upper-denied": ("plan_amount_upper",), "fixed": ("plan_amount_upper",),
        "unused-fixed": ("plan_amount",), "missing-upper": (), "paid-denied": ("paid",),
    }[scenario]
    store = _grant(store, omit=omit)
    trial = build_trial(ref, request)
    preview = preview_inputs(store, trial)
    result = compute_factor(store, ref, request)
    assert preview.can_submit
    expected_gap = {
        "upper-denied": ("plan_amount_upper", "denied", "补证字段未获准"),
        "missing-upper": ("plan_amount_upper", "missing", "缺"),
        "paid-denied": ("paid", "denied", "补证字段未获准"),
    }.get(scenario)
    if expected_gap:
        field, state, reason = expected_gap
        gap = next(gap for gap in result.gaps if gap["field"] == field)
        assert not result.rows
        assert (gap["subject"], gap["event"], gap["period"]) == ("A.SH", "EV1", "2024-01-01T08:00:00+08:00")
        assert reason in gap["reason"]
        assert field not in gap["evidence"][0]
        check = next(item for item in preview.checks if item["field"] == field and item["state"] == state)
        assert (check["subject"], check["product"]) == ("A.SH", "factor_input")
        assert reason in check["reason"]
        print(scenario, {"preview": check, "production": gap})
    else:
        expected = (500_000, "plan_amount") if scenario == "fixed" else (1_000_000, "plan_amount_upper")
        row = _progress(result, *expected)
        assert not [item for item in preview.checks if item["state"] == "denied"]
        print(scenario, row["value"], row["components"])


def test_buyback_workbench_reopens_and_exports_only_permitted_progress(tmp_path, monkeypatch):
    store, ref, request = _plan(tmp_path / "source")
    _grant(store)
    page = open_factors(monkeypatch, tmp_path)
    monkeypatch.setenv("HETU_DATA_ROOT", str(store.root))
    choose_factor(page, "buyback_progress")
    page.selectbox(key="factor_source_buyback_progress").set_value(ref.snapshot_id).run()
    page.text_input(key="factor_subjects_buyback_progress").set_value("A.SH")
    page.date_input(key="factor_date_buyback_progress").set_value(request.trade_date).run()
    run_trial(page)
    assert not page.exception
    assert page.dataframe[0].value["读数"].tolist() == [0.2]
    attempt = next(iter(page.session_state["factor_attempts"].values()))
    original = _progress(attempt.result, 1_000_000, "plan_amount_upper")
    assert "price_cap" not in original["inputs"][0]
    legacy_inputs = read_facts(
        DataStore(store.root), ref, get_factor("buyback_progress"), attempt.trial.request
    ).records("events", "A.SH")
    assert legacy_inputs[0]["price_cap"] == 1250

    calls = []
    compute = factor_page.compute_factor

    def track(*args, **kwargs):
        calls.append("compute")
        return compute(*args, **kwargs)

    downloads = []
    download = factor_navigation.st.download_button

    def capture(label, data, *args, **kwargs):
        if label == "下载该项获准证据":
            downloads.append(json.loads(data()))
        return download(label, data, *args, **kwargs)

    monkeypatch.setattr(factor_page, "compute_factor", track)
    monkeypatch.setattr(factor_navigation.st, "download_button", capture)
    current = _grant(store, omit=("price_cap",))
    current_row = _progress(compute_factor(current, ref, request), 1_000_000, "plan_amount_upper")
    assert "price_cap" not in current_row["inputs"][0]
    page.run()
    assert page.dataframe[0].value["读数"].tolist() == [0.2]
    page.button(key="factor_evidence_row_0").click().run()
    assert not page.exception
    assert downloads
    assert downloads[-1]["value"] == 0.2
    assert downloads[-1]["inputs"][0]["source_ref"] == "回购原公告"
    assert "price_cap" not in json.dumps(downloads[-1])
    assert all("price_cap" not in item.value for item in page.json)
    assert not calls
    legacy = replace(attempt.result, rows=[dict(
        original, inputs=legacy_inputs,
        components={key: value for key, value in original["components"].items() if key != "currency"},
    )])
    old_download = visible_evidence(current, attempt.trial, legacy, row_index=0, operation="download")
    assert old_download["permitted"] and old_download["item"]["value"] == 0.2
    assert old_download["item"]["inputs"][0]["currency"] == "CNY"
    assert "price_cap" not in json.dumps(old_download)
    assert legacy.rows[0]["inputs"][0]["price_cap"] == 1250
    print("grant narrowed: 20% new + original, no formula restart, exported", downloads[-1])

    page.button(key="factor_return_to_draft").click().run()
    _grant(store, omit=("paid",))
    page.run()
    assert any("paid 补证字段未获准" in item.value for item in page.markdown)
    assert not calls
    run_trial(page)
    assert not page.exception
    assert calls == ["compute"]
    assert any("paid 补证字段未获准" in frame.value.get("reason", []).tolist()
               for frame in page.dataframe if "reason" in frame.value)
    print("paid grant narrowed: preflight and explicit page run denied")


def test_buyback_complete_original_is_not_hidden_by_a_cropped_asset(tmp_path):
    cropped, a, request = _plan(tmp_path / "cropped")
    full, b, _ = _plan(tmp_path / "full", group=True)
    cropped, full = _grant(cropped, omit=("plan_amount_upper",)), _grant(full)
    completed = []
    for assets in (((cropped, a), (full, b)), ((full, b), (cropped, a))):
        library = _library(cropped, *assets)
        trial = build_trial(library, request)
        preview = preview_inputs(cropped, trial)
        assert not [item for item in preview.checks if item["state"] == "denied"]
        result = compute_factor(cropped, library, request)
        report = visible_evidence(cropped, trial, result, row_index=0, operation="download")
        assert report["permitted"]
        row = report["item"]
        assert row["value"] == 0.2
        assert [(proof["snapshot_id"], proof["plan_amount_upper"]) for proof in row["inputs"]] == [
            (b.snapshot_id, 1_000_000),
        ]
        completed.append((trial, result))
    _revoke(cropped, "factor_input")
    for trial, result in completed:
        row, = visible_evidence(DataStore(cropped.root), trial, result)["rows"]
        assert row["value"] == 0.2
    print("two asset orders: 20%, complete proof only", b.snapshot_id, "still 20% when unused asset revoked")


def test_weighted_score_uses_same_authorized_buyback_proof(tmp_path):
    cropped, a, request = _plan(tmp_path / "cropped")
    full, b, _ = _plan(tmp_path / "full", group=True)
    cropped, full = _grant(cropped, omit=("plan_amount_upper",)), _grant(full)
    library = _library(cropped, (cropped, a), (full, b))
    trial = build_trial(library, replace(
        request, factor_id="weighted_factor_score",
        parameters={"components": {"buyback_progress": {"weight": 1, "direction": 1}}},
    ))
    result = compute_factor(cropped, library, trial.request)
    row, = result.rows
    assert row["components"]["components"]["buyback_progress"]["raw"] == 0.2
    event, = [item for item in row["inputs"] if item.get("kind") == "buyback"]
    assert (event["snapshot_id"], event["plan_amount_upper"]) == (b.snapshot_id, 1_000_000)
    assert "price_cap" not in event
    _grant(full, omit=("price_cap",))
    old, = visible_evidence(DataStore(cropped.root), trial, result)["rows"]
    assert old["components"]["components"]["buyback_progress"]["raw"] == 0.2
    print("weighted component: 20% from complete permitted proof; old score independent of price_cap")


def test_buyback_two_permitted_originals_cannot_overwrite_a_real_ceiling_conflict(tmp_path):
    first, a, request = _plan(tmp_path / "one-million")
    second, b, _ = _plan(tmp_path / "two-million", upper=2_000_000)
    for assets in (((first, a), (second, b)), ((second, b), (first, a))):
        library = _library(first, *assets)
        result = compute_factor(first, library, request)
        assert not result.rows
        gap, = result.gaps
        assert (gap["subject"], gap["event"], gap["field"]) == ("A.SH", "EV1", "plan_amount_upper")
        assert {(item["snapshot_id"], item["value"]) for item in gap["evidence"]} == {
            (a.snapshot_id, 1_000_000), (b.snapshot_id, 2_000_000),
        }
    print("two asset orders: genuine 1,000,000 vs 2,000,000 ceiling conflict preserved")


@pytest.mark.parametrize(("same_announcement", "type_revoked"), [(True, False), (False, False), (True, True)],
                         ids=["same-announcement", "same-local-id-only", "same-announcement-type-revoked"])
def test_buyback_split_registration_requires_and_retains_shared_original(tmp_path, same_announcement, type_revoked):
    announcement = "https://disclosures.example/notice/issuer-one-buyback"
    first, a, request = _plan(tmp_path / "upper", paid=False, announcement=announcement)
    second, b, _ = _plan(
        tmp_path / "paid", missing_upper=True,
        announcement=announcement if same_announcement else "https://disclosures.example/notice/other-buyback",
    )
    omitted = ("plan_amount_basis",) if type_revoked else ()
    first, second = _grant(first, omit=omitted), _grant(second, omit=omitted)
    completed = []
    for assets in (((first, a), (second, b)), ((second, b), (first, a))):
        library = _library(first, *assets)
        trial = build_trial(library, request)
        result = compute_factor(first, library, request)
        if type_revoked:
            assert not result.rows and any(gap["field"] == "plan_amount_basis" for gap in result.gaps)
            assert any(check["field"] == "plan_amount_basis" and check["state"] == "denied"
                       for check in preview_inputs(first, trial).checks)
            print("split registration plan type revoked", result.gaps[0]["reason"])
            continue
        if not same_announcement:
            assert not result.rows
            gap, = result.gaps
            assert (gap["subject"], gap["event"], gap["field"]) == ("A.SH", "EV1", "event_identity")
            assert {item["snapshot_id"] for item in gap["evidence"]} == {a.snapshot_id, b.snapshot_id}
            continue
        report = visible_evidence(first, trial, result, row_index=0, operation="download")
        assert report["permitted"] and report["item"]["value"] == 0.2
        inputs = {proof["snapshot_id"]: proof for proof in report["item"]["inputs"]}
        assert set(inputs) == {a.snapshot_id, b.snapshot_id}
        assert (inputs[a.snapshot_id]["plan_amount_upper"], inputs[b.snapshot_id]["paid"]) == (1_000_000, 200_000)
        completed.append((trial, result))
    if same_announcement and not type_revoked:
        _revoke(second, "factor_input")
        for trial, result in completed:
            assert not visible_evidence(DataStore(first.root), trial, result)["rows"]
            assert not compute_factor(DataStore(first.root), trial.source, request).rows
    if not type_revoked:
        print("split registration:", "20%, both proofs required" if same_announcement else "same ID insufficient")


def test_buyback_revoked_plan_type_does_not_change_denominator(tmp_path, monkeypatch):
    store, ref, request = _plan(tmp_path / "source", fixed=True, fixed_with_upper=True)
    page = open_factors(monkeypatch, tmp_path)
    monkeypatch.setenv("HETU_DATA_ROOT", str(store.root))
    choose_factor(page, "buyback_progress")
    page.selectbox(key="factor_source_buyback_progress").set_value(ref.snapshot_id).run()
    page.text_input(key="factor_subjects_buyback_progress").set_value("A.SH")
    page.date_input(key="factor_date_buyback_progress").set_value(request.trade_date).run()
    run_trial(page)
    assert page.dataframe[0].value["读数"].tolist() == [0.4]
    original = next(iter(page.session_state["factor_attempts"].values()))
    current = _grant(store, omit=("plan_amount_basis",))
    result = compute_factor(current, ref, request)
    print("方案类型撤权后", [row["value"] for row in result.rows], result.gaps)
    assert not result.rows
    assert any(gap["field"] == "plan_amount_basis" and "未获准" in gap["reason"] for gap in result.gaps)
    assert "fixed" not in json.dumps(result.gaps, ensure_ascii=False)
    page.run()
    assert not visible_evidence(current, original.trial, original.result)["rows"]
    assert any("plan_amount_basis 补证字段未获准" in item.value for item in page.markdown)
    run_trial(page)
    assert any("plan_amount_basis" in frame.value.get("field", []).tolist()
               for frame in page.dataframe if "field" in frame.value)
    assert any("受限" in heading.value for heading in page.subheader)
    _grant(store)
    page.run()
    run_trial(page)
    assert page.dataframe[0].value["读数"].tolist() == [0.4]
    print("许可恢复后", page.dataframe[0].value["读数"].tolist())


@pytest.mark.parametrize("reverse", [False, True])
@pytest.mark.parametrize("fixed_with_upper", [True, False], ids=["with-upper", "fixed-only"])
def test_buyback_payment_cannot_supply_permission_for_plan_terms(tmp_path, reverse, fixed_with_upper):
    announcement = "https://disclosures.example/notice/issuer-one-buyback"
    terms, terms_ref, request = _plan(
        tmp_path / "terms", fixed=True, fixed_with_upper=fixed_with_upper, paid=False, announcement=announcement,
    )
    _, document, _ = example_query("buyback_progress")
    payment = dict(document["tables"]["events"][0], announcement_ref=announcement, code="A.SH")
    payment = {field: payment[field] for field in (
        "code", "event_id", "kind", "available_at", "paid", "currency", "announcement_ref",
    )}
    payer, payer_ref = local_fact_source(tmp_path / "payment", {"events": [payment]})
    terms, payer = _grant(terms), _grant(payer)
    assets = [(terms, terms_ref), (payer, payer_ref)]
    library = _library(terms, *(reversed(assets) if reverse else assets))
    trial = build_trial(library, request)
    initial = compute_factor(terms, library, request)
    row, = initial.rows
    assert row["value"] == 0.4
    assert next(item for item in row["inputs"] if "plan_amount_basis" in item)["snapshot_id"] == terms_ref.snapshot_id
    current = _grant(terms, omit=("plan_amount_basis",))
    checks = preview_inputs(current, trial).checks
    denied = compute_factor(current, library, request)
    print("条款撤权", reverse, [item["value"] for item in denied.rows], denied.gaps)
    assert not denied.rows
    gap, = denied.gaps
    assert (gap["field"], gap["event"]) == ("plan_amount_basis", "EV1")
    assert gap["evidence"][0]["snapshot_id"] == terms_ref.snapshot_id
    assert "plan_amount_basis" not in gap["evidence"][0]
    assert any(check["field"] == "plan_amount_basis" and check["state"] == "denied"
               and check["source"] == terms_ref.snapshot_id for check in checks)
    assert not visible_evidence(current, trial, initial)["rows"]
    restored = _grant(terms)
    assert compute_factor(restored, library, request).rows[0]["value"] == 0.4
    assert visible_evidence(restored, trial, initial)["rows"][0]["value"] == 0.4
    print("条款许可恢复", reverse, 0.4)


def _buyback_coverage_release(path, *, split=False):
    owner, notice = local_fact_source(path / "notice", {
        "calendar": ANNOUNCEMENT_CALENDAR, "events": [_announcement()],
    })
    owner = _announcement_grant(owner)
    coverage = [
        dict(code="A.SH", kind="buyback", start="2024-01-02", end="2024-01-26", coordinate="cov-private",
             available_at=FRIDAY_18, source_ref="回购独立覆盖原件"),
    ]
    if split:
        coverage.append(dict(
            code="A.SH", kind="buyback", start="2024-01-29", end="2024-01-29", coordinate="cov-second",
            available_at="2024-01-29T09:00:00+08:00", source_ref="回购第二段覆盖原件",
        ))
    covered, proof = local_fact_source(path / "coverage", {"event_coverage": coverage})
    library = _library(owner, (owner, notice), (covered, proof))
    return owner, library, covered, proof


@pytest.mark.parametrize("split", [False, True])
def test_coverage_view_and_download_follow_its_own_member_grant(tmp_path, monkeypatch, split):
    from datetime import datetime

    from hetu_quant.factors.core import CN

    owner, library, covered, proof = _buyback_coverage_release(tmp_path, split=split)
    monkeypatch.setattr(factor_page, "workbench_now", lambda: datetime(2024, 1, 29, 16, tzinfo=CN))
    page = open_factors(monkeypatch, tmp_path)
    monkeypatch.setenv("HETU_DATA_ROOT", str(owner.root))
    choose_factor(page, "buyback_plan")
    page.selectbox(key="factor_source_buyback_plan").set_value(library.library_id)
    page.text_input(key="factor_subjects_buyback_plan").set_value("A.SH").run()
    run_trial(page)
    attempt, = page.session_state["factor_attempts"].values()
    assert attempt.result.rows[0]["value"] == "已通过"
    captions = [item.value for item in page.caption]
    assert any("覆盖期间 2024-01-02 至 2024-01-26" in item for item in captions)
    unknown = "2024-01-27 至 2024-01-28" if split else "2024-01-27 至 2024-01-29"
    assert any(unknown in item for item in captions)

    attachments = []
    download = factor_navigation.st.download_button

    def record_download(label, data, *args, **kwargs):
        if label == "下载该项获准证据":
            attachments.append(data())
        return download(label, data, *args, **kwargs)

    monkeypatch.setattr(factor_navigation.st, "download_button", record_download)
    page.button(key="factor_evidence_row_0").click().run()
    assert not page.exception
    assert json.loads(page.json[0].value)["announcement"]["coverage"]["basis"][0]["source_ref"] == "回购独立覆盖原件"
    limited = attachments[-1]
    assert json.loads(limited)["value"] == "已通过"
    assert "回购原公告".encode() in limited
    for restricted in ("2024-01-02", "cov-private", "回购独立覆盖原件", str(covered.root), proof.snapshot_id):
        assert restricted.encode() not in limited
    _announcement_grant(covered)
    page.run()
    allowed = attachments[-1]
    included = json.loads(allowed)["announcement"]["coverage"]
    assert included["intervals"][0] == {"start": "2024-01-02", "end": "2024-01-26"}
    assert included["basis"][0]["snapshot_id"] == proof.snapshot_id
    assert included["basis"][0]["source_root"] == str(covered.root)
    assert included["basis"][0]["coordinate"] == "cov-private"
    assert "回购独立覆盖原件".encode() in allowed
    print("附件字节", len(limited), "→", len(allowed), "覆盖成员", proof.snapshot_id, "未证", included["uncovered"])

    config_path = covered.root / "data-products.json"
    config = json.loads(config_path.read_text())
    export = config["products"]["factor_input"]["permission"]
    for fields in (["start", "end"], ["start", "source_ref"]):
        export["allowed_export_fields"] = fields
        config_path.write_text(json.dumps(config))
        page.run()
        assert json.loads(page.json[0].value)["announcement"]["coverage"] == included
        payload = attachments[-1]
        assert "回购原公告".encode() in payload
        scope = json.loads(payload)["announcement"]["coverage"]
        if "end" in fields:
            assert scope["intervals"] == included["intervals"]
        else:
            assert scope["intervals"] == [] and scope["basis"] == []
        for restricted in ("cov-private", "回购独立覆盖原件", str(covered.root), proof.snapshot_id):
            assert restricted.encode() not in payload
        print("覆盖附件白名单", fields, scope)
