"""Exercise after-close publications with synthetic local sources."""

import json
from datetime import date
from io import BytesIO

import pytest
from hetu_data.library import publish_library
from hetu_data.store import DataStore as KernelStore

from after_close_cases import JAN, make_after_close_source
from hetu_quant.after_close import generate_after_close, read_after_close
from hetu_quant.data import AccessDenied, DataStore


def _asset(store, ref, *tables):
    return dict(root=str(store.root), snapshot_id=ref.snapshot_id, tables=list(tables))


@pytest.fixture
def no_after_close_ranking(monkeypatch):
    def unexpected(*args, **kwargs):
        pytest.fail("本轮隔离盘后验收不得执行榜单")

    monkeypatch.setattr("hetu_quant.after_close.run_ranking", unexpected)
    monkeypatch.setattr("hetu_quant.ranking.run_ranking", unexpected)
    monkeypatch.setattr("hetu_quant.ranking._score_table", unexpected)
    monkeypatch.setattr("hetu_quant.ranking._finalize_table", unexpected)
    monkeypatch.setattr("hetu_quant.worker._execute_ranking", unexpected)
    # These fixtures deliberately omit the matching boards/memberships/index package.
    # DailyRef dispatch can try ranking without that package. Exercise its normal missing-input branch.
    monkeypatch.setattr("hetu_quant.after_close._ranking_input", lambda *args: None)


def _generate_c7f7461_shape(store, source, *, trade_date, output_root):
    """Use the c7f7461 JSON contract in the portable regression fixture."""
    ref = generate_after_close(store, source, trade_date=trade_date, output_root=output_root)
    path = output_root / "results" / ref.result_id / "result.json"
    release = json.loads(path.read_bytes())
    release.pop("_signal_basis", None)
    if previous := release["previous"]:
        keys = ("signal_date", "targets", "origin", "result_id", "computed_at",
                "source_id" if previous["origin"] == "recomputed" else "export_allowed")
        release["previous"] = {key: previous[key] for key in keys}
    path.write_text(json.dumps(release), encoding="utf-8")
    return ref


@pytest.mark.parametrize("origin", ["recomputed", "saved"])
def test_c7f7461_after_close_history(tmp_path, monkeypatch, no_after_close_ranking, origin):
    from zipfile import ZipFile

    from streamlit.testing.v1 import AppTest

    from hetu_quant.reporting import deferred_result_download
    from test_web_workflow import APP_PATH, _text

    root = tmp_path / "research"
    store, fixed = make_after_close_source(tmp_path / "data", prior=True)
    prior_store, prior_fixed = store, fixed
    prior_ref = None
    if origin == "saved":
        prior_store, prior_fixed = make_after_close_source(tmp_path / "earlier", prior=True)
        prior_ref = _generate_c7f7461_shape(prior_store, prior_fixed,
                                           trade_date=date(2023, 12, 29), output_root=root)
    ref = _generate_c7f7461_shape(store, fixed, trade_date=JAN, output_root=root)
    result_dir = root / "results"
    raw = json.loads((result_dir / ref.result_id / "result.json").read_bytes())
    previous = raw["previous"]
    weights = {"VOL_02": 0.5, "VOL_03": 0.5}
    changes = {"VOL_01": "入选", "VOL_02": "保留", "VOL_03": "退出"}
    prior_id = prior_ref.result_id if prior_ref else None
    assert previous["origin"] == origin and previous["result_id"] == prior_id
    assert previous["signal_date"] == "2023-12-29" and previous["computed_at"]
    assert {"input", "_signal_basis", "data_nature"}.isdisjoint(previous)
    assert "_signal_basis" not in raw
    assert {row["code"]: row["target_weight"] for row in previous["targets"]} == weights
    assert {row["code"]: row["change"] for row in raw["changes"]} == changes
    if prior_ref:
        prior_release = json.loads((result_dir / prior_id / "result.json").read_bytes())
        assert prior_release["target"]["targets"] == previous["targets"]
    else:
        assert previous["source_id"] == raw["source"]["id"]

    conflicting = []
    if origin == "recomputed":
        assert previous["source_id"]
        for name, override in (
            ("old-source-conflict", {"source_id": "another-snapshot"}),
            ("new-source-conflict", {"input": dict(raw["source"], root=str(tmp_path / "missing-root"))}),
        ):
            bad_ref = type(ref)(name, root, ref.status)
            directory = result_dir / name
            directory.mkdir()
            (directory / "result.json").write_text(json.dumps({
                **raw, "result_id": name, "previous": {**previous, **override},
            }), encoding="utf-8")
            conflicting.append(bad_ref)
    originals = {path: path.read_bytes() for path in result_dir.rglob("*") if path.is_file()}

    def no_recomputation(*args, **kwargs):
        pytest.fail("重开 c7f7461 的发布时不得再计算信号或搜索上期")

    monkeypatch.setattr("hetu_quant.after_close.build_signal_targets", no_recomputation)
    monkeypatch.setattr("hetu_quant.after_close._previous", no_recomputation)
    monkeypatch.setenv("HETU_DATA_ROOT", str(store.root))
    monkeypatch.setenv("HETU_QUANT_ROOT", str(root))
    page = AppTest.from_file(str(APP_PATH), default_timeout=60).run()
    page.sidebar.radio[0].set_value("结果与导出").run()
    page.selectbox(key="result_select").set_value(ref.result_id).run()

    expected_source = f"上期性质 离线合成样例 · 上期固定输入 {prior_fixed.snapshot_id}"

    def check_disclosed():
        viewed = read_after_close(ref)
        try:
            with ZipFile(BytesIO(deferred_result_download(ref))) as archive:
                exported = json.loads(archive.read("result.json"))
        except PermissionError:
            exported = None
        displayed_weights = [(row["code"], row["target_weight"]) for row in viewed["previous"]["targets"]]
        print(f"{origin}: fixed={viewed['previous'].get('input')}, "
              f"targets={displayed_weights}, "
              f"limit={viewed['previous'].get('restricted_reason')}, zip={exported is not None}, "
              f"page={[row for row in _text(page).splitlines() if '上期性质' in row]}")
        text = _text(page)
        assert not page.exception and expected_source in text
        assert "上期明细受限" not in text
        shown_prior = next(line for line in text.splitlines() if "上次有效信号" in line)
        assert "2023-12-29" in shown_prior and previous["computed_at"] in shown_prior
        if prior_id:
            assert prior_id in shown_prior
        assert all(viewed["previous"][key] == value for key, value in previous.items())
        assert viewed["previous"]["input"] == {
            "kind": "snapshot", "id": prior_fixed.snapshot_id, "root": str(prior_store.root.resolve()),
        }
        assert viewed["previous"]["data_nature"] == "离线合成样例"
        assert viewed["changes"] == raw["changes"]
        assert any(dict(zip(table.value.code, table.value.target_weight, strict=True)) == weights
                   for table in page.dataframe if "target_weight" in table.value)
        table = next(table.value for table in page.dataframe if "prior_weight" in table.value)
        assert dict(zip(table.code, table.change, strict=True)) == changes
        assert exported is not None
        assert exported["previous"] == viewed["previous"] and exported["changes"] == raw["changes"]
        assert "_signal_basis" not in exported and "_signal_basis" not in exported["previous"]

    check_disclosed()
    policy = prior_store.root / "data-products.json"
    granted = policy.read_bytes()
    narrowed = json.loads(granted)
    for product in narrowed["products"].values():
        if product.get("tables") == ["daily_bars"]:
            product["permission"]["allowed_uses"] = ["daily_archive"]
    policy.write_text(json.dumps(narrowed), encoding="utf-8")
    page.run()
    restricted = read_after_close(ref)
    assert not page.exception and "上期明细受限" in _text(page)
    assert restricted["previous"]["targets"] == [] and restricted["previous"]["restricted_reason"]
    assert all(row["code"] != "VOL_03" and row.get("prior_weight") is None and row.get("prior_code") is None
               for row in restricted["changes"])
    close = next(row["close_raw"] for row in restricted["observations"] if row["code"] == "VOL_01")
    assert close == 10
    observations = next(table.value for table in page.dataframe if {"code", "close_raw"} <= set(table.value))
    assert observations.loc[observations.code.eq("VOL_01"), "close_raw"].tolist() == [10]
    assert not any("VOL_03" in table.value.code.values for table in page.dataframe
                   if "prior_weight" in table.value or "target_weight" in table.value)
    with pytest.raises(PermissionError):
        deferred_result_download(ref)
    print(f"{origin} 撤权：上期 0 行，退出信息不可见，独立收盘 {close:g} 元，ZIP 拒绝")
    policy.write_bytes(granted)
    page.run()
    check_disclosed()

    for bad_ref in conflicting:
        page.selectbox(key="result_select").set_value(bad_ref.result_id).run()
        broken = read_after_close(bad_ref)
        assert not page.exception and "上期明细受限" in _text(page)
        assert broken["previous"]["targets"] == []
        if bad_ref.result_id == "old-source-conflict":
            assert "上期固定输入 待证" in _text(page) and "another-snapshot" not in _text(page)
        assert all(row["code"] != "VOL_03" and row["change"] == "受限" for row in broken["changes"])
        with pytest.raises(PermissionError):
            deferred_result_download(bad_ref)
        print(f"{bad_ref.result_id}：上期受限，ZIP 拒绝")
    assert {path: path.read_bytes() for path in result_dir.rglob("*") if path.is_file()} == originals
    print(f"{origin}：重开、刷新、下载与恢复后新增发布 0，原件字节一致，计算和搜索均未触发守卫")


@pytest.mark.parametrize("kind", ["library", "daily"])
def test_c7f7461_after_close_fixed_source_id(tmp_path, monkeypatch, no_after_close_ranking, kind):
    from after_close_cases import make_revision_library
    from hetu_quant.daily_research import daily_id

    if kind == "library":
        store, fixed = make_revision_library(tmp_path / "library")
        source_id = fixed.library_id
        expected = dict(kind=kind, id=source_id, root=str(fixed.root.resolve()))
    else:
        from hetu_data.daily_read import pin_daily
        from hetu_data.daily_store import publish_batch

        store, fixed = _daily_month_end_root(tmp_path / "daily", spare=False)
        source_id = daily_id(fixed)
        expected = dict(kind=kind, id=f"{fixed.root_id}/{fixed.sequence}", root=str(fixed.root.resolve()),
                        root_id=fixed.root_id, sequence=fixed.sequence)
    root = tmp_path / "research"
    ref = _generate_c7f7461_shape(store, fixed, trade_date=date(2024, 2, 1), output_root=root)
    path = root / "results" / ref.result_id / "result.json"
    original = path.read_bytes()
    saved = json.loads(original)["previous"]
    assert saved["origin"] == "recomputed" and saved["source_id"] == source_id
    assert "input" not in saved and "_signal_basis" not in saved
    if kind == "daily":
        publish_batch(store, operation_id="later-empty-coverage", records=(), originals=(), coverage=[
            dict(table="corporate_actions", product_id="test_bt_actions", available_at="2024-02-02T15:00:00+08:00",
                 partition="code=VOL_01", coverage=["2024-02-02", "2024-02-02"]),
        ])
        assert pin_daily(store).sequence > fixed.sequence

    def forbidden(*args, **kwargs):
        pytest.fail("固定旧来源读回不得重算或重搜")

    monkeypatch.setattr("hetu_quant.after_close.build_signal_targets", forbidden)
    monkeypatch.setattr("hetu_quant.after_close._previous", forbidden)
    previous = read_after_close(ref)["previous"]
    assert previous["input"] == expected
    assert previous["signal_date"] == str(JAN) and previous["targets"] == saved["targets"]
    assert path.read_bytes() == original
    print(f"{kind}：旧 source_id {source_id} 读回固定输入 {expected['id']}，目标保持原值")


@pytest.mark.parametrize("mode", ["reject", "fallback", "restricted-saved", "same-nature", "unused-cap"])
def test_recomputed_previous_uses_historical_daily_nature(tmp_path, no_after_close_ranking, mode):
    # Only the signal day uses the sample caps. Observation days use ordinary sources.
    store, fixed = _daily_month_end_root(
        tmp_path / "days", natures=None if mode in {"same-nature", "unused-cap"} else {"market_cap": "离线合成样例"},
    )
    if mode == "unused-cap":
        from hetu_data.daily_read import pin_daily
        from hetu_data.daily_store import publish_batch

        product_id = next(key for key, product in store.config["products"].items()
                          if product.get("tables") == ["market_cap"])
        publish_batch(store, operation_id="unused-cap", originals=(), coverage=(), records=[dict(
            table="market_cap", source="synthetic", authority=dict(data_nature="离线合成样例"),
            values=dict(product_id=product_id, code="NOT_IN_POOL", date="2023-12-29",
                        available_at="2023-12-29T14:55:00+08:00", market_cap_cny=9_000_000_000),
        )])
        fixed = pin_daily(store)
    root = tmp_path / "research"
    if mode in {"fallback", "restricted-saved"}:
        tables = tuple(store.config["products"][key]["tables"][0] for key in store.config["products"]
                       if store.config["products"][key].get("tables"))
        old, ref = make_after_close_source(tmp_path / "earlier", prior=True, nature_by_table=dict.fromkeys(tables))
        december = generate_after_close(old, ref, trade_date=date(2023, 12, 29), output_root=root)
        if mode == "restricted-saved":
            jan_store, jan_ref = make_after_close_source(tmp_path / "jan", nature_by_table=dict.fromkeys(tables))
            january = generate_after_close(jan_store, jan_ref, trade_date=JAN, output_root=root)
            assert read_after_close(january)["target"]["status"] == "ready"
            policy = jan_store.root / "data-products.json"
            narrowed = json.loads(policy.read_bytes())
            for product in narrowed["products"].values():
                if product.get("tables") == ["daily_bars"]:
                    product["permission"]["allowed_uses"] = ["daily_archive"]
            policy.write_text(json.dumps(narrowed))
    result = generate_after_close(store, fixed, trade_date=date(2024, 2, 1), output_root=root)
    raw = json.loads((root / "results" / result.result_id / "result.json").read_text())
    assert raw["data_nature"] == "已发布本地输入"
    assert raw["target"]["status"] == "ordinary" and raw["changes"] == []
    prior = raw["previous"]
    print(f"{mode}: previous={prior and {k: prior[k] for k in ('origin', 'signal_date', 'data_nature', 'targets')}}, "
          f"gap={raw['previous_gap']}")
    if mode in {"fallback", "restricted-saved"}:
        assert raw["previous"]["result_id"] == december.result_id
        assert raw["previous"]["signal_date"] == "2023-12-29"
        assert raw["previous"]["origin"] == "saved" and raw["previous"]["data_nature"] == raw["data_nature"]
        assert {row["code"]: row["target_weight"] for row in raw["previous"]["targets"]} == {
            "VOL_02": 0.5, "VOL_03": 0.5,
        }
    elif mode == "reject":
        assert raw["previous"] is None and "2024-01-31 混合来源" in raw["previous_gap"]
    else:
        assert prior["origin"] == "recomputed" and prior["signal_date"] == str(JAN)
        assert prior["data_nature"] == raw["data_nature"] and prior["input"]["sequence"] == fixed.sequence
        assert prior["cutoff"] == "2024-01-31T15:00:00+08:00" and prior["computed_at"]
        assert {row["code"]: row["target_weight"] for row in prior["targets"]} == {"VOL_01": 0.25, "VOL_02": 0.75}


@pytest.mark.parametrize("origin", ["saved", "recomputed"])
def test_previous_reopen_is_read_only_and_masks_the_exit(tmp_path, monkeypatch, no_after_close_ranking, origin):
    from zipfile import ZipFile

    from streamlit.testing.v1 import AppTest

    from hetu_quant.reporting import deferred_result_download
    from test_web_workflow import APP_PATH, _text

    root = tmp_path / "research"
    store, fixed = make_after_close_source(tmp_path / "data", prior=True)
    prior_store = store
    saved = None
    if origin == "saved":
        prior_store, prior_fixed = make_after_close_source(tmp_path / "saved-data", prior=True)
        saved = generate_after_close(prior_store, prior_fixed, trade_date=date(2023, 12, 29), output_root=root)
    ref = generate_after_close(store, fixed, trade_date=JAN, output_root=root)
    originals = {path: path.read_bytes() for path in (root / "results").glob("*/result.json")}
    raw = json.loads(originals[root / "results" / ref.result_id / "result.json"])
    previous = raw["previous"]
    assert previous["origin"] == origin and previous["signal_date"] == "2023-12-29"
    assert previous["data_nature"] == "离线合成样例"
    assert {row["code"]: row["target_weight"] for row in previous["targets"]} == {"VOL_02": 0.5, "VOL_03": 0.5}
    assert {row["code"]: row["change"] for row in raw["changes"]} == {
        "VOL_01": "入选", "VOL_02": "保留", "VOL_03": "退出",
    }

    # Count the actual bound calculation and search functions only after publication.
    import hetu_quant.after_close as close_module

    calls = []
    for name in ("build_signal_targets", "_previous"):
        original = getattr(close_module, name)

        def record(*args, _name=name, _original=original, **kwargs):
            calls.append(_name)
            return _original(*args, **kwargs)

        monkeypatch.setattr(close_module, name, record)

    monkeypatch.setenv("HETU_DATA_ROOT", str(store.root))
    monkeypatch.setenv("HETU_QUANT_ROOT", str(root))
    page = AppTest.from_file(str(APP_PATH), default_timeout=60).run()
    page.sidebar.radio[0].set_value("结果与导出").run()
    page.selectbox(key="result_select").set_value(ref.result_id).run()
    visible = read_after_close(ref)
    assert visible["previous"]["targets"] == previous["targets"]
    assert visible["changes"] == raw["changes"]
    assert any({"prior_code", "prior_weight"} <= set(frame.value) for frame in page.dataframe)
    with ZipFile(BytesIO(deferred_result_download(ref))) as archive:
        assert json.loads(archive.read("result.json"))["previous"] == visible["previous"]

    policy = prior_store.root / "data-products.json"
    initial_policy = policy.read_bytes()
    narrowed = json.loads(initial_policy)
    for product in narrowed["products"].values():
        if product.get("tables") == ["daily_bars"]:
            product["permission"]["allowed_uses"] = ["daily_archive"]
    policy.write_text(json.dumps(narrowed))
    page.run()
    restricted = read_after_close(ref)
    print(f"{origin}: reopen_calls={calls}, projected_changes={restricted['changes']}")
    assert not page.exception and "上期明细受限" in _text(page)
    assert restricted["previous"]["targets"] == []
    if saved:
        assert {row["code"] for row in restricted["changes"]} == {"VOL_01", "VOL_02"}
        assert all(row["change"] == "受限" and row["prior_code"] is None and row["prior_weight"] is None
                   for row in restricted["changes"])
        page_changes = next(frame.value for frame in page.dataframe if "prior_weight" in frame.value)
        assert "VOL_03" not in page_changes.code.values
        page.selectbox(key="result_select").set_value(saved.result_id).run()
        reopened_original = read_after_close(saved)
        assert not reopened_original["target"]["targets"] and not reopened_original["target"]["candidates"]
        assert reopened_original["observations"] and any("信号明细受限" in item.value for item in page.warning)
        assert not any("target_weight" in frame.value for frame in page.dataframe)
        with pytest.raises(PermissionError):
            deferred_result_download(saved)
        page.selectbox(key="result_select").set_value(ref.result_id).run()
    else:
        assert restricted["target"]["targets"] == [] and restricted["changes"] == []
    assert next(row for row in restricted["observations"] if row["code"] == "VOL_01")["close_raw"] == 10
    with pytest.raises(PermissionError):
        deferred_result_download(ref)

    policy.write_bytes(initial_policy)
    page.run()
    restored = read_after_close(ref)
    assert restored["previous"]["targets"] == previous["targets"] and restored["changes"] == raw["changes"]
    if saved:
        assert read_after_close(saved)["target"]["targets"] == previous["targets"]
    assert not page.exception and "上期明细受限" not in _text(page)
    assert calls == []
    assert {path: path.read_bytes() for path in (root / "results").glob("*/result.json")} == originals


def test_previous_disclosure_checks_legacy_suspension_field(tmp_path, no_after_close_ranking):
    from after_close_cases import FEB

    root = tmp_path / "research"
    old, old_fixed = make_after_close_source(tmp_path / "jan", suspended_code="VOL_20",
                                            missing_observations=("VOL_20",))
    earlier = generate_after_close(old, old_fixed, trade_date=JAN, output_root=root)
    source, fixed = make_after_close_source(tmp_path / "feb", bars_through=FEB)
    result = generate_after_close(source, fixed, trade_date=FEB, output_root=root)
    original = read_after_close(earlier)
    assert original["target"]["status"] == "ready"
    assert any(gap.get("code") == "VOL_20" and gap.get("reason") == "月末有证停牌"
               for gap in original["target"]["gaps"])
    assert read_after_close(result)["previous"]["targets"] == original["target"]["targets"]
    policy = old.root / "data-products.json"
    granted = policy.read_bytes()
    narrowed = json.loads(granted)
    for product in narrowed["products"].values():
        if product.get("tables") == ["security_status"]:
            from hetu_quant.data import TABLE_SCHEMAS

            product["permission"]["allowed_fields"] = [
                field for field in TABLE_SCHEMAS["security_status"]["columns"] if field != "is_suspended"
            ]
    policy.write_text(json.dumps(narrowed))
    assert read_after_close(earlier)["target"]["targets"] == []
    restricted = read_after_close(result)
    assert restricted["previous"]["targets"] == [] and restricted["observations"]
    policy.write_bytes(granted)
    assert read_after_close(result)["previous"]["targets"] == original["target"]["targets"]
    print("撤销旧快照 security_status.is_suspended，原信号及引用均受限，恢复后按原信号读回。")


def test_revision_signal_does_not_disclose_restricted_original_targets(tmp_path, no_after_close_ranking):
    root = tmp_path / "research"
    old, old_fixed = make_after_close_source(tmp_path / "original")
    original = generate_after_close(old, old_fixed, trade_date=JAN, output_root=root)
    new, new_fixed = make_after_close_source(tmp_path / "revised", suspended_code="VOL_01",
                                            missing_observations=("VOL_01",))
    revision = generate_after_close(new, new_fixed, trade_date=JAN, output_root=root, revision_of=original.result_id)
    files = {path: path.read_bytes() for path in (root / "results").glob("*/result.json")}
    visible = read_after_close(revision)
    assert any(row["field"] == "target_weight" and row["code"] == "VOL_01" and row["before"] == 0.25
               for row in visible["revision_changes"])
    # Excluding one of the 20 eligible instruments leaves 19 and only the lowest-volatility seat.
    assert {row["code"]: row["target_weight"] for row in visible["target"]["targets"]} == {"VOL_02": 1.0}
    policy = old.root / "data-products.json"
    granted = policy.read_bytes()
    narrowed = json.loads(granted)
    for product in narrowed["products"].values():
        if product.get("tables") == ["daily_bars"]:
            product["permission"]["allowed_uses"] = ["daily_archive"]
    policy.write_text(json.dumps(narrowed))
    limited = read_after_close(revision)
    assert limited["revision_signal_limit"] and limited["target"]["targets"] == visible["target"]["targets"]
    assert all(row["field"] not in {"rank", "signal_value", "target_weight"} for row in limited["revision_changes"])
    assert limited["observations"]
    policy.write_bytes(granted)
    assert read_after_close(revision)["revision_changes"] == visible["revision_changes"]
    assert all(path.read_bytes() == contents for path, contents in files.items())


def test_daily_recomputed_export_rechecks_only_signal_use(tmp_path, no_after_close_ranking):
    from zipfile import ZipFile

    from hetu_quant.reporting import deferred_result_download

    store, fixed = _daily_month_end_root(tmp_path / "days")
    policy = store.root / "data-products.json"
    config = json.loads(policy.read_bytes())
    for product in config["products"].values():
        product["permission"]["allowed_operations"] = ["read", "download"]
    policy.write_text(json.dumps(config))
    ref = generate_after_close(store, fixed, trade_date=date(2024, 2, 1), output_root=tmp_path / "research")
    expected = {"VOL_01": 0.25, "VOL_02": 0.75}
    # The fixture's competing 99-unit quote is restricted to ranking and never participates here.
    with ZipFile(BytesIO(deferred_result_download(ref))) as archive:
        result = json.loads(archive.read("result.json"))
        assert {row["code"]: row["target_weight"] for row in result["previous"]["targets"]} == expected
    for product in config["products"].values():
        if product.get("tables") == ["market_cap"]:
            product["permission"]["allowed_operations"] = ["read"]
    policy.write_text(json.dumps(config))
    result = read_after_close(ref)
    assert {row["code"]: row["target_weight"] for row in result["previous"]["targets"]} == expected
    with pytest.raises(PermissionError):
        deferred_result_download(ref)
    print("无关行情产品不影响 ZIP；撤回实际市值下载权后，页面上期权重仍为 25%/75%，下载被拒。")


def test_after_close_click_reconfirms_nature_before_publish(tmp_path, monkeypatch, no_after_close_ranking):
    from streamlit.testing.v1 import AppTest

    from test_web_workflow import APP_PATH, _after_close_form, _displayed_input

    store, fixed = _daily_month_end_root(tmp_path / "days", natures={"market_cap": "离线合成样例"})
    root = tmp_path / "research"
    original = generate_after_close(store, fixed, trade_date=JAN, output_root=root)
    original_path = root / "results" / original.result_id / "result.json"
    original_bytes = original_path.read_bytes()
    policy = store.root / "data-products.json"
    granted = policy.read_bytes()
    restricted = json.loads(granted)
    for product in restricted["products"].values():
        if product.get("tables") == ["market_cap"]:
            product["permission"]["allowed_uses"].remove("low_volatility_preparation")

    page = _after_close_form(monkeypatch, store.root, root)
    page.selectbox(key="after_close_source").set_value("按日数据")
    page.date_input(key="after_close_trade_date").set_value(JAN).run()
    assert "混合来源" in _displayed_input(page)
    policy.write_text(json.dumps(restricted))
    page.button(key="after_close_generate").click().run()
    print("generation files after unconfirmed change:", len(list((root / "results").glob("*/result.json"))))
    assert not page.exception and len(list((root / "results").glob("*/result.json"))) == 1
    assert any("混合来源" in item.value and "已发布本地输入" in item.value for item in page.error)
    with pytest.raises(ValueError, match="已确认来源性质 混合来源，生成时为 已发布本地输入"):
        generate_after_close(store, fixed, trade_date=JAN, output_root=root, expected_nature="混合来源")
    page.run()
    assert len(list((root / "results").glob("*/result.json"))) == 1
    page.button(key="after_close_generate").click().run()
    generated = page.session_state["after_close_result"]
    value = json.loads((root / "results" / generated / "result.json").read_text())
    assert (value["source"]["sequence"], value["trade_date"], value["data_nature"], value["revision_of"]) == (
        fixed.sequence, str(JAN), "已发布本地输入", None,
    )
    assert len(list((root / "results").glob("*/result.json"))) == 2

    policy.write_bytes(granted)
    page = AppTest.from_file(str(APP_PATH), default_timeout=180).run()
    page.sidebar.radio[0].set_value("结果与导出").run()
    page.selectbox(key="result_select").set_value(original.result_id).run()
    assert "混合来源" in _displayed_input(page)
    policy.write_text(json.dumps(restricted))
    page.button(key="after_close_revise").click().run()
    assert not page.exception and len(list((root / "results").glob("*/result.json"))) == 2
    assert any("混合来源" in item.value and "已发布本地输入" in item.value for item in page.error)
    page.run()
    assert len(list((root / "results").glob("*/result.json"))) == 2
    page.button(key="after_close_revise").click().run()
    revision = page.selectbox(key="result_select").value
    value = json.loads((root / "results" / revision / "result.json").read_text())
    assert (value["source"]["sequence"], value["trade_date"], value["data_nature"], value["revision_of"]) == (
        fixed.sequence, str(JAN), "已发布本地输入", original.result_id,
    )
    assert len(list((root / "results").glob("*/result.json"))) == 3
    assert original_path.read_bytes() == original_bytes
    print(f"新生成和另存修订各自拦截 0 份增量，刷新 0，复核后各 1 份。"
          f"生成 {generated}，修订 {revision}，原发布 {original.result_id} 字节一致，固定序号 {fixed.sequence}。")


@pytest.mark.parametrize("changed", ["publication", "through", "empty_through", "source_root", "daily_sequence"])
def test_after_close_evaluation_reconfirms_changed_input(tmp_path, monkeypatch, no_after_close_ranking, changed):
    import shutil

    from hetu_data.daily_read import pin_daily
    from hetu_data.daily_store import initialize_daily, publish_batch
    from streamlit.testing.v1 import AppTest

    from hetu_quant.after_close import list_after_close_evidence, read_after_close_evidence
    from test_web_workflow import APP_PATH

    through = date(2024, 2, 1)
    store, fixed = make_after_close_source(tmp_path / "data")
    root = tmp_path / "research"
    shown = generate_after_close(store, fixed, trade_date=JAN, output_root=root)
    selected = shown
    if changed == "publication":
        selected = generate_after_close(store, fixed, trade_date=JAN, output_root=root)
        assert selected.result_id != shown.result_id
    source_root = store.root
    if changed == "source_root":
        source_root = tmp_path / "active-source"
        source_root.symlink_to(store.root, target_is_directory=True)
    elif changed == "daily_sequence":
        source_root = tmp_path / "daily-source"
        source_root.mkdir()
        (source_root / "data-products.json").write_text(json.dumps(store.config), encoding="utf-8")
        store = DataStore(source_root)
        initialize_daily(store)
        fixed = pin_daily(store)
    monkeypatch.setenv("HETU_QUANT_ROOT", str(root))
    monkeypatch.setenv("HETU_DATA_ROOT", str(source_root))
    page = AppTest.from_file(str(APP_PATH), default_timeout=60).run()
    page.sidebar.radio(key="page_nav").set_value("结果与导出").run()
    page.selectbox(key="result_select").set_value(shown.result_id)
    page.date_input(key="after_close_evaluation_through").set_value(through).run()

    if changed == "publication":
        page.selectbox(key="result_select").set_value(selected.result_id)
    elif changed == "through":
        through = date(2024, 2, 2)
        page.date_input(key="after_close_evaluation_through").set_value(through)
    elif changed == "empty_through":
        page.date_input(key="after_close_evaluation_through").set_value(None)
    elif changed == "source_root":
        other_root = tmp_path / "other-source"
        shutil.copytree(store.root, other_root)
        source_root.unlink()
        source_root.symlink_to(other_root, target_is_directory=True)
    else:
        publish_batch(store, operation_id="evaluation-new-day", originals=(), coverage=(), records=[{
            "table": "daily_bars", "source": "synthetic", "values": {
                "product_id": "test_bt_daily", "code": "VOL_01", "date": "2024-02-02", "close_raw": 10,
                "available_at": "2024-02-02T15:00:00+08:00",
            },
        }])
        newer = pin_daily(store)
        assert newer.sequence > fixed.sequence
        fixed = newer
        page.run()
        page.button(key="after_close_followup_daily_switch").click()

    page.button(key="after_close_evaluate").click().run()
    assert not page.exception
    for result_id in {shown.result_id, selected.result_id}:
        assert not list_after_close_evidence(root, result_id)
    assert not list((root / "after-close-evaluations").glob("*/evaluation.json"))
    assert any("评价未发布" in error.value and "重新" in error.value for error in page.error)

    page.run()
    assert not list((root / "after-close-evaluations").glob("*/evaluation.json"))
    if changed == "empty_through":
        assert page.button(key="after_close_evaluate").proto.disabled
        page.date_input(key="after_close_evaluation_through").set_value(through).run()
    page.button(key="after_close_evaluate").click().run()
    assert not page.exception and not page.error
    link, = list_after_close_evidence(root, selected.result_id)
    published = read_after_close_evidence(root, link)
    assert (published["publication_id"], published["through"]) == (selected.result_id, str(through))
    source_id = f"daily-{fixed.root_id}-{fixed.sequence}" if changed == "daily_sequence" else fixed.snapshot_id
    assert (published["source"]["root"], published["source"]["id"]) == (str(source_root.resolve()), source_id)
    assert {row["status"] for row in published["horizons"]} == {"pending"}
    assert len(list((root / "after-close-evaluations").glob("*/evaluation.json"))) == 1


def test_after_close_rejects_nature_change_during_generation(tmp_path, monkeypatch, no_after_close_ranking):
    import hetu_quant.after_close as close_module

    day = date(2024, 2, 1)
    # The ordinary calendar and the sample bars both participate until the archive grant is removed.
    store, fixed = _daily_month_end_root(tmp_path / "days", bars_through=day,
                                        natures={"daily_bars": "离线合成样例"})
    root = tmp_path / "research"
    policy = store.root / "data-products.json"
    narrowed = json.loads(policy.read_bytes())
    for product in narrowed["products"].values():
        if product.get("tables") == ["daily_bars"]:
            product["permission"]["allowed_uses"].remove("daily_archive")
    read_observations = close_module._read_observations

    def change_before_observations(*args, **kwargs):
        # Only change timing of the real grant update. Production readers make their own decisions.
        policy.write_text(json.dumps(narrowed))
        return read_observations(*args, **kwargs)

    monkeypatch.setattr(close_module, "_read_observations", change_before_observations)
    with pytest.raises(ValueError, match="已确认来源性质 混合来源，生成时为 已发布本地输入"):
        generate_after_close(store, fixed, trade_date=day, output_root=root, expected_nature="混合来源")
    assert not list((root / "results").iterdir())
    print("生成读行情前才撤权，落盘前复核性质变化，新增盘后发布 0。")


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
    page.run()
    shown = next(str(item.value) for item in page.markdown if "本次输入" in str(item.value))
    assert "按日数据" in shown and f"日库序号 {pin_daily(store).sequence}" in shown
    assert str(store.root) in shown and f"请求日 {day}" in shown and "性质 " in shown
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


def _daily_month_end_root(path, *, natures=None, spare=True, **options):
    """把完整月末材料转成固定日库；natures 按表登记 authority.data_nature。"""
    import shutil

    from hetu_data.daily_read import pin_daily
    from hetu_data.daily_store import initialize_daily, publish_batch

    through = options.get("bars_through", JAN)
    reached = options.get("calendar_through", date(2024, 2, 5))
    old, original = make_after_close_source(path / "source", rankings=False, **options)
    root = path / "days"
    root.mkdir(parents=True)
    config = json.loads(json.dumps(old.config))
    if spare:
        # A product that is never adopted for these purposes must not change the determination.
        config["products"]["spare"] = {"fee_class": "free", "permission": {
            "status": "declared_free", "allowed_uses": ["ranking_historical"],
        }}
    (root / "data-products.json").write_text(json.dumps(config))
    store = DataStore(root)
    initialize_daily(store)
    shutil.copytree(old.root / "evidence", root / "evidence")
    roster = "synthetic-roster.json"
    shutil.copyfile(old.root / roster, root / roster)
    objects = json.loads((root / roster).read_text())
    tables = ("calendar", "daily_bars", "security_status", "corporate_actions", "market_cap",
              "historical_securities", "knowledge_evidence")
    early = "2020-10-30T12:00:00+08:00"
    timed = {"daily_bars", "security_status"}
    records, products = [], {}
    for table in tables:
        frame = old.read_table(original, table)
        manifest = old.load_manifest(original)
        products[table] = next(item["product_id"] for item in manifest["items"] if item["table"] == table)
        for raw in frame.astype(object).where(frame.notna(), None).to_dict("records"):
            values = {key: value for key, value in raw.items() if value is not None}
            if table in timed:
                values["available_at"] = f"{values['date']}T15:00:00+08:00"
            record = dict(table=table, values=values, source="synthetic")
            if table == "calendar":
                record["obtained_at"] = early
            if (natures or {}).get(table):
                record["authority"] = dict(data_nature=natures[table])
            records.append(record)
    if spare:
        records.append(dict(table="daily_bars", source="spare", values=dict(
            product_id="spare", date=str(JAN), code="VOL_01", close_raw=99, amount_cny=1,
            available_at=f"{JAN}T15:00:00+08:00",
        )))
    at_close = f"{through}T15:00:00+08:00"
    coverage = [
        dict(table="corporate_actions", product_id=products["corporate_actions"], partition=f"code={item['code']}",
             available_at=at_close, coverage=["2021-01-01", str(through)],
             query_coverage=[dict(start="2021-01-01", end=str(through), basis="ex_date")]) for item in objects
    ]
    coverage.append(dict(table="historical_securities", product_id=products["historical_securities"],
                         available_at=early, start="2021-01-01", end=str(reached), objects=objects,
                         target_scope=dict(complete=True, source_ref=roster)))
    publish_batch(store, operation_id="month-end", originals=(), records=records, coverage=coverage)
    return store, pin_daily(store)


def _forge_old_daily_record(branch_root, published_dir, result_id, *, clear_assets=True):
    """隔离副本模拟旧格式：标签写成普通，根、序号与目标原样保留；原发布不改写。"""
    import shutil

    target = branch_root / "results" / result_id
    target.parent.mkdir(parents=True, exist_ok=True)
    shutil.copytree(published_dir, target)
    path = target / "result.json"
    value = json.loads(path.read_text(encoding="utf-8"))
    if clear_assets:
        value["source"]["assets"] = []
    value["data_nature"] = "已发布本地输入"
    path.write_text(json.dumps(value, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return path, path.read_bytes()


def _expected_changes(current_targets, previous_targets):
    """手工核对：同一身份保留，未匹配的本期为入选，未匹配的旧成员为退出。"""
    by_identity = {row["identity_id"]: row for row in previous_targets}
    matched, out = set(), []
    for row in current_targets:
        peer = by_identity.get(row["identity_id"])
        if peer:
            matched.add(peer["code"])
        out.append((row["code"], "保留" if peer else "入选",
                    peer["target_weight"] if peer else None, row["target_weight"]))
    for row in previous_targets:
        if row["code"] not in matched:
            out.append((row["code"], "退出", row["target_weight"], None))
    return sorted(out)


def test_legacy_daily_nature_uses_original_authority(tmp_path, monkeypatch):
    import shutil

    from streamlit.testing.v1 import AppTest

    from hetu_quant.backtest_data import read_low_volatility_inputs
    from hetu_quant.experiments import ExperimentStore
    from hetu_quant.strategies import build_signal_targets
    from test_web_workflow import APP_PATH, _after_close_app, _text

    SAMPLE, ORDINARY = "离线合成样例", "已发布本地输入"
    TABLES = ("calendar", "daily_bars", "security_status", "corporate_actions", "market_cap",
              "historical_securities", "knowledge_evidence")
    february, maturity = date(2024, 2, 29), date(2024, 3, 1)
    denied_original_reads = []
    monkeypatch.setattr("hetu_data.daily_read.read_daily_original",
                        lambda *args, **kwargs: denied_original_reads.append(1))
    marks = {table: None for table in ("calendar", "corporate_actions", "daily_bars", "historical_securities",
                                       "knowledge_evidence", "market_cap", "security_status", "trading_rules",
                                       "boards", "memberships", "index_bars", "theme_library")}
    dec_store, dec_ref = make_after_close_source(tmp_path / "december", prior=True, nature_by_table=marks)
    january_roots = {
        "ordinary": _daily_month_end_root(tmp_path / "jan-ordinary", calendar_through=february),
        "ordinary-b": _daily_month_end_root(tmp_path / "jan-ordinary-b", calendar_through=february),
        "synthetic": _daily_month_end_root(tmp_path / "jan-synthetic", calendar_through=february,
                                           natures=dict.fromkeys(TABLES, SAMPLE)),
        "mixed": _daily_month_end_root(tmp_path / "jan-mixed", calendar_through=february,
                                       natures={"daily_bars": SAMPLE}),
    }
    current_roots = {
        "ordinary": _daily_month_end_root(tmp_path / "cur-ordinary", bars_through=february,
                                          calendar_through=maturity, missing_cap=True, missing_cap_day=JAN),
        "sample": _daily_month_end_root(tmp_path / "cur-sample", bars_through=february, calendar_through=maturity,
                                        missing_cap=True, missing_cap_day=JAN,
                                        natures=dict.fromkeys(TABLES, SAMPLE)),
    }
    # The current root must not be able to recompute the January target, or the selection would be masked.
    for name, (cur_root, cur_ref) in current_roots.items():
        recomputed = build_signal_targets(read_low_volatility_inputs(cur_root, cur_ref, signal_date=JAN), JAN)
        assert recomputed.status != "ready", name

    def run(name, *, january, current, expect_january, original_is_proved_sample, distractor=False, after=None):
        branch = tmp_path / f"branch-{name}"
        root = branch / "research"
        jan_root, jan_ref = january_roots[january]
        cur_root, cur_ref = current_roots[current]
        dec = generate_after_close(dec_store, dec_ref, trade_date=date(2023, 12, 29), output_root=root)
        dec_doc = read_after_close(dec)
        assert dec_doc["target"]["status"] == "ready" and dec_doc["data_nature"] == ORDINARY
        if distractor:
            # A different-nature release on the same signal day, published first.
            generate_after_close(january_roots["synthetic"][0], january_roots["synthetic"][1],
                                 trade_date=JAN, output_root=root)
        scratch = branch / "scratch"
        january_result = generate_after_close(jan_root, jan_ref, trade_date=JAN, output_root=scratch)
        jan = read_after_close(january_result)
        assert jan["target"]["status"] == "ready" and jan["signal_date"] == "2024-01-31"
        jan_weights = {row["code"]: row["target_weight"] for row in jan["target"]["targets"]}
        assert jan_weights == {"VOL_01": .25, "VOL_02": .75}
        jan_id = january_result.result_id
        original_path, original_bytes = _forge_old_daily_record(
            root, scratch / "results" / jan_id, jan_id)
        if after:
            after(jan_root)
        app = _after_close_app(monkeypatch, cur_root.root, root, trade_date=february, snapshot_id="按日数据")
        result_id = app.session_state["after_close_result"]
        raw = read_after_close(ExperimentStore(root).get_result(result_id))
        published = json.loads((root / "results" / result_id / "result.json").read_text(encoding="utf-8"))
        assert raw["target"]["status"] == "ready" and raw["signal_date"] == "2024-02-29"
        selected = raw["previous"]
        selected_weights = {row["code"]: row["target_weight"] for row in selected["targets"]}
        expected_previous = jan if expect_january else dec_doc
        expected_previous_weights = {row["code"]: row["target_weight"]
                                     for row in expected_previous["target"]["targets"]}
        observed_changes = sorted((row["code"], row["change"], row["prior_weight"], row["weight"])
                                  for row in raw["changes"])
        expected_changes = _expected_changes(raw["target"]["targets"], expected_previous["target"]["targets"])
        assert selected["result_id"] == (jan_id if expect_january else dec.result_id), name
        assert selected["origin"] == "saved" and selected_weights == expected_previous_weights, name
        assert observed_changes == expected_changes, name
        assert published["previous"]["result_id"] == selected["result_id"]
        assert selected["data_nature"] == raw["data_nature"] == published["data_nature"]
        assert selected["input"]["kind"] == "daily" if expect_january else selected["input"]["kind"] == "snapshot"
        assert jan_id in _text(app) or dec.result_id in _text(app)
        reopened_page = AppTest.from_file(str(APP_PATH), default_timeout=180).run()
        reopened_page.sidebar.radio[0].set_value("结果与导出").run()
        reopened_page.selectbox(key="result_select").set_value(result_id).run()
        reopened = read_after_close(ExperimentStore(root).get_result(result_id))
        assert reopened["previous"]["result_id"] == selected["result_id"]
        assert reopened["changes"] == raw["changes"]
        assert selected["result_id"] in _text(reopened_page)
        if original_is_proved_sample:
            old = read_after_close(ExperimentStore(root).get_result(jan_id))
            assert old["data_nature_review"]["original"] == ORDINARY
            corrected_nature = old["data_nature_review"]["current"]
            assert corrected_nature == SAMPLE
            reopened_page.selectbox(key="result_select").set_value(jan_id).run()
            assert ORDINARY in _text(reopened_page) and SAMPLE in _text(reopened_page)
        assert original_path.read_bytes() == original_bytes
        print(f"{name}: previous={selected['result_id']} nature={raw['data_nature']} "
              f"weights={selected_weights} changes={observed_changes}")
        return raw

    run("ordinary", january="ordinary", current="ordinary", expect_january=True,
        original_is_proved_sample=False, distractor=True)
    run("synthetic", january="synthetic", current="ordinary", expect_january=False,
        original_is_proved_sample=True)
    run("mixed", january="mixed", current="ordinary", expect_january=False,
        original_is_proved_sample=False)
    run("same-nature-sample", january="synthetic", current="sample", expect_january=True,
        original_is_proved_sample=True)
    run("restricted", january="ordinary", current="ordinary", expect_january=False,
        original_is_proved_sample=False, after=lambda store: (store.root / "data-products.json").write_text(
            json.dumps({"products": {}})))
    run("missing-root", january="ordinary-b", current="ordinary", expect_january=False,
        original_is_proved_sample=False, after=lambda store: shutil.rmtree(store.root))
    assert denied_original_reads == []


def test_daily_nature_follows_the_adopted_scope(tmp_path):
    from hetu_data.daily_store import publish_batch

    from hetu_quant.after_close import MIXED_NATURE, ORDINARY_NATURE, input_nature

    SAMPLE = "离线合成样例"
    store, fixed = _daily_month_end_root(tmp_path / "older")
    manifest = json.loads((store.root / "data-products.json").read_text(encoding="utf-8"))
    bars_product = next(name for name, product in manifest["products"].items()
                        if product.get("tables") == ["daily_bars"])
    # An older row the signal still adopts: inside the 37-month window, outside the one-year observation window.
    publish_batch(store, operation_id="older-sample", originals=(), records=[dict(
        table="daily_bars", source="synthetic", authority=dict(data_nature=SAMPLE),
        values=dict(product_id=bars_product, code="VOL_01", date="2022-06-30", close_raw=10,
                    open_raw=10, high_raw=10, low_raw=10, volume_shares=1001, amount_cny=30000000,
                    available_at="2022-06-30T15:00:00+08:00"),
    )], coverage=())
    from hetu_data.daily_read import pin_daily
    fixed = pin_daily(store)
    assert input_nature(store, fixed, JAN) == MIXED_NATURE

    clean, clean_ref = _daily_month_end_root(tmp_path / "unused")
    manifest = json.loads((clean.root / "data-products.json").read_text(encoding="utf-8"))
    bars_product = next(name for name, product in manifest["products"].items()
                        if product.get("tables") == ["daily_bars"])
    manifest["products"]["spare"] = {"fee_class": "free", "permission": {
        "status": "declared_free", "allowed_uses": ["low_volatility_preparation"],
    }}
    (clean.root / "data-products.json").write_text(json.dumps(manifest), encoding="utf-8")
    # A permitted product and coordinate that generation never adopts for any purpose or code.
    publish_batch(clean, operation_id="unused-product", originals=(), records=[
        dict(table="daily_bars", source="spare", authority=dict(data_nature=SAMPLE), values=dict(
            product_id="spare", code="SPARE_01", date="2023-06-15", close_raw=42,
            open_raw=42, high_raw=42, low_raw=42, volume_shares=9999, amount_cny=1,
            available_at="2023-06-15T15:00:00+08:00")),
    ], coverage=())
    from hetu_data.daily_read import pin_daily
    clean_ref = pin_daily(clean)
    assert input_nature(clean, clean_ref, JAN) == ORDINARY_NATURE
    print("older adopted sample row -> mixed; permitted unused product -> ordinary")


def test_snapshot_candidate_nature_is_rederived_from_its_original_reference(tmp_path):
    from after_close_cases import JAN, make_after_close_source
    from hetu_quant.after_close import generate_after_close, read_after_close

    SAMPLE, ORDINARY = "离线合成样例", "已发布本地输入"
    marks = {table: None for table in ("calendar", "corporate_actions", "daily_bars", "historical_securities",
                                       "knowledge_evidence", "market_cap", "security_status", "trading_rules",
                                       "boards", "memberships", "index_bars", "theme_library")}
    mixed_marks = dict(marks, daily_bars=SAMPLE)
    dec_store, dec_ref = make_after_close_source(tmp_path / "december", prior=True, nature_by_table=marks)
    mixed_store, mixed_ref = make_after_close_source(tmp_path / "mixed", nature_by_table=mixed_marks)
    february, maturity = date(2024, 2, 29), date(2024, 3, 1)
    ordinary_store, ordinary_ref = make_after_close_source(
        tmp_path / "ordinary", bars_through=february, calendar_through=maturity,
        missing_cap=True, missing_cap_day=JAN, nature_by_table=marks)
    root = tmp_path / "research"
    dec = generate_after_close(dec_store, dec_ref, trade_date=date(2023, 12, 29), output_root=root)
    assert read_after_close(dec)["data_nature"] == ORDINARY
    scratch = tmp_path / "scratch"
    mixed = generate_after_close(mixed_store, mixed_ref, trade_date=JAN, output_root=scratch)
    assert read_after_close(mixed)["data_nature"] == "混合来源"
    # The current root cannot recompute the January target, so the selection is not masked.
    from hetu_quant.backtest_data import read_low_volatility_inputs
    from hetu_quant.strategies import build_signal_targets
    assert build_signal_targets(
        read_low_volatility_inputs(ordinary_store, ordinary_ref, signal_date=JAN), JAN).status != "ready"
    # A pre-change publication labelled ordinary but actually built from mixed marks.
    path, original_bytes = _forge_old_daily_record(
        root, scratch / "results" / mixed.result_id, mixed.result_id, clear_assets=False)
    current = read_after_close(generate_after_close(ordinary_store, ordinary_ref, trade_date=february,
                                                    output_root=root))
    assert current["data_nature"] == ORDINARY and current["target"]["status"] == "ready"
    assert current["previous"]["result_id"] == dec.result_id != mixed.result_id
    assert current["previous"]["origin"] == "saved"
    assert path.read_bytes() == original_bytes
    print(f"mixed candidate skipped; selected={current['previous']['result_id']} mixed={mixed.result_id}")


def test_previous_details_are_masked_when_not_disclosable(tmp_path):
    import pytest

    from after_close_cases import JAN, make_after_close_source
    from hetu_quant.after_close import generate_after_close, read_after_close
    from hetu_quant.reporting import export_result

    february, maturity = date(2024, 2, 29), date(2024, 3, 1)
    january_store, january_ref = make_after_close_source(tmp_path / "january")
    root = tmp_path / "research"
    january = generate_after_close(january_store, january_ref, trade_date=JAN, output_root=root)
    current_store, current_ref = make_after_close_source(
        tmp_path / "current", bars_through=february, calendar_through=maturity)
    current = generate_after_close(current_store, current_ref, trade_date=february, output_root=root)
    disclosed = read_after_close(current)
    assert disclosed["previous"]["result_id"] == january.result_id
    assert disclosed["previous"]["targets"] and disclosed["changes"]
    assert any(row["prior_weight"] is not None for row in disclosed["changes"])
    frozen = (root / "results" / current.result_id / "result.json").read_bytes()

    # The previous publication's own source no longer grants anything.
    (january_store.root / "data-products.json").write_text(json.dumps({"products": {}}), encoding="utf-8")
    masked = read_after_close(current)
    assert masked["previous"]["result_id"] == january.result_id
    assert masked["previous"]["targets"] == []
    assert masked["previous"]["restricted_reason"]
    assert masked["changes"] and all(row["change"] == "受限" for row in masked["changes"])
    assert all(row["prior_code"] is None and row["prior_weight"] is None for row in masked["changes"])
    assert all("上期" not in str(row["reason"]) or row["reason"] == masked["previous"]["restricted_reason"]
               for row in masked["changes"])
    # Independent current observations stay readable and no restricted value leaks.
    assert masked["observations"] and all(row.get("close_raw") is not None for row in masked["observations"])
    leaked = [row["target_weight"] for row in disclosed["previous"]["targets"]]
    previous_projection = json.dumps(masked["previous"], ensure_ascii=False, default=str)
    assert not any(str(weight) in previous_projection for weight in leaked)
    assert not any(row["prior_weight"] is not None or row["prior_code"] is not None for row in masked["changes"])
    assert (root / "results" / current.result_id / "result.json").read_bytes() == frozen
    # The ZIP re-authorizes the previous dependency and must not be weakened.
    with pytest.raises(PermissionError):
        export_result(current, tmp_path / "export")
    print(f"masked previous={masked['previous']['result_id']} reason={masked['previous']['restricted_reason']}")


def test_non_adopted_signal_tables_do_not_change_nature(tmp_path):
    from after_close_cases import JAN
    from hetu_quant.after_close import ORDINARY_NATURE, generate_after_close, read_after_close

    SAMPLE = "离线合成样例"
    february, maturity = date(2024, 2, 29), date(2024, 3, 1)
    ordinary_day = date(2024, 2, 1)
    january_root, january_ref = _daily_month_end_root(tmp_path / "january", calendar_through=february)
    root = tmp_path / "research"
    january = generate_after_close(january_root, january_ref, trade_date=JAN, output_root=root)
    jan = read_after_close(january)
    assert jan["target"]["status"] == "ready" and jan["data_nature"] == ORDINARY_NATURE

    # Marks only in tables an ordinary day never adopts for the signal.
    marks = {"knowledge_evidence": SAMPLE, "historical_securities": SAMPLE,
             "corporate_actions": SAMPLE, "market_cap": SAMPLE}
    cases = (
        ("ordinary", ordinary_day, dict(bars_through=february, calendar_through=maturity), "ordinary"),
        ("calendar", february, dict(bars_through=february, calendar_through=maturity,
                                    calendar_gap=str(february)), "calendar_unknown"),
        ("blocked", february, dict(bars_through=february, calendar_through=maturity,
                                   missing_cap=True, missing_cap_day=february), "blocked"),
    )
    for name, day, options, expected in cases:
        # A month end that reaches the signal tables does adopt them, so the blocked case is built
        # without marks and only proves that a blocked target never fabricates exits.
        natures = marks if name != "blocked" else None
        store, fixed = _daily_month_end_root(tmp_path / name, natures=natures, **options)
        result = read_after_close(generate_after_close(store, fixed, trade_date=day, output_root=root))
        assert result["data_nature"] == ORDINARY_NATURE, name
        assert result["target"]["status"] == expected, name
        assert result["signal_date"] is None and result["changes"] == [], name
        assert result["previous"]["result_id"] == january.result_id, name
        assert {row["code"]: row["target_weight"] for row in result["previous"]["targets"]} == {
            "VOL_01": .25, "VOL_02": .75,
        }
        print(f"{name}: nature={result['data_nature']} status={result['target']['status']} "
              f"previous={result['previous']['result_id']} changes={result['changes']}")


def test_observation_scope_follows_production_adoption(tmp_path):
    from hetu_data.daily_read import pin_daily
    from hetu_data.daily_store import publish_batch

    from hetu_quant.after_close import MIXED_NATURE, ORDINARY_NATURE, generate_after_close, read_after_close

    SAMPLE = "离线合成样例"
    ordinary_day = date(2024, 2, 1)
    february, maturity = date(2024, 2, 29), date(2024, 3, 1)
    options = dict(bars_through=february, calendar_through=maturity)

    def bars_product(store):
        manifest = json.loads((store.root / "data-products.json").read_text(encoding="utf-8"))
        return next(name for name, product in manifest["products"].items()
                    if product.get("tables") == ["daily_bars"])

    # A sample-marked status row outside the single day the observation read adopts is never adopted.
    unused, unused_ref = _daily_month_end_root(tmp_path / "unused", **options)
    publish_batch(unused, operation_id="outside-scope", originals=(), records=[
        dict(table="security_status", source="synthetic", authority=dict(data_nature=SAMPLE), values=dict(
            product_id=bars_product(unused), code="VOL_01", date="2024-01-31", is_listed=True, is_st=False,
            is_suspended=False, available_at="2024-01-31T15:00:00+08:00")),
    ], coverage=())
    unused_ref = pin_daily(unused)
    unused_result = read_after_close(generate_after_close(unused, unused_ref, trade_date=ordinary_day,
                                                         output_root=tmp_path / "unused-out"))
    assert unused_result["data_nature"] == ORDINARY_NATURE

    # An actually adopted, attested member does change the nature.
    adopted, adopted_ref = _daily_month_end_root(tmp_path / "adopted", **options)
    publish_batch(adopted, operation_id="attested", originals=(), records=[
        dict(table="daily_bars", source="synthetic", authority=dict(data_nature=SAMPLE), values=dict(
            product_id=bars_product(adopted), code="VOL_01", date="2023-06-15", close_raw=10,
            open_raw=10, high_raw=10, low_raw=10, volume_shares=1001, amount_cny=30000000,
            available_at="2023-06-15T15:00:00+08:00")),
    ], coverage=())
    adopted_ref = pin_daily(adopted)
    adopted_result = read_after_close(generate_after_close(adopted, adopted_ref, trade_date=ordinary_day,
                                                          output_root=tmp_path / "adopted-out"))
    assert adopted_result["data_nature"] == MIXED_NATURE
    print(f"conflict/outside-scope -> {unused_result['data_nature']}; attested member -> "
          f"{adopted_result['data_nature']}")


def test_previous_disclosure_uses_current_permission_not_nature(tmp_path):
    import pytest

    from after_close_cases import JAN, make_after_close_source
    from hetu_quant.after_close import generate_after_close, read_after_close
    from hetu_quant.reporting import export_result

    february, maturity = date(2024, 2, 29), date(2024, 3, 1)
    january_store, january_ref = make_after_close_source(tmp_path / "january")
    root = tmp_path / "research"
    january = generate_after_close(january_store, january_ref, trade_date=JAN, output_root=root)
    current_store, current_ref = make_after_close_source(
        tmp_path / "current", bars_through=february, calendar_through=maturity)
    current = generate_after_close(current_store, current_ref, trade_date=february, output_root=root)
    assert read_after_close(current)["previous"]["targets"]

    # The previous source stays provable in nature, but the purpose its targets rest on is withdrawn.
    policy = january_store.root / "data-products.json"
    narrowed = json.loads(policy.read_text(encoding="utf-8"))
    for product in narrowed["products"].values():
        if product.get("tables") == ["daily_bars"]:
            product["permission"]["allowed_uses"] = ["ranking_historical"]
    policy.write_text(json.dumps(narrowed), encoding="utf-8")
    assert read_after_close(january)["data_nature"] == "离线合成样例"
    masked = read_after_close(current)
    assert masked["previous"]["result_id"] == january.result_id
    assert masked["previous"]["targets"] == [] and masked["previous"]["restricted_reason"]
    assert masked["changes"] and all(row["change"] == "受限" and row["prior_weight"] is None
                                     for row in masked["changes"])
    assert masked["observations"] and all(row.get("close_raw") is not None for row in masked["observations"])
    with pytest.raises(PermissionError):
        export_result(current, tmp_path / "export")

    # A recomputed previous is produced under the current permissions and stays readable.
    prior_store, prior_ref = make_after_close_source(tmp_path / "prior", prior=True)
    recomputed = read_after_close(generate_after_close(prior_store, prior_ref, trade_date=JAN,
                                                      output_root=tmp_path / "recomputed"))
    assert recomputed["previous"]["origin"] == "recomputed"
    assert recomputed["previous"]["targets"] and not recomputed["previous"].get("restricted_reason")
    print(f"field-restricted previous masked: {masked['previous']['restricted_reason']}")


def test_calendar_gap_month_end_does_not_adopt_signal_tables(tmp_path):
    from after_close_cases import JAN, make_after_close_source
    from hetu_quant.after_close import ORDINARY_NATURE, generate_after_close, read_after_close

    SAMPLE = "离线合成样例"
    marks = {table: None for table in ("calendar", "corporate_actions", "daily_bars", "historical_securities",
                                       "knowledge_evidence", "market_cap", "security_status", "trading_rules",
                                       "boards", "memberships", "index_bars", "theme_library")}
    dec_store, dec_ref = make_after_close_source(tmp_path / "december", prior=True, nature_by_table=marks)
    root = tmp_path / "research"
    dec = generate_after_close(dec_store, dec_ref, trade_date=date(2023, 12, 29), output_root=root)
    assert read_after_close(dec)["data_nature"] == ORDINARY_NATURE

    # A missing calendar day breaks the 37-consecutive-month-end check, so production returns
    # before the signal-table loop and adopts none of those tables.
    store, fixed = _daily_month_end_root(
        tmp_path / "gap", calendar_gap="2023-06-30", natures={"market_cap": SAMPLE})
    result = read_after_close(generate_after_close(store, fixed, trade_date=JAN, output_root=root))
    assert result["target"]["status"] == "blocked", result["target"]["gaps"]
    assert result["data_nature"] == ORDINARY_NATURE
    assert result["signal_date"] is None and result["changes"] == []
    assert result["previous"] is not None and result["previous"]["targets"]
    assert result["previous"]["origin"] in {"saved", "recomputed"}
    print(f"calendar-gap month end: nature={result['data_nature']} status={result['target']['status']} "
          f"previous={result['previous']['result_id'] or result['previous']['origin']} changes={result['changes']}")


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
    page = AppTest.from_file(str(Path(app.__file__)), default_timeout=300).run()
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
    page = AppTest.from_file(str(Path(app.__file__)), default_timeout=300).run()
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
    page.button(key="after_close_followup_daily_switch").click().run()
    assert not page.exception and not page.error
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
