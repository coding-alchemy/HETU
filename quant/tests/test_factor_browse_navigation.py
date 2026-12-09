import pytest

from test_factor_workbench import choose_factor, open_factors, run_trial


def test_reference_evidence_roundtrip(monkeypatch, tmp_path):
    """本期与最近可算的证据经真实按钮往返：页眉、下载名与获准字节各归其日与原件。"""
    import json
    from datetime import date

    from factor_cases import WORKBENCH_CODE, WORKBENCH_FRIDAY, WORKBENCH_MONDAY, usability_reference_case
    from hetu_quant.data import DataStore
    from hetu_quant.ui import factor_navigation

    gap_ref, full_ref = usability_reference_case(tmp_path)
    store = DataStore(gap_ref.root)
    thursday, monday = date(2024, 1, 25), date(2024, 1, 29)

    downloads = []
    download_button = factor_navigation.st.download_button

    def capture(label, data, *args, **kwargs):
        if label == "下载该项获准证据":
            downloads.append((kwargs.get("file_name"), json.loads(data)))
        return download_button(label, data, *args, **kwargs)

    monkeypatch.setattr(factor_navigation.st, "download_button", capture)

    def grant_export(allowed):
        config = store.root / "data-products.json"
        document = json.loads(config.read_text())
        for product in ("wb_daily", "wb_calendar", "wb_proofs"):
            document["products"][product]["permission"]["allow_export"] = allowed
        config.write_text(json.dumps(document, ensure_ascii=False))

    grant_export(True)
    page = open_factors(monkeypatch, tmp_path)
    monkeypatch.setenv("HETU_DATA_ROOT", str(store.root))
    choose_factor(page, "price_momentum")
    # 两份同日发布在周一原件上分歧，自动比较要求显式手选来源；先切到补齐发布再切回缺价发布。
    page.selectbox(key="factor_source_price_momentum").set_value(full_ref.snapshot_id).run()
    page.selectbox(key="factor_source_price_momentum").set_value(gap_ref.snapshot_id).run()
    page.text_input(key="factor_subjects_price_momentum").set_value(WORKBENCH_CODE)
    page.number_input(key="factor_param_price_momentum_skip").set_value(0).run()
    page.date_input(key="factor_date_price_momentum").set_value(thursday).run()
    run_trial(page)
    page.date_input(key="factor_date_price_momentum").set_value(monday).run()
    run_trial(page)
    runs = page.session_state["factor_runs"]
    attempts = list(runs.attempts.values())
    assert len(attempts) == 2
    thursday_attempt, monday_attempt = attempts
    assert thursday_attempt.result.rows[0]["value"] == pytest.approx(0.25)

    def captions():
        return [item.value for item in page.caption]

    def detail():
        return "\n".join(section.value for section in page.json)

    # 本期：周一缺价行。
    page.button(key="factor_evidence_gap_0").click().run()
    assert page.sidebar.radio(key="page_nav").value == "数据"
    assert any("本次试算的输入" in item.value for item in page.subheader)
    header = " ".join(captions())
    assert "本期" in header and WORKBENCH_MONDAY in header and "15:00" in header
    assert gap_ref.snapshot_id in header
    current_name, current_item = downloads[-1]
    assert "current" in current_name and WORKBENCH_MONDAY in current_name
    assert current_item["period"] == WORKBENCH_MONDAY
    assert current_item["evidence"][0]["code"] == WORKBENCH_CODE
    assert current_item["evidence"][0]["snapshot_id"] == gap_ref.snapshot_id
    assert "18:00" not in detail()
    page.button(key="factor_return_to_draft").click().run()
    assert page.sidebar.radio(key="page_nav").value == "因子库"

    # 最近可算：周五 10／12 元的两日取价。
    page.button(key="factor_evidence_row_0_reference").click().run()
    assert page.sidebar.radio(key="page_nav").value == "数据"
    header = " ".join(captions())
    assert "最近可算" in header and WORKBENCH_FRIDAY in header
    assert gap_ref.snapshot_id in header
    reference_name, reference_item = downloads[-1]
    assert "reference" in reference_name and WORKBENCH_FRIDAY in reference_name
    assert reference_name != current_name
    assert reference_item["value"] == pytest.approx(0.20)
    prices = {quote["date"]: quote["close"] for quote in reference_item["inputs"] if quote.get("close") is not None}
    assert prices == {"2024-01-25": 10, "2024-01-26": 12}
    page.button(key="factor_return_to_draft").click().run()

    # 撤回下载权：不得取得附件，仍获查看权的内容可见。
    grant_export(False)
    page.run()
    page.button(key="factor_evidence_row_0_reference").click().run()
    assert not downloads[2:]
    assert any("下载" in item.value for item in page.caption) or not any(
        item.label == "下载该项获准证据" for item in page.get("download_button")
    )
    assert "2024-01-26" in detail()
    page.button(key="factor_return_to_draft").click().run()

    # 新发布算出周一 +25% 后，旧尝试仍按原日和原件回看。
    grant_export(True)
    page.selectbox(key="factor_source_price_momentum").set_value(full_ref.snapshot_id).run()
    run_trial(page)
    fresh = list(runs.attempts.values())[-1]
    assert (fresh.trial.trade_date, fresh.result.rows[0]["value"]) == (monday, pytest.approx(0.25))
    page.selectbox(key="factor_archived_attempt").set_value(monday_attempt.id).run()
    page.button(key=f"factor_evidence_gap_0_{monday_attempt.id}").click().run()
    header = " ".join(captions())
    assert "本期" in header and WORKBENCH_MONDAY in header and gap_ref.snapshot_id in header
    archived_name, archived_item = downloads[-1]
    assert archived_item["evidence"][0]["snapshot_id"] == gap_ref.snapshot_id
    assert archived_item["period"] == WORKBENCH_MONDAY
    page.button(key="factor_return_to_draft").click().run()
    page.selectbox(key="factor_archived_attempt").set_value(monday_attempt.id).run()
    page.button(key=f"factor_evidence_row_0_{monday_attempt.id}_reference").click().run()
    header = " ".join(captions())
    assert "最近可算" in header and WORKBENCH_FRIDAY in header
    assert downloads[-1][1]["value"] == pytest.approx(0.20)
    page.button(key="factor_return_to_draft").click().run()
    page.selectbox(key="factor_archived_attempt").set_value(thursday_attempt.id).run()
    page.button(key=f"factor_evidence_row_0_{thursday_attempt.id}").click().run()
    header = " ".join(captions())
    assert "本期" in header and "2024-01-25" in header and gap_ref.snapshot_id in header
    assert downloads[-1][1]["value"] == pytest.approx(0.25)
    print("本期", current_name, "参考", reference_name, "旧尝试", archived_name)


def test_browse_roundtrip_preserves_trial(monkeypatch, tmp_path):
    page = open_factors(monkeypatch, tmp_path)
    page.text_input(key="factor_search").set_value("price_momentum").run()
    page.button(key="factor_load_teaching").click().run()
    page.number_input(key="factor_param_price_momentum_skip").set_value(0).run()
    run_trial(page)
    page.button(key="factor_evidence_row_0").click().run()
    assert page.sidebar.radio(key="page_nav").value == "数据"
    assert any("本次试算的输入" in item.value for item in page.subheader)
    assert any("2024-01-30" in item.value and "2024-01-31" in item.value for item in page.json)
    page.button(key="factor_return_to_draft").click().run()
    assert page.sidebar.radio(key="page_nav").value == "因子库"
    assert page.number_input(key="factor_param_price_momentum_skip").value == 0


@pytest.mark.parametrize("choose_before_browse", [True, False], ids=["factor-first", "data-first"])
def test_published_daily_can_be_brought_into_trial(monkeypatch, tmp_path, choose_before_browse):
    from datetime import date

    from factor_cases import local_volume_source

    store, ref = local_volume_source(tmp_path / "volume", code="A.SH")
    page = open_factors(monkeypatch, tmp_path)
    monkeypatch.setenv("HETU_DATA_ROOT", str(store.root))
    if choose_before_browse:
        choose_factor(page, "traded_amount")
    page.sidebar.radio(key="page_nav").set_value("数据").run()
    page.radio(key="factor_data_mode").set_value("因子输入").run()
    page.selectbox(key="factor_browser_source").set_value("快照 · " + ref.snapshot_id).run()
    page.selectbox(key="factor_browser_table").set_value("daily_bars").run()
    page.text_input(key="factor_browser_codes").set_value("A.SH")
    day = date(2024, 4, 1)
    page.date_input(key="factor_browser_dates").set_value((day, day))
    page.button(key="factor_browser_query_submit").click().run()
    assert not page.exception
    result = next(table.value for table in page.dataframe if "amount_cny" in table.value.columns)
    assert result.amount_cny.tolist() == [15_000_000]
    page.button(key="factor_browser_to_trial").click().run()
    assert page.sidebar.radio(key="page_nav").value == "因子库"
    if not choose_before_browse:
        choose_factor(page, "traded_amount")
    observed = (
        page.selectbox(key="factor_source_traded_amount").value,
        page.text_input(key="factor_subjects_traded_amount").value,
        page.date_input(key="factor_date_traded_amount").value,
    )
    print("带入来源、对象及日期", choose_before_browse, observed)
    assert observed == (ref.snapshot_id, "A.SH", day)
    assert page.selectbox(key="factor_source_traded_amount").value == ref.snapshot_id
    assert not page.session_state["factor_attempts"]
    run_trial(page)
    reading = page.dataframe[0].value.iloc[0]["读数"]
    assert reading == 15_000_000.0
    print("带入后的成交额", choose_before_browse, reading)
    if not choose_before_browse:
        choose_factor(page, "pair_hedge_beta")
        assert page.selectbox(key="factor_source_pair_hedge_beta").value == ref.snapshot_id
        assert page.date_input(key="factor_date_pair_hedge_beta").value == day
        assert page.text_input(key="factor_role_pair_hedge_beta_0").value == "A.SH"
        assert page.text_input(key="factor_role_pair_hedge_beta_1").value == ""
        assert any("第二腿" in error.value for error in page.error)
        assert not any(button.key == "factor_compute" and not button.disabled for button in page.button)
        assert len(page.session_state["factor_attempts"]) == 1
        page.button(key="factor_load_teaching").click().run()
        assert any("离线合成示例" in item.value for item in page.caption)


@pytest.mark.parametrize("entry", ["import", "direct", "teach-other"])
def test_switching_factor_restores_edited_import_date(monkeypatch, tmp_path, entry):
    from datetime import date, time

    from factor_cases import local_volume_source
    from hetu_quant.ui import factor_page
    from test_factor_workbench_review import _browse, _query

    imported, edited = date(2024, 4, 1), date(2024, 1, 10)
    manual_cutoff = time(16)
    store, ref = local_volume_source(tmp_path / "quotes", code="A.SH", amount_by_date={str(edited): 20_000_000})
    submitted = []
    compute = factor_page._compute_trial

    def trace(trial, root):
        result = compute(trial, root)
        submitted.append((trial.source, trial.subjects, trial.trade_date, result.rows[0]["value"]))
        return result

    monkeypatch.setattr(factor_page, "_compute_trial", trace)
    page = open_factors(monkeypatch, tmp_path)
    monkeypatch.setenv("HETU_DATA_ROOT", str(store.root))
    if entry != "direct":
        _browse(page, ref, "daily_bars", day=imported)
        _query(page)
        page.button(key="factor_browser_to_trial").click().run()
    choose_factor(page, "traded_amount")
    expected = []
    if entry == "direct":
        page.selectbox(key="factor_source_traded_amount").set_value(ref.snapshot_id).run()
        page.text_input(key="factor_subjects_traded_amount").set_value("A.SH").run()
    else:
        run_trial(page)
        assert page.dataframe[0].value["读数"].tolist() == [15_000_000]
        expected.append((ref, ("A.SH",), imported, 15_000_000))
    page.date_input(key="factor_date_traded_amount").set_value(edited).run()
    page.time_input(key="factor_cutoff_traded_amount").set_value(manual_cutoff).run()
    run_trial(page)
    assert page.dataframe[0].value["读数"].tolist() == [20_000_000]
    expected.append((ref, ("A.SH",), edited, 20_000_000))
    assert list(page.session_state["factor_attempts"].values())[-1].trial.cutoff.time() == manual_cutoff
    before_switch = list(submitted)
    previous_attempts = tuple(page.session_state["factor_attempts"])
    # 首次切到本会话从未编辑过的因子：立即继承仍适用的手选日期、截止与带入来源。
    choose_factor(page, "price_momentum")
    inherited = (
        page.selectbox(key="factor_source_price_momentum").value,
        page.date_input(key="factor_date_price_momentum").value,
        page.time_input(key="factor_cutoff_price_momentum").value,
    )
    print(entry, "首次切到价格动量的继承条件", inherited)
    assert inherited == (ref.snapshot_id, edited, manual_cutoff)
    assert submitted == before_switch
    assert tuple(page.session_state["factor_attempts"]) == previous_attempts
    choose_factor(page, "up_amount_share")
    if entry == "teach-other":
        page.button(key="factor_load_teaching").click().run()
        assert any("离线合成示例" in item.value for item in page.caption)
    choose_factor(page, "traded_amount")
    draft = (page.selectbox(key="factor_source_traded_amount").value,
             page.text_input(key="factor_subjects_traded_amount").value,
             page.date_input(key="factor_date_traded_amount").value,
             page.time_input(key="factor_cutoff_traded_amount").value)
    print(entry, "切换后草稿", draft, "生产调用增量", len(submitted) - len(before_switch),
          "尝试增量", len(page.session_state["factor_attempts"]) - len(previous_attempts))
    assert submitted == before_switch
    assert tuple(page.session_state["factor_attempts"]) == previous_attempts
    run_trial(page)
    print(entry, "生产请求及读数", submitted)
    assert draft == (ref.snapshot_id, "A.SH", edited, manual_cutoff)
    assert submitted == [*expected, (ref, ("A.SH",), edited, 20_000_000)]
    attempts = list(page.session_state["factor_attempts"].values())
    assert [item.id for item in attempts[:-1]] == list(previous_attempts)
    assert [(item.trial.trade_date, item.result.rows[0]["value"]) for item in attempts] == [
        (day, reading) for _, _, day, reading in submitted
    ]
    _browse(page, ref, "daily_bars", day=imported)
    _query(page)
    page.button(key="factor_browser_to_trial").click().run()
    assert page.date_input(key="factor_date_traded_amount").value == imported
    assert len(submitted) == len(expected) + 1
    run_trial(page)
    assert submitted[-1] == (ref, ("A.SH",), imported, 15_000_000)
    print(entry, "再次带入", submitted[-1])
    if entry == "teach-other":
        choose_factor(page, "up_amount_share")
        # 示例上下文不写入研究草稿：切回先恢复本地草稿，再显式进入示例。
        assert page.selectbox(key="factor_source_up_amount_share").value == ref.snapshot_id
        page.button(key="factor_load_teaching").click().run()
        assert any("离线合成示例" in item.value for item in page.caption)


def test_manual_source_removed_keeps_choice_and_reports_unavailable(monkeypatch, tmp_path):
    """手选来源被撤下后保留原键与日期，就地说明不可用，且不自动换源。"""
    import shutil
    from datetime import date, datetime

    from factor_cases import WORKBENCH_CODE, usability_local_case
    from hetu_quant.factors.core import CN
    from hetu_quant.ui import factor_page

    now = datetime(2024, 1, 29, 16, tzinfo=CN)
    monkeypatch.setattr(factor_page, "workbench_now", lambda: now)
    ref = usability_local_case(tmp_path / "gone", scenario="source_competition")
    page = open_factors(monkeypatch, tmp_path)
    monkeypatch.setenv("HETU_DATA_ROOT", str(ref.root))
    choose_factor(page, "price_momentum")
    page.selectbox(key="factor_source_price_momentum").set_value(ref.snapshot_id).run()
    page.text_input(key="factor_subjects_price_momentum").set_value(WORKBENCH_CODE).run()
    before = page.date_input(key="factor_date_price_momentum").value
    assert before == date(2024, 1, 26)

    shutil.rmtree(ref.root / "snapshots" / ref.snapshot_id)
    page.run()
    assert page.selectbox(key="factor_source_price_momentum").value == ref.snapshot_id
    assert "所选来源当前不可用" in " ".join(item.value for item in page.warning)
    assert page.date_input(key="factor_date_price_momentum").value == before
    assert page.button(key="factor_compute").disabled
    assert not page.session_state["factor_attempts"]

    # 数据页带入一份已撤下的来源：保留带入键并要求重新确认，不自动换源。
    page = open_factors(monkeypatch, tmp_path)
    monkeypatch.setenv("HETU_DATA_ROOT", str(ref.root))
    page.session_state["factor_browse_incoming"] = dict(
        source=ref,
        subjects=(WORKBENCH_CODE,),
        trade_date=date(2024, 1, 26),
        context=dict(table="daily_bars", axis="date", coordinate="2024-01-26",
                     record_key=None, start="2024-01-26", end="2024-01-26"),
    )
    page.run()
    assert page.selectbox(key="factor_source_up_amount_share").value == ref.snapshot_id
    assert "所选来源当前不可用" in " ".join(item.value for item in page.warning)
    assert page.button(key="factor_compute").disabled
    assert not page.session_state["factor_attempts"]


def _draft_captions(page):
    return " ".join(item.value for item in page.caption)


def _draft_attempts(page):
    return list(page.session_state["factor_attempts"].values())


def _draft_computable(page):
    return [button for button in page.button if button.key == "factor_compute" and not button.disabled]


def test_local_draft_resolves_identity_and_preserves_choices(monkeypatch, tmp_path):
    """空白研究草稿按最新获准本地资料定日；三种唯一写法冻结同一代码；反例撤下确认。"""
    from datetime import date, datetime, time

    from factor_cases import (
        WORKBENCH_CODE,
        WORKBENCH_FRIDAY,
        WORKBENCH_MONDAY,
        WORKBENCH_NAME,
        WORKBENCH_OLD_NAME,
        WORKBENCH_OTHER,
        usability_identity_case,
        usability_local_case,
    )
    from hetu_quant.data import DataStore
    from hetu_quant.factors.core import CN
    from hetu_quant.ui import factor_page

    now = datetime(2024, 1, 29, 16, tzinfo=CN)
    monkeypatch.setattr(factor_page, "workbench_now", lambda: now)
    reads = []
    read_range = DataStore.read_range

    def record(self, ref, name, **kwargs):
        reads.append((name, kwargs.get("product_id")))
        return read_range(self, ref, name, **kwargs)

    monkeypatch.setattr(DataStore, "read_range", record)
    subjects_key = "factor_subjects_price_momentum"

    def open_page(root, factor_id="price_momentum"):
        page = open_factors(monkeypatch, tmp_path)
        monkeypatch.setenv("HETU_DATA_ROOT", str(root))
        choose_factor(page, factor_id)
        return page

    ref = usability_local_case(tmp_path / "comp", scenario="source_competition")
    page = open_page(ref.root)

    # 空白研究草稿：对象留空并提示输入，不带教学证券、样例日期或读数。
    assert page.text_input(key=subjects_key).value == ""
    assert "输入证券代码或名称" in _draft_captions(page)
    assert page.date_input(key="factor_date_price_momentum").value is None
    assert page.button(key="factor_compute").disabled
    assert not [error for error in page.error if "请补齐观察日与信息截止" in error.value]
    assert not _draft_attempts(page)

    # 周一名录用于初查。定日回到周五后，仍确认代码，但周一取得的名称尚无凭据。
    page.number_input(key="factor_param_price_momentum_skip").set_value(0)
    page.text_input(key=subjects_key).set_value(WORKBENCH_NAME).run()
    assert f"名称待证 · {WORKBENCH_CODE}" in _draft_captions(page)
    assert WORKBENCH_FRIDAY in _draft_captions(page) and ref.snapshot_id in _draft_captions(page)
    assert not _draft_attempts(page)
    run_trial(page)
    first, = _draft_attempts(page)
    assert first.trial.subjects == (WORKBENCH_CODE,)
    assert first.trial.source == ref
    assert (first.trial.trade_date, first.trial.cutoff) == (
        date(2024, 1, 26), datetime(2024, 1, 26, 15, tzinfo=CN)
    )
    assert first.result.rows[0]["value"] == pytest.approx(0.20)

    # 手选周一：按钮与冻结请求都保留周一，来源仍自动选中甲，主结果报周一缺行。
    page.date_input(key="factor_date_price_momentum").set_value(date(2024, 1, 29)).run()
    assert WORKBENCH_MONDAY in _draft_captions(page) and ref.snapshot_id in _draft_captions(page)
    run_trial(page)
    manual = _draft_attempts(page)[-1]
    assert len(_draft_attempts(page)) == 2
    assert manual.trial.trade_date == date(2024, 1, 29)
    assert manual.trial.source == ref
    assert not manual.result.rows
    assert any(gap["period"] == WORKBENCH_MONDAY for gap in manual.result.gaps)
    assert not [item for item in reads if item[1] == "wb_archive"]

    # 「使用本地最新日期」只恢复自动取日；完整代码与裸代码冻结同一代码与读数。
    page.button(key="factor_latest_date_price_momentum").click().run()
    assert WORKBENCH_FRIDAY in _draft_captions(page)
    before_input = len(_draft_attempts(page))
    for needle in (WORKBENCH_CODE, "000123"):
        page.text_input(key=subjects_key).set_value(needle).run()
        assert f"名称待证 · {WORKBENCH_CODE}" in _draft_captions(page)
        assert len(_draft_attempts(page)) == before_input
        run_trial(page)
        attempt = _draft_attempts(page)[-1]
        before_input += 1
        assert attempt.trial.subjects == (WORKBENCH_CODE,)
        assert attempt.trial.trade_date == date(2024, 1, 26)
        assert attempt.result.rows[0]["value"] == pytest.approx(0.20)

    # 未知与清空：撤下确认，不得沿用旧对象提交。
    page.text_input(key=subjects_key).set_value("未知证券").run()
    assert "未找到可核对的对象" in _draft_captions(page)
    assert not _draft_computable(page)
    assert len(_draft_attempts(page)) == 4
    page.text_input(key=subjects_key).set_value("").run()
    assert "输入证券代码或名称" in _draft_captions(page)
    assert not _draft_computable(page)

    # 批量重复：同一身份的名称与代码须合并或移除后才能提交。
    page.text_input(key=subjects_key).set_value(f"{WORKBENCH_NAME} {WORKBENCH_CODE}").run()
    assert "重复" in _draft_captions(page)
    assert not _draft_computable(page)
    assert len(_draft_attempts(page)) == 4

    # 配对一侧改写保留另一侧。
    choose_factor(page, "pair_hedge_beta")
    page.text_input(key="factor_role_pair_hedge_beta_0").set_value(WORKBENCH_NAME)
    page.text_input(key="factor_role_pair_hedge_beta_1").set_value(WORKBENCH_OTHER).run()
    assert f"{WORKBENCH_NAME} · {WORKBENCH_CODE}" in _draft_captions(page)
    page.text_input(key="factor_role_pair_hedge_beta_0").set_value(WORKBENCH_CODE).run()
    assert page.text_input(key="factor_role_pair_hedge_beta_1").value == WORKBENCH_OTHER
    assert len(_draft_attempts(page)) == 4

    # 改名原件：周一输入新名，定日回到周五时按规范代码确认并显示周五旧名。
    renamed = usability_identity_case(tmp_path / "rename", variant="rename")
    page = open_page(renamed.root)
    page.text_input(key=subjects_key).set_value(WORKBENCH_NAME).run()
    assert f"{WORKBENCH_OLD_NAME} · {WORKBENCH_CODE}" in _draft_captions(page)
    assert WORKBENCH_FRIDAY in _draft_captions(page)
    # 手选周五截止后不能用后来才披露的新名命中。
    page.time_input(key="factor_cutoff_price_momentum").set_value(time(16))
    page.date_input(key="factor_date_price_momentum").set_value(date(2024, 1, 26)).run()
    assert "未找到可核对的对象" in _draft_captions(page)
    assert not _draft_attempts(page)

    # 历史许可只到上周时，仍可在获准期间确认身份。
    history = usability_identity_case(tmp_path / "history", variant="history")
    page = open_page(history.root)
    page.text_input(key=subjects_key).set_value(WORKBENCH_CODE).run()
    assert f"· {WORKBENCH_CODE}" in _draft_captions(page)
    assert "未找到可核对的对象" not in _draft_captions(page)
    assert not _draft_attempts(page)

    # 无本地发布：说明原因并给数据页入口，档案与示例仍可打开。
    page = open_factors(monkeypatch, tmp_path)
    monkeypatch.setenv("HETU_DATA_ROOT", str(tmp_path / "empty"))
    choose_factor(page, "price_momentum")
    assert "当前数据根没有本地已发布输入" in _draft_captions(page)
    assert any(button.key == "factor_open_data_page" for button in page.button)
    assert any("完整档案" in item.label for item in page.expander)
    assert not _draft_computable(page)
    assert not _draft_attempts(page)
