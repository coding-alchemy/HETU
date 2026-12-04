"""Opt-in Beijing-time collection windows on the durable maintenance queue."""

from __future__ import annotations

import json
from collections import defaultdict
from contextlib import closing
from dataclasses import dataclass, replace
from datetime import date, datetime, time, timedelta

from hetu_data.access import AccessDenied
from hetu_data.catalog import CN
from hetu_data.daily_read import pin_daily, read_daily_facts
from hetu_data.daily_store import _DISCLOSURES, _connect, daily_state
from hetu_data.jobs import JobService, submit_update_plan
from hetu_data.locking import worker_lock
from hetu_data.models import DataRequest
from hetu_data.store import _date_gaps
from hetu_data.updates import _segment_identity, plan_update


@dataclass(frozen=True)
class CollectionWindow:
    target: date
    name: str
    due: datetime


def due_windows(now, start, calendar):
    if now.utcoffset() is None:
        raise ValueError("collection clock must carry a timezone")
    now = now.astimezone(CN)
    windows = []
    last_open = None
    cursor = start
    while cursor <= now.date():
        flag = calendar.get(cursor)
        if flag is None:
            last_open = None
        elif flag is True:
            if last_open:
                windows.append(CollectionWindow(last_open, "catchup", datetime.combine(cursor, time(8), CN)))
            windows.extend([
                CollectionWindow(cursor, "close", datetime.combine(cursor, time(17, 30), CN)),
                CollectionWindow(cursor, "disclosures", datetime.combine(cursor, time(22, 30), CN)),
            ])
            last_open = cursor
        cursor += timedelta(days=1)
    return tuple(window for window in sorted(windows, key=lambda window: window.due) if window.due <= now)


def _market_calendar(store, ref, products, begin, end):
    flags = {}
    for product in products:
        result = read_daily_facts(
            store, ref, "calendar", codes=(), start=begin, end=end, columns=("date", "is_trading_day"),
            purpose="daily_archive", product_id=product,
        )
        calendars = result["rows"].dropna()
        for row in calendars.itertuples(index=False):
            flags.setdefault(date.fromisoformat(row.date), set()).add(bool(row.is_trading_day))
    return {day: flags.pop() for day, flags in flags.items() if len(flags) == 1}


def _ensure_pending_table(conn):
    conn.execute("CREATE TABLE IF NOT EXISTS daily_collection_pending (window_id TEXT, product_id TEXT, "
                 "reason TEXT NOT NULL, start TEXT, end TEXT, scope TEXT, PRIMARY KEY (window_id, product_id))")
    columns = {item["name"] for item in conn.execute("PRAGMA table_info(daily_collection_pending)")}
    for column in ("start", "end", "scope"):
        if column not in columns:
            conn.execute(f'ALTER TABLE daily_collection_pending ADD COLUMN "{column}" TEXT')


def enqueue_windows(store, tasks, now):
    """Only the scheduled worker calls this function; it plans without contacting providers."""
    from hetu_data.daily_cutover import require_active_writer

    with worker_lock(store.root, reentrant=True):
        require_active_writer(store.root)
        return _enqueue_windows(store, tasks, now)


def _enqueue_windows(store, tasks, now):
    from hetu_data.daily_cutover import collection_root_id

    contract_path = store.root / "maintenance-contracts.json"
    if not contract_path.is_file():
        return (), ("automation is not enabled",)
    contracts = json.loads(contract_path.read_text(encoding="utf-8"))
    configured = contracts.get("collection_windows", {})
    state = daily_state(store)
    if not state or configured.get("enabled") is not True:
        return (), ("automation is not enabled on this daily root",)
    approved = contracts.get("limits", {}).get("approved_scope_ref")
    if not approved or not configured.get("calendar_products"):
        return (), ("collection contract or calendar scope is missing",)
    scope = contracts.get("maintenance", {})
    begin, end = date.fromisoformat(scope["start"]), date.fromisoformat(scope["end"])
    today = min(now.astimezone(CN).date(), end)
    calendars = []
    for products in configured["calendar_products"].values():
        calendars.append(_market_calendar(store, pin_daily(store), products, begin, today))
    calendar = {
        day: flag for day, flag in calendars[0].items()
        if all(calendar.get(day) is flag for calendar in calendars[1:])
    }
    mode = configured.get("mode", "free")
    purpose = configured.get("purpose", "daily_archive")
    codes = tuple(scope.get("object_filter", {}).get("codes", ()))
    reasons = [f"{day}: market calendar unproved or conflicting"
               for day in (begin + timedelta(days=i) for i in range((today - begin).days + 1))
               if day not in calendar]
    service = JobService(tasks)
    jobs = service.list()
    retried = {job.retry_of_job_id for job in jobs if job.retry_of_job_id}
    by_submission = defaultdict(list)
    for job in jobs:
        submission = service.original_submission_id(job.job_id) if job.retry_of_job_id else job.submission_id
        by_submission[submission].append(job)
    serial = collection_root_id(store.root, state[0])
    scope_key = _collection_scope(mode, purpose, codes)
    windows = {
        f"collection:{serial}:{approved}:{window.target}:{window.name}": window
        for window in due_windows(now, begin, calendar)
    }
    if not windows:
        return (), tuple(reasons)
    with closing(_connect(store)) as conn, conn:
        _ensure_pending_table(conn)

    completed = defaultdict(list)
    enqueued = []
    for submission, window in windows.items():
        products = tuple(configured.get("products", {}).get(window.name, ()))
        related = by_submission[submission]
        for prior in related:
            definition = tasks.read_definition(prior.definition_id)
            failures = _remember_completed(completed, window, prior, definition)
            if prior.job_id in retried:
                continue
            if prior.state == "interrupted" and not prior.retry_of_job_id:
                if products:
                    enqueued.append(service.retry(prior.job_id, f"{prior.submission_id}:recover"))
            elif prior.state in {"failed", "cancelled", "interrupted"}:
                reasons.append(f"{window.target}/{window.name}/{prior.job_id}: {prior.reason or prior.state}")
                for failure in failures:
                    objects = ",".join(failure["codes"]) or "全市场"
                    reasons.append(f"{window.target}/{window.name}/{failure['product_id']} "
                                   f"{objects} {failure['start']}..{failure['end']}: {failure['reason']}")
        if not products:
            reasons.append(f"{window.target}/{window.name}: no approved products")
        # A frozen request is the publication boundary. An interrupted job may
        # recover that request, but late sources need another authorized window.
        if related or not products:
            continue
        start = (window.target if window.name == "close"
                 else max(begin, window.target - timedelta(days=int(scope.get("collection_lookback_days", 1)) - 1)))
        if start > window.target or window.target > end:
            continue
        request = DataRequest(products, codes, start, window.target, now.astimezone(CN), purpose, mode=mode)
        product_ends, segments, reused = {}, [], []
        missing = {}
        latest = window.target
        for product in products:
            finish = window.target
            try:
                tables = set(store.product(product).get("tables", ()))
                if window.name == "catchup" and tables and tables <= _DISCLOSURES.keys():
                    finish = min(end, window.due.date() - timedelta(days=1))
                product_request = replace(request, product_ids=(product,), end=finish)
                store._check_scope(product_request, product, "acquire")
                planned = plan_update(product_request, store, contracts)
            except (AccessDenied, ValueError, KeyError) as error:
                missing[product] = (str(start), str(finish), str(error))
            else:
                if planned["unresolved"]:
                    missing[product] = (str(start), str(finish), "; ".join(planned["unresolved"]))
                    continue
                product_ends[product] = str(finish)
                segments.extend(planned["segments"])
                reused.extend(planned["reused_coverage"])
                latest = max(latest, finish)
        with closing(_connect(store)) as conn, conn:
            conn.executemany(
                "INSERT INTO daily_collection_pending(window_id, product_id, start, end, reason, scope)"
                " VALUES (?, ?, ?, ?, ?, ?) ON CONFLICT(window_id,product_id) DO UPDATE SET reason=excluded.reason",
                [(submission, product, *detail, scope_key) for product, detail in missing.items()],
            )
        if not product_ends:
            continue
        plan = plan_update(replace(request, product_ids=tuple(product_ends), end=latest), store, contracts,
                           audited_segments=segments)
        plan["reused_coverage"] = reused
        plan["collection"] = {"name": window.name, "target": str(window.target), "due": window.due.isoformat(),
                              "product_ends": product_ends}
        for segment in plan["segments"]:
            segment["collection_window"] = submission
        enqueued.append(submit_update_plan(tasks, plan, submission))

    with closing(_connect(store)) as conn, conn:
        for submission, product, left, right, reason, pending_scope in conn.execute(
            "SELECT window_id, product_id, start, end, reason, scope FROM daily_collection_pending "
            "ORDER BY window_id, product_id"
        ).fetchall():
            window = windows.get(submission)
            if window is None:
                continue
            if pending_scope is None and by_submission[submission]:
                prior_request = tasks.read_definition(by_submission[submission][0].definition_id)["request"]
                pending_scope = _collection_scope(
                    prior_request["mode"], prior_request["purpose"], prior_request["codes"],
                )
            if left is not None and right is not None and _completed_scope_covers(
                completed[window.target, product], window.due, left, right, pending_scope,
            ):
                conn.execute("DELETE FROM daily_collection_pending WHERE window_id=? AND product_id=?",
                             (submission, product))
            else:
                reasons.append(f"{window.target}/{window.name}/{product} {left}..{right}: {reason}")
    return tuple(enqueued), tuple(dict.fromkeys(reasons))


def _collection_scope(mode, purpose, codes):
    return json.dumps([mode, purpose, sorted(codes)])


def _completed_scope_covers(candidates, due, left, right, pending_scope):
    if pending_scope is None:
        return False
    mode, purpose, requested = json.loads(pending_scope)
    covered = defaultdict(list)
    for at, start, end, scope in candidates:
        if at < due:
            continue
        successful_mode, successful_purpose, codes = json.loads(scope)
        if (successful_mode, successful_purpose) != (mode, purpose):
            continue
        for code in codes or (None,):
            covered[code].append((date.fromisoformat(start), date.fromisoformat(end)))
    return all(
        not _date_gaps(date.fromisoformat(left), date.fromisoformat(right), covered[code])
        for code in requested or (None,)
    )


def _remember_completed(completed, window, job, definition):
    # The worker publishes this receipt after the daily commit. A failed job
    # can still prove success for an independent product in the same window.
    if job.state in {"queued", "running", "cancel_requested"} or job.output is None:
        return ()
    path = job.output / "update.json"
    if not path.is_file():
        return ()
    report = json.loads(path.read_text(encoding="utf-8"))
    request = definition["request"]
    ends = definition["collection"].get("product_ends", {})
    for item in definition["segments"]:
        segment = _segment_identity(item)
        product = segment["product_id"]
        if product in ends and segment in report["completed"]:
            codes = segment.get("local_cross_section_codes", segment["codes"])
            scope = _collection_scope(request["mode"], request["purpose"], codes)
            completed[window.target, product].append((window.due, segment["start"], segment["end"], scope))
    if job.state == "succeeded":
        for item in definition["reused_coverage"]:
            product, dates = item["product_id"], item.get("coverage")
            if product not in ends or not dates:
                continue
            partition_code = next((part[5:] for part in item.get("partition", "").split("|")
                                   if part.startswith("code=")), None)
            codes = item.get("codes", [partition_code] if partition_code else [])
            scope = _collection_scope(request["mode"], request["purpose"], codes)
            completed[window.target, product].append((window.due, *dates, scope))
    return report.get("failures", ())
