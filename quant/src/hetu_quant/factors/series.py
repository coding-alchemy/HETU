"""Window selection shared by formulas that use daily prices."""

from dataclasses import replace
from datetime import date, datetime

import numpy as np

from .core import (
    CN,
    MissingFact,
    check_conflict,
    close_cutoff,
    event_in_window,
    money_in_yuan,
    number,
    positive,
    price_per_share,
    quotation,
    require,
    yuan_per_stock_share,
)
from .sources import (
    calendar_market,
    calendar_records,
    calendar_witnesses,
    daily_row_states,
    known_records,
    open_calendar_days,
    quote_subject,
)

_DAILY_FIELD_LABELS = {"close": "收盘价", "close_raw": "收盘价", "open_raw": "开盘价", "amount_cny": "成交额"}


def _row_state_evidence(state, field, kind):
    """缺口出处只带可回查的行坐标与截止前获准凭据，不带表值与晚到时刻。"""
    return {
        "code": state["code"],
        "date": state["date"],
        "product_id": state["product_id"],
        "snapshot_id": state["snapshot_id"],
        "source_root": state["source_root"],
        "source_ref": state.get("source_ref"),
        "registration_product_id": state.get("registration_product_id"),
        "evidence_ref": state.get("evidence_ref"),
        "available_at": state["available_at"],
        "existence_field": state["existence_field"],
        "field": field,
        "_workbench_fields": (state["existence_field"],),
        "_workbench_row_state": kind,
    }


def _calendar(facts, request, market, calendar_id=None):
    if market_calendar := getattr(facts, "market_calendar", None):
        return market_calendar(market, calendar_id, str(request.trade_date))
    rows = facts.versions.get("calendar")
    rows = (calendar_records(rows, request.cutoff, facts.calendar_revision_selections)
            if rows is not None else facts.records("calendar"))
    return calendar_witnesses(
        (row for row in rows if row["date"] <= str(request.trade_date)), market, calendar_id=calendar_id,
    )


def sessions(facts, request, market=None, *, calendar_id=None):
    return sorted(open_calendar_days(_calendar(facts, request, market, calendar_id)))


def mainland_weekend(request):
    return request.trade_date.weekday() >= 5 and all(
        isinstance(code, str) and calendar_market(code) for code in request.subjects
    )


def effective_session(request, calendars):
    """Keep unverified weekdays as requested, and resolve a closure to a proven session."""
    requested = request.trade_date.isoformat()
    flags = [{row.get("is_trading_day") for row in cal.get(requested, ())} for cal in calendars.values()]
    weekend = request.trade_date.weekday() >= 5 and None not in calendars
    # Independent securities can report partial results. A pair or a benchmark needs a common session.
    paired = request.parameters.get("benchmark") or request.factor_id.startswith("pair_")
    closed = {False} in flags if paired else all(state == {False} for state in flags)
    if not calendars or all(state == {True} for state in flags) or not (weekend or closed):
        return request.trade_date
    days = set.intersection(*(open_calendar_days(calendar) for calendar in calendars.values()))
    earlier = (date.fromisoformat(day) for day in days if day < requested)
    return max((day for day in earlier if close_cutoff(day) <= request.cutoff), default=None)


def session_request(request, day):
    """档案复算固定版本截止，按时点计算保留用户设置的北京时间。"""
    if day is None or day == request.trade_date:
        return request
    cutoff = request.cutoff if request.archive_replay else datetime.combine(
        day, request.cutoff.astimezone(CN).time(), CN,
    )
    return replace(request, trade_date=day, cutoff=cutoff)


def _request_calendars(facts, request):
    codes = request.subjects
    if benchmark := request.parameters.get("benchmark"):
        codes = (*codes, benchmark)
    proxies = facts.records("sector_proxies")
    markets = {calendar_market(quote_subject(proxies, request, code)) for code in codes}
    return {market: _calendar(facts, request, market) for market in markets}


def preceding_session(facts, request, calendar_history):
    calendars = _request_calendars(facts, request)
    recent = effective_session(request, calendars)
    if recent is None:
        # A short price prefetch is not the boundary of this publication's calendar.
        if rows := calendar_history():
            recent = effective_session(request, {market: calendar_witnesses(rows, market) for market in calendars})
    require(recent is not None, "calendar", "请求日为非交易日，当前数据版本未查到更早的有据交易日")
    return recent


def require_proven_session(facts, request):
    for calendar in _request_calendars(facts, request).values():
        require(str(request.trade_date) in open_calendar_days(calendar), "calendar", "计算日截止前缺可核对的开市依据")


def calendar_dependencies(calendar, start, end):
    return [
        [dict(row, _workbench_fields=("date", "is_trading_day")) for row in rows]
        for day, rows in sorted(calendar.items())
        if start <= day <= end and len({row.get("is_trading_day") for row in rows}) == 1
    ]


def pair_calendar_dependencies(groups):
    """A proven closure on either leg suffices to rule out a common session."""
    days = {}
    for witnesses in groups:
        days.setdefault(witnesses[0]["date"], []).append(witnesses)
    required = []
    for alternatives in days.values():
        closed = [row for witnesses in alternatives for row in witnesses if row["is_trading_day"] is False]
        required.extend([closed] if closed else alternatives)
    return required


def require_consistent_calendar(calendar, start, end, subject):
    for day, witnesses in sorted(calendar.items()):
        if start <= day <= end and len({row.get("is_trading_day") for row in witnesses}) > 1:
            raise MissingFact("calendar", "窗口内交易日历冲突", subject=subject, period=day)


def pair_sample_days(calendars, observation, count, *, previous=False, observed_days=()):
    """Walk backward until the most recent common sessions are proved or history is exhausted."""
    result = []
    candidates = set(observed_days).union(*(calendar.keys() for calendar in calendars))
    for day in sorted(candidates, reverse=True):
        if day > observation or (previous and day == observation):
            continue
        flags = [{row.get("is_trading_day") for row in calendar.get(day, ())} for calendar in calendars]
        if {False} in flags:
            continue
        if all(state == {True} for state in flags):
            result.append(day)
            if len(result) == count:
                break
        else:
            raise MissingFact("calendar", "可能影响共同取样日的交易日历未证", period=day)
    if not previous:
        require(result and result[0] == observation, "calendar", "观察日缺两腿共同交易日历", period=observation)
    return list(reversed(result))


def is_price_index_quote(row):
    return row.get("close") is not None and row.get("return_basis") in ("price", "price_return")


def daily_observations(facts, request, code, *, table="daily_bars"):
    observed = {row["date"]: row for row in known_records(facts, table, request, code)}
    if table == "daily_bars":
        observed.update(
            {
                row["date"]: dict(row, quote_table="index_bars")
                for row in known_records(facts, "index_bars", request, code)
                if row["date"] not in observed and is_price_index_quote(row)
            }
        )
    return observed


def require_calendar_for_observations(calendar, observed, start, end, code):
    undocumented = sorted(
        day for day in observed if start <= day <= end
        and {row.get("is_trading_day") for row in calendar.get(day, ())} not in ({True}, {False})
    )
    if undocumented:
        raise MissingFact("calendar", "窗口内有行情的日期缺交易日历凭据", subject=code, period=undocumented[0])


def daily(
    facts, request, code, count=None, *, previous=False, table="daily_bars",
    continuous=False, market=None, calendar_id=None, sample_days=None,
):
    market = market or calendar_market(code)
    calendar = _calendar(facts, request, market, calendar_id)
    open_days = open_calendar_days(calendar)
    days = sorted(open_days)
    if sample_days is None:
        require(days and days[-1] == str(request.trade_date), "calendar", "缺少当日交易日或窗口日历", subject=code)
    if previous:
        days = days[:-1]
    if count is not None:
        require(len(days) >= count, "calendar", f"至少需要 {count} 个交易日", subject=code)
        days = days[-count:]
    if sample_days is not None:
        require(set(sample_days) <= open_days, "calendar", "配对取样日缺交易日历凭据", subject=code)
        days = sample_days
    observed = daily_observations(facts, request, code, table=table)
    states = daily_row_states(facts, request, code) if table == "daily_bars" else {}
    if table in ("daily_bars", "index_bars"):
        for row in known_records(facts, "index_bars", request, code):
            if row.get("return_basis") not in ("price", "price_return") or row.get("close") is not None:
                continue
            if row.get("snapshot_id") and row.get("source_root"):
                states.setdefault(row["date"], dict(
                    row, existence_field="return_basis",
                    fields={"close": row.get("_workbench_close_state", "missing_value")},
                ))
    if days and sample_days is None:
        undocumented = sorted(day for day in observed if days[0] <= day <= days[-1] and day not in days)
        if undocumented:
            raise MissingFact("calendar", "窗口内有行情的日期缺交易日历凭据", subject=code, period=undocumented[0])
    # Report a missing observation-day quote before earlier window holes so the
    # workbench can distinguish a current partial row from an unproved history.
    observation = str(request.trade_date)
    checks = [observation, *(day for day in days if day != observation)] if observation in days else days
    for day in checks:
        if day not in observed:
            suspended = any(
                row["date"] == day and row.get("is_suspended") is True for row in facts.records("security_status", code)
            )
            authorization = [entry for entry in facts.daily_authorizations if code in entry["codes"]]
            restricted = authorization and not any(entry["start"] <= day <= entry["end"] for entry in authorization)
            field = (
                "amount_cny"
                if request.factor_id in ("traded_amount", "market_amount", "market_amount_percentile")
                else "close_raw"
            )
            if field in facts.daily_proof_denials.get((code, day), ()):
                raise MissingFact(field, f"{field} 补证字段未获准", subject=code, period=day)
            if restricted or suspended:
                # 有据停牌与授权期间不足保持原有状态，先于行状态分支，也不触发历史参考。
                reason = "所需交易日超出产品授权期间" if restricted else "已证停牌"
                raise MissingFact(
                    field, reason, subject=code, period=day, evidence=authorization if restricted else None
                )
            state = states.get(day)
            unavailable = {name: kind for name, kind in (state or {}).get("fields", {}).items() if kind != "known"}
            if unavailable:
                # 该行在截止前已可证：只报所需取价缺值或缺凭据，并带行坐标与获准出处。
                target = field if field in unavailable else sorted(unavailable)[0]
                label = _DAILY_FIELD_LABELS.get(target, target)
                kind = unavailable[target]
                if kind == "restricted":
                    raise MissingFact(target, f"{day} {label}字段未获准", subject=code, period=day)
                reason = f"{day} 缺{label}" if kind == "missing_value" else f"{day} {label}缺可核对凭据"
                raise MissingFact(
                    target, reason, subject=code, period=day,
                    evidence=[_row_state_evidence(state, target, kind)],
                )
            raise MissingFact(field, "交易日行情缺失", subject=code, period=day)
    rows = []
    for day in days:
        row = observed[day]
        if denied := facts.daily_proof_denials.get((code, day)):
            row = dict(row, _workbench_denied_proofs=tuple(sorted(denied)))
        rows.append(row)
    if rows and sample_days is None:
        require_consistent_calendar(calendar, days[0], str(request.trade_date), code)
        if facts.access or hasattr(facts, "market_calendar"):
            rows[0] = dict(
                rows[0], _workbench_calendar=calendar_dependencies(calendar, days[0], str(request.trade_date))
            )
    return continuous_prices(facts, request, code, rows) if continuous else rows


def yuan_amount(row, field="amount_cny"):
    value = number(row, field)
    currency = quotation(row, field, "currency")
    unit = quotation(row, field, "unit")
    return money_in_yuan(value, currency, unit, subject=row.get("code"), period=row.get("date"), evidence=[row])


def continuous_prices(facts, request, code, rows):
    if prove := getattr(facts, "archive_continuous", None):
        return prove(request, code, rows)
    if not rows or all(row.get("close") is not None for row in rows):
        return rows
    left, right = rows[0]["date"], rows[-1]["date"]
    coverage = [
        row
        for row in known_records(facts, "action_coverage", request, code)
        if (row.get("start") or "9999") <= left <= right <= (row.get("end") or "")
    ]
    require(coverage, "close", "实际窗口缺连续可比价格或行动覆盖凭据", subject=code, period=[left, right])
    splits, actions = {}, {}
    for event in known_records(facts, "corporate_actions", request, code):
        day = event_in_window(event, left, right)
        if day:
            check_conflict(event, "action_type")
            require(
                event.get("action_type") in (None, "cash_dividend", "bonus_split", "split"),
                "action_type",
                "窗口内行动缺连续价格处理依据",
                subject=code,
                period=day,
                evidence=[event],
            )
            splits[day] = splits.get(day, 1) * positive(number(event, "m"), "m")
            actions.setdefault(day, []).append(event)
    multiplier, adjusted, applied = 1.0, [], []
    action_days = iter(sorted(actions))
    next_action = next(action_days, None)
    for row in rows:
        while next_action is not None and next_action <= row["date"]:
            applied.extend(actions[next_action])
            multiplier *= splits[next_action]
            next_action = next(action_days, None)
        values = {
            field: number(row, raw) * multiplier
            for field, raw in (("close", "close_raw"), ("high", "high_raw"), ("low", "low_raw"))
            if row.get(raw) is not None
        }
        quote = dict(row, **values, action_coverage=coverage, applied_actions=list(applied))
        if "close" in values:
            quote["close_derived_from"] = "close_raw"
        adjusted.append(quote)
    return adjusted


def comparable_close_field(row):
    return "close_raw" if row.get("close_derived_from") == "close_raw" else "close"


def comparable_price_field(row, field="close"):
    if field == "close":
        return comparable_close_field(row)
    if row.get("close_derived_from") == "close_raw" and field in ("high", "low") and f"{field}_raw" in row:
        return f"{field}_raw"
    return field


def comparable_price_scales(rows, values, field="close", *, to_yuan=False):
    if not rows:
        return values, None
    fields = [comparable_price_field(row, field) for row in rows]
    units = [quotation(row, name, "unit") for row, name in zip(rows, fields, strict=True)]
    currencies = [quotation(row, name, "currency") for row, name in zip(rows, fields, strict=True)]
    where = dict(subject=rows[0].get("code"), period=[rows[0]["date"], rows[-1]["date"]], evidence=rows)
    require(len(set(currencies) - {None}) <= 1, "currency", "可比收盘价缺同币种换算依据", **where)
    known = set(units) - {None}
    if len(known) <= 1 and not (to_yuan and known and known <= {"分/股", "分/份"}):
        return values, None
    if None not in units and known <= {"点", "指数点", "点位"}:
        return values, "点"
    if None not in units and known <= {"元/股", "分/股", "CNY/股"}:
        normalizer, target = yuan_per_stock_share, "元/股"
    elif None not in units and known <= {"元/份", "分/份", "CNY/份"}:
        normalizer, target = price_per_share, "元/份"
        currencies = [currency or "CNY" for currency in currencies]
    else:
        require(False, "unit", "可比收盘价缺同尺度换算依据", **where)
    normalized = [
        normalizer(value, currency, unit, **where)
        for value, currency, unit in zip(values, currencies, units, strict=True)
    ]
    return np.asarray(normalized, dtype=float), target


def comparable_prices(records, field="close", *, to_yuan=False):
    raw = np.array([positive(number(row, field), field) for row in records], dtype=float)
    return comparable_price_scales(records, raw, field=field, to_yuan=to_yuan)


def comparable_bar_prices(records, field_windows, *, to_yuan=False):
    if not records:
        return {field: np.array([], dtype=float) for field in field_windows}, None
    flat_rows, flat_values, flat_fields = [], [], []
    lengths = {}
    for field, window_slice in field_windows.items():
        selected = records[window_slice]
        lengths[field] = len(selected)
        for row in selected:
            flat_rows.append(row)
            flat_values.append(positive(number(row, field), field))
            flat_fields.append(comparable_price_field(row, field))
    units = [quotation(row, name, "unit") for row, name in zip(flat_rows, flat_fields, strict=True)]
    currencies = [quotation(row, name, "currency") for row, name in zip(flat_rows, flat_fields, strict=True)]
    where = dict(subject=records[0].get("code"), period=[records[0]["date"], records[-1]["date"]], evidence=records)
    require(len(set(currencies) - {None}) <= 1, "currency", "可比价格缺同币种换算依据", **where)
    known = set(units) - {None}
    if to_yuan:
        require("分/股" not in known or None not in units, "unit", "可比价格缺同尺度换算依据", **where)
        scaled = np.asarray(
            [yuan_per_stock_share(v, c, u, **where) for v, c, u in zip(flat_values, currencies, units, strict=True)],
            dtype=float,
        )
        target = "元/股"
    elif len(known) <= 1:
        scaled, target = np.asarray(flat_values, dtype=float), None
    elif None not in units and known <= {"点", "指数点", "点位"}:
        scaled, target = np.asarray(flat_values, dtype=float), "点"
    elif None not in units and known <= {"元/股", "分/股", "CNY/股"}:
        scaled = np.asarray(
            [yuan_per_stock_share(v, c, u, **where) for v, c, u in zip(flat_values, currencies, units, strict=True)],
            dtype=float,
        )
        target = "元/股"
    elif None not in units and known <= {"元/份", "分/份", "CNY/份"}:
        currencies = [c or "CNY" for c in currencies]
        scaled = np.asarray(
            [price_per_share(v, c, u, **where) for v, c, u in zip(flat_values, currencies, units, strict=True)],
            dtype=float,
        )
        target = "元/份"
    else:
        require(False, "unit", "可比价格缺同尺度换算依据", **where)
    offset = 0
    by_field = {}
    for field, length in lengths.items():
        by_field[field] = scaled[offset : offset + length]
        offset += length
    return by_field, target


def prices(records, field="close"):
    values, _ = comparable_prices(records, field)
    return values


def returns(values):
    return values[1:] / values[:-1] - 1


def require_aligned_return_intervals(code, benchmark, intervals, reference):
    """Require both legs' original windows to supply the same return intervals."""
    if intervals == reference:
        return
    own, base = set(intervals), set(reference)
    left, right = max(own - base), max(base - own)
    raise MissingFact(
        "return_interval",
        f"同起讫日收益区间不足，需要 {len(intervals)} 个，已有 {len(own & base)} 个。"
        f"{code} {left[0]} → {left[1]}，基准 {benchmark} {right[0]} → {right[1]}",
        subject=f"{code}, {benchmark}",
        period=max(left[1], right[1]),
    )
