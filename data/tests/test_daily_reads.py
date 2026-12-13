"""Fixed sequence and information cutoff are distinct on the live read path."""

from datetime import date, datetime

import pytest

from hetu_data import DataStore
from hetu_data.catalog import CN
from hetu_data.daily_store import initialize_daily, publish_batch


def quote(value, version, published, **extra):
    return {
        "table": "daily_bars", "source": "exchange", "coordinate": "bar-A",
        "revision_id": version,
        "values": {
            "product_id": "cn_a_daily", "code": "SYNTH.SH", "date": "2024-01-31",
            "close_raw": value, "available_at": published, **extra,
        },
    }


def test_current_historical_and_frozen_reads(tmp_path):
    from hetu_data.daily_read import pin_daily, read_daily_facts

    store = DataStore(tmp_path / "day")
    initialize_daily(store)
    first = quote(10, "original", "2024-01-31T14:59:00+08:00")
    correction = {**quote(12, "correction", "2024-02-02T10:00:00+08:00"), "supersedes": "original"}
    publish_batch(store, operation_id="first", records=[first], originals=(), coverage=())
    original_ref = pin_daily(store)
    publish_batch(store, operation_id="next", records=[correction], originals=(), coverage=())
    current_ref = pin_daily(store)
    day = date(2024, 1, 31)
    cutoff = datetime(2024, 1, 31, 15, tzinfo=CN)

    def read(ref, as_of=None):
        return read_daily_facts(
            store, ref, "daily_bars", codes=("SYNTH.SH",), start=day, end=day, columns=("close_raw",),
            purpose="daily_archive", as_of=as_of,
        )

    assert read(current_ref)["rows"].close_raw.tolist() == [12]
    assert read(original_ref)["rows"].close_raw.tolist() == [10]
    assert read(current_ref, cutoff)["rows"].close_raw.tolist() == [10]
    another = DataStore(tmp_path / "other")
    initialize_daily(another)
    publish_batch(another, operation_id="next", records=[correction], originals=(), coverage=())
    with pytest.raises(ValueError, match="root"):
        read(pin_daily(another))
    result = read_daily_facts(
        another, pin_daily(another), "daily_bars", codes=("SYNTH.SH",), start=day, end=day,
        columns=("close_raw",), purpose="daily_archive", as_of=cutoff,
    )
    assert result["rows"].empty
    assert result["gaps"]


def test_daily_range_and_event_axes(tmp_path):
    from hetu_data.daily_read import pin_daily, read_daily_facts

    store = DataStore(tmp_path)
    initialize_daily(store)
    day = date(2024, 1, 31)
    first = quote(10, "one", "2024-01-31T14:59:00+08:00", volume_shares=100)
    witness = {**quote(11, "one", "2024-01-31T14:59:00+08:00"), "source": "independent"}
    config = {
        "provider": "local_file", "fee_class": "free",
        "permission": {"status": "declared_free", "allowed_uses": ["daily_archive"]},
    }
    store.config["products"]["fixture_filing"] = config
    publish_batch(store, operation_id="figures", records=[first, witness, {
        "table": "financial_reports", "source": "filing",
        "values": {"product_id": "fixture_filing", "code": "SYNTH.SH", "report_period": "2023Q4",
                   "available_at": "2024-02-03T10:00:00+08:00"},
    }], originals=(), coverage=())
    ref = pin_daily(store)
    prices = read_daily_facts(
        store, ref, "daily_bars", codes=("SYNTH.SH",), start=day, end=day,
        columns=("close_raw", "volume_shares"), purpose="daily_archive",
    )
    assert prices["rows"].volume_shares.tolist() == [100]
    assert prices["rows"].close_raw.isna().all()
    assert prices["gaps"][0]["field"] == "close_raw"
    assert prices["gaps"][0]["reason"] == "conflicting_values"

    period = date(2023, 12, 31)
    def filing(as_of):
        return read_daily_facts(
            store, ref, "financial_reports", codes=("SYNTH.SH",), start=period, end=period, axis="report_period",
            columns=("report_period",), purpose="daily_archive", as_of=as_of,
        )["rows"]

    assert filing(datetime(2024, 2, 2, 15, tzinfo=CN)).empty
    assert filing(datetime(2024, 2, 5, 15, tzinfo=CN)).report_period.tolist() == ["2023Q4"]


def test_business_date_never_proves_prior_publication(tmp_path):
    from hetu_data.daily_read import pin_daily, read_daily_facts

    store = DataStore(tmp_path)
    initialize_daily(store)
    observed = {**quote(12, "original", None), "obtained_at": "2024-02-02T10:00:00+08:00"}
    publish_batch(store, operation_id="obtained-later", records=[observed], originals=(), coverage=())
    day = date(2024, 1, 31)
    cut = datetime(2024, 2, 1, 15, tzinfo=CN)

    def close(as_of=None):
        return read_daily_facts(store, pin_daily(store), "daily_bars", codes=("SYNTH.SH",),
                                start=day, end=day, columns=("close_raw",), purpose="daily_archive", as_of=as_of)

    assert close()["rows"].close_raw.tolist() == [12]
    assert close(cut)["rows"].empty
    evidence = {**quote(12, "original", "2024-01-31T14:59:00+08:00"), "obtained_at": observed["obtained_at"]}
    publish_batch(store, operation_id="documented-release", records=[evidence], originals=(), coverage=())
    assert close(cut)["rows"].close_raw.tolist() == [12]


def test_membership_intervals_are_selected_before_conflict_resolution(tmp_path):
    from hetu_data.daily_read import pin_daily, read_daily_facts

    store = DataStore(tmp_path)
    initialize_daily(store)
    store.config["products"]["roster"] = {"fee_class": "free", "permission": {"status": "declared_free"}}
    records = [{"table": "memberships", "values": {
        "code": "SYNTH.SH", "board_id": "R", "effective_from": f"{year}-01-01",
        "effective_to": f"{year}-12-31", "available_at": f"{year}-01-01T09:00:00+08:00", "product_id": "roster",
    }} for year in (2023, 2025)]
    publish_batch(store, operation_id="rosters", records=records, originals=(), coverage=())
    for year in (2023, 2024, 2025):
        day = date(year, 6, 1)
        result = read_daily_facts(store, pin_daily(store), "memberships", codes=("SYNTH.SH",), start=day, end=day,
                                  columns=("effective_from", "effective_to"), purpose="daily_archive")
        assert result["rows"].effective_from.tolist() == ([f"{year}-01-01"] if year != 2024 else [])
        assert all(gap["reason"] != "conflicting_values" for gap in result["gaps"])


def test_membership_revision_shortens_its_applicable_interval(tmp_path):
    from hetu_data.daily_read import pin_daily, read_daily_facts

    store = DataStore(tmp_path)
    initialize_daily(store)
    store.config["products"]["roster"] = {"fee_class": "free", "permission": {"status": "declared_free"}}
    old = dict(table="memberships", source="exchange", coordinate="member-A", revision_id="old", values=dict(
        code="SYNTH.SH", board_id="R", product_id="roster", effective_from="2024-01-01",
        effective_to="2024-12-31", available_at="2024-01-01T09:00:00+08:00",
    ))
    publish_batch(store, operation_id="old-roster", records=[old], originals=(), coverage=())
    frozen = pin_daily(store)
    corrected = dict(old, revision_id="new", supersedes="old", values=dict(
        old["values"], effective_to="2024-03-31", available_at="2024-04-01T09:00:00+08:00",
    ))
    publish_batch(store, operation_id="shortened-roster", records=[corrected], originals=(), coverage=())

    def members(ref, day, columns=("code", "effective_to"), **scope):
        return read_daily_facts(store, ref, "memberships", codes=("SYNTH.SH",), start=day, end=day,
                                columns=columns, purpose="daily_archive", **scope)["rows"]

    june = date(2024, 6, 1)
    assert members(frozen, june).effective_to.tolist() == ["2024-12-31"]
    assert members(pin_daily(store), june, ("code",)).empty
    assert members(pin_daily(store), date(2024, 3, 31)).effective_to.tolist() == ["2024-03-31"]
    historical = members(pin_daily(store), june, as_of=datetime(2024, 3, 31, 15, tzinfo=CN))
    assert historical.effective_to.tolist() == ["2024-12-31"]


def test_membership_revision_moves_the_start_without_merging_an_independent_period(tmp_path):
    from hetu_data.daily_read import pin_daily, read_daily_facts

    store = DataStore(tmp_path)
    initialize_daily(store)
    store.config["products"]["roster"] = {"fee_class": "free", "permission": {"status": "declared_free"}}
    old = dict(table="memberships", source="exchange", coordinate="member-A", revision_id="v1", values=dict(
        code="SYNTH.SH", board_id="R", product_id="roster", effective_from="2024-01-01",
        effective_to="2024-12-31", available_at="2024-01-01T09:00:00+08:00",
    ))
    publish_batch(store, operation_id="old-roster", records=[old], originals=(), coverage=())
    frozen = pin_daily(store)
    corrected = dict(old, revision_id="v2", supersedes="v1", values=dict(
        old["values"], effective_from="2024-05-01", available_at="2024-04-01T09:00:00+08:00",
    ))
    publish_batch(store, operation_id="moved-roster", records=[corrected], originals=(), coverage=())
    active = pin_daily(store)

    def period(ref, day, **scope):
        selection = read_daily_facts(
            store, ref, "memberships", codes=("SYNTH.SH",), start=day, end=day,
            columns=("effective_from", "effective_to"), purpose="daily_archive", **scope,
        )
        return list(selection["rows"].itertuples(index=False, name=None))

    february, june = date(2024, 2, 1), date(2024, 6, 1)
    assert period(frozen, february) == [("2024-01-01", "2024-12-31")]
    assert period(active, february) == []
    assert period(active, june) == [("2024-05-01", "2024-12-31")]
    assert period(active, date(2024, 1, 1), axis="effective_from") == []
    assert period(active, date(2024, 5, 1), axis="effective_from") == [("2024-05-01", "2024-12-31")]
    assert period(active, february, as_of=datetime(2024, 3, 31, 15, tzinfo=CN)) == [
        ("2024-01-01", "2024-12-31"),
    ]

    independent = dict(old, coordinate="independent-registration", values=dict(
        old["values"], effective_to="2024-04-30",
    ))
    publish_batch(store, operation_id="independent-roster", records=[independent], originals=(), coverage=())
    assert period(pin_daily(store), february) == [("2024-01-01", "2024-04-30")]
    assert period(pin_daily(store), june) == [("2024-05-01", "2024-12-31")]


def test_daily_coverage_counts_missing_symbols_and_local_prepare_skips_closed_days(tmp_path):
    from dataclasses import replace

    from hetu_data import DataRequest
    from hetu_data.daily_read import pin_daily
    from hetu_data.library import query_library

    store = DataStore(tmp_path)
    initialize_daily(store)
    store.config["products"]["sessions"] = {"fee_class": "free", "permission": {"status": "declared_free"}}
    left, right = date(2024, 2, 2), date(2024, 2, 5)
    records = [{"table": "calendar", "values": {
        "date": f"2024-02-0{n}", "product_id": "sessions", "is_trading_day": n in (2, 5),
        "available_at": "2024-02-01T08:00:00+08:00",
    }} for n in range(2, 6)]
    records.extend(quote(value, str(day), f"{day}T14:55:00+08:00", date=str(day))
                   for day, value in ((left, 10), (right, 12)))
    publish_batch(store, operation_id="calendar-and-quotes", records=records, originals=(), coverage=())
    req = DataRequest(("cn_a_daily",), ("SYNTH.SH", "OTHER.SH"), left, right,
                      datetime(2024, 2, 5, 15, tzinfo=CN), "daily_archive")
    result = query_library(store, pin_daily(store), codes=req.codes, start=left, end=right,
                           columns=("code", "date", "close_raw"))
    assert result["status"] == "limited"
    assert set(result["gaps"].query("reason == 'missing_row'").code) == {"OTHER.SH"}
    assert result["coverage"]["expected"] == 4 and result["coverage"]["actual"] == 2
    own = replace(req, codes=("SYNTH.SH",))
    prepared = store.prepare(own, allow_acquire=False)
    assert store.read_table(prepared, "daily_bars").close_raw.tolist() == [10, 12]
    saturday = date(2024, 2, 3)
    closed = query_library(store, pin_daily(store), codes=own.codes, start=saturday, end=saturday,
                           columns=("close_raw",))
    assert closed["status"] == "complete" and closed["gaps"].empty and closed["bars"].empty
    assert closed["coverage"] == dict(actual=0, expected=0, no_trade=1, unknown=0)
    assert not store.invocations


@pytest.mark.parametrize("status", ["suspended", "absent", "restricted"])
def test_daily_browse_and_query_agree_on_proven_suspension(tmp_path, status):
    import json

    from streamlit.testing.v1 import AppTest

    from hetu_data.daily_read import pin_daily
    from hetu_data.library import query_library

    product = dict(fee_class="free", permission=dict(
        status="declared_free", allowed_uses=["daily_archive", "factor_calculation"],
    ))
    status_product = product if status != "restricted" else dict(product, permission=dict(
        product["permission"], allowed_fields=["code", "date"],
    ))
    (tmp_path / "data-products.json").write_text(json.dumps({"products": {
        "cn_a_daily": product, "sessions": product, "status": status_product,
    }}))
    store = DataStore(tmp_path)
    initialize_daily(store)
    day = date(2024, 1, 31)
    records = [quote(10, "first", f"{day}T14:55:00+08:00"), dict(table="calendar", values=dict(
        product_id="sessions", date=str(day), is_trading_day=True,
    ))]
    if status != "absent":
        records.append(dict(table="security_status", values=dict(
            product_id="status", code="OTHER.SH", date=str(day), is_suspended=True,
            source_ref="halt-notice",
        )))
    publish_batch(store, operation_id="quotes-and-coverage", records=records, originals=(), coverage=())

    expected = 1 if status == "suspended" else 2
    reason = "suspended" if status == "suspended" else "missing_row"
    result = query_library(store, pin_daily(store), codes=("SYNTH.SH", "OTHER.SH"), start=day, end=day,
                           columns=("code", "date", "close_raw"))
    assert result["coverage"]["actual"] == 1 and result["coverage"]["expected"] == expected
    assert result["coverage"]["no_trade"] == int(status == "suspended")
    assert result["bars"].close_raw.tolist() == [10]
    assert result["gaps"][["code", "reason"]].to_dict("records") == [dict(code="OTHER.SH", reason=reason)]
    assert result["status"] == ("complete" if status == "suspended" else "limited")

    page = AppTest.from_string(
        "from pathlib import Path\nfrom hetu_data import DataStore\n"
        "from hetu_data.ui.data_page import render_daily_inputs\n"
        f"render_daily_inputs(DataStore(Path({str(tmp_path)!r})))",
    ).run()
    page.selectbox(key="factor_browser_table").set_value("daily_bars").run()
    page.text_input(key="factor_browser_codes").set_value("SYNTH.SH OTHER.SH")
    page.date_input(key="factor_browser_dates").set_value((day, day))
    page.multiselect(key="factor_browser_fields_daily_bars").set_value(["code", "date", "close_raw"])
    page.button(key="factor_browser_query_submit").click().run()
    assert not page.exception
    assert any(item.value == f"实有 1，应有 {expected}" for item in page.caption)
    suspension_shown = any("OTHER.SH" in item.value and "已证停牌" in item.value for item in page.caption)
    assert suspension_shown == (status == "suspended")
    assert page.dataframe[0].value.close_raw.tolist() == [10]
    assert any(
        gap.get("code") == "OTHER.SH" and gap.get("reason") == reason
        for item in page.json for gap in json.loads(item.value)
    )


def test_restricted_revisions_sql_and_exports(tmp_path):
    from hetu_data.daily_read import pin_daily, read_daily_facts
    from hetu_data.library import query_library_sql

    store = DataStore(tmp_path)
    initialize_daily(store)
    first = quote(10, "one", "2024-01-31T14:59:00+08:00", volume_shares=100)
    next_quote = {
        **quote(12, "two", "2024-02-02T10:00:00+08:00"), "supersedes": "one",
        "authority": {"allowed_fields": ["date", "code"]},
    }
    publish_batch(store, operation_id="figures", records=[first, next_quote], originals=(), coverage=())
    ref = pin_daily(store)
    day = date(2024, 1, 31)
    selection = {
        "root_id": ref.root_id, "sequence": ref.sequence, "root": str(ref.root),
        "codes": ["SYNTH.SH"], "start": day.isoformat(), "end": day.isoformat(),
        "columns": ["close_raw", "volume_shares"], "purpose": "daily_archive",
    }
    assert query_library_sql(store, selection, "SELECT sum(volume_shares) FROM daily_bars").iloc[0, 0] == 100
    with pytest.raises(ValueError, match="daily_bars"):
        query_library_sql(store, selection, "SELECT * FROM read_parquet('unapproved.parquet')")
    result = read_daily_facts(
        store, ref, "daily_bars", codes=("SYNTH.SH",), start=day, end=day,
        columns=("close_raw", "volume_shares"), purpose="daily_archive",
    )
    assert result["rows"].close_raw.isna().all()
    assert result["rows"].volume_shares.tolist() == [100]
    assert {"field": "close_raw", "reason": "restricted"} in result["gaps"]
    download = read_daily_facts(
        store, ref, "daily_bars", codes=("SYNTH.SH",), start=day, end=day,
        columns=("close_raw", "volume_shares"), purpose="daily_archive", operation="download",
    )
    assert download["rows"].empty


def test_event_date_query_follows_the_known_version(tmp_path):
    from hetu_data.daily_read import pin_daily, read_daily_facts

    store = DataStore(tmp_path)
    initialize_daily(store)
    store.config["products"]["filings"] = {
        "fee_class": "free", "provider": "local_file",
        "permission": {"status": "declared_free", "allowed_uses": ["daily_archive"]},
    }
    first = {
        "table": "corporate_actions", "source": "exchange", "coordinate": "release-42",
        "revision_id": "original", "values": {
            "event_id": "dividend-A", "product_id": "filings", "code": "SYNTH.SH",
            "available_at": "2024-01-31T14:00:00+08:00", "ex_date": "2024-02-02", "d": 0.2,
        },
    }
    corrected = {**first, "revision_id": "correction", "supersedes": "original", "values": {
        **first["values"], "available_at": "2024-02-01T18:00:00+08:00", "ex_date": "2024-02-05",
    }}
    publish_batch(store, operation_id="release", records=[first], originals=(), coverage=())
    old = pin_daily(store)
    publish_batch(store, operation_id="correction", records=[corrected], originals=(), coverage=())
    fixed = pin_daily(store)

    def cash(ref, day, cutoff=None, axis="ex_date"):
        return read_daily_facts(
            store, ref, "corporate_actions", codes=("SYNTH.SH",), start=day, end=day, axis=axis,
            columns=("ex_date", "d"), purpose="daily_archive", as_of=cutoff,
        )["rows"].to_dict("records")

    friday, monday = date(2024, 2, 2), date(2024, 2, 5)
    assert cash(old, friday) == [{"ex_date": "2024-02-02", "d": 0.2}]
    assert cash(fixed, friday, datetime(2024, 2, 1, 15, tzinfo=CN)) == cash(old, friday)
    assert cash(fixed, friday) == []
    assert cash(fixed, monday) == [{"ex_date": "2024-02-05", "d": 0.2}]
    assert cash(fixed, friday, axis=None) == []
    assert cash(fixed, monday, axis=None) == cash(fixed, monday)


def test_registered_operations_and_field_metadata_are_scoped(tmp_path):
    from hetu_data.daily_read import pin_daily, read_daily_facts

    store = DataStore(tmp_path)
    initialize_daily(store)
    candidate = quote(10, "original", "2024-01-31T14:59:00+08:00",
                      close_raw_unit="分/股", close_raw_currency="CNY")
    permitted = {**candidate, "authority": {"allowed_fields": ["code", "date", "close_raw"]}}
    hidden = {**candidate, "authority": {"allowed_operations": ["backup"]}}
    day = date(2024, 1, 31)

    def read():
        return read_daily_facts(store, pin_daily(store), "daily_bars", codes=("SYNTH.SH",), start=day, end=day,
                                columns=("close_raw",), purpose="daily_archive", attest=True)

    publish_batch(store, operation_id="backup-only", records=[hidden], originals=(), coverage=())
    assert read()["rows"].empty
    publish_batch(store, operation_id="readable", records=[permitted], originals=(), coverage=())
    visible = read()["attested_records"]
    assert [row["close_raw"] for row in visible] == [10]
    proof = visible[0]["field_evidence"]["close_raw"]
    assert proof["unit"] is None and proof["currency"] is None
    assert len(proof["sources"]) == 1


def test_factor_read_uses_daily_read_grant_without_a_purpose_list(tmp_path):
    from hetu_data.daily_read import pin_daily, read_daily_facts

    store = DataStore(tmp_path)
    initialize_daily(store)
    day = date(2024, 1, 31)
    candidate = quote(10, "one", f"{day}T14:59:00+08:00", amount_cny=500)
    candidate["authority"] = {"allowed_fields": ["code", "date", "close_raw"],
                              "allowed_operations": ["read", "download"]}

    def read(purpose, operation="read"):
        return read_daily_facts(
            store, pin_daily(store), "daily_bars", codes=("SYNTH.SH",), start=day, end=day,
            columns=("close_raw", "amount_cny"), purpose=purpose, operation=operation,
        )["rows"]

    publish_batch(store, operation_id="archive-observation", records=[candidate], originals=(), coverage=())
    research = read("factor_calculation")
    assert research.close_raw.tolist() == [10]
    assert research.amount_cny.isna().all()
    assert read("factor_calculation", "download").empty
    assert read("backtest_low_volatility").empty

    store.config["products"]["cn_a_daily"]["permission"]["allowed_uses"] = ["daily_archive"]
    assert read("factor_calculation").empty
    assert read("daily_archive").close_raw.tolist() == [10]


def test_fixed_reader_rechecks_a_replaced_product_permission_file(tmp_path):
    import json

    from hetu_data.daily_read import pin_daily, read_daily_facts

    config = tmp_path / "data-products.json"
    policy = {"status": "declared_free", "allowed_uses": ["daily_archive"]}
    document = {"products": {"cn_a_daily": {"fee_class": "free", "permission": policy}}}
    config.write_text(json.dumps(document))
    store = DataStore(tmp_path)
    initialize_daily(store)
    publish_batch(store, operation_id="known", records=[quote(10, "one", "2024-01-31T14:59:00+08:00")],
                  originals=(), coverage=())
    fixed = pin_daily(store)
    day = date(2024, 1, 31)

    def read():
        return read_daily_facts(store, fixed, "daily_bars", codes=("SYNTH.SH",), start=day, end=day,
                                columns=("close_raw",), purpose="daily_archive")

    assert read()["rows"].close_raw.tolist() == [10]
    policy["allowed_fields"] = ["code", "date"]
    config.write_text(json.dumps(document))
    assert read()["rows"].empty
    assert {"field": "close_raw", "reason": "restricted"} in read()["gaps"]
    del policy["allowed_fields"]
    config.write_text(json.dumps(document))
    assert read()["rows"].close_raw.tolist() == [10]


def test_whole_local_original_requires_its_own_evidence_permission(tmp_path, monkeypatch):
    import json
    from pathlib import Path

    from hetu_data.access import AccessDenied
    from hetu_data.daily_read import pin_daily, read_daily_facts, read_daily_original

    root = tmp_path / "data"
    root.mkdir()
    config = root / "data-products.json"
    policy = {"status": "declared_free", "allowed_uses": ["daily_archive"],
              "allowed_operations": ["read", "import", "evidence"]}
    document = {"products": {"local_quotes": {
        "kind": "market", "tables": ["daily_bars"], "provider": "local_file", "fee_class": "free",
        "permission": policy,
    }}}
    config.write_text(json.dumps(document))
    source = tmp_path / "bars.csv"
    source.write_text("date,code,close_raw,amount_cny\n2024-01-31,SYNTH.SH,10,555\n")
    manifest = tmp_path / "import.json"
    manifest.write_text(json.dumps({"items": [{"product_id": "local_quotes", "files": [source.name],
        "table": "daily_bars", "source": {"name": "synthetic", "obtained_at": "2024-01-31T15:00:00+08:00",
                                          "permission_basis": "synthetic", "fee_class": "free"}}]}))
    store = DataStore(root)
    initialize_daily(store)
    store.import_files(manifest, (source,))
    fixed = pin_daily(store)
    day = date(2024, 1, 31)
    result = read_daily_facts(store, fixed, "daily_bars", codes=("SYNTH.SH",), start=day, end=day,
                              columns=("close_raw",), purpose="daily_archive")
    origin = result["sources"][0]
    assert "original" not in origin
    address = {field: origin[field] for field in ("day", "sequence", "ordinal")}
    assert read_daily_original(store, fixed, "daily_bars", address, purpose="daily_archive") == source.read_bytes()
    policy["allowed_fields"] = ["code", "date", "close_raw", "source_ref"]
    config.write_text(json.dumps(document))
    previous = Path.read_bytes
    opened = []

    def spy(path):
        opened.append(path)
        return previous(path)

    monkeypatch.setattr(Path, "read_bytes", spy)
    with pytest.raises(AccessDenied, match="whole original"):
        read_daily_original(store, fixed, "daily_bars", address, purpose="daily_archive")
    assert not opened
def test_fixed_pages_cli_notebook_and_legacy_scope(tmp_path, monkeypatch):
    import json
    from datetime import timedelta
    from pathlib import Path

    from streamlit.testing.v1 import AppTest

    from hetu_data.cli import main

    root = tmp_path / "root"
    root.mkdir()
    product = {
        "permission": {"status": "declared_free", "allowed_uses": ["daily_archive"],
                       "allowed_operations": ["read", "download"]},
        "fee_class": "free", "provider": "local_file",
    }
    (root / "data-products.json").write_text(json.dumps({"products": {"cn_a_daily": product}}))
    store = DataStore(root)
    initialize_daily(store)
    first_day = date(2024, 1, 1)
    records = [
        {**quote(index + 10, "original", "2024-02-01T14:00:00+08:00"),
         "coordinate": f"day-{index}",
         "values": {"product_id": "cn_a_daily", "code": "SYNTH.SH", "date": str(first_day + timedelta(days=index)),
                    "close_raw": index + 10, "available_at": "2024-02-01T14:00:00+08:00"}}
        for index in range(26)
    ]
    publish_batch(store, operation_id="initial", records=records, originals=(), coverage=())
    page = AppTest.from_string(
        "from hetu_data import DataStore\n"
        "from hetu_data.ui.data_page import render_library\n"
        "from pathlib import Path\n"
        f"render_library(DataStore(Path({str(root)!r})))",
        default_timeout=15,
    ).run()
    page.text_input(key="library_codes").set_value("SYNTH.SH")
    page.date_input(key="library_start").set_value(first_day)
    page.date_input(key="library_end").set_value(date(2024, 1, 26))
    page.button(key="library_query").click().run()
    assert not page.exception
    assert page.dataframe[0].value["close_raw"].tolist() == list(range(10, 35))

    latest = {**records[-1], "revision_id": "correction", "supersedes": "original",
              "values": {**records[-1]["values"], "close_raw": 40, "available_at": "2024-02-02T14:00:00+08:00"}}
    publish_batch(store, operation_id="later", records=[latest], originals=(), coverage=())
    page.button(key="library_next_page").click().run()
    assert page.dataframe[0].value["close_raw"].tolist() == [35]
    fixed = page.session_state["library_submitted_selection"]

    output = tmp_path / "latest.csv"
    assert main(["query", "--root", str(root), "--codes", "SYNTH.SH", "--start", "2024-01-26", "--end",
                 "2024-01-26", "--columns", "close_raw", "--output", str(output)]) == 0
    assert output.read_text().splitlines() == ["close_raw", "40.0"]

    fixed_path = tmp_path / "fixed.json"
    fixed_path.write_text(json.dumps(fixed))
    monkeypatch.setenv("HETU_ARCHIVE_SELECTION", str(fixed_path))
    notebook = Path(__file__).resolve().parents[2] / "quant/notebooks/data_archive.ipynb"
    namespace = {}
    cells = [cell for cell in json.loads(notebook.read_text())["cells"] if cell["cell_type"] == "code"]
    for cell in cells[:4]:
        exec("".join(cell["source"]), namespace)
    assert namespace["bars"]["close_raw"].tolist() == list(range(10, 36))
    product["permission"]["allowed_fields"] = ["date", "code"]
    (root / "data-products.json").write_text(json.dumps({"products": {"cn_a_daily": product}}))
    page.run()
    assert page.dataframe[0].value["close_raw"].isna().all()


def test_actions_count_proved_notices_and_report_unidentified_competitors(tmp_path):
    from hetu_data.daily_read import pin_daily, read_daily_facts

    store = DataStore(tmp_path)
    initialize_daily(store)
    store.config["products"]["filings"] = {"fee_class": "free", "permission": {"status": "declared_free"}}
    action = dict(code="SYNTH.SH", product_id="filings", action_type="dividend", ex_date="2024-02-05",
                  available_at="2024-01-31T14:00:00+08:00", d=0.5)
    records = [
        {"table": "corporate_actions", "source": source, "coordinate": source,
         "values": dict(action, **evidence, source_ref=source)}
        for source, evidence in [
            ("exchange-A", {"event_id": "d1", "announcement_ref": "exchange-notice-1"}),
            ("exchange-copy", {"announcement_ref": "exchange-notice-1"}),
            ("exchange-B", {"event_id": "d2", "announcement_ref": "exchange-notice-2"}),
            ("unknown-A", {}),
            ("unknown-B", {}),
        ]
    ]
    publish_batch(store, operation_id="actions", records=records, originals=(), coverage=())
    day = date(2024, 2, 5)
    result = read_daily_facts(
        store, pin_daily(store), "corporate_actions", codes=("SYNTH.SH",), start=day, end=day,
        columns=("code", "d"), purpose="daily_archive",
    )
    assert result["rows"].d.sum() == 1
    assert len(result["rows"]) == 2
    assert {item["source_ref"] for item in result["sources"] if item["field"] == "d"} == {
        "exchange-A", "exchange-copy", "exchange-B",
    }
    pending = [gap for gap in result["gaps"] if gap["reason"] == "event_identity_unproved"]
    assert {item["source_ref"] for gap in pending for item in gap["sources"]} == {"unknown-A", "unknown-B"}


def test_pending_disclosure_is_linked_to_later_filing_and_fixed_sequence(tmp_path):
    from hetu_data.daily_read import pin_daily, read_daily_facts
    from hetu_data.daily_store import operation_receipt

    store = DataStore(tmp_path)
    initialize_daily(store)
    store.config["products"]["filings"] = {"fee_class": "free", "permission": {"status": "declared_free"}}
    event = {
        "table": "corporate_actions", "source": "exchange", "coordinate": "notice",
        "values": {"code": "SYNTH.SH", "ex_date": "2024-02-05", "d": 0.5,
                   "event_id": "d1", "product_id": "filings", "source_ref": "undated"},
    }
    original = publish_batch(store, operation_id="receipt", records=[event], originals=(), coverage=())
    before = pin_daily(store)
    original_member = operation_receipt(store, original)["members"][0]
    assert operation_receipt(store, original)["pending_review"] == [
        {"reason": "business_date_unproved", "field": "available_at", "member": original_member, "resolved_by": None},
    ]
    initial = store.read_table(original, "corporate_actions")
    assert initial.empty
    assert initial.attrs["gaps"][0] == operation_receipt(store, original)["pending_review"][0]
    correction = dict(event, values=dict(event["values"], available_at="2024-02-03T11:00:00+08:00",
                                         source_ref="official-publication"))
    filed = publish_batch(store, operation_id="filing", records=[correction], originals=(), coverage=())
    after = pin_daily(store)
    filed_member = operation_receipt(store, filed)["members"][0]
    assert operation_receipt(store, original)["pending_review"] == [
        {"reason": "business_date_unproved", "field": "available_at",
         "member": original_member, "resolved_by": filed_member},
    ]
    assert operation_receipt(store, filed)["resolves_review"] == [
        {"reason": "business_date_unproved", "field": "available_at",
         "member": original_member, "resolved_by": filed_member},
    ]

    def read(ref):
        day = date(2024, 2, 5)
        return read_daily_facts(store, ref, "corporate_actions", codes=("SYNTH.SH",), start=day, end=day,
                                columns=("code", "d"), purpose="daily_archive")

    assert read(before)["rows"].empty
    assert read(before)["gaps"][0]["reason"] == "business_date_unproved"
    assert read(before)["gaps"][0]["sources"][0]["source_ref"] == "undated"
    assert read(after)["rows"].d.tolist() == [0.5]
    assert not read(after)["gaps"]


def test_daily_exchange_can_be_found_by_old_code(tmp_path):
    from hetu_data.daily_read import pin_daily, read_daily_facts

    store = DataStore(tmp_path)
    initialize_daily(store)
    store.config["products"]["filings"] = {"fee_class": "free", "permission": {"status": "declared_free"}}
    record = {"table": "share_exchanges", "values": {
        "from_code": "SYNTH.SH", "to_code": "CHANGED.SH", "effective_date": "2024-02-05", "event_id": "E1",
        "product_id": "filings", "available_at": "2024-01-31T15:00:00+08:00",
    }}
    publish_batch(store, operation_id="exchange", records=[record], originals=(), coverage=())
    day = date(2024, 2, 5)
    result = read_daily_facts(
        store, pin_daily(store), "share_exchanges", codes=("SYNTH.SH",), start=day, end=day,
        columns=("from_code", "to_code"), purpose="daily_archive",
    )
    assert result["rows"].to_dict("records") == [{"from_code": "SYNTH.SH", "to_code": "CHANGED.SH"}]


def test_daily_price_quality_does_not_discard_independent_volume(tmp_path):
    from hetu_data.daily_read import pin_daily, read_daily_facts
    from hetu_data.library import query_library

    store = DataStore(tmp_path)
    initialize_daily(store)
    day = date(2024, 1, 31)
    first = quote(99, "one", "2024-01-31T14:59:00+08:00",
                  open_raw=9.5, high_raw=10, low_raw=9, volume_shares=100)
    publish_batch(store, operation_id="bad-quote", records=[first], originals=(), coverage=())
    ref = pin_daily(store)
    read = read_daily_facts(store, ref, "daily_bars", codes=("SYNTH.SH",), start=day, end=day,
                            columns=("close_raw", "volume_shares"), purpose="daily_archive")
    assert read["rows"].close_raw.isna().all()
    assert read["rows"].volume_shares.tolist() == [100]
    assert read["gaps"][0]["reason"] == "invalid_ohlc"
    assert read["gaps"][0]["sources"][0]["value"] == 99
    result = query_library(store, ref, codes=("SYNTH.SH",), start=day, end=day, columns=("close_raw",))
    assert result["status"] == "limited"
    assert result["coverage"]["actual"] == 0
    assert "invalid_ohlc" in set(result["gaps"].reason)


def test_daily_calendar_keeps_common_and_market_specific_record_separate(tmp_path):
    from hetu_data.daily_read import calendar_schedule, pin_daily, read_daily_facts

    store = DataStore(tmp_path)
    initialize_daily(store)
    product = {"fee_class": "free", "permission": {"status": "declared_free"}}
    store.config["products"]["common"] = product
    store.config["products"]["shenzhen"] = dict(product, markets=["SZ"])
    day = date(2024, 1, 31)
    records = [
        {"table": "calendar", "values": {"date": str(day), "product_id": pid, "is_trading_day": flag}}
        for pid, flag in (("common", True), ("shenzhen", False))
    ]
    publish_batch(store, operation_id="sessions", records=records, originals=(), coverage=())
    ref = pin_daily(store)
    read = read_daily_facts(
        store, ref, "calendar", codes=(), start=day, end=day, columns=("product_id", "is_trading_day"),
        purpose="daily_archive",
    )
    assert not read["gaps"]
    assert read["rows"].set_index("product_id").is_trading_day.to_dict() == {"common": True, "shenzhen": False}
    schedule = calendar_schedule(store, ref.sequence, day, day, "daily_archive")
    assert schedule["SH"][str(day)] is True
    assert schedule["SZ"][str(day)] is False


def test_imported_action_notices_keep_independent_terms_and_page_date_roles(tmp_path):
    import json

    from streamlit.testing.v1 import AppTest

    from hetu_data.daily_read import pin_daily, read_daily_facts, read_daily_original

    policy = {"status": "declared_free", "allowed_uses": ["daily_archive", "factor_calculation"],
              "allowed_operations": ["read", "import", "evidence"]}
    (tmp_path / "data-products.json").write_text(json.dumps({"products": {"filings": {
        "provider": "local_file", "fee_class": "free", "permission": policy, "tables": ["corporate_actions"],
    }}}))
    store = DataStore(tmp_path)
    initialize_daily(store)
    csv = tmp_path / "actions.csv"
    csv.write_text(
        "code,ex_date,action_type,d,event_id,available_at,record_date,pay_date,stock_listing_date\n"
        "SYNTH.SH,2024-02-05,cash_dividend,0.5,d1,2024-02-03T11:00:00+08:00,2024-02-02,2024-02-06,2024-02-07\n"
        "SYNTH.SH,2024-02-05,cash_dividend,0.5,d2,2024-02-03T11:00:00+08:00,2024-02-02,2024-02-08,2024-02-09\n"
        "SYNTH.SH,2024-02-12,cash_dividend,0.5,d3,,,,\n"
    )
    manifest = tmp_path / "manifest.json"
    manifest.write_text(json.dumps({"items": [{
        "product_id": "filings", "table": "corporate_actions", "files": [csv.name],
        "source": {"name": "fixture", "obtained_at": "2024-02-03T16:00:00+08:00",
                   "permission_basis": "synthetic", "fee_class": "free"},
    }]}))
    store.import_files(manifest, (csv,))
    window = date(2024, 2, 8)
    page = AppTest.from_string(
        "from pathlib import Path\nfrom hetu_data import DataStore\n"
        "from hetu_data.ui.data_page import render_daily_inputs\n"
        f"render_daily_inputs(DataStore(Path({str(tmp_path)!r})))",
    ).run()
    page.selectbox(key="factor_browser_table").set_value("corporate_actions").run()
    axis = page.selectbox(key="factor_browser_axis_corporate_actions")
    assert {"record_date", "pay_date", "stock_listing_date"} <= set(axis.options)
    axis.set_value("pay_date")
    page.text_input(key="factor_browser_codes").set_value("SYNTH.SH")
    page.date_input(key="factor_browser_dates").set_value((window, window))
    fields = ["code", "pay_date", "d", "event_id"]
    page.multiselect(key="factor_browser_fields_corporate_actions").set_value(fields)
    page.button(key="factor_browser_query_submit").click().run()
    assert not page.exception
    assert page.dataframe[0].value[fields].to_dict("records") == [
        {"code": "SYNTH.SH", "pay_date": str(window), "d": 0.5, "event_id": "d2"},
    ]
    after = read_daily_facts(
        store, pin_daily(store), "corporate_actions", codes=("SYNTH.SH",), start=window, end=window,
        columns=tuple(fields), purpose="factor_calculation", axis="pay_date",
    )
    assert after["rows"].to_dict("records") == [
        {"code": "SYNTH.SH", "pay_date": str(window), "d": 0.5, "event_id": "d2"},
    ]
    pending_date = date(2024, 2, 12)
    pending = read_daily_facts(
        store, pin_daily(store), "corporate_actions", codes=("SYNTH.SH",), start=pending_date, end=pending_date,
        columns=("code", "ex_date", "d"), purpose="daily_archive",
    )
    assert pending["rows"].empty and pending["gaps"][0]["reason"] == "business_date_unproved"
    source = pending["gaps"][0]["sources"][0]
    address = {field: source[field] for field in ("day", "sequence", "ordinal")}
    assert read_daily_original(
        store, pin_daily(store), "corporate_actions", address, purpose="daily_archive",
    ) == csv.read_bytes()


def _import_action_fixture(root):
    import json

    policy = {"status": "declared_free", "allowed_uses": ["daily_archive", "factor_calculation"],
              "allowed_operations": ["read", "import", "evidence"]}
    (root / "data-products.json").write_text(json.dumps({"products": {"filings": {
        "provider": "local_file", "fee_class": "free", "permission": policy, "tables": ["corporate_actions"],
    }}}))
    store = DataStore(root)
    initialize_daily(store)

    def ingest(name, *, action="cash_dividend", ex_date="2024-02-05", cash=0.5, multiple=1,
               available_at="2024-02-03T11:00:00+08:00", pay_date="", notice="", event="", coordinate="",
               revision_id="", supersedes=""):
        csv = root / f"{name}.csv"
        csv.write_text(
            "code,ex_date,action_type,d,m,available_at,pay_date,announcement_ref,event_id\n"
            f"SYNTH.SH,{ex_date},{action},{cash},{multiple},{available_at},{pay_date},{notice},{event}\n"
        )
        manifest = root / f"{name}.json"
        manifest.write_text(json.dumps({"items": [{
            "product_id": "filings", "table": "corporate_actions", "files": [csv.name],
            "source": {"name": "fixture", "obtained_at": "2024-02-20T16:00:00+08:00",
                       "permission_basis": "synthetic", "fee_class": "free", "coordinate": coordinate,
                       "revision_id": revision_id, "supersedes": supersedes},
        }]}))
        return store.import_files(manifest, (csv,)), csv.read_bytes()

    return store, ingest


def test_sibling_action_cannot_resolve_a_pending_dividend(tmp_path):
    from hetu_data.daily_read import pin_daily, read_daily_facts, read_daily_original
    from hetu_data.daily_store import operation_receipt

    store, ingest = _import_action_fixture(tmp_path)
    original, raw = ingest("original", available_at="", notice="notice-123", coordinate="cash-line")
    undated = pin_daily(store)
    original_member, = operation_receipt(store, original)["members"]
    sibling, _ = ingest("sibling", action="split", cash=0, multiple=1.2, notice="notice-123", event="split-1",
                        coordinate="split-line")
    with_sibling = pin_daily(store)
    day = date(2024, 2, 5)

    def read(ref):
        return read_daily_facts(store, ref, "corporate_actions", codes=("SYNTH.SH",), start=day, end=day,
                                columns=("action_type", "d", "m", "event_id"), purpose="daily_archive")

    pending, = operation_receipt(store, original)["pending_review"]
    assert pending["resolved_by"] is None and pending["field"] == "available_at"
    assert not operation_receipt(store, sibling)["resolves_review"]
    visible = read(with_sibling)
    assert visible["rows"].event_id.tolist() == ["split-1"]
    gap, = visible["gaps"]
    assert gap["reason"] == "business_date_unproved" and gap["field"] == "available_at"
    assert read_daily_original(store, with_sibling, "corporate_actions", original_member,
                               purpose="daily_archive") == raw
    print("same notice: split-1 visible, original cash-dividend timestamp pending, original CSV readable")
    filed, _ = ingest("filed", notice="notice-123", event="cash-1", coordinate="cash-line")
    completed = read(pin_daily(store))
    assert not completed["gaps"]
    assert completed["rows"].set_index("event_id").d.to_dict() == {"split-1": 0.0, "cash-1": 0.5}
    closed, = operation_receipt(store, original)["pending_review"]
    assert closed["member"] == original_member
    assert closed["resolved_by"] == operation_receipt(store, filed)["members"][0]
    assert operation_receipt(store, filed)["resolves_review"] == [closed]
    assert read(undated)["rows"].empty and read(with_sibling)["gaps"][0]["reason"] == "business_date_unproved"
    print("matching cash filing: original and completion receipts cross-reference, current cash=0.5")


@pytest.mark.parametrize("proved", [False, True])
def test_payment_date_filter_does_not_hide_action_identity_competitors(tmp_path, proved):
    from datetime import datetime

    from streamlit.testing.v1 import AppTest

    from hetu_data.daily_read import pin_daily, read_daily_facts

    store, ingest = _import_action_fixture(tmp_path)
    pay_dates = ("2024-02-15", "2024-02-16")
    for index, pay_date in enumerate(pay_dates):
        ingest(f"cash-{index}", pay_date=pay_date, coordinate=f"cash-line-{index}", revision_id="original",
               available_at=f"2024-02-0{3 + index}T11:00:00+08:00")
    original = pin_daily(store)
    if proved:
        for index, pay_date in enumerate(pay_dates):
            ingest(f"proof-{index}", pay_date=pay_date, coordinate=f"cash-line-{index}", revision_id="proved",
                   supersedes="original", event=f"cash-{index}", available_at="2024-02-05T11:00:00+08:00")
    amended = pin_daily(store)
    page = AppTest.from_string(
        "from pathlib import Path\nfrom hetu_data import DataStore\n"
        "from hetu_data.ui.data_page import render_daily_inputs\n"
        f"render_daily_inputs(DataStore(Path({str(tmp_path)!r})))",
    ).run()
    page.selectbox(key="factor_browser_table").set_value("corporate_actions").run()
    fields = ["code", "ex_date", "pay_date", "d"]
    for axis, date_text in (("pay_date", "2024-02-15"), ("pay_date", "2024-02-16"), ("ex_date", "2024-02-05")):
        window = date.fromisoformat(date_text)
        read = read_daily_facts(
            store, amended, "corporate_actions", codes=("SYNTH.SH",), start=window, end=window,
            columns=tuple(fields), purpose="factor_calculation", axis=axis,
        )
        expected = [0.5, 0.5] if axis == "ex_date" else [0.5]
        assert read["rows"].d.tolist() == (expected if proved else [])
        previous = read_daily_facts(
            store, original, "corporate_actions", codes=("SYNTH.SH",), start=window, end=window,
            columns=tuple(fields), purpose="factor_calculation", axis=axis,
        )
        previous_gaps = [gap for gap in previous["gaps"] if gap["reason"] == "event_identity_unproved"]
        assert previous["rows"].empty and len(previous_gaps) == (2 if axis == "ex_date" else 1)
        if proved:
            prior_cutoff = read_daily_facts(
                store, amended, "corporate_actions", codes=("SYNTH.SH",), start=window, end=window,
                columns=tuple(fields), purpose="factor_calculation", axis=axis,
                as_of=datetime.fromisoformat("2024-02-05T10:59:59+08:00"),
            )
            assert prior_cutoff["rows"].empty and prior_cutoff["gaps"] == previous["gaps"]
        print(f"{axis}={window}, sequence={original.sequence}→{amended.sequence}: "
              f"old_gaps={len(previous_gaps)}, cash={read['rows'].d.tolist()}, gaps={read['gaps']}")
        assert ("event_identity_unproved" in {gap["reason"] for gap in read["gaps"]}) is not proved
        page.selectbox(key="factor_browser_axis_corporate_actions").set_value(axis)
        page.text_input(key="factor_browser_codes").set_value("SYNTH.SH")
        page.date_input(key="factor_browser_dates").set_value((window, window))
        page.multiselect(key="factor_browser_fields_corporate_actions").set_value(fields)
        page.button(key="factor_browser_query_submit").click().run()
        assert not page.exception
        assert any(f"{len(read['rows'])} 条获准记录" in caption.value for caption in page.caption)
        if proved:
            assert sorted(page.dataframe[0].value["d"].tolist()) == sorted(read["rows"].d.tolist())
            assert set(page.dataframe[0].value[axis]) == {str(window)}
            assert not page.json
        else:
            assert not page.dataframe
            assert any("event_identity_unproved" in element.value for element in page.json)
