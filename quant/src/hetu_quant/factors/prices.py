"""Trend and momentum from the same comparable daily price series."""

from bisect import bisect_right
from dataclasses import replace
from datetime import date, timedelta

import numpy as np
import pandas as pd

from .core import by_subject, number, output, positive, require, window
from .series import calendar_dependencies, daily, prices, require_consistent_calendar, returns, sessions
from .sources import calendar_market, known_records, open_calendar_days, quote_subject


def _comparable_bars(facts, request, code, count, *, previous=False):
    when = str(request.trade_date)
    declared = [
        row
        for row in known_records(facts, "sector_proxies", request, code)
        if (row.get("valid_from") or "9999") <= when <= (row.get("valid_to") or "9999")
    ]
    if not declared:
        return daily(facts, request, code, count, previous=previous, continuous=True)
    require(len(declared) == 1, "sector_proxies", "同日板块代理来源冲突", subject=code)
    proxy = declared[0]
    mode = proxy.get("kind")
    if mode in ("index", "etf"):
        symbol = proxy.get("symbol")
        require(symbol, "symbol", "缺已声明的板块指数或 ETF")
        return [
            dict(row, sector_proxy=proxy)
            for row in daily(facts, request, symbol, count, previous=previous, continuous=True)
        ]
    require(mode == "weighted", "sector_proxies", "未知板块序列构造口径")
    return _weighted_sector_bars(facts, request, code, count, previous, proxy)


def _weighted_sector_bars(facts, request, code, count, previous, proxy):
    from .core import close_cutoff
    from .cross_section import scope

    days = sessions(facts, request)
    if previous:
        days = days[:-1]
    require(len(days) >= count, "calendar", "板块价格序列历史不足", subject=code)
    days = days[-count:]
    level = 100.0
    result = [dict(code=code, date=days[0], close=level, sector_proxy=proxy)]
    for left, right in zip(days[:-1], days[1:], strict=True):
        day = date.fromisoformat(left)
        historical = replace(request, trade_date=day, cutoff=min(request.cutoff, close_cutoff(day)))
        codes, membership, complete = scope(facts, historical, code)
        require(complete, "memberships", "板块自建序列缺当期完整成员", subject=code, period=left)
        weights = {row["member"]: number(row, "weight") for row in membership}
        require(
            abs(sum(weights.values()) - 1) <= 1e-8 and all(weight >= 0 for weight in weights.values()),
            "weight",
            "板块自建序列需要同日完整非负权重",
            subject=code,
            period=left,
        )
        changes, inputs = {}, []
        for symbol in codes:
            lookup = {row["date"]: row for row in facts.records("daily_bars", symbol)}
            require(left in lookup and right in lookup, "close", "缺成员两日可比收盘", subject=symbol, period=right)
            selected = [lookup[left], lookup[right]]
            values = prices(selected)
            changes[symbol] = float(values[1] / values[0] - 1)
            inputs.extend(selected)
        level *= sum(weights[symbol] * changes[symbol] for symbol in codes) + 1
        result.append(
            dict(
                code=code,
                date=right,
                close=level,
                sector_proxy=proxy,
                weights=weights,
                original_members=membership,
                member_bars=inputs,
            )
        )
    return result


def _comparable(facts, request, code, count, *, previous=False):
    rows = _comparable_bars(facts, request, code, count, previous=previous)
    return rows, prices(rows, "close")


def _mean(facts, request, code):
    rows, values = _comparable(facts, request, code, window(request))
    return rows, values, float(values.mean())


def sma(facts, request):
    def calculate(code):
        rows, values, mean = _mean(facts, request, code)
        return output(code, mean, "元/股", dict(close=float(values[-1]), window=len(values)), rows)

    return by_subject(facts, request, calculate)


def sma_filter(facts, request):
    def calculate(code):
        rows, values, mean = _mean(facts, request, code)
        return output(code, int(values[-1] > mean), "信号", dict(mean=mean, close=float(values[-1])), rows)

    return by_subject(facts, request, calculate)


def sma_cross(facts, request):
    short = window(request, "short")
    long = window(request, "long", 2)
    require(short < long, "short", "短窗必须小于长窗")

    def calculate(code):
        rows, values = _comparable(facts, request, code, long + 1)
        previous = values[-short - 1 : -1].mean() - values[:-1].mean()
        current = values[-short:].mean() - values[1:].mean()
        direction = int(previous <= 0 < current) - int(previous >= 0 > current)
        return output(code, direction, "信号", dict(previous_gap=float(previous), current_gap=float(current)), rows)

    return by_subject(facts, request, calculate)


def donchian_breakout(facts, request):
    upper_window, lower_window = window(request, "upper_window"), window(request, "lower_window")

    def calculate(code):
        rows = _comparable_bars(facts, request, code, max(upper_window, lower_window) + 1)
        upper = max(number(row, "high") for row in rows[-upper_window - 1 : -1])
        lower = min(number(row, "low") for row in rows[-lower_window - 1 : -1])
        close = number(rows[-1], "close")
        return output(
            code,
            int(close > upper) - int(close < lower),
            "信号",
            dict(upper=upper, lower=lower, close=close, channel_end=rows[-2]["date"]),
            rows,
        )

    return by_subject(facts, request, calculate)


def momentum(facts, request, code):
    skip = request.parameters.get("skip", 0)
    require(type(skip) is int and skip >= 0, "skip", "跳期需要非负整数")
    months = request.parameters.get("months", 0)
    require(type(months) is int and months >= 0, "months", "自然月数需要非负整数")
    calendar = None
    if market_calendar := getattr(facts, "market_calendar", None):
        proxy_rows = known_records(facts, "sector_proxies", request, code)
        price_code = quote_subject(proxy_rows, request, code)
        calendar = market_calendar(calendar_market(price_code), None, str(request.trade_date))
    if months:
        require(skip == 0, "skip", "自然月预设不跳期")
        boundary = (pd.Timestamp(request.trade_date) - pd.DateOffset(months=months)).date()
        days = sorted(open_calendar_days(calendar)) if calendar is not None else sessions(facts, request)
        position = bisect_right(days, str(boundary)) - 1
        require(position >= 0, "calendar", "自然月锚点无证", period=str(boundary), subject=code)
        require(
            (boundary - pd.Timestamp(days[position]).date()) <= timedelta(days=15),
            "calendar",
            "自然月锚点附近缺日历",
            period=str(boundary),
            subject=code,
        )
        count = len(days) - position
    else:
        count = window(request) + skip + 1
    if skip:
        dates = sorted(open_calendar_days(calendar)) if calendar is not None else sessions(facts, request)
        if calendar is not None:
            observation = str(request.trade_date)
            require(dates and dates[-1] == observation, "calendar", "观察日缺已证交易日历", subject=code,
                    period=observation)
        require(len(dates) >= count, "calendar", "跳期窗口不齐")
        if calendar is not None:
            left = dates[-count]
            require_consistent_calendar(calendar, left, observation, code)
            for table in ("daily_bars", "index_bars"):
                for row in known_records(facts, table, request, price_code):
                    day = row["date"]
                    if table == "index_bars" and row.get("return_basis") not in ("price", "price_return"):
                        continue
                    require(not left <= day <= observation or day in calendar,
                            "calendar", "窗口内有行情的日期缺交易日历凭据", subject=price_code, period=day)
        end = date.fromisoformat(dates[-skip - 1])
        rows, values = _comparable(facts, replace(request, trade_date=end), code, count - skip)
        if calendar is not None:
            skipped = calendar_dependencies(calendar, str(end), observation)
            rows[0] = dict(rows[0], _workbench_calendar=[*rows[0].get("_workbench_calendar", ()), *skipped])
    else:
        rows, values = _comparable(facts, request, code, count)
    return float(values[-1] / values[0] - 1), rows


def price_momentum(facts, request):
    def calculate(code):
        value, rows = momentum(facts, request, code)
        return output(code, value, "比例", dict(anchor=rows[0]["date"], end=rows[-1]["date"]), rows)

    return by_subject(facts, request, calculate)


def absolute_momentum(facts, request):
    threshold = number(request.parameters, "threshold")

    def calculate(code):
        value, rows = momentum(facts, request, code)
        return output(
            code,
            value - threshold,
            "比例",
            dict(own_return=value, threshold=threshold, passed=value > 0 and value > threshold),
            rows,
        )

    return by_subject(facts, request, calculate)


def risk_adjusted_momentum(facts, request):
    count = window(request, "vol_window", 2)
    epsilon = positive(number(request.parameters, "epsilon"), "epsilon")

    def calculate(code):
        value, motion = momentum(facts, request, code)
        rows, values = _comparable(facts, request, code, count + 1)
        vol = float(returns(values).std(ddof=1) * np.sqrt(252))
        return output(code, value / (vol + epsilon), "分数", dict(momentum=value, volatility=vol), motion + rows)

    return by_subject(facts, request, calculate)


def relative_strength(facts, request):
    benchmark = request.parameters.get("benchmark")
    require(bool(benchmark), "benchmark", "需要指定同口径基准")

    def calculate(code):
        value, rows = momentum(facts, request, code)
        base, reference = momentum(facts, request, benchmark)
        return output(
            code,
            value - base,
            "比例",
            dict(momentum=value, benchmark=benchmark, benchmark_return=base),
            rows + reference,
        )

    return by_subject(facts, request, calculate)


def short_reversal(facts, request):
    def calculate(code):
        value, rows = momentum(facts, request, code)
        return output(code, -value, "比例", dict(price_return=value), rows)

    return by_subject(facts, request, calculate)


def price_deviation_z(facts, request):
    def calculate(code):
        rows, values, mean = _mean(facts, request, code)
        require(len(values) >= 2, "window", "样本标准差至少需要两个收盘")
        deviation = positive(float(values.std(ddof=1)), "standard_deviation")
        return output(
            code, float((values[-1] - mean) / deviation), "标准分", dict(mean=mean, standard_deviation=deviation), rows
        )

    return by_subject(facts, request, calculate)
