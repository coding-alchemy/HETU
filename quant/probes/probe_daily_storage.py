"""Compare local layouts on the same deterministic synthetic workbench inputs."""

import argparse
import json
import os
import platform
import shutil
from collections import Counter
from datetime import date, datetime, timedelta
from io import BytesIO
from pathlib import Path
from statistics import median
from time import perf_counter
from types import SimpleNamespace
from unittest.mock import patch

import duckdb
import pandas as pd
import pyarrow.parquet as pq
from hetu_data import DataRequest, DataStore
from hetu_data.catalog import CN
from hetu_data.daily_read import pin_daily
from hetu_data.daily_store import initialize_daily, publish_batch
from hetu_data.models import data_request_to_dict
from streamlit.testing.v1 import AppTest

from hetu_quant.factors import FactorRequest, compute_factor
from hetu_quant.ui import app


def _timed(call, repetitions=3):
    times = []
    result = None
    for _ in range(repetitions):
        start = perf_counter()
        result = call()
        times.append(perf_counter() - start)
    return result, {"first_seconds": times[0], "warm_median_seconds": median(times[1:] or times)}


def _size(paths):
    return {"files": len(paths), "bytes": sum(path.stat().st_size for path in paths)}


def _records(day, index, codes):
    clock = f"{day}T14:59:00+08:00"
    return [
        {"table": "calendar", "source": "synthetic", "values": {
            "product_id": "calendar", "date": str(day), "is_trading_day": True, "available_at": clock,
        }},
        *[{"table": "daily_bars", "source": "synthetic", "values": {
            "product_id": "quotes", "date": str(day), "code": code, "amount_cny": 100 * (index + 1),
            "amount_cny_unit": "元", "amount_cny_currency": "CNY", "available_at": clock,
        }} for code in codes],
    ]


def measure_cross_year_append(work, codes_count):
    """Replay a local provider response through both normal publishers and observe file writes."""
    from hetu_data.daily_store import operation_receipt

    work.mkdir(parents=True, exist_ok=False)
    dates = pd.bdate_range("2023-08-01", periods=242).strftime("%Y-%m-%d")
    days = pd.date_range(dates[0], dates[-1])
    codes = tuple(f"S{index:06}.SH" for index in range(codes_count))
    product = dict(provider="local_file", kind="daily", fee_class="free",
                   permission=dict(status="declared_free", allowed_operations=["read", "import"],
                                   allowed_uses=["factor_calculation", "daily_archive"]))
    products = {
        "quotes": {**product, "kind": "market", "source_api": "daily", "storage_layout": "year",
                   "tables": ["daily_bars"]},
        "calendar": {**product, "kind": "calendar", "tables": ["calendar"]},
    }

    def quotes(symbols):
        return pd.DataFrame(
            (day, code, 10, 12, 9, 11, 1000, 11_000)
            for day in dates for code in symbols
        ).set_axis(("date", "code", "open_raw", "high_raw", "low_raw", "close_raw", "volume_shares", "amount_cny"),
                   axis="columns")

    base_bars, calendar, extra_bars = (work / name for name in ("quotes.json", "calendar.csv", "extra.json"))
    quotes(codes).to_json(base_bars, orient="records")
    quotes(("EXTRA.SH",)).to_json(extra_bars, orient="records")
    pd.DataFrame(dict(date=days.strftime("%Y-%m-%d"), is_trading_day=days.weekday < 5)).to_csv(
        calendar, index=False,
    )

    def manifest(inputs):
        source = dict(name="offline synthetic input", fee_class="free", permission_basis="synthetic fixture",
                      obtained_at="2024-08-01T15:00:00+08:00", published_at="2024-08-01T14:55:00+08:00")
        items = [
            dict(product_id="calendar" if path == calendar else "quotes",
                 table="calendar" if path == calendar else "daily_bars", files=[path.name], source=source)
            for path in inputs
        ]
        for path, item in zip(inputs, items, strict=True):
            if path == calendar:
                continue
            selected = ("EXTRA.SH",) if path == extra_bars else codes
            request = DataRequest(("quotes",), selected, date.fromisoformat(dates[0]), date.fromisoformat(dates[-1]),
                                  datetime(2024, 8, 1, 15, tzinfo=CN), "daily_archive")
            item.update(format="provider_json", request=data_request_to_dict(request),
                        query={"api": "daily", "params": {"start_date": dates[0], "end_date": dates[-1]}})
        return items

    def inventory(root):
        return {str(path.relative_to(root)): path.stat().st_size for path in root.rglob("*") if path.is_file()}

    def measure(layout):
        root = work / layout
        root.mkdir()
        (root / "data-products.json").write_text(json.dumps({"products": products}))
        offline = SimpleNamespace(decode_response=lambda body, **_: pd.read_json(BytesIO(body), dtype={"date": str}))
        store = DataStore(root, providers={"local_file": offline})
        if layout == "daily":
            initialize_daily(store)
        plan = work / f"{layout}-base.json"
        plan.write_text(json.dumps({"items": manifest((base_bars, calendar))}))
        store.import_files(plan, (base_bars, calendar))
        before = inventory(root)
        plan = work / f"{layout}-append.json"
        plan.write_text(json.dumps({"items": manifest((extra_bars,))}))
        written, writes = Counter(), Counter()
        peak, stage = 0, {}
        write_table, copy_file, replace, unlink = pq.write_table, shutil.copyfile, os.replace, os.unlink

        def capture(path):
            nonlocal peak
            path = Path(path)
            if not path.is_relative_to(root):
                return
            entry = path.relative_to(root)
            length = path.stat().st_size
            part = ("day_parquet" if entry.parts[0] == "days" else
                    "originals" if "raw" in entry.parts or entry.parts[0] == "daily-originals" else
                    "annual_parquet" if "-year-" in path.name else
                    "standardizing_parquet")
            written[part] += length
            writes[part] += 1
            stage[path] = length
            peak = max(peak, sum(stage.values()))

        def observed_write(table, where, *args, **kwargs):
            result = write_table(table, where, *args, **kwargs)
            capture(where)
            return result

        def observed_copy(source, destination, *args, **kwargs):
            result = copy_file(source, destination, *args, **kwargs)
            capture(destination)
            return result

        def observed_replace(source, destination, *args, **kwargs):
            result = replace(source, destination, *args, **kwargs)
            stage.pop(Path(source), None)
            return result

        def observed_unlink(path, *args, **kwargs):
            result = unlink(path, *args, **kwargs)
            stage.pop(Path(path), None)
            return result

        started = perf_counter()
        with (
            patch.object(pq, "write_table", observed_write), patch.object(shutil, "copyfile", observed_copy),
            patch.object(os, "replace", observed_replace), patch.object(os, "unlink", observed_unlink),
        ):
            receipt = store.import_files(plan, (extra_bars,))
        elapsed = perf_counter() - started
        after = inventory(root)
        actual = store.read_table(receipt, "daily_bars")
        assert len(actual) == 242 and set(actual.code) == {"EXTRA.SH"}
        assert set(pd.to_numeric(actual.close_raw)) == {11}
        replaced = (sum(row["replaced"] for row in operation_receipt(store, receipt)["days"])
                    if layout == "daily" else 0)
        assert replaced == (242 if layout == "daily" else 0)
        annual_files = [path for path in after if "-year-" in path and path not in before]
        assert len(annual_files) == (2 if layout == "legacy" else 0)
        return dict(initial_files=len(before), final_files=len(after),
                    initial_bytes=sum(before.values()), final_bytes=sum(after.values()),
                    net_bytes=sum(after.values()) - sum(before.values()),
                    written_data_bytes=sum(written.values()), written_by_kind=dict(written),
                    write_count_by_kind=dict(writes), replaced_day_files=replaced,
                    annual_files_written=len(annual_files), peak_staged_data_bytes=peak,
                    seconds=elapsed, appended_rows=len(actual))
    return {"dates": [dates[0], dates[-1]], "initial_objects": codes_count, "appended_objects": 1,
            "quotes_columns": list(quotes(codes[:1]).columns),
            "scope": "production annual and daily publishers, same offline calendar and provider OHLCV response",
            "staging": "peak observed staged data files, excluding catalog journals and OS buffers",
            "legacy": measure("legacy"), "daily": measure("daily")}


def measure_workbench(data_root, task_root, codes, observation, count, expected):
    page = AppTest.from_file(str(Path(app.__file__)), default_timeout=600)
    with patch.dict("os.environ", {"HETU_DATA_ROOT": str(data_root), "HETU_QUANT_ROOT": str(task_root)}):
        page.run()
        page.sidebar.radio(key="page_nav").set_value("因子库").run()
        page.selectbox(key="factor_id").set_value("traded_amount").run()
        page.selectbox(key="factor_source_traded_amount").set_value("按日数据").run()
        page.text_input(key="factor_subjects_traded_amount").set_value(" ".join(codes))
        page.date_input(key="factor_date_traded_amount").set_value(observation)
        page.selectbox(key="factor_param_traded_amount_mode").set_value("mean").run()
        page.number_input(key="factor_param_traded_amount_window").set_value(count).run()
        stamp = perf_counter()
        next(button for button in page.button if button.label == "计算因子").click().run()
        runs = page.session_state["factor_runs"]
        if runs.future is not None:
            runs.future.result(timeout=600)
            page.run()
        elapsed = perf_counter() - stamp
        attempt = list(runs.attempts.values())[-1]
        assert not page.exception and attempt.result and len(attempt.result.rows) == len(codes)
        table = next(frame.value for frame in page.dataframe if "读数" in frame.value)
        assert table["读数"].tolist() == [expected] * len(codes)
        return {"page_rows": len(table), "page_seconds": elapsed}


def run(work, codes_count, repetitions=3):
    if not 1 <= codes_count <= 6000:
        raise ValueError("choose between 1 and 6000 synthetic codes")
    work.mkdir(parents=True, exist_ok=False)
    fresh = work / "daily"
    fresh.mkdir()
    policy = {"status": "declared_free", "allowed_uses": ["factor_calculation", "daily_archive"]}
    product = {"fee_class": "free", "provider": "local_file", "permission": policy}
    (fresh / "data-products.json").write_text(json.dumps({"products": {"calendar": product, "quotes": product}}))
    store = DataStore(fresh, providers={})
    initialize_daily(store)
    codes = tuple(f"S{index:06}.SH" for index in range(codes_count))
    dates = tuple(pd.bdate_range("2024-01-01", periods=252).date)
    legacy = work / "annual"
    legacy.mkdir()
    begin = perf_counter()
    for index, day in enumerate(dates):
        publish_batch(store, operation_id=str(day), records=_records(day, index, codes), originals=(), coverage=())
    initial_seconds = perf_counter() - begin
    begin = perf_counter()
    rows = pd.DataFrame(
        ({"date": str(day), "code": code, "amount_cny": float(100 * (index + 1))}
         for index, day in enumerate(dates) for code in codes)
    )
    annual_path = legacy / "daily_bars-2024.parquet"
    rows.to_parquet(annual_path, compression="zstd", index=False)
    annual_seconds = perf_counter() - begin
    del rows
    paths = sorted((fresh / "days").rglob("*.parquet"))
    original = _size(paths)
    fixed = pin_daily(store)
    print(f"Published {len(codes)} objects across {len(dates)} sessions in {initial_seconds:.2f}s", flush=True)
    observation = dates[-1]
    close = datetime.combine(observation, datetime.min.time(), CN) + timedelta(hours=15)
    report = {
        "sample": {"objects": len(codes), "sessions": len(dates), "quote_rows": len(codes) * len(dates),
                   "source": "synthetic equal input, weekdays", "first": str(dates[0]), "last": str(observation)},
        "runtime": {"platform": platform.platform(), "duckdb": duckdb.__version__,
                    "timing": "First scan may already use filesystem cache. DuckDB comparator uses four threads."},
        "layouts": {"daily": original | {"initial_write_seconds": initial_seconds},
                    "annual_comparator": _size([annual_path]) | {"initial_write_seconds": annual_seconds}},
        "reads": {},
    }
    for count in (60, 252):
        expected = (100 * (len(dates) - count + 1) + 100 * len(dates)) / 2
        with duckdb.connect(config={"threads": 4}) as reader:
            daily_values, daily_sql = _timed(lambda count=count: reader.execute(
                'SELECT avg(daily_bars.amount_cny) FROM read_parquet(?) WHERE table_name=\'daily_bars\' GROUP BY code',
                [[str(path) for path in paths[-count:]]],
            ).fetchall())
            annual_values, annual_sql = _timed(lambda count=count: reader.execute(
                "SELECT avg(amount_cny) FROM read_parquet(?) WHERE date>=? GROUP BY code",
                [str(annual_path), str(dates[-count])],
            ).fetchall())
        assert daily_values == annual_values == [(expected,)] * codes_count
        request = FactorRequest("traded_amount", codes, observation, close, dict(mode="mean", window=count))
        result, public = _timed(lambda request=request: compute_factor(store, fixed, request), repetitions)
        assert len(result.rows) == codes_count and not result.gaps
        assert all(row["value"] == expected for row in result.rows)
        report["reads"][str(count)] = {"expected": expected, "daily_duckdb": daily_sql,
                                      "annual_duckdb": annual_sql, "public_compute": public,
                                      "daily_files": count, "annual_files": 1}
        print(f"Production {count}-session result: {len(result.rows)} rows in {public['first_seconds']:.2f}s",
              flush=True)
        del result
    for count in (60, 252):
        evaluation = report["reads"][str(count)]
        page_result = measure_workbench(fresh, work / "research", codes, observation, count, evaluation["expected"])
        evaluation.update(page_result)
        print(f"Workbench {count}-session result: {evaluation['page_rows']} rows "
              f"in {evaluation['page_seconds']:.2f}s", flush=True)
    before = _size(paths)
    stamp = perf_counter()
    receipt = publish_batch(store, operation_id="synthetic-cross-year-add", originals=(), coverage=(), records=[
        _records(day, index, ("EXTRA.SH",))[-1] for index, day in enumerate(dates[-242:], len(dates) - 242)
    ])
    from hetu_data.daily_store import operation_receipt

    changed = [row["day"] for row in operation_receipt(store, receipt)["days"] if row["replaced"]]
    after = _size(paths)
    report["single_code_addition"] = {
        "days_replaced": len(changed), "bytes_written": sum(path.stat().st_size for path in paths[-242:]),
        "net_bytes": after["bytes"] - before["bytes"], "elapsed_seconds": perf_counter() - stamp,
    }
    return report


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--work", type=Path, required=True, help="New isolated probe root")
    parser.add_argument("--output", type=Path, required=True, help="New JSON report")
    parser.add_argument("--codes", type=int, default=32)
    parser.add_argument("--repetitions", type=int, default=3)
    parser.add_argument("--storage-only", action="store_true", help="Measure cross-year writes on both importers")
    args = parser.parse_args()
    if args.repetitions < 1:
        parser.error("--repetitions must be positive")
    if args.output.exists() or args.work.exists():
        raise FileExistsError("use new probe paths")
    metrics = measure_cross_year_append(args.work, args.codes) if args.storage_only else (
        run(args.work, args.codes, args.repetitions)
    )
    with args.output.open("x") as output:
        json.dump(metrics, output, ensure_ascii=False, indent=2)


if __name__ == "__main__":
    main()
