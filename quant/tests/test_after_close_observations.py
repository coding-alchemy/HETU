"""Exercise after-close publications with synthetic local sources."""

import json
from datetime import date

import pytest
from hetu_data.library import publish_library
from hetu_data.store import DataStore as KernelStore

from after_close_cases import JAN, make_after_close_source
from hetu_quant.after_close import generate_after_close, read_after_close
from hetu_quant.data import AccessDenied, DataStore


def _asset(store, ref, *tables):
    return dict(root=str(store.root), snapshot_id=ref.snapshot_id, tables=list(tables))


def test_library_observation_keeps_granted_bars(tmp_path):
    store, granted = make_after_close_source(tmp_path / "granted")
    other, denied = make_after_close_source(
        tmp_path / "denied", daily_allowed_uses=["ranking_historical"], change_close=99,
    )
    allowed = _asset(store, granted, "daily_bars", "calendar", "knowledge_evidence")
    ranking_only = _asset(other, denied, "daily_bars", "knowledge_evidence")
    baseline = publish_library(store, asset_snapshots=[allowed])
    mixed = publish_library(store, asset_snapshots=[ranking_only, allowed])

    first = read_after_close(generate_after_close(store, baseline, trade_date=JAN, output_root=tmp_path / "out"))
    result = read_after_close(generate_after_close(store, mixed, trade_date=JAN, output_root=tmp_path / "out"))

    assert result["actual_cutoff"] == "2024-01-31"
    assert result["coverage"]["count"] == 20
    assert result["observations"] == first["observations"]
    assert next(row for row in result["observations"] if row["code"] == "VOL_01")["close_raw"] == 10
    assert any(gap.get("snapshot_id") == denied.snapshot_id and gap["field"] == "daily_bars"
               and "用途未许可" in gap["reason"] for gap in result["observation_gaps"])


def test_historical_turnover_conflict_blocks_only_turnover_median(tmp_path):
    conflict_date = "2024-01-19"
    store, original = make_after_close_source(tmp_path / "original")
    other, alternate = make_after_close_source(tmp_path / "alternate", amount_change=(conflict_date, 60_000_000))
    source = publish_library(store, asset_snapshots=[
        _asset(store, original, "daily_bars", "calendar"), _asset(other, alternate, "daily_bars"),
    ])

    result = read_after_close(generate_after_close(store, source, trade_date=JAN, output_root=tmp_path / "out"))

    observed = {row["code"]: row for row in result["observations"]}
    assert "amount_median_20d" not in observed["VOL_01"]
    assert observed["VOL_01"]["amount_cny"] == 30_000_000
    assert observed["VOL_01"]["raw_change"] == observed["VOL_01"]["raw_volatility_60d"] == 0.0
    assert observed["VOL_02"]["amount_median_20d"] == 30_000_000
    conflict = next(gap for gap in result["observation_gaps"] if gap.get("code") == "VOL_01"
                    and gap.get("date") == conflict_date and gap.get("field") == "amount_cny")
    assert "冲突" in conflict["reason"]
    assert {item["snapshot_id"] for item in conflict["sources"]} == {original.snapshot_id, alternate.snapshot_id}


@pytest.mark.parametrize("allowed_uses", [["ranking_historical"], None], ids=["ranking-only", "purpose-unproved"])
def test_observation_auxiliary_purpose_does_not_borrow_ranking_permission(tmp_path, monkeypatch, allowed_uses):
    store, daily = make_after_close_source(tmp_path / "daily")
    ancillary, restricted = make_after_close_source(
        tmp_path / "ranking-only",
        auxiliary_uses={"calendar": allowed_uses, "security_status": allowed_uses},
        suspended_code="VOL_20",
    )
    bars = _asset(store, daily, "daily_bars", "knowledge_evidence")
    unlicensed = _asset(ancillary, restricted, "calendar", "security_status")
    allowed = _asset(store, daily, "calendar", "security_status")
    output = tmp_path / "results"
    range_files = KernelStore._range_files

    def assert_readable(self, ref, name, **request):
        assert not (self.root == ancillary.root and name in {"calendar", "security_status"}), (ref, name)
        return range_files(self, ref, name, **request)

    monkeypatch.setattr(KernelStore, "_range_files", assert_readable)

    def publish(*assets):
        group = publish_library(store, asset_snapshots=assets)
        return read_after_close(generate_after_close(store, group, trade_date=JAN, output_root=output))

    free = publish(bars)
    denied = publish(bars, unlicensed)
    restored = publish(bars, unlicensed, allowed)
    assert {result["coverage"]["count"] for result in (free, denied, restored)} == {20}
    assert denied["observations"] == free["observations"]
    assert "VOL_20" not in denied["coverage"]["suspended"]
    assert {(x["field"], x["purpose"]) for x in denied["observation_gaps"]
            if x.get("snapshot_id") == restricted.snapshot_id and x.get("source_root") == str(ancillary.root)} == {
        ("calendar", "daily_archive"), ("security_status", "daily_archive"),
    }
    for field in ("raw_change", "amount_median_20d", "raw_volatility_60d"):
        assert field not in denied["observations"][0]
    assert restored["observations"][0]["close_raw"] == 10
    assert restored["observations"][0]["amount_median_20d"] == 30_000_000
    assert restored["observations"][0]["raw_change"] == 0
    print("calendar-only denial: coverage=20, metrics absent, suspension excluded; allowed: 30000000, 0%")


def test_reopened_close_annotation_requires_the_evidence_products_observation_permission(tmp_path, monkeypatch):
    uses = ["ranking_historical"]
    store, restricted = make_after_close_source(
        tmp_path / "restricted", correction_only=True, rankings=True,
        auxiliary_uses={"knowledge_evidence": uses},
    )
    owner, admitted = make_after_close_source(
        tmp_path / "admitted", correction_only=True, rankings=True,
        auxiliary_uses={"knowledge_evidence": [*uses, "daily_archive"]},
    )
    reads = []
    read_table, range_files = KernelStore.read_table, KernelStore._range_files

    def track_table(self, ref, name):
        if name == "knowledge_evidence":
            reads.append((self.root, ref.snapshot_id, None))
        return read_table(self, ref, name)

    def track_range(self, ref, name, **request):
        if name == "knowledge_evidence":
            reads.append((self.root, ref.snapshot_id, request["product_id"]))
        return range_files(self, ref, name, **request)

    monkeypatch.setattr(KernelStore, "read_table", track_table)
    monkeypatch.setattr(KernelStore, "_range_files", track_range)
    for asset, name in ((
        _asset(store, restricted, "daily_bars", "calendar"), "bare",
    ), (
        _asset(store, restricted, "daily_bars", "calendar", "security_status", "corporate_actions", "boards",
               "memberships", "index_bars", "knowledge_evidence"), "ranking-only",
    ), (
        _asset(owner, admitted, "daily_bars", "calendar", "security_status", "corporate_actions", "boards",
               "memberships", "index_bars", "knowledge_evidence"), "daily_archive",
    )):
        reads.clear()
        source = publish_library(store, asset_snapshots=[asset])
        saved = generate_after_close(store, source, trade_date=JAN, output_root=tmp_path / "publications")
        generation_reads = reads.copy()
        reads.clear()
        result = read_after_close(saved)
        row = next(row for row in result["observations"] if row["code"] == "VOL_01")
        print(f"{name}: {saved.result_id}, close={row['close_raw']}, "
              f"published={row.get('revised_published_at')}, version_note={row.get('version_note')}, "
              f"generation={generation_reads}, reopen={reads}")
        assert row["close_raw"] == 12
        if name == "daily_archive":
            assert row["revised_published_at"] == "2024-02-02T12:00:00+08:00"
            assert generation_reads == reads == [(owner.root, admitted.snapshot_id, "test_bt_knowledge")]
        else:
            assert row.get("revised_published_at") is None
            assert row["version_note"] == "原价公开时点未知"
            assert not generation_reads and not reads
        if name == "ranking-only":
            denied = next(gap for gap in result["observation_gaps"] if gap.get("field") == "knowledge_evidence")
            assert (denied["purpose"], denied["product_id"], denied["snapshot_id"], denied["source_root"]) == (
                "daily_archive", "test_bt_knowledge", restricted.snapshot_id, str(store.root),
            )
            assert "用途未许可" in denied["reason"]
            print(f"permission gap: {denied}")
        if name != "bare":
            assert result["rankings"]["purpose"] == "ranking_historical"
            assert {item["board_kind"] for item in result["rankings"]["boards"]} == {"industry", "theme"}


def _paid_daily(root):
    root.mkdir()
    product = "licensed_daily"
    (root / "data-products.json").write_text(json.dumps({"schema_version": 1, "products": {product: dict(
        fee_class="paid", kind="daily", provider="local_file", requires_codes=True, tables=["daily_bars"],
        provider_timezone="Asia/Shanghai", permission={"status": "verified_free"}, notes="合成日线",
    )}}))
    rights = dict(product_id=product, codes=["A.SH"], start="2024-03-29", end="2024-04-01",
                  markets=["SH"], allowed_operations=["read", "import"], allowed_uses=["daily_archive"],
                  acquire_until="2099-12-31", retained_use=True, approved_scope_ref="synthetic",
                  license_ref="synthetic")
    grant = root / "data-entitlements.json"
    grant.write_text(json.dumps({"grants": [rights]}))
    manifest = root / "original.json"
    manifest.write_text(json.dumps({"mode": "paid", "items": [dict(
        product_id=product, table="daily_bars", files=["bars.csv"], source=dict(
            name="模拟窄范围许可", fee_class="paid", permission_basis="合成测试材料",
            obtained_at="2024-04-01T18:00:00+08:00",
        ),
    )]}))
    path = root / "bars.csv"
    path.write_text("code,date,open_raw,high_raw,low_raw,close_raw,volume_shares,amount_cny\n"
                    "A.SH,2024-03-29,8,8,8,8,100,800\nA.SH,2024-04-01,9,9,9,9,100,900\n")
    owner = DataStore(root)
    ref = owner.import_files(manifest, (path,))
    grant.write_text(json.dumps({"grants": [dict(rights, start="2024-04-01")]}))
    return owner, ref


def test_daily_archive_keeps_free_history_with_single_day_paid_grant(tmp_path, monkeypatch):
    today = date(2024, 4, 1)
    store, free = make_after_close_source(tmp_path / "free", bars_through=today, calendar_through=today)
    owner, paid = _paid_daily(tmp_path / "paid")
    with pytest.raises(AccessDenied, match="period grant"):
        owner.read_range(paid, "daily_bars", codes=("A.SH",), start=date(2024, 3, 29), end=today,
                         columns=("code", "close_raw"))
    assert owner.read_range(
        paid, "daily_bars", codes=("A.SH",), start=today, end=today, columns=("close_raw",),
    ).close_raw.tolist() == [9]

    underlying = KernelStore._range_files
    reads = []

    def observed(self, ref, name, **request):
        if self.root == owner.root and name == "daily_bars":
            reads.append(request)
        return underlying(self, ref, name, **request)

    monkeypatch.setattr(KernelStore, "_range_files", observed)
    group = publish_library(store, asset_snapshots=[
        _asset(store, free, "daily_bars", "calendar"), _asset(owner, paid, "daily_bars"),
    ])
    saved = generate_after_close(store, group, trade_date=today, output_root=tmp_path / "results")
    result = read_after_close(saved)
    assert reads and all(r["start"] == r["end"] == today and tuple(r["codes"]) == ("A.SH",) for r in reads)
    assert result["actual_cutoff"] == str(today)
    assert result["coverage"]["count"] == 21
    rows = {row["code"]: row for row in result["observations"]}
    assert rows["VOL_01"]["amount_median_20d"] == 30_000_000
    assert rows["A.SH"]["close_raw"] == 9
    assert "amount_median_20d" not in rows["A.SH"]
    gap = next(gap for gap in result["observation_gaps"]
               if gap.get("code") == "A.SH" and gap.get("field") == "amount_median_20d")
    assert (gap["start"], gap["end"], gap["input_field"], len(gap["missing_dates"])) == (
        "2024-03-05", "2024-03-29", "amount_cny", 19,
    )
    print(f"mixed source: publication={saved.result_id}, cutoff={today}, coverage=21, "
          "A.SH close=9, 19 missing amount days 2024-03-05 through 2024-03-29")


def test_today_turnover_conflict_reopens_both_originals_in_either_order(tmp_path, monkeypatch):
    from streamlit.testing.v1 import AppTest

    from hetu_quant.models import ResultRef
    from test_web_workflow import APP_PATH, _after_close_app

    store, left = make_after_close_source(tmp_path / "left")
    other, right = make_after_close_source(tmp_path / "right", amount_change=(str(JAN), 60_000_000))
    originals = [_asset(store, left, "daily_bars", "calendar"), _asset(other, right, "daily_bars")]
    conflicts = []
    output = tmp_path / "results"
    for order in (originals, originals[::-1]):
        group = publish_library(store, asset_snapshots=order)
        app = _after_close_app(monkeypatch, store.root, output, trade_date=JAN, snapshot_id=group.library_id)
        saved = ResultRef(app.session_state["after_close_result"], output, "limited")
        result = read_after_close(saved)
        reopened = AppTest.from_file(str(APP_PATH)).run()
        reopened.sidebar.radio[0].set_value("结果与导出").run()
        reopened.selectbox(key="result_select").set_value(saved.result_id).run()
        assert not reopened.exception
        gap_rows = next(table.value for table in reopened.dataframe if "sources" in table.value.columns)
        sources = gap_rows.loc[gap_rows.code.eq("VOL_01") & gap_rows.date.eq(str(JAN))
                               & gap_rows.field.eq("amount_cny"), "sources"].iloc[0]
        assert {(item["value"], item["unit"]) for item in sources} == {
            (30_000_000, "人民币元"), (60_000_000, "人民币元"),
        }
        observed = {row["code"]: row for row in result["observations"]}
        assert (result["coverage"]["count"], observed["VOL_01"]["close_raw"]) == (20, 10)
        assert observed["VOL_01"]["amount_cny"] is None
        assert "amount_median_20d" not in observed["VOL_01"]
        assert observed["VOL_02"]["amount_median_20d"] == 30_000_000
        conflict = next(gap for gap in result["observation_gaps"]
                        if (gap.get("code"), gap.get("date"), gap.get("field")) == ("VOL_01", str(JAN), "amount_cny"))
        assert {(fact["snapshot_id"], fact["value"], fact["unit"]) for fact in conflict["sources"]} == {
            (left.snapshot_id, 30_000_000, "人民币元"), (right.snapshot_id, 60_000_000, "人民币元"),
        }
        assert all(fact["source_root"] and fact["product_id"] and fact["source_ref"] for fact in conflict["sources"])
        print(f"same-day conflict: publication={saved.result_id}, close=10, median withheld, {conflict}")
        conflicts.append(conflict)
    assert conflicts[0] == conflicts[1]
    policy = other.root / "data-products.json"
    narrowed = json.loads(policy.read_bytes())
    narrowed["products"]["test_bt_daily"]["permission"]["allowed_fields"] = ["code", "date", "close_raw"]
    policy.write_text(json.dumps(narrowed))
    reopened.run(timeout=30)
    gap_rows = next(table.value for table in reopened.dataframe if "sources" in table.value.columns)
    sources = gap_rows.loc[gap_rows.code.eq("VOL_01") & gap_rows.date.eq(str(JAN))
                           & gap_rows.field.eq("amount_cny"), "sources"].iloc[0]
    assert [item["value"] for item in sources] == [30_000_000]
    observed = next(table.value for table in reopened.dataframe if "raw_volatility_60d" in table.value.columns)
    assert observed.loc[observed.code.eq("VOL_01"), "close_raw"].iloc[0] == 10
    visible = read_after_close(saved)
    assert not any(asset["root"] == str(other.root) and asset["table"] == "daily_bars" and asset["sources"]
                   for asset in visible["source"]["assets"])
    print(f"{saved.result_id}: only independent amount witness 30000000 remains; close=10")


def test_daily_ref_after_close_observation_keeps_purpose_boundary(tmp_path):
    from datetime import date

    from hetu_data import DataStore
    from hetu_data.daily_read import pin_daily
    from hetu_data.daily_store import initialize_daily, publish_batch
    from streamlit.testing.v1 import AppTest

    from hetu_quant.after_close import generate_after_close, read_after_close

    store = DataStore(tmp_path / "data")
    initialize_daily(store)
    for product, uses in (("calendar", ["daily_archive", "low_volatility_preparation"]),
                          ("bars", ["daily_archive"]), ("denied", ["ranking_historical"])):
        store.config["products"][product] = {"fee_class": "free", "permission": {
            "status": "declared_free", "allowed_uses": uses,
        }}
    (store.root / "data-products.json").write_text(json.dumps(store.config))
    day, following = date(2024, 1, 30), date(2024, 1, 31)
    clock = "2024-01-29T12:00:00+08:00"
    records = [{
        "table": "calendar", "source": "synthetic", "values": {
            "product_id": "calendar", "date": str(point), "available_at": clock, "is_trading_day": True,
        },
    } for point in (day, following)]
    records.extend({
        "table": "daily_bars", "source": "synthetic", "values": {
            "product_id": product, "date": str(day), "code": "A.SH",
            "close_raw": close, "amount_cny": 100, "available_at": "2024-01-30T14:59:00+08:00",
        },
    } for product, close in (("bars", 10), ("denied", 90)))
    publish_batch(store, operation_id="observations", records=records, originals=(), coverage=())
    ref = generate_after_close(store, pin_daily(store), trade_date=day, output_root=tmp_path / "research")
    release = read_after_close(ref)
    assert release["observations"][0]["close_raw"] == 10
    assert release["source"]["kind"] == "daily"
    assert release["source"]["sequence"] == pin_daily(store).sequence
    assert release["target"]["status"] == "ordinary"
    page = AppTest.from_string(
        "from pathlib import Path\nfrom hetu_quant.data import DataStore\n"
        "from hetu_quant.ui.after_close_page import render_after_close_form\n"
        f"render_after_close_form(DataStore(Path({str(store.root)!r})), Path({str(tmp_path / 'web')!r}))"
    ).run()
    page.selectbox(key="after_close_source").set_value("按日数据")
    page.date_input(key="after_close_trade_date").set_value(day)
    page.button(key="after_close_generate").click().run()
    assert not page.exception
    assert any("close_raw" in item.value and item.value.close_raw.tolist() == [10] for item in page.dataframe)


@pytest.mark.parametrize("legacy", [False, True], ids=["current", "legacy"])
def test_daily_ref_after_close_reopens_authorized_turnover_conflict(tmp_path, monkeypatch, legacy):
    from hetu_data.daily_read import pin_daily, read_daily_facts
    from hetu_data.daily_store import initialize_daily, publish_batch
    from streamlit.testing.v1 import AppTest

    from hetu_quant.models import ResultRef
    from test_web_workflow import APP_PATH, _after_close_app

    root = tmp_path / "quotes"
    root.mkdir()
    config_path = root / "data-products.json"
    config = {"products": {name: {
        "fee_class": "free", "permission": {"status": "declared_free", "allowed_uses": ["daily_archive"]},
    } for name in ("left", "right", "late")}}
    right_fields = [
        "code", "date", "close_raw", "amount_cny", "amount_cny_unit", "available_at", "source_ref",
    ]
    right = config["products"]["right"]["permission"]
    right["allowed_fields"] = right_fields
    config_path.write_text(json.dumps(config))
    store = DataStore(root)
    initialize_daily(store)
    def publish_quote(product, reference, amount):
        publish_batch(store, operation_id=reference, originals=(), coverage=(), records=[dict(
            table="daily_bars", source=reference, values=dict(
                product_id=product, code="A.SH", date=str(JAN), close_raw=10, amount_cny=amount,
                available_at=f"{JAN}T14:55:00+08:00", source_ref=reference, amount_cny_unit="元",
            ),
        )])

    publish_quote("left", "original-left", 100)
    publish_quote("right", "original-right", 200)
    fixed = pin_daily(store)
    baseline = read_daily_facts(store, fixed, "daily_bars", codes=("A.SH",), start=JAN, end=JAN,
                                columns=("close_raw", "amount_cny"), purpose="daily_archive")
    assert baseline["gaps"][0]["reason"] == "conflicting_values"
    assert {source["source_ref"] for source in baseline["gaps"][0]["sources"]} == {
        "original-left", "original-right",
    }

    output = tmp_path / "results"
    page = _after_close_app(monkeypatch, root, output, trade_date=JAN, snapshot_id="按日数据")
    saved = ResultRef(page.session_state["after_close_result"], output, "limited")
    publication = output / "results" / saved.result_id / "result.json"
    if legacy:
        prior_format = json.loads(publication.read_bytes())
        witness_fields = {"product_id", "field", "sequence", "ordinal", "source_ref", "code", "day",
                          "published_at", "value", "unit", "currency"}
        for gap in prior_format["observation_gaps"]:
            if "sources" in gap:
                gap["sources"] = [{key: value for key, value in item.items() if key in witness_fields}
                                  for item in gap["sources"]]
        publication.write_text(json.dumps(prior_format))
    original_bytes = publication.read_bytes()
    document = read_after_close(saved)
    observed = document["observations"][0]
    assert observed["close_raw"] == 10 and observed["amount_cny"] is None
    own = [gap for gap in document["observation_gaps"] if gap.get("code") == "A.SH"
           and gap.get("date") == str(JAN) and gap.get("field") == "amount_cny"]
    assert len(own) == 1 and own[0]["reason"] == "conflicting_values"
    assert {(item["source_ref"], item["value"]) for item in own[0]["sources"]} == {
        ("original-left", 100), ("original-right", 200),
    }
    reopened = AppTest.from_file(str(APP_PATH)).run()
    reopened.sidebar.radio[0].set_value("结果与导出").run()
    reopened.selectbox(key="result_select").set_value(saved.result_id).run()

    def displayed_witnesses(close=10):
        assert not reopened.exception and not reopened.error
        assert reopened.selectbox(key="result_select").value == saved.result_id
        frames = [table.value for table in reopened.dataframe]
        observed = next(frame for frame in frames if "close_raw" in frame.columns and "amount_cny" in frame.columns)
        assert observed.close_raw.tolist() == [close]
        assert observed.amount_cny.isna().all() and observed.amount_median_20d.isna().all()
        gaps = next(frame for frame in frames if "sources" in frame.columns)
        turnover = gaps[gaps.field.eq("amount_cny") & gaps.code.eq("A.SH") & gaps.date.eq(str(JAN))]
        assert turnover.reason.tolist() == ["conflicting_values"]
        witnesses = turnover.sources.iloc[0]
        by_product = {item["product_id"]: item for item in witnesses}
        assert len(by_product) == len(witnesses)
        return turnover.iloc[0], by_product

    gap, sources = displayed_witnesses()
    assert {(item["source_ref"], item["value"], item["unit"]) for item in sources.values()} == {
        ("original-left", 100, "元"), ("original-right", 200, "元"),
    }
    right.update(allowed_fields=["code", "date", "close_raw", "amount_cny"])
    config_path.write_text(json.dumps(config))
    reopened.run()
    gap, sources = displayed_witnesses()
    assert sources["left"]["source_ref"] == "original-left"
    assert sources["right"]["value"] == 200
    assert all(sources["right"].get(field) is None for field in ("source_ref", "unit", "published_at"))
    assert isinstance(gap.source_limit, str) and gap.source_limit

    right["allowed_fields"].remove("amount_cny")
    config_path.write_text(json.dumps(config))
    reopened.run()
    gap, sources = displayed_witnesses()
    assert set(sources) == {"left"} and sources["left"]["value"] == 100
    assert isinstance(gap.source_limit, str) and gap.source_limit
    public_gap = next(gap for gap in read_after_close(saved)["observation_gaps"] if gap.get("field") == "amount_cny")
    assert [source["value"] for source in public_gap["sources"]] == [100]

    right.pop("allowed_fields")
    right["allowed_uses"] = ["ranking_historical"]
    config_path.write_text(json.dumps(config))
    reopened.run()
    gap, sources = displayed_witnesses()
    assert set(sources) == {"left"}
    assert isinstance(gap.source_limit, str) and gap.source_limit

    right.update(allowed_uses=["daily_archive"], allowed_fields=right_fields)
    config_path.write_text(json.dumps(config))
    publish_quote("right", "late-right", 300)
    assert pin_daily(store).sequence > fixed.sequence
    reopened.run()
    _, sources = displayed_witnesses()
    assert {(item["source_ref"], item["value"]) for item in sources.values()} == {
        ("original-left", 100), ("original-right", 200),
    }
    left = config["products"]["left"]["permission"]
    right["allowed_fields"] = [field for field in right_fields if field != "close_raw"]
    config_path.write_text(json.dumps(config))
    reopened.run()
    displayed_witnesses()
    assert publication.read_bytes() == original_bytes
    print(f"{saved.result_id} / S={fixed.sequence} / right close denied / page close=10 / frozen bytes unchanged")

    left["allowed_fields"] = right["allowed_fields"]
    config_path.write_text(json.dumps(config))
    publish_quote("late", "late-close-witness", 300)
    reopened.run()
    displayed_witnesses("受限")
    assert any("A.SH" in item.value and "close_raw" in item.value and "受限" in item.value
               for item in reopened.caption)
    assert read_after_close(saved)["observations"][0]["close_raw"] is None
    assert publication.read_bytes() == original_bytes
    print(f"{saved.result_id} / S={fixed.sequence} / both close grants denied / page close=受限 / API close=None "
          f"/ later witness S={pin_daily(store).sequence} / frozen bytes unchanged")

    left.pop("allowed_fields")
    config_path.write_text(json.dumps(config))
    reopened.run()
    displayed_witnesses()
    assert publication.read_bytes() == original_bytes
    assert [path.name for path in publication.parent.parent.iterdir()] == [saved.result_id]
    print(f"{saved.result_id} / S={fixed.sequence} / left close grant restored / page close=10 "
          "/ frozen bytes unchanged")


@pytest.mark.parametrize("legacy", [False, True], ids=["current", "legacy"])
def test_reopening_daily_observation_rechecks_each_frozen_dependency(tmp_path, monkeypatch, legacy):
    from datetime import timedelta

    from hetu_data.daily_read import pin_daily
    from hetu_data.daily_store import initialize_daily, publish_batch
    from streamlit.testing.v1 import AppTest

    from hetu_quant.models import ResultRef
    from test_web_workflow import APP_PATH, _after_close_app

    root = tmp_path / "data"
    root.mkdir()
    policy = root / "data-products.json"
    permissions = {name: {"status": "declared_free", "allowed_uses": ["daily_archive"]}
                   for name in ("calendar", "closed", "history", "previous", "today")}

    def save_permissions(path=policy):
        path.write_text(json.dumps({"products": {name: {"fee_class": "free", "permission": value}
                                                 for name, value in permissions.items()}}))

    save_permissions()
    store = DataStore(root)
    initialize_daily(store)
    days = [JAN - timedelta(days=offset) for offset in range(61, -1, -1)]
    closed, previous = days[-6], days[-2]
    late = f"{JAN}T18:00:00+08:00"
    records = [dict(table="calendar", source="synthetic-calendar", values=dict(
        product_id="closed" if day == closed else "calendar", date=str(day), is_trading_day=day != closed,
    )) for day in days]
    records += [dict(table="daily_bars", source="synthetic-quotes", coordinate=str(day), revision_id="original",
                     values=dict(
        product_id="today" if day == JAN else "previous" if day == previous else "history",
        code="A.SH", date=str(day), close_raw=12 if day == JAN else 10, amount_cny=100,
        available_at=late if day == JAN else f"{day}T15:00:00+08:00",
    )) for day in days if day != closed]
    publish_batch(store, operation_id="observation-history", originals=(), records=records, coverage=())

    output = tmp_path / "research"
    initial = _after_close_app(monkeypatch, root, output, trade_date=JAN, snapshot_id="按日数据")
    saved = ResultRef(initial.session_state["after_close_result"], output, "limited")
    publication = output / "results" / saved.result_id / "result.json"
    if legacy:
        old_format = json.loads(publication.read_bytes())
        old_format.pop("_observation_windows", None)
        for row in old_format["observations"]:
            row.pop("_metric_inputs", None)
        publication.write_text(json.dumps(old_format))
    original = publication.read_bytes()
    page = AppTest.from_file(str(APP_PATH)).run()
    page.sidebar.radio[0].set_value("结果与导出").run()
    page.selectbox(key="result_select").set_value(saved.result_id).run()

    def readback(*restricted):
        assert not page.exception and not page.error
        assert page.selectbox(key="result_select").value == saved.result_id
        observed = next(table.value.iloc[0] for table in page.dataframe if "raw_volatility_60d" in table.value)
        assert observed.close_raw == 12 and observed.amount_cny == 100
        expected = dict(raw_change=pytest.approx(0.2), raw_volatility_60d=pytest.approx(0.2 * (252 / 60) ** 0.5),
                        amount_median_20d=100, revised_published_at=late)
        for field, value in expected.items():
            assert observed[field] == ("受限" if field in restricted else value), field
        for field in restricted:
            assert any("A.SH" in caption.value and field in caption.value for caption in page.caption)
        assert publication.read_bytes() == original
        print(f"{saved.result_id} / {observed[list(expected)].to_dict()} / frozen bytes unchanged")

    readback()
    fields = ["code", "date", "close_raw", "amount_cny", "available_at"]
    for product, revoked, restricted in (
        ("previous", "close_raw", ("raw_change", "raw_volatility_60d")),
        ("history", "close_raw", ("raw_volatility_60d",)),
        ("previous", "amount_cny", ("amount_median_20d",)),
        ("today", "available_at", ("revised_published_at",)),
    ):
        permissions[product]["allowed_fields"] = [field for field in fields if field != revoked]
        save_permissions()
        page.run()
        readback(*restricted)
        del permissions[product]["allowed_fields"]

    permissions["closed"]["allowed_fields"] = ["date"]
    save_permissions()
    page.run()
    readback("raw_volatility_60d", "amount_median_20d")
    del permissions["closed"]["allowed_fields"]
    save_permissions()
    page.run()
    readback()
    if not legacy:
        # Keep the original and revised releases independently authorizable.
        revised_root = tmp_path / "revision-data"
        revised_root.mkdir()
        revised_policy = revised_root / "data-products.json"
        save_permissions(revised_policy)
        revised_store = DataStore(revised_root)
        initialize_daily(revised_store)
        publish_batch(revised_store, operation_id="observation-history", originals=(), records=records, coverage=())
        later = f"{JAN}T19:00:00+08:00"
        correction = dict(records[-1], revision_id="correction", supersedes="original",
                          values=dict(records[-1]["values"], close_raw=13, amount_cny=0, available_at=later))
        publish_batch(revised_store, operation_id="late-correction", originals=(), coverage=(), records=[correction])
        revised = generate_after_close(revised_store, pin_daily(revised_store), trade_date=JAN, output_root=output,
                                       revision_of=saved.result_id)
        revised_path = output / "results" / revised.result_id / "result.json"
        revised_bytes = revised_path.read_bytes()
        page.run()
        page.selectbox(key="result_select").set_value(revised.result_id).run()

        def revision_cells(field, expected):
            assert not page.exception and not page.error
            assert page.selectbox(key="result_select").value == revised.result_id
            changes = next(table.value for table in page.dataframe if "before" in table.value)
            cells, = changes.loc[changes.field.eq(field), ["before", "after"]].values.tolist()
            assert [float(cell) if isinstance(value, int) else cell
                    for value, cell in zip(expected, cells, strict=True)] == expected
            assert publication.read_bytes() == original and revised_path.read_bytes() == revised_bytes
            print(f"{revised.result_id} / {field} before,after={cells} / both frozen files unchanged")

        revision_cells("revised_published_at", [late, later])
        permissions["today"]["allowed_fields"] = [field for field in fields if field != "available_at"]
        save_permissions()
        save_permissions(revised_policy)
        page.run()
        revision_cells("revised_published_at", ["受限", "受限"])
        del permissions["today"]["allowed_fields"]
        save_permissions()
        save_permissions(revised_policy)
        page.run()
        revision_cells("revised_published_at", [late, later])

        revision_cells("close_raw", [12, 13])
        for before, after, expected in ((False, True, [12, "受限"]), (True, False, ["受限", 13]),
                                        (True, True, ["受限", "受限"]), (False, False, [12, 13])):
            for path, denied in ((policy, before), (revised_policy, after)):
                if denied:
                    permissions["today"]["allowed_fields"] = [field for field in fields if field != "close_raw"]
                else:
                    permissions["today"].pop("allowed_fields", None)
                save_permissions(path)
            page.run()
            revision_cells("close_raw", expected)
            revision_cells("amount_cny", [100, 0])
            observed = next(table.value.iloc[0] for table in page.dataframe if "raw_volatility_60d" in table.value)
            assert observed.close_raw == ("受限" if after else 13)

        permissions["today"]["allowed_fields"] = [field for field in fields if field != "amount_cny"]
        save_permissions(revised_policy)
        page.run()
        revision_cells("amount_cny", [100, "受限"])
        revision_cells("close_raw", [12, 13])


@pytest.mark.parametrize("original_kind", ["snapshot", "library", "daily"])
@pytest.mark.parametrize("revised_kind", ["snapshot", "library", "daily"])
def test_mixed_storage_revision_rechecks_each_source(tmp_path, monkeypatch, original_kind, revised_kind):
    from hetu_data.daily_read import pin_daily
    from hetu_data.daily_store import initialize_daily, publish_batch
    from streamlit.testing.v1 import AppTest

    from after_close_cases import make_revision_library
    from test_web_workflow import APP_PATH

    def source(root, kind, price):
        if kind == "snapshot":
            return (*make_after_close_source(root, change_close=price, correction_only=True), "test_bt_daily")
        if kind == "library":
            return (*make_revision_library(root, original_price=99, revised_price=price), "test_bt_daily")
        root.mkdir()
        (root / "data-products.json").write_text(json.dumps({"products": {"quotes": {
            "fee_class": "free", "permission": {"status": "declared_free", "allowed_uses": ["daily_archive"]},
        }}}))
        store = DataStore(root)
        initialize_daily(store)
        publish_batch(store, operation_id="mixed-observation", originals=(), coverage=(), records=[
            dict(table="daily_bars", source="synthetic-quotes", values=dict(
                code="VOL_01", date=str(JAN), product_id="quotes", close_raw=price,
                available_at=f"{JAN}T14:55:00+08:00",
            )),
        ])
        return store, pin_daily(store), "quotes"

    sides = [source(tmp_path / "original", original_kind, 10), source(tmp_path / "revised", revised_kind, 13)]
    (original_store, original_source, _), (revised_store, revised_source, _) = sides
    output = tmp_path / "research"
    original = generate_after_close(original_store, original_source, trade_date=JAN, output_root=output)
    revised = generate_after_close(revised_store, revised_source, trade_date=JAN, output_root=output,
                                   revision_of=original.result_id)
    files = {path: path.read_bytes() for ref in (original, revised)
             for path in (output / "results" / ref.result_id).rglob("*") if path.is_file()}
    policies = [store.root / "data-products.json" for store, _, _ in sides]
    grants = [path.read_bytes() for path in policies]
    monkeypatch.setenv("HETU_QUANT_ROOT", str(output))
    monkeypatch.setenv("HETU_DATA_ROOT", str(revised_store.root))
    page = AppTest.from_file(str(APP_PATH), default_timeout=30).run()
    page.sidebar.radio(key="page_nav").set_value("结果与导出").run()
    page.selectbox(key="result_select").set_value(revised.result_id).run()

    def compare(expected):
        assert not page.exception and not page.error
        assert page.selectbox(key="result_select").value == revised.result_id
        changes = next(table.value for table in page.dataframe if "before" in table.value)
        cells, = changes.loc[changes.field.eq("close_raw") & changes.code.eq("VOL_01"),
                             ["before", "after"]].values.tolist()
        assert [float(cell) if cell != "受限" else cell for cell in cells] == expected
        reopened = read_after_close(revised)
        assert next(change for change in reopened["revision_changes"] if change["field"] == "close_raw"
                    and change["code"] == "VOL_01")["after"] == expected[1]
        observed = next(row for row in reopened["observations"] if row["code"] == "VOL_01")
        assert observed["close_raw"] == (None if expected[1] == "受限" else 13)
        if expected[1] == "受限":
            assert "close_raw" in observed["restricted_fields"]
            assert all(row["code"] != "VOL_01" for row in reopened["close_evidence"])
        assert all(path.read_bytes() == data for path, data in files.items())
        print(f"{original_kind} → {revised_kind} / {original.result_id} → {revised.result_id} / close={cells} "
              "/ both frozen releases unchanged")

    compare([10, 13])
    narrowed = []
    for (_, _, product), grant in zip(sides, grants, strict=True):
        current = json.loads(grant)
        current["products"][product]["permission"]["allowed_fields"] = ["code", "date", "amount_cny"]
        narrowed.append(json.dumps(current))
    for index, expected in enumerate((["受限", 13], [10, "受限"])):
        policies[index].write_text(narrowed[index])
        page.run()
        compare(expected)
        policies[index].write_bytes(grants[index])
        page.run()
        compare([10, 13])
    for policy, current in zip(policies, narrowed, strict=True):
        policy.write_text(current)
    page.run()
    compare(["受限", "受限"])


def test_offline_original_reopen_uses_frozen_coordinates_and_migration(tmp_path):
    from hetu_data.daily_migration import migrate_snapshot
    from hetu_data.daily_read import pin_daily
    from hetu_data.daily_store import initialize_daily, publish_batch

    config = {"products": {"quotes": dict(provider="local_file", kind="market", tables=["daily_bars"],
                                         fee_class="free", permission=dict(status="declared_free",
                                             allowed_uses=["daily_archive"], allowed_operations=["read", "migrate"]))}}
    old_root, daily_root = tmp_path / "old", tmp_path / "daily"
    for root in (old_root, daily_root):
        root.mkdir()
        (root / "data-products.json").write_text(json.dumps(config))
    source = DataStore(old_root)
    data = old_root / "bars.csv"
    data.write_text(f"date,code,close_raw\n{JAN},VOL_01,10\n")
    plan = old_root / "plan.json"
    plan.write_text(json.dumps({"items": [dict(table="daily_bars", product_id="quotes", files=[data.name],
                                              source=dict(name="offline", fee_class="free",
                                                          permission_basis="synthetic",
                                                          obtained_at=f"{JAN}T15:00:00+08:00"))]}))
    legacy = source.import_files(plan, (data,))
    output = tmp_path / "out"
    original = generate_after_close(source, legacy, trade_date=JAN, output_root=output)
    store = DataStore(daily_root)
    initialize_daily(store)
    publish_batch(store, operation_id="correction", originals=(), coverage=(), records=[dict(
        table="daily_bars", source="synthetic", values=dict(code="VOL_01", date=str(JAN), close_raw=13,
                                                            product_id="quotes", available_at=f"{JAN}T18:00:00+08:00"),
    )])
    fixed = pin_daily(store)
    offline = old_root.with_name("offline")
    old_root.rename(offline)
    revised = generate_after_close(store, fixed, trade_date=JAN, output_root=output, revision_of=original.result_id)
    filenames = [output / "results" / ref.result_id / "result.json" for ref in (original, revised)]
    bytes_at_publication = [path.read_bytes() for path in filenames]

    def prices(before):
        view = read_after_close(revised)
        row, = [row for row in view["revision_changes"] if row["field"] == "close_raw"]
        assert row == dict(code="VOL_01", date=str(JAN), field="close_raw", before=before, after=13)
        assert [path.read_bytes() for path in filenames] == bytes_at_publication
        print(f"{original.result_id} → {revised.result_id}: {before} → 13; files unchanged")
        return view

    assert "迁移映射不可用" in prices("受限")["revision_source_limit"]
    offline.rename(old_root)
    prices(10)
    migrate_snapshot(store, legacy)
    old_root.rename(offline)
    prices(10)

    retired = tmp_path / "retired-daily"
    retired.mkdir()
    (retired / "data-products.json").write_text(json.dumps(config))
    old_daily = DataStore(retired)
    initialize_daily(old_daily)
    publish_batch(old_daily, operation_id="original", originals=(), coverage=(), records=[dict(
        table="daily_bars", source="synthetic", values=dict(code="VOL_01", date=str(JAN), close_raw=10,
                                                            product_id="quotes", available_at=f"{JAN}T14:55:00+08:00"),
    )])
    original = generate_after_close(old_daily, pin_daily(old_daily), trade_date=JAN, output_root=output)
    retired_offline = retired.with_name("offline-daily")
    retired.rename(retired_offline)
    revised = generate_after_close(store, fixed, trade_date=JAN, output_root=output, revision_of=original.result_id)
    filenames = [output / "results" / ref.result_id / "result.json" for ref in (original, revised)]
    bytes_at_publication = [path.read_bytes() for path in filenames]
    assert "原日库读入受限" in prices("受限")["revision_source_limit"]
    retired_offline.rename(retired)
    prices(10)


def test_daily_after_close_download_reauthorizes_deferred_delivery(tmp_path, monkeypatch):
    from io import BytesIO
    from zipfile import ZipFile

    from hetu_data.daily_read import pin_daily
    from hetu_data.daily_store import initialize_daily, publish_batch
    from streamlit.runtime.media_file_manager import MediaFileManager, MediaFileStorageError
    from streamlit.testing.v1 import AppTest

    from hetu_quant.reporting import export_result
    from test_web_workflow import APP_PATH

    root = tmp_path / "data"
    root.mkdir()
    config = {"products": {
        "quotes": dict(fee_class="free", permission=dict(status="declared_free", allowed_uses=["daily_archive"],
                                                        allowed_operations=["read", "download"])),
        "old-cap": dict(fee_class="free", permission=dict(status="declared_free", allowed_uses=["daily_archive"],
                                                          allowed_operations=["read"])),
    }}
    policy = root / "data-products.json"
    policy.write_text(json.dumps(config))
    store = DataStore(root)
    initialize_daily(store)
    publish_batch(store, operation_id="authorized", originals=(), coverage=(), records=[dict(
        table="daily_bars", source="synthetic", values=dict(code="VOL_01", date=str(JAN), close_raw=10,
                                                            product_id="quotes", available_at=f"{JAN}T14:55:00+08:00"),
    )])
    control = generate_after_close(store, pin_daily(store), trade_date=JAN, output_root=tmp_path / "research")
    publish_batch(store, operation_id="unrelated", originals=(), coverage=(), records=[dict(
        table="market_cap", source="synthetic", values=dict(code="UNUSED.SH", date="2001-01-03",
                                                          market_cap_cny=123456, product_id="old-cap",
                                                          available_at="2001-01-03T14:55:00+08:00"),
    )])
    ref = generate_after_close(store, pin_daily(store), trade_date=JAN, output_root=tmp_path / "research")
    before, after = read_after_close(control), read_after_close(ref)
    assert {key: before[key] for key in ("observations", "target", "rankings")} == {
        key: after[key] for key in ("observations", "target", "rankings")
    }
    monkeypatch.setenv("HETU_DATA_ROOT", str(root))
    monkeypatch.setenv("HETU_QUANT_ROOT", str(ref.root))
    requests = []
    original_add = MediaFileManager.add_deferred

    def registered(manager, *args, **kwargs):
        deliver = original_add(manager, *args, **kwargs)
        requests.append((manager, deliver, args[0]))
        return deliver

    monkeypatch.setattr(MediaFileManager, "add_deferred", registered)
    page = AppTest.from_file(str(APP_PATH)).run()
    page.sidebar.radio(key="page_nav").set_value("结果与导出").run()
    page.selectbox(key="result_select").set_value(ref.result_id).run()
    page.button(key="export_result").click().run()
    assert not page.exception and not page.error and requests
    manager, identifier, payload = requests[-1]
    with ZipFile(BytesIO(payload())) as archive:
        assert archive.namelist() == ["result.json"]
        raw = archive.read("result.json")
        assert b"UNUSED.SH" not in raw and b"old-cap" not in raw
        document = json.loads(raw)
        assert document["result_id"] == ref.result_id
        assert document["observations"][0]["close_raw"] == 10
        assert document["source"]["sequence"] == pin_daily(store).sequence
        assert "_metric_inputs" not in document["observations"][0]
    assert manager.execute_deferred(identifier)
    config["products"]["quotes"]["permission"]["allowed_operations"] = ["read"]
    policy.write_text(json.dumps(config))
    assert read_after_close(ref)["observations"][0]["close_raw"] == 10
    with pytest.raises(MediaFileStorageError, match="未获导出许可"):
        manager.execute_deferred(identifier)
    with pytest.raises(PermissionError, match="未获导出许可"):
        export_result(ref, tmp_path / "denied")
    page.run()
    assert not any(button.key == "export_result" for button in page.button)
    print(f"{ref.result_id} ZIP result.json / 10 元；原下载请求在撤权后拒绝；仍可查看 10 元")


@pytest.mark.parametrize("other_product", [False, True], ids=["single", "two_products"])
def test_legacy_zip_accepts_explicit_complete_bar_fields(tmp_path, monkeypatch, other_product):
    from io import BytesIO
    from zipfile import ZipFile

    from hetu_data.store import TABLE_SCHEMAS
    from streamlit.runtime.media_file_manager import MediaFileManager, MediaFileStorageError
    from streamlit.testing.v1 import AppTest

    from hetu_quant.reporting import export_result
    from test_web_workflow import APP_PATH

    root = tmp_path / "old"
    root.mkdir()
    store = DataStore(root)
    policy = store.root / "data-products.json"
    grant = dict(status="declared_free", allowed_uses=["daily_archive"],
                 allowed_operations=["read", "import", "download"])
    product = dict(provider="local_file", kind="market", tables=["daily_bars"], fee_class="free", permission=grant)
    products = {"quotes": product}
    csvs = {"quotes": "code,close_raw\nVOL_01,10\n"}
    expected = {"VOL_01": (10, None, "quotes")}
    if other_product:
        products["other_quotes"] = {**product, "permission": grant.copy()}
        csvs = {"quotes": "code,close_raw,volume_shares\nA.SH,11,123\n",
                "other_quotes": "code,close_raw\nB.SZ,10\n"}
        expected = {"A.SH": (11, 123, "quotes"), "B.SZ": (10, None, "other_quotes")}
    config = {"products": products}
    policy.write_text(json.dumps(config))
    bars, items = [], []
    for product_id, csv in csvs.items():
        path = root / f"{product_id}.csv"
        header, rows = csv.split("\n", 1)
        path.write_text(f"date,{header}\n{JAN},{rows}")
        bars.append(path)
        items.append(dict(table="daily_bars", product_id=product_id, files=[path.name],
                          source=dict(name="synthetic", fee_class="free", permission_basis="synthetic",
                                      obtained_at=f"{JAN}T15:00:00+08:00")))
    plan = root / "plan.json"
    plan.write_text(json.dumps({"items": items}))
    source = DataStore(root).import_files(plan, tuple(bars))
    ref = generate_after_close(DataStore(store.root), source, trade_date=JAN, output_root=tmp_path / "results")

    def observations(document):
        assert document["result_id"] == ref.result_id
        return {row["code"]: (row["close_raw"], row["volume_shares"], row["product_id"])
                for row in document["observations"]}

    assert export_result(ref, tmp_path / "original-zip").is_file()
    for metadata in products.values():
        metadata["permission"]["allowed_fields"] = list(TABLE_SCHEMAS["daily_bars"]["columns"])
    assert len(grant["allowed_fields"]) == 12
    policy.write_text(json.dumps(config))
    with ZipFile(export_result(ref, tmp_path / "explicit-fields")) as archive:
        assert observations(json.loads(archive.read("result.json"))) == expected
    print(f"{ref.result_id}: 12 个正式字段逐一获准，ZIP 读回 {expected}")

    unused = "volume_shares" if other_product else "close_price_return"
    products["other_quotes" if other_product else "quotes"]["permission"]["allowed_fields"].remove(unused)
    policy.write_text(json.dumps(config))
    monkeypatch.setenv("HETU_DATA_ROOT", str(root))
    monkeypatch.setenv("HETU_QUANT_ROOT", str(ref.root))
    requests = []
    original_add = MediaFileManager.add_deferred

    def registered(manager, *args, **kwargs):
        identifier = original_add(manager, *args, **kwargs)
        requests.append((manager, identifier, args[0]))
        return identifier

    monkeypatch.setattr(MediaFileManager, "add_deferred", registered)
    page = AppTest.from_file(str(APP_PATH)).run()
    page.sidebar.radio(key="page_nav").set_value("结果与导出").run()
    page.selectbox(key="result_select").set_value(ref.result_id).run()
    table = next(item.value for item in page.dataframe if "close_raw" in item.value)
    assert observations(read_after_close(ref)) == expected
    assert table.set_index("code").close_raw.to_dict() == {code: values[0] for code, values in expected.items()}
    if other_product:
        assert table.set_index("code").at["A.SH", "volume_shares"] == 123
    print(f"{ref.result_id}: 撤去未用字段 {unused} 后页面仍显示 {expected}")
    assert any(button.key == "export_result" for button in page.button), [item.value for item in page.warning]
    page.button(key="export_result").click().run()
    manager, identifier, payload = requests[-1]
    assert manager.execute_deferred(identifier)
    with ZipFile(BytesIO(payload())) as archive:
        document = json.loads(archive.read("result.json"))
        assert observations(document) == expected
        assert "close_price_return" not in document["observations"][0]
    used = "volume_shares" if other_product else "close_raw"
    grant["allowed_fields"].remove(used)
    policy.write_text(json.dumps(config))
    with pytest.raises(MediaFileStorageError, match="未获导出许可"):
        manager.execute_deferred(identifier)
    print(f"{ref.result_id}: 撤去未用字段后 ZIP 仍为 {expected}，撤去实际字段 {used} 后同一下载回调拒绝交付")


def test_reopen_coverage_and_identity_permissions(tmp_path, monkeypatch):
    from streamlit.testing.v1 import AppTest

    from test_web_workflow import APP_PATH

    store, source = make_after_close_source(tmp_path / "data", suspended_code="VOL_20",
                                           missing_observations=("VOL_19", "VOL_20"))
    path = store.root / "data-products.json"
    config = json.loads(path.read_bytes())
    manifest = store.load_manifest(source)
    products = {item["table"]: item["product_id"] for item in manifest["items"]}
    output = tmp_path / "results"
    ref = generate_after_close(store, source, trade_date=JAN, output_root=output)
    frozen = output / "results" / ref.result_id / "result.json"
    contents = frozen.read_bytes()
    original = read_after_close(ref)
    assert original["coverage"]["suspended"] == ["VOL_20"]
    assert original["coverage"]["unresolved"] == ["VOL_19"]
    assert original["identity_evidence"] and original["identity_evidence"][0]["evidence_ref"]
    monkeypatch.setenv("HETU_DATA_ROOT", str(store.root))
    monkeypatch.setenv("HETU_QUANT_ROOT", str(output))
    page = AppTest.from_file(str(APP_PATH), default_timeout=30).run()
    page.sidebar.radio(key="page_nav").set_value("结果与导出").run()
    page.selectbox(key="result_select").set_value(ref.result_id).run()

    def reopen():
        path.write_text(json.dumps(config))
        page.run()
        assert not page.error and not page.exception
        view = read_after_close(ref)
        assert frozen.read_bytes() == contents and view["target"] == original["target"]
        assert view["coverage"]["codes"] == original["coverage"]["codes"]
        assert next(row["close_raw"] for row in view["observations"] if row["code"] == "VOL_01") == 10
        return view, [item.value for item in page.markdown]

    status = config["products"][products["security_status"]]["permission"]
    status["allowed_fields"] = ["code", "date"]
    limited, copy = reopen()
    assert limited["coverage"]["suspended"] == []
    assert limited["coverage"]["unresolved"] == ["VOL_19", "VOL_20"]
    assert not any("有证暂停 VOL_20" in line for line in copy)
    assert any("行情或状态待证 VOL_19、VOL_20" in line for line in copy)
    status.pop("allowed_fields")

    identity = config["products"][products["historical_securities"]]["permission"]
    identity["allowed_fields"] = ["code", "valid_from"]
    limited, copy = reopen()
    assert limited["identity_evidence"]
    assert {field for row in limited["identity_evidence"] for field in row} == {"code", "valid_from"}
    assert any("有证暂停 VOL_20" in line for line in copy)
    identity.pop("allowed_fields")
    restored, _ = reopen()
    assert restored["identity_evidence"] == original["identity_evidence"]
    assert restored["coverage"] == original["coverage"]
    print(f"{ref.result_id}: 停牌撤权移入待证、身份限为 code/valid_from、恢复原读数；冻结文件字节相同")


def test_migrated_library_reopens_verified_revision_clock(tmp_path, monkeypatch):
    from datetime import datetime

    from hetu_data.daily_migration import migrate_library
    from hetu_data.daily_store import initialize_daily
    from hetu_data.library import read_known_closes
    from streamlit.testing.v1 import AppTest

    from after_close_cases import make_revision_library
    from test_web_workflow import APP_PATH

    old, source = make_revision_library(tmp_path / "old")
    raw_policy = old.root / "data-products.json"
    config = json.loads(raw_policy.read_bytes())
    for product in config["products"].values():
        product["permission"]["allowed_operations"] = ["read", "migrate"]
    raw_policy.write_text(json.dumps(config))
    granted = raw_policy.read_bytes()
    output = tmp_path / "results"
    ref = generate_after_close(DataStore(old.root), source, trade_date=JAN, output_root=output)
    frozen = output / "results" / ref.result_id / "result.json"
    contents = frozen.read_bytes()
    stamp = "2024-02-02T12:00:00+08:00"

    def observed(document):
        row = next(row for row in document["observations"] if row["code"] == "VOL_01")
        return row["code"], row["date"], row["close_raw"], row.get("revised_published_at")

    expected = ("VOL_01", str(JAN), 12, stamp)
    assert observed(read_after_close(ref)) == expected
    root = tmp_path / "new"
    root.mkdir()
    policy = root / "data-products.json"
    policy.write_text(json.dumps(config))
    migrated = DataStore(root)
    initialize_daily(migrated)
    migrate_library(migrated, source)
    old.root.rename(old.root.with_name("offline"))
    monkeypatch.setenv("HETU_DATA_ROOT", str(tmp_path / "unmapped"))
    unmapped = read_after_close(ref)
    row = next(row for row in unmapped["observations"] if "close_raw" in row.get("restricted_fields", ()))
    assert row["close_raw"] is None and row["revised_published_at"] is None
    monkeypatch.setenv("HETU_DATA_ROOT", str(root))

    def direct(cutoff):
        known, _ = read_known_closes(migrated, source, codes=("VOL_01",), start=JAN, end=JAN,
                                     at=datetime.fromisoformat(cutoff))
        return list(known[["code", "date", "close_raw", "published_at"]].itertuples(index=False, name=None))

    assert direct("2024-02-02T11:59:59+08:00") == [
        ("VOL_01", str(JAN), 10, "2024-01-31T15:00:00+08:00"),
    ]
    assert direct(stamp) == [expected]
    assert observed(read_after_close(ref)) == expected
    monkeypatch.setenv("HETU_QUANT_ROOT", str(output))
    page = AppTest.from_file(str(APP_PATH), default_timeout=30).run()
    page.sidebar.radio(key="page_nav").set_value("结果与导出").run()
    page.selectbox(key="result_select").set_value(ref.result_id).run()
    table = next(item.value for item in page.dataframe if "revised_published_at" in item.value)
    assert table.loc[table.code.eq("VOL_01"), "revised_published_at"].tolist() == [stamp]
    for product in config["products"].values():
        if "knowledge_evidence" in product.get("tables", ()):
            product["permission"]["allowed_fields"] = ["record_key"]
    policy.write_text(json.dumps(config))
    limited = read_after_close(ref)
    assert observed(limited) == ("VOL_01", str(JAN), 12, None)
    assert "revised_published_at" in next(row for row in limited["observations"]
                                         if row["code"] == "VOL_01")["restricted_fields"]
    page.run()
    table = next(item.value for item in page.dataframe if "revised_published_at" in item.value)
    assert table.loc[table.code.eq("VOL_01"), "revised_published_at"].tolist() == ["受限"]
    policy.write_bytes(granted)
    assert observed(read_after_close(ref)) == expected
    assert frozen.read_bytes() == contents
    print(f"{ref.result_id}: 原库离线，直接查询与重开均读回 {expected}，时点撤权后仍可见 12")


def test_daily_ref_month_end_and_rankings_use_the_existing_formulas(tmp_path, monkeypatch):
    import shutil
    from datetime import datetime
    from pathlib import Path
    from zoneinfo import ZoneInfo

    import pandas as pd
    from hetu_data.daily_read import pin_daily
    from hetu_data.daily_store import initialize_daily, publish_batch
    from streamlit.testing.v1 import AppTest

    from hetu_quant.daily_research import daily_id
    from hetu_quant.models import RankingDefinition
    from hetu_quant.ranking import run_ranking
    from hetu_quant.ui import app

    maturity = date(2024, 2, 29)
    old, original = make_after_close_source(tmp_path / "old", rankings=True, calendar_through=maturity)
    root = tmp_path / "days"
    root.mkdir()
    (root / "data-products.json").write_text(json.dumps(old.config))
    store = DataStore(root)
    initialize_daily(store)
    shutil.copytree(old.root / "evidence", root / "evidence")
    roster = "synthetic-roster.json"
    shutil.copyfile(old.root / roster, root / roster)
    objects = json.loads((root / roster).read_text())
    tables = ("calendar", "daily_bars", "security_status", "corporate_actions", "market_cap",
              "historical_securities", "knowledge_evidence", "boards", "memberships", "index_bars", "theme_library")
    early = "2020-10-30T12:00:00+08:00"
    timed = {"daily_bars", "security_status", "index_bars"}
    records = []
    products = {}
    for table in tables:
        frame = old.read_table(original, table)
        manifest = old.load_manifest(original)
        products[table] = next(item["product_id"] for item in manifest["items"] if item["table"] == table)
        for raw in frame.astype(object).where(frame.notna(), None).to_dict("records"):
            values = {key: value for key, value in raw.items() if value is not None}
            if table in timed:
                values["available_at"] = f"{values['date']}T15:00:00+08:00"
            record = dict(table=table, values=values, source="synthetic")
            if table in {"calendar", "boards", "theme_library"}:
                record["obtained_at"] = early
            records.append(record)
    at_close = f"{JAN}T15:00:00+08:00"
    coverage = [
        dict(table="corporate_actions", product_id=products["corporate_actions"], partition=f"code={item['code']}",
             available_at=at_close, coverage=["2021-01-01", str(JAN)],
             query_coverage=[dict(start="2021-01-01", end=str(JAN), basis="ex_date")]) for item in objects
    ]
    coverage.append(dict(table="historical_securities", product_id=products["historical_securities"],
                         available_at=early, start="2021-01-01", end="2024-02-05", objects=objects,
                         target_scope=dict(complete=True, source_ref=roster)))
    publish_batch(store, operation_id="month-end", originals=(), records=records, coverage=coverage)
    fixed = pin_daily(store)
    publication = generate_after_close(store, fixed, trade_date=JAN, output_root=tmp_path / "out")
    result = read_after_close(publication)
    assert result["source"]["sequence"] == fixed.sequence
    assert result["target"]["status"] == "ready", result["target"]["gaps"]
    assert [(row["code"], row["target_weight"]) for row in result["target"]["targets"]] == [
        ("VOL_01", 0.25), ("VOL_02", 0.75),
    ]
    # One real board in each list is below the unchanged five-board recommendation threshold.
    assert result["rankings"]["status"] == "limited"
    assert [reason.split("：")[0] for reason in result["rankings"]["limitations"]] == [
        "industry boards eligible 1 < 5", "theme boards eligible 1 < 5",
    ]
    by_kind = pd.DataFrame(result["rankings"]["boards"]).set_index("board_kind").board_id.to_dict()
    assert by_kind == {"industry": "SYN_INDUSTRY", "theme": "BK0425"}
    direct = run_ranking(RankingDefinition(
        as_of=datetime(2024, 1, 31, 23, 59, 59, 999999, tzinfo=ZoneInfo("Asia/Shanghai")),
        cutoff=JAN, snapshot_id=daily_id(fixed), benchmark_id="csi300_price",
        parameters={"purpose": "ranking_historical"},
    ), fixed, tmp_path / "ranking")
    assert direct.status == result["rankings"]["status"]
    document = json.loads((direct.root / "results" / direct.result_id / "result.json").read_text())
    assert document["snapshot_id"] == daily_id(fixed)
    assert {item["source"]["daily_ref"] for item in document["sources"]} == {daily_id(fixed)}
    monkeypatch.setenv("HETU_DATA_ROOT", str(root))
    monkeypatch.setenv("HETU_QUANT_ROOT", str(tmp_path / "web"))
    page = AppTest.from_file(str(Path(app.__file__)), default_timeout=60).run()
    page.sidebar.radio(key="page_nav").set_value("研究提交").run()
    assert page.selectbox(key="research_snapshot").value == daily_id(fixed)
    page.selectbox(key="research_purpose").set_value("ranking_historical")
    page.date_input(key="research_cutoff").set_value(JAN)
    page.text_input(key="research_as_of").set_value(f"{JAN}T23:59:59+08:00").run()
    page.button(key="check_qualification").click().run()
    assert not page.exception and not page.error
    displayed = [json.loads(item.value) for item in page.json]
    assert any(item.get("snapshot_id") == daily_id(fixed) for item in displayed if isinstance(item, dict))
    assert any(item.get("can_run") is True for item in displayed if isinstance(item, dict))

    from hetu_quant.after_close import list_after_close_evidence, read_after_close_evidence

    monkeypatch.setenv("HETU_QUANT_ROOT", str(publication.root))
    page = AppTest.from_file(str(Path(app.__file__)), default_timeout=60).run()
    page.sidebar.radio(key="page_nav").set_value("结果与导出").run()
    page.selectbox(key="result_select").set_value(publication.result_id).run()
    page.selectbox(key="after_close_followup_source").set_value("按日数据").run()

    def evaluate(through, expected, expected_sequence):
        page.date_input(key="after_close_evaluation_through").set_value(through).run()
        page.button(key="after_close_evaluate").click().run()
        assert not page.exception and not page.error
        evaluation = page.session_state["last_after_close_evaluation"]
        links = list_after_close_evidence(publication.root, publication.result_id)
        link = next(item for item in links if item["source_id"] == evaluation)
        saved = read_after_close_evidence(publication.root, link)
        assert saved["publication_id"] == publication.result_id and saved["through"] == str(through)
        assert saved["source"]["sequence"] == expected_sequence
        rows = [row for row in saved["horizons"] if row["horizon_months"] == 1]
        assert {row["status"] for row in rows} == {expected}
        print(f"{evaluation} origin={publication.result_id} through={through} input={saved['source']} horizons={rows}")
        return {row["code"]: row for row in rows}

    evaluate(JAN, "pending", fixed.sequence)
    limited = evaluate(maturity, "limited", fixed.sequence)
    assert all(row.get("reason") for row in limited.values())
    proof_clock = f"{maturity}T14:55:00+08:00"
    targets = {row["code"] for row in result["target"]["targets"]}
    publish_batch(store, operation_id="evaluation-close", originals=(), records=[dict(
        table="daily_bars", source="synthetic", values=dict(code=code, date=str(maturity), close_raw=12,
                                                            product_id=products["daily_bars"],
                                                            available_at=proof_clock),
    ) for code in sorted(targets)], coverage=[dict(
        table="corporate_actions", product_id=products["corporate_actions"], partition=f"code={code}",
        available_at=proof_clock, coverage=[str(JAN), str(maturity)],
        query_coverage=[dict(start=str(JAN), end=str(maturity), basis="ex_date")],
    ) for code in sorted(targets)])
    page.run()
    fully_proved = evaluate(maturity, "mature", pin_daily(store).sequence)
    assert fully_proved["VOL_01"]["label_return"] == pytest.approx(0.2)

    from zipfile import ZipFile

    from hetu_quant.reporting import export_result

    for product in old.config["products"].values():
        product.setdefault("permission", {})["allowed_operations"] = ["read", "download"]
    (root / "data-products.json").write_text(json.dumps(old.config))
    archive = export_result(publication, tmp_path / "export")
    with ZipFile(archive) as exported:
        result_json = json.loads(exported.read("result.json"))
        assert result_json["source"]["sequence"] == fixed.sequence
        assert result_json["result_id"] == publication.result_id
        assert result_json["rankings"]["result_id"] == result["rankings"]["result_id"]
        assert b"SYN_INDUSTRY" in exported.read("ranking/boards.csv")
        print(f"ZIP {publication.result_id} contains fixed embedded ranking and {exported.namelist()}")
