"""Public entry point for reproducible factor calculations."""

from dataclasses import replace
from datetime import timedelta

from hetu_data.models import DailyRef

from .catalog import FactorDefinition, get_factor, list_factors
from .core import (
    CN,
    FactorFacts,
    FactorRequest,
    FactorResult,
    MissingFact,
    TeachingSource,
    close_cutoff,
    resolve_request,
)
from .cross_section import component_requests
from .series import mainland_weekend, preceding_session, require_proven_session, session_request
from .sources import read_facts

__all__ = [
    "FactorDefinition",
    "FactorFacts",
    "FactorRequest",
    "FactorResult",
    "TeachingSource",
    "close_cutoff",
    "compute_factor",
    "list_factors",
]


def compute_factor(store, source, request):
    definition = get_factor(request.factor_id)
    requested_day = request.trade_date
    if request.cutoff.utcoffset() is None:
        raise ValueError("信息截止须带时区")
    identity = next(
        (getattr(source, key) for key in ("case_id", "snapshot_id", "library_id") if hasattr(source, key)), "",
    )
    facts = FactorFacts({}, {"id": identity, "nature": "本地档案复算" if request.archive_replay else "本地已发布"})
    try:
        request = resolve_request(definition, request)
        component_requests(request)
        resolve_session = (
            request.use_previous_session and not isinstance(source, TeachingSource)
            and bool(request.subjects)
            and bool({"daily_bars", "index_bars", "market_cap"} & definition.fields.keys())
        )
        input_request = request
        if resolve_session and request.archive_replay and mainland_weekend(request):
            # Mainland cash equities do not trade on weekends. Start the archive read on Friday,
            # then verify the chosen session against that same archive before using any prices.
            friday = requested_day - timedelta(days=requested_day.weekday() - 4)
            end = min(friday, request.cutoff.astimezone(CN).date())
            if close_cutoff(end) > request.cutoff:
                end -= timedelta(days=1)
            input_request = replace(request, trade_date=end)
        facts = read_facts(store, source, definition, input_request)
        if not request.subjects:
            raise MissingFact("subjects", "请选择适用对象")
        if resolve_session:
            def calendar_history():
                if request.archive_replay:
                    from .archive_inputs import archive_calendars_before

                    return archive_calendars_before(store, source, request)
                if isinstance(source, DailyRef):
                    from .daily_inputs import daily_calendar_rows

                    return daily_calendar_rows(store, source, definition.purpose, request)
                return ()  # Ordinary libraries already read all registered calendar entries.

            session = preceding_session(facts, request, calendar_history)
            if session != requested_day:
                request = session_request(request, session)
                if request != input_request:
                    facts = read_facts(store, source, definition, request)
                    require_proven_session(facts, request)
        result = definition.compute(facts, request)
    except MissingFact as error:
        result = facts.result(request, [], [error])
    result.version = definition.version
    result.archive_replay = request.archive_replay
    if result.trade_date != requested_day:
        result.requested_trade_date = requested_day
    result._source_ref = replace(source, root=source.root.expanduser().resolve()) if source.root is not None else source
    return result
