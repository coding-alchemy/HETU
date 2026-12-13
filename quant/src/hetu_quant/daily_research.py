"""Research reads pinned to the same daily root, sequence, purpose and information cutoff."""

import os
import sqlite3
from datetime import date
from pathlib import Path
from types import SimpleNamespace

import pandas as pd
from hetu_data.daily_coverage import read_daily_coverage
from hetu_data.daily_read import read_daily_facts, validate_ref
from hetu_data.daily_store import ACTION_ID_FIELDS
from hetu_data.store import TABLE_SCHEMAS


def daily_id(ref):
    return f"daily-{ref.root_id}-{ref.sequence}"


def _daily_owners(store):
    from hetu_data.daily_cutover import resolve_active_root
    from hetu_data.daily_store import daily_state

    from hetu_quant.data import DataStore

    configured = os.environ.get("HETU_DATA_ROOT")
    if configured:
        root = resolve_active_root(Path(configured).expanduser()).resolve()
        if root != store.root.resolve() and daily_state(SimpleNamespace(root=root)):
            yield DataStore(root)
    yield store


def registered_daily_ref(store, identifier):
    from hetu_data.daily_read import pin_daily
    from hetu_data.daily_store import daily_state
    from hetu_data.models import DailyRef

    prefix, separator, sequence = identifier.rpartition("-")
    if not identifier.startswith("daily-") or not separator or not sequence.isdecimal():
        return None
    identity = prefix.removeprefix("daily-")
    for owner in _daily_owners(store):
        state = daily_state(owner)
        if state and state[0] == identity:
            ref = DailyRef(pin_daily(owner).root, identity, int(sequence))
            validate_ref(owner, ref)
            return ref
    raise ValueError("frozen daily reference is absent from the configured research inputs")


def local_research_inputs(store, *, selected=None, on_unreadable=None):
    from hetu_data.daily_read import pin_daily
    from hetu_data.daily_store import daily_state

    snapshots = store.list_snapshot_ids(on_unreadable=on_unreadable or (lambda sid, error: None))
    daily = [daily_id(pin_daily(owner)) for owner in _daily_owners(store) if daily_state(owner)]
    choices = [*dict.fromkeys(daily), *snapshots]
    if selected and selected.startswith("daily-") and selected not in choices:
        # Latest is available for new drafts. An existing selection can still name an older committed version.
        try:
            fixed = registered_daily_ref(store, selected)
        except (OSError, ValueError, sqlite3.Error):
            fixed = None
        if fixed is not None:
            choices.append(selected)
    return choices


def research_table(store, ref, table, purpose, cutoff, *, start=date(1900, 1, 1), end=None, mode=None, codes=(),
                   calendar_market=None):
    columns = tuple(TABLE_SCHEMAS[table]["columns"])
    extras = ACTION_ID_FIELDS if table == "corporate_actions" else ()
    if table == "knowledge_evidence":
        start = date(1900, 1, 1)
    result = read_daily_facts(store, ref, table, codes=codes, start=start, end=end or cutoff.date(),
                              columns=(*columns, *extras),
                              purpose=purpose, as_of=cutoff, mode=mode, calendar_market=calendar_market,
                              axis="ex_date" if table == "corporate_actions" else None)
    if table == "corporate_actions":
        result["rows"].attrs["action_reviews"] = [
            gap for gap in result["gaps"] if gap["reason"] in {"business_date_unproved", "event_identity_unproved"}
        ]
    return result


def research_coverage(store, ref, table, purpose, cutoff):
    """Coverage is itself a licensed, dated assertion. An empty table is no coverage claim."""
    return read_daily_coverage(store, ref, table, purpose, cutoff)


class DailyResearchInputs:
    """Supply the existing qualification algorithms with authorized, cutoff-bound daily tables."""

    def __init__(self, store, ref, purpose, start, end, cutoff, *, mode="free", extra=()):
        from hetu_quant.data import PURPOSE_TABLES

        self.store = store
        self.root = store.root
        self.ref = ref
        self.purpose = purpose
        self.tables = {}
        listed = []
        for table in dict.fromkeys((*PURPOSE_TABLES[purpose], *extra)):
            result = research_table(store, ref, table, purpose, cutoff, start=start, end=end, mode=mode,
                                    calendar_market="" if table == "calendar" else None)
            frame = result["rows"]
            self.tables[table] = frame
            listed.extend({"table": table, "product_id": product, "source": {"daily_ref": daily_id(ref)}}
                          for product in frame.product_id.dropna().unique())
        coverage = research_coverage(store, ref, "corporate_actions", purpose, cutoff)
        # An independently verified no-action coverage entry is a valid input with zero action rows.
        listed.extend({"table": "corporate_actions", "product_id": item["product_id"],
                       "source": {"daily_ref": daily_id(ref)}} for item in coverage if item.get("product_id"))
        self.manifest = {"table_files": [*listed, *coverage], "items": listed, "failures": [], "gaps": {}}

    def load_manifest(self, ref):
        validate_ref(self.store, ref)
        return self.manifest

    def _verify_hashes(self, ref, manifest):
        validate_ref(self.store, ref)

    def product(self, product):
        return self.store.product(product)

    def check_access(self, *args, **kwargs):
        return self.store.check_access(*args, **kwargs)

    def read_table(self, ref, table):
        if ref != self.ref:
            raise ValueError("ranking read changed the fixed daily reference")
        return self.tables.get(table, pd.DataFrame(columns=TABLE_SCHEMAS[table]["columns"]))

    def qualify(self, request, ref, *, record=False):
        from hetu_quant.data_qualification import qualify_data

        return qualify_data(self, request, ref, record=False)
