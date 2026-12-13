"""同一次显式尝试内的「最近可算」历史参考。

观察日有行但所需取价缺值或缺有效凭据时，在该次尝试内按获准交易日由近到远
查找同一发布的可算读数。每个候选用自己的截止，历史仅限各候选日当时可用的事实；
优先复用同因子、版本、对象、参数、截止及来源皆相符的已登记结果，否则走原公式。
参考不另起会话尝试。
"""

from dataclasses import replace
from datetime import date

from .archive_inputs import archive_calendars_before
from .catalog import get_factor
from .core import close_cutoff
from .series import sessions
from .sources import _fields, calendar_market, calendar_witnesses, open_calendar_days, quote_subject, read_facts


def _row_state_gap(result, trade_date):
    """观察日缺口是否说明「该行已可证、所需取价缺值或缺凭据」。"""
    for gap in result.gaps:
        if str(gap.get("period")) != str(trade_date):
            continue
        for item in gap.get("evidence") or ():
            if isinstance(item, dict) and item.get("_workbench_row_state"):
                return gap
    return None


def candidate_days(store, trial):
    """同一发布内、该对象已证且早于观察日的交易日，由近到远。"""
    today = str(trial.trade_date)
    if trial.archive_replay:
        rows = archive_calendars_before(store, trial.source, trial.request)
        codes = trial.subjects
        if benchmark := trial.request.parameters.get("benchmark"):
            codes = (*codes, benchmark)
        markets = {calendar_market(code) for code in codes}
        calendars = [open_calendar_days(calendar_witnesses(rows, market)) for market in markets]
        days = sorted(set.intersection(*calendars)) if calendars else []
        return [day for day in reversed(days) if day < today]
    definition = get_factor(trial.factor_id)
    facts = read_facts(store, trial.source, definition, trial.request)
    markets = {
        calendar_market(quote_subject(facts.records("sector_proxies"), trial.request, code))
        for code in trial.subjects
    }
    calendars = [set(sessions(facts, trial.request, market)) for market in markets]
    days = sorted(set.intersection(*calendars)) if calendars else []
    return [day for day in reversed(days) if day < today]


def _registered_readings(registered):
    """本会话已登记且确有读数的结果，以及它们已登记的历史参考。"""
    for attempt in registered:
        if attempt.state == "completed" and attempt.result is not None and attempt.result.rows:
            yield attempt.trial.for_result(attempt.result), attempt.result
        if attempt.reference is not None and attempt.reference[1].rows:
            yield attempt.reference


def _search(store, trial, result, registered, compute):
    if _row_state_gap(result, trial.trade_date) is None:
        return None, ""
    definition = get_factor(trial.factor_id)
    if "daily_bars" not in _fields(definition, trial.request):
        return None, ""
    try:
        candidates = candidate_days(store, trial)
    except (ValueError, OSError, KeyError, PermissionError):
        return None, "历史范围无法读取，未取得最近可算读数。"
    if not candidates:
        return None, "同一发布内没有更早的获准交易日可核算最近可算。"
    readings = tuple(_registered_readings(registered))
    for day in candidates:
        day_date = date.fromisoformat(day)
        cutoff = min(close_cutoff(day_date), trial.cutoff)
        candidate = replace(trial, trade_date=day_date, cutoff=cutoff)
        reused = next((reading for reading in readings if reading[0] == candidate), None)
        if reused is not None:
            return reused, ""
        try:
            computed = compute(candidate)
        except (ValueError, OSError, KeyError, PermissionError):
            continue
        if computed.rows and computed.trade_date == candidate.trade_date:
            return (candidate, computed), ""
    note = f"已核查 {candidates[0]} 至 {candidates[-1]} 共 {len(candidates)} 个候选交易日，均无可算读数。"
    return None, note


def latest_reading(store, trial, result, *, registered=(), compute):
    """返回 (参考或 None, 说明)。参考为 (该候选日的冻结请求, 该候选日的结果)。

    参考查找整体兜底：任何异常都降级为说明文字，主结果照常写回。
    """
    try:
        return _search(store, trial, result, registered, compute)
    except Exception:
        return None, "最近可算查找未能完成，主结果不受影响。"
