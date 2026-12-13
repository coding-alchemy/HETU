"""Generate and reopen independent, immutable after-close research publications."""

from __future__ import annotations

import json
import os
from collections import defaultdict
from dataclasses import asdict
from datetime import date, datetime, time, timedelta
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Literal
from uuid import uuid4

import pandas as pd
from hetu_data.library import (
    daily_codes,
    query_library,
    read_known_closes,
    read_scoped_product,
    selected_snapshot_assets,
)
from hetu_data.models import DailyRef, LibraryRef

from hetu_quant.backtest_data import (
    _SIGNAL_USE,
    CN,
    SIGNAL_LOOKBACK_MONTHS,
    _calendar_flags,
    _complete_month_ends,
    _permission_sources,
    _public_at,
    _signal_calendar,
    read_low_volatility_inputs,
)
from hetu_quant.data import TABLE_SCHEMAS, AccessDenied, DataQualityError, DataStore, SnapshotTamperedError
from hetu_quant.models import RankingDefinition, ResultRef, SnapshotRef
from hetu_quant.ranking import freeze_ranking_protocol, run_ranking
from hetu_quant.strategies import build_signal_targets

STRATEGY = "low_volatility"
_RESULT_KIND = "after_close"
_OBS = ("code", "date", "open_raw", "high_raw", "low_raw", "close_raw", "volume_shares", "amount_cny",
        "product_id", "source_ref")
_OBSERVATION_REVISION_FIELDS = (*_OBS[2:8], "revised_published_at")
_TARGET_REVISION_FIELDS = ("rank", "signal_value", "target_weight")
_OBSERVATION_USE = "daily_archive"
_OBSERVATION_AUXILIARIES = ("calendar", "security_status", "security_events", "securities")
_OBSERVATION_METRICS = dict(raw_change=("close_raw", 2), amount_median_20d=("amount_cny", 20),
                            raw_volatility_60d=("close_raw", 61))
_RULE = "37个完整月末形成36个月税前总收益；样本标准差、最低十分位、并列按代码、收盘时点市值加权"
SAMPLE_NATURE = "离线合成样例"
ORDINARY_NATURE = "已发布本地输入"
MIXED_NATURE = "混合来源"
UNPROVED_NATURE = "来源性质待证"
_SOURCE_TABLES = ("daily_bars", *_OBSERVATION_AUXILIARIES, "historical_securities", "corporate_actions",
                  "market_cap", "knowledge_evidence", "boards", "memberships", "index_bars", "theme_library")
# The reasons read_low_volatility_inputs records when it returns before the signal-table loop.
_SIGNAL_EARLY_REASONS = {"未证实 37 个连续完整月末", "独立历史普通股原池及覆盖分母未证"}
# The daily projection only counts rows the generation actually reads for one of these purposes.
_DAILY_NATURE_SCOPES = {
    "calendar": (_OBSERVATION_USE, _SIGNAL_USE),
    "daily_bars": (_OBSERVATION_USE, _SIGNAL_USE),
    "security_status": (_OBSERVATION_USE, _SIGNAL_USE),
    "knowledge_evidence": (_OBSERVATION_USE, _SIGNAL_USE),
    "historical_securities": (_SIGNAL_USE,),
    "corporate_actions": (_SIGNAL_USE,),
    "market_cap": (_SIGNAL_USE,),
}


def _json_records(frame):
    return json.loads(frame.to_json(orient="records", double_precision=15, date_format="iso"))


def _publish_json(path, value):
    path.write_text(json.dumps(value, ensure_ascii=False, indent=2, allow_nan=False) + "\n", encoding="utf-8")


def _manifest_path(root, result_id):
    if not result_id or Path(result_id).name != result_id or result_id.startswith("."):
        raise ValueError("无效的盘后发布标识")
    return Path(root) / "results" / result_id / "result.json"


def _frozen_after_close(ref):
    path = _manifest_path(ref.root, ref.result_id)
    result = json.loads(path.read_text(encoding="utf-8"))
    if result.get("kind") != _RESULT_KIND or result.get("result_id") != ref.result_id:
        raise ValueError("所选结果不是有效的盘后发布")
    return result


def read_after_close(ref: ResultRef) -> dict:
    from contextlib import nullcontext

    from hetu_data.library import _open_libraries, library_read_scope

    scope = nullcontext() if _open_libraries.get() is not None else library_read_scope()
    with scope:
        result = _frozen_after_close(ref)
        inputs = _reopen_target_disclosure(result)
        _reopen_observations(result)
        _reopen_revisions(ref, result)
        _reopen_nature(result, inputs=inputs)
        _reopen_previous_disclosure(ref, result)
        result.pop("_signal_basis", None)
        if result.get("previous"):
            result["previous"].pop("_signal_basis", None)
        return result


_PREVIOUS_LIMIT = "当前权限不许披露上期目标与权重"
_PREVIOUS_LIMIT_NATURE = "当前权限不许证明上期来源性质，上期目标与权重不予披露"
_PREVIOUS_DIFFERENT = "原发布引用了不同性质的上期，不能作为同类比较"
_TARGET_LIMIT = "当前许可不能核实原信号的依据"


def _signal_basis(inputs, targets):
    """Record the facts needed to authorize disclosure of the frozen signal."""
    def rows(frame, fields):
        return sorted(_json_records(frame.reindex(columns=fields)),
                      key=lambda row: json.dumps(row, sort_keys=True))

    selected = {row["code"] for row in targets}
    caps = inputs.market_cap
    return dict(
        month_ends=list(inputs.month_ends), pool_size=inputs.pool_size,
        closes=rows(inputs.closes, ("code", "target_code", "date", "close_raw")),
        identities=rows(inputs.identities, ("code", "valid_from", "valid_to", "identity_id", "active", "source_ref")),
        actions=rows(inputs.actions, ("code", "target_code", "ex_date", "action_type", "m", "d")),
        market_cap=rows(caps[caps["code"].isin(selected)] if not caps.empty else caps,
                        ("code", "date", "market_cap_cny")),
        gaps=_json_records(pd.DataFrame(inputs.gaps)),
    )


def _reference_store(source):
    root = Path(source["root"])
    kind = source["kind"]
    if not root.is_dir() or kind == "daily" and not (root / "catalog.sqlite").is_file():
        raise FileNotFoundError(root)
    if kind == "daily":
        fixed = DailyRef(root, source["root_id"], source["sequence"])
    else:
        fixed = {"library": LibraryRef, "snapshot": SnapshotRef}[kind](source["id"], root)
    return DataStore(root), fixed


def _legacy_signal_fields_readable(store, fixed, inputs):
    from hetu_quant.backtest_data import _purpose_allowed
    from hetu_quant.factors.sources import _permission_fields

    # Legacy signal table reads can return whole rows, so verify their field grants separately.
    fields = {
        "calendar": {"date", "is_trading_day", "product_id"},
        "daily_bars": {"code", "date", "close_raw", "product_id", "source_ref"},
        "historical_securities": {"code", "valid_from", "valid_to", "listed", "market", "board",
                                  "evidence_ref", "source_ref"},
        "knowledge_evidence": {"table_name", "record_key", "revision_id", "supersedes", "published_at",
                               "verified", "evidence_ref", "sha256"},
        "market_cap": {"code", "date", "market_cap_cny", "available_at"},
    }
    if not inputs.actions.empty:
        fields["corporate_actions"] = {"code", "ex_date", "action_type", "m", "d", "available_at"}
    if any(gap.get("reason") == "月末有证停牌" for gap in inputs.gaps):
        fields["security_status"] = {"code", "date", "is_suspended"}
    for table, required in fields.items():
        for owner, _member, manifest in selected_snapshot_assets(store, fixed, table):
            for entry in manifest["table_files"]:
                if entry["table"] != table:
                    continue
                product = entry["product_id"]
                if not _purpose_allowed(owner, manifest, table, product, _SIGNAL_USE):
                    continue
                allowed = _permission_fields(owner, manifest, table, product)
                if allowed is not None and not required <= allowed:
                    return False
    return True


def _signal_targets_readable(store, fixed, inputs, frozen, targets) -> bool:
    """Check recorded factual dependencies using the original close, without generating a new signal."""
    if (inputs.day_kind != "month_end" or len(inputs.month_ends) != SIGNAL_LOOKBACK_MONTHS + 1
            or inputs.pool_size is None or inputs.closes.empty
            or any(row.get("blocking", True) for row in inputs.gaps)):
        return False
    if not isinstance(fixed, DailyRef) and not _legacy_signal_fields_readable(store, fixed, inputs):
        return False
    if (cutoff := frozen.get("cutoff")) and inputs.cutoff != datetime.fromisoformat(cutoff):
        return False
    if basis := frozen.get("_signal_basis"):
        return basis == _signal_basis(inputs, targets)

    # Older releases have no separate basis. Verify their recorded input evidence when present
    # and require direct proof for every prior holding. A new input gap cannot certify disclosure.
    for key, frame in (("close_evidence", inputs.closes), ("identity_evidence", inputs.identities)):
        if key in frozen and frozen[key] != _json_records(frame):
            return False
    historical_gaps = (frozen.get("target") or {}).get("gaps", ())
    if any(row not in historical_gaps for row in _json_records(pd.DataFrame(inputs.gaps))):
        return False
    identities = {(row.code, row.identity_id, row.source_ref)
                  for row in inputs.identities.itertuples() if row.active}
    caps = set(inputs.market_cap.get("code", ()))
    return bool(targets) and all(
        (row["code"], row["identity_id"], row["source_ref"]) in identities and row["code"] in caps
        for row in targets
    )


def _reopen_target_disclosure(result):
    """The original publication has the same current read boundary as its frozen references."""
    target = result["target"]
    if target["status"] != "ready":
        return None
    inputs = None
    try:
        store, fixed = _reference_store(result["source"])
        inputs = read_low_volatility_inputs(store, fixed, signal_date=date.fromisoformat(result["signal_date"]))
        if _signal_targets_readable(store, fixed, inputs, result, target["targets"]):
            return inputs
    except (AccessDenied, OSError, ValueError, KeyError, TypeError, SnapshotTamperedError):
        pass
    target.update(targets=[], candidates=[], gaps=[], pool_size=None, executable_from=None,
                  restricted_reason=_TARGET_LIMIT)
    result["changes"] = []
    result["coverage"]["pool_size"] = None
    return inputs


def _reopen_previous_disclosure(ref, result):
    """Project the previous details and every change that could re-derive them under current permissions."""
    previous = result.get("previous")
    if not previous:
        return
    try:
        identifier = previous.get("result_id")
        day = date.fromisoformat(previous["signal_date"])
        legacy_source_id = None
        if previous["origin"] == "saved" and identifier:
            frozen = _frozen_after_close(ResultRef(identifier, ref.root, "limited"))
            if (frozen["signal_date"] != str(day) or frozen["target"]["status"] != "ready"
                    or frozen["target"]["targets"] != previous["targets"]):
                raise ValueError("上期信号与原发布不一致")
            source = frozen["source"]
        elif previous["origin"] == "recomputed" and not identifier:
            frozen = previous
            original = result["source"]
            if "input" in previous:
                source = previous["input"]
                if not isinstance(source, dict):
                    raise ValueError("上期信号固定来源无效")
                if source.get("root") is None and (source["id"], source["kind"]) == (original["id"], original["kind"]):
                    source = dict(source, root=original["root"])
            else:
                # c7f7461 recomputed against the enclosing release's fixed input.
                legacy_source_id = previous["source_id"]
                if not legacy_source_id or not original["root"]:
                    raise ValueError("旧版回算缺少固定来源")
                source = original
        else:
            raise ValueError("上期信号缺少固定来源")
        store, fixed = _reference_store(source)
        fixed_input = _fixed_input(fixed)
        if legacy_source_id is not None:
            from hetu_quant.daily_research import daily_id

            expected_source_id = daily_id(fixed) if isinstance(fixed, DailyRef) else fixed_input["id"]
            if legacy_source_id != expected_source_id or source["id"] != fixed_input["id"]:
                raise ValueError("旧版回算与原发布固定来源不一致")
        inputs = read_low_volatility_inputs(store, fixed, signal_date=day)
        previous_nature = input_nature(store, fixed, day, inputs=inputs)
        if previous_nature == UNPROVED_NATURE:
            reason = _PREVIOUS_LIMIT_NATURE
        elif not _signal_targets_readable(store, fixed, inputs, frozen, previous["targets"]):
            reason = _PREVIOUS_LIMIT
        else:
            own = (result.get("data_nature_review") or {}).get("current") or result.get("data_nature")
            if own in {ORDINARY_NATURE, SAMPLE_NATURE} and previous_nature != own:
                result["previous"] = {
                    **previous, "data_nature": previous_nature, "input": fixed_input,
                    "non_comparable_reason": _PREVIOUS_DIFFERENT, "historical": True,
                }
                result["changes"] = [
                    {**row, "historical": True, "comparison_status": _PREVIOUS_DIFFERENT}
                    for row in result.get("changes", ())
                ]
            else:
                previous.setdefault("data_nature", previous_nature)
                previous.setdefault("input", fixed_input)
            return
    except (AccessDenied, OSError, ValueError, KeyError, TypeError, SnapshotTamperedError):
        reason = _PREVIOUS_LIMIT
    result["previous"] = {**previous, "targets": [], "restricted_reason": reason}
    if "input" not in previous:
        result["previous"].pop("source_id", None)
    result["changes"] = [
        dict(code=row["code"], weight=row["weight"], change="受限", prior_code=None, prior_weight=None, reason=reason)
        for row in result.get("changes", ()) if row.get("weight") is not None
    ]


def _reopen_nature(result, *, inputs=None):
    """Show the frozen label next to what the current fixed source still proves; original bytes stay."""
    original = result.get("data_nature")
    try:
        store, fixed = _reference_store(result["source"])
        day = date.fromisoformat(result["trade_date"])
        current = input_nature(store, fixed, day, inputs=inputs)
    except (AccessDenied, OSError, ValueError, KeyError, TypeError, SnapshotTamperedError):
        current = UNPROVED_NATURE
    result["data_nature_review"] = dict(original=original, current=current)


def _reopen_observations(result, *, alternate_root=None):
    coordinates = [(row["code"], row["date"]) for row in result["observations"]]
    if result["source"]["kind"] == "daily":
        _reopen_daily_observations(result)
    else:
        _reopen_legacy_observations(result, alternate_root=alternate_root)
    visible_codes = {row["code"] for row in result["observations"] if row.get("code")}
    coverage = result["coverage"]
    published_count = coverage["count"]
    coverage["codes"] = [code for code in coverage["codes"] if code in visible_codes]
    coverage["count"] = published_count if len(coverage["codes"]) == published_count else None
    _reopen_coverage_and_identity(result, alternate_root=alternate_root)
    hidden = {coordinate: set(row.get("restricted_fields", ())) & {"code", "date"}
              for coordinate, row in zip(coordinates, result["observations"], strict=True)}
    for gap in result["observation_gaps"]:
        limited = hidden.get((gap.get("code"), gap.get("date")), ())
        for field in limited:
            gap.pop(field, None)
        if "date" in limited:
            for key in ("start", "end", "missing_dates"):
                gap.pop(key, None)
    dates = {row.get("date") for row in result["observations"]}
    if result["actual_cutoff"] and result["actual_cutoff"] not in dates:
        result["actual_cutoff"] = None
    _reopen_signal_closes(result, alternate_root=alternate_root)
    _reopen_legacy_sources(result)


def _reopen_legacy_sources(result):
    from hetu_quant.factors.sources import _permission_fields

    source = result["source"]
    visible = []
    owners = {}
    for asset in source.get("assets", ()):
        try:
            root = Path(asset["root"])
            if not root.is_dir():
                continue
            if root not in owners:
                owners[root] = DataStore(root)
            owner = owners[root]
            ref = SnapshotRef(asset["snapshot_id"], root)
            manifest = owner.load_manifest(ref)
            product, table = asset["product_id"], asset["table"]
            metadata, permission = _permission_sources(owner, manifest, table, product)
            bounds = [item["allowed_uses"] for item in (permission, *metadata) if "allowed_uses" in item]
            uses = {_OBSERVATION_USE, _SIGNAL_USE, result["rankings"]["purpose"]}
            for bound in bounds:
                uses.intersection_update(bound if isinstance(bound, (list, tuple)) else ())
            if not uses:
                continue
            allowed = _permission_fields(owner, manifest, table, product)
            visible.append(asset if allowed is None or "source_ref" in allowed else {**asset, "sources": []})
        except (OSError, KeyError, TypeError, ValueError, SnapshotTamperedError):
            continue
    source["assets"] = visible


def _reopen_daily_observations(result, *, operation="read"):
    from hetu_data.daily_read import read_daily_facts, reopen_daily_conflicts

    observations = result["observations"]
    windows = result.pop("_observation_windows", {})
    conflicts = [gap for gap in result["observation_gaps"] if gap.get("sources")
                 and gap["reason"] in {"conflicting_values", "revision_cycle"}]
    if not observations and not conflicts:
        return
    metrics = {field for row in observations for field in _OBSERVATION_METRICS if row.get(field) is not None}
    legacy = bool(metrics and not windows)
    source = result["source"]
    supported = {}
    legacy_support = {}
    current_windows = {}
    known_closes = {}
    witnesses = [([], True)] * len(conflicts)
    try:
        root = Path(source["root"])
        if not (root / "catalog.sqlite").is_file():
            raise FileNotFoundError(root)
        fixed = DailyRef(root, source["root_id"], source["sequence"])
        store = DataStore(root)
        if observations:
            dates = [row["date"] for row in observations]
            start = min([*dates, *(windows[metric][0] for metric in metrics if metric in windows)])
            codes = tuple(sorted({row["code"] for row in observations}))
            current = read_daily_facts(
                store, fixed, "daily_bars", codes=codes, start=start, end=max(dates), columns=_OBS,
                purpose=_OBSERVATION_USE, operation=operation,
            )["rows"]
            supported = {(row["code"], row["date"]): row for row in current.to_dict("records")}
            if metrics:
                if legacy:
                    start = (pd.Timestamp(result["trade_date"]) - pd.DateOffset(years=1)).date().isoformat()
                calendar = read_daily_facts(
                    store, fixed, "calendar", codes=(), start=start, end=max(dates),
                    columns=("date", "is_trading_day"), purpose=_OBSERVATION_USE, require_all_witnesses=legacy,
                    operation=operation,
                )["rows"]
                current_windows = _observation_windows(calendar, max(dates))
                if legacy and (used := [days for metric, days in current_windows.items() if metric in metrics]):
                    # Older releases did not save the inputs. They can be proved only when every
                    # live candidate for each necessary date and field is visible and agrees.
                    history = read_daily_facts(
                        store, fixed, "daily_bars", codes=codes, start=min(days[0] for days in used), end=max(dates),
                        columns=("code", "date", "close_raw", "amount_cny"), purpose=_OBSERVATION_USE,
                        require_all_witnesses=True, operation=operation,
                    )["rows"]
                    legacy_support = {(row["code"], row["date"]): row for row in history.to_dict("records")}
            if any(row.get("revised_published_at") for row in observations):
                known, _ = read_known_closes(store, fixed, codes=codes, start=date.fromisoformat(min(dates)),
                                             end=date.fromisoformat(max(dates)),
                                             at=datetime.fromisoformat(result["generated_at"]),
                                             purpose=_OBSERVATION_USE, operation=operation)
                known_closes = {(row["code"], row["date"]): row for row in known.to_dict("records")}
        if conflicts:
            witnesses = reopen_daily_conflicts(store, fixed, "daily_bars", conflicts, purpose=_OBSERVATION_USE,
                                               operation=operation)
    except (OSError, ValueError, KeyError, TypeError, SnapshotTamperedError) as error:
        result["observation_source_limit"] = f"原日库读入受限：{error}"

    for row in observations:
        coordinate = row["code"], row["date"]
        matching = supported.get(coordinate, {})
        restricted = [field for field in _OBS if row.get(field) is not None and row[field] != matching.get(field)]
        inputs = row.pop("_metric_inputs", {})
        for metric, (field, _) in _OBSERVATION_METRICS.items():
            if row.get(metric) is None:
                continue
            days = current_windows.get(metric, ())
            if legacy:
                proved = days and all(pd.notna(legacy_support.get((row["code"], day), {}).get(field)) for day in days)
            else:
                proved = days and days == windows.get(metric) and inputs.get(metric) == [
                    supported.get((row["code"], day), {}).get(field) for day in days
                ]
            if field in restricted or not proved:
                restricted.append(metric)
        if legacy and any(metric in restricted for metric in _OBSERVATION_METRICS):
            row["observation_limit"] = "旧发布未保存实际取样，当前获准凭据不足以复核该指标"
        if published := row.get("revised_published_at"):
            known = known_closes.get(coordinate, {})
            if ("close_raw" in restricted or known.get("close_raw") != row.get("close_raw")
                    or known.get("published_at") != published):
                restricted.append("revised_published_at")
        if "close_raw" in restricted and row.get("version_note") is not None:
            restricted.append("version_note")
        if restricted:
            row.update(dict.fromkeys(restricted))
            row["restricted_fields"] = restricted
    for gap, (visible, restricted) in zip(conflicts, witnesses, strict=True):
        gap["sources"] = visible
        if restricted:
            gap["source_limit"] = "部分冲突凭据或字段当前不可查阅"


def _legacy_observation_source(result, alternate_root=None):
    from hetu_data.daily_migration import migrated_library
    from hetu_data.daily_store import legacy_operation
    from hetu_data.library import load_library

    source = result["source"]
    root = Path(source["root"])
    fixed = (LibraryRef if source["kind"] == "library" else SnapshotRef)(source["id"], root)
    candidates = dict.fromkeys(path for path in (str(root), alternate_root, os.environ.get("HETU_DATA_ROOT")) if path)
    for path in candidates:
        if not Path(path).is_dir():
            continue
        store = DataStore(Path(path))
        try:
            if source["kind"] == "library":
                document = (load_library(store, fixed) if store.root.resolve() == root.resolve()
                            else migrated_library(store, fixed))
                if document:
                    return store, fixed, document
            elif mapped := legacy_operation(store, fixed):
                return store, mapped, None
            elif store.root.resolve() == root.resolve():
                store.load_manifest(fixed)
                return store, fixed, None
        except (OSError, ValueError, KeyError, SnapshotTamperedError):
            continue
    raise FileNotFoundError(f"原输入或迁移映射不可用：{root}/{source['id']}")


def _reopen_fields(store, fixed, document, table, *, start, end, codes, fields, purpose, cutoff=None, operation="read"):
    from hetu_data.daily_read import read_daily_facts
    from hetu_data.library import _read_migrated_library, _select_revisions

    from hetu_quant.factors.sources import _permission_fields

    if isinstance(fixed, DailyRef):
        return read_daily_facts(store, fixed, table, codes=codes, start=start, end=end, columns=fields,
                                purpose=purpose, as_of=cutoff, operation=operation)["rows"]
    if document and document.get("_migrated_daily"):
        return _read_migrated_library(store, document, table, codes=codes, start=start, end=end, columns=fields,
                                      purpose=purpose, as_of=cutoff)
    if isinstance(fixed, SnapshotRef) and store.load_manifest(fixed).get("daily_operation"):
        from hetu_data.daily_read import project_daily_rows
        from hetu_data.daily_store import operation_rows

        receipt = store.load_manifest(fixed)["daily_operation"]
        bound = {"start": start, "end": end} if "date" in fields else {}
        rows = operation_rows(store, receipt, table, codes=codes, **bound)
        return project_daily_rows(store.current_daily_permissions(), table, rows, fields, purpose, "read", cutoff)[
            "rows"
        ]
    products, _ = _observation_products(store, fixed, str(end), table, purpose=purpose)
    frames = []
    for owner, member, manifest in selected_snapshot_assets(store, fixed, table):
        key = str(owner.root.resolve()), member.snapshot_id
        for product in products.get(key, ()):
            allowed = _permission_fields(owner, manifest, table, product)
            columns = tuple(field for field in fields if allowed is None or field in allowed)
            if not columns:
                continue
            frame = read_scoped_product(owner, member, table, codes=codes, start=start, end=end,
                                        columns=columns, product_id=product)
            frames.append(frame.assign(source_root=key[0], snapshot_id=key[1], product_id=product))
    if not frames:
        return pd.DataFrame(columns=fields)
    merged = pd.concat(frames, ignore_index=True)
    if document:
        merged = _select_revisions(merged, table, document["revision_selections"])
    return merged.reindex(columns=fields)


def _reopen_coverage_and_identity(result, *, alternate_root=None, operation="read"):
    coverage = result["coverage"]
    unsettled = set(coverage["suspended"]) | set(coverage["unresolved"])
    identities = result.get("identity_evidence", ())
    if not unsettled and not identities:
        return
    proved_suspended, visible_codes, visible_identities = set(), set(), []
    try:
        source = result["source"]
        if source["kind"] == "daily":
            root = Path(source["root"])
            if not (root / "catalog.sqlite").is_file():
                raise FileNotFoundError(root)
            store, fixed, document = DataStore(root), DailyRef(root, source["root_id"], source["sequence"]), None
        else:
            store, fixed, document = _legacy_observation_source(result, alternate_root)
        day = date.fromisoformat(result["trade_date"])
        if unsettled:
            codes = tuple(sorted(unsettled))
            statuses = _reopen_fields(store, fixed, document, "security_status", start=day, end=day, codes=codes,
                                      fields=("code", "date", "is_suspended"), purpose=_OBSERVATION_USE,
                                      operation=operation)
            statuses = statuses.loc[statuses.date.eq(str(day))].dropna(subset=["code"])
            visible_codes.update(statuses.code)
            for code, rows in statuses.groupby("code"):
                flags = set(rows.is_suspended.dropna().astype(str).str.lower())
                if flags and flags <= {"true", "1"}:
                    proved_suspended.add(code)
            remaining = tuple(sorted(unsettled - visible_codes))
            if remaining:
                bars = _reopen_fields(store, fixed, document, "daily_bars", start=date.min, end=day, codes=remaining,
                                      fields=("code", "date"), purpose=_OBSERVATION_USE, operation=operation)
                visible_codes.update(bars.code.dropna())
        if identities:
            visible_identities = _reopen_identity_rows(store, fixed, document, result, identities, day, operation)
    except (OSError, ValueError, KeyError, TypeError, SnapshotTamperedError):
        pass
    visible_codes.update(row["code"] for row in visible_identities if row.get("code"))
    coverage["suspended"] = sorted(set(coverage["suspended"]) & proved_suspended)
    coverage["unresolved"] = sorted((unsettled - set(coverage["suspended"])) & visible_codes)
    if unsettled - visible_codes:
        coverage["status_limited"] = True
    result["identity_evidence"] = visible_identities


def _reopen_identity_rows(store, fixed, document, result, identities, day, operation):
    from hetu_quant.backtest_data import _scope_objects

    cutoff = datetime.fromisoformat(result["cutoff"])
    codes = tuple(sorted({item["code"] for item in identities}))
    hist = _reopen_fields(store, fixed, document, "historical_securities", start=date.min, end=day, codes=codes,
                          fields=("code", "valid_from", "valid_to", "listed", "source_ref", "evidence_ref"),
                          purpose=_SIGNAL_USE, cutoff=cutoff, operation=operation)
    if hist.empty:
        return []
    proof = _reopen_fields(store, fixed, document, "knowledge_evidence", start=date.min, end=day, codes=(),
                           fields=("record_key", "table_name", "evidence_ref", "verified"), purpose=_SIGNAL_USE,
                           cutoff=cutoff, operation=operation)
    verified = {(row.record_key, row.evidence_ref) for row in proof.itertuples(index=False)
                if row.table_name == "historical_securities" and str(row.verified).lower() in ("1", "true")}
    _, objects = _scope_objects(store, fixed, str(day), str(day), cutoff)
    roster = {(item["code"], item.get("valid_from")): item for item in (objects or ())}
    visible = []
    for item in identities:
        matches = hist.loc[hist.code.eq(item["code"]) & hist.valid_from.eq(item["valid_from"])]
        if matches.empty:
            continue
        projected = {field: item[field] for field in ("code", "valid_from", "valid_to", "source_ref")
                     if field in item and matches[field].dropna().eq(item[field]).any()}
        if (item["code"], item.get("evidence_ref")) in verified and matches.evidence_ref.eq(item["evidence_ref"]).any():
            projected["evidence_ref"] = item["evidence_ref"]
        for row in matches.itertuples(index=False):
            if pd.isna(row.listed) or "valid_to" not in projected and item.get("valid_to"):
                continue
            active = str(row.listed).lower() in ("true", "1") and not (
                pd.notna(row.valid_to) and row.valid_to and row.valid_to < str(day))
            if active == item.get("active") and "evidence_ref" in projected:
                projected["active"] = active
        original = roster.get((item["code"], item["valid_from"]), {})
        if "evidence_ref" in projected:
            for field in ("identity_id", "continuation"):
                if field in item and original.get(field) == item[field]:
                    projected[field] = item[field]
        visible.append(projected)
    return visible


def _legacy_library_bars(store, fixed, document, *, codes, start, end, fields, purpose):
    from hetu_data.browse import BrowseSelection, _scoped_bar_page
    from hetu_data.library import _product_read_scope, _read_migrated_library

    from hetu_quant.factors.sources import _permission_fields

    projection = ("code", "date", *sorted(fields))
    if document.get("_migrated_daily"):
        if purpose == _OBSERVATION_USE:
            result = query_library(store, fixed, codes=codes, start=start, end=end, columns=projection)
            return result["bars"].reindex(columns=projection)
        return _read_migrated_library(store, document, "daily_bars", codes=codes, start=start, end=end,
                                      columns=projection, purpose=purpose)
    scopes = []
    for table in ("daily_bars", *_OBSERVATION_AUXILIARIES):
        products, _ = _observation_products(store, fixed, str(end), table, purpose=purpose)
        for owner, member, manifest in selected_snapshot_assets(store, fixed, table):
            key = str(owner.root.resolve()), member.snapshot_id
            for product in products.get(key, ()):
                scope = _product_read_scope(owner, product, codes=codes if table != "calendar" else None,
                                            start=start, end=end)
                if scope is None:
                    continue
                subjects, left, right = scope
                allowed = _permission_fields(owner, manifest, table, product)
                scopes.append(dict(root=key[0], snapshot_id=key[1], product_id=product, table=table,
                                   allowed=True, subjects=subjects or (), start=left, end=right,
                                   fields=TABLE_SCHEMAS[table]["columns"] if allowed is None else allowed))
    selection = BrowseSelection(fixed, purpose, "daily_bars", projection, codes, start, end)
    rows, total, _, _ = _scoped_bar_page(store, selection, scopes, document, 1, 5000)
    if total > len(rows):
        rows, _, _, _ = _scoped_bar_page(store, selection, scopes, document, 1, total)
    return rows.reindex(columns=projection)


def _legacy_revision_evidence(result, changes, *, alternate_root=None, purpose=_OBSERVATION_USE, cutoff=None):
    from hetu_quant.factors.sources import _permission_fields

    store, fixed, document = _legacy_observation_source(result, alternate_root)
    dates = [date.fromisoformat(change["date"]) for change in changes]
    start, end = min(dates), max(dates)
    codes = tuple(sorted({change["code"] for change in changes}))
    requested = {change["field"] for change in changes}
    check_time = "revised_published_at" in requested
    fields = requested - {"revised_published_at"}
    cutoff = cutoff or datetime.fromisoformat(result["generated_at"])
    if check_time:
        fields.add("close_raw")
    if document is not None:
        bars = _legacy_library_bars(store, fixed, document, codes=codes, start=start, end=end, fields=fields,
                                     purpose=purpose)
        visible = _agreed_observations([bars])
        if check_time:
            _legacy_observation_times(store, fixed, visible, codes=codes, start=start, end=end,
                                      cutoff=cutoff, purpose=purpose)
        return visible
    manifest = store.load_manifest(fixed)
    if receipt := manifest.get("daily_operation"):
        from hetu_data.daily_read import project_daily_rows
        from hetu_data.daily_store import operation_rows

        candidates = operation_rows(store, receipt, "daily_bars", codes=codes, start=start, end=end)
        current = project_daily_rows(store.current_daily_permissions(), "daily_bars", candidates,
                                     ("code", "date", *sorted(fields)), purpose, "read", None, attest=check_time)
        visible = _agreed_observations([current["rows"]])
        for row in current.get("attested_records", ()):
            support = visible.get((row.get("code"), row.get("date")))
            stamps = [item["published_at"] for item in row.get("field_evidence", {}).get("close_raw", {}).get(
                "sources", ()) if item.get("published_at") and _public_at(item["published_at"], cutoff)]
            if support is not None and stamps:
                support["revised_published_at"] = max(stamps, key=datetime.fromisoformat)
        return visible
    key = str(store.root.resolve()), fixed.snapshot_id
    products, _ = _observation_products(store, fixed, str(end), "daily_bars", purpose=purpose)
    frames = []
    for product in products.get(key, ()):
        allowed = _permission_fields(store, manifest, "daily_bars", product)
        if allowed is not None and not {"code", "date"} <= allowed:
            continue
        readable = fields if allowed is None else fields & allowed
        if not readable:
            continue
        frame = read_scoped_product(store, fixed, "daily_bars", codes=codes, start=start, end=end,
                                    columns=("code", "date", *sorted(readable)), product_id=product)
        if not frame.empty:
            frames.append(frame)
    visible = _agreed_observations(frames)
    if check_time and visible:
        _legacy_observation_times(store, fixed, visible, codes=codes, start=start, end=end,
                                  cutoff=cutoff, purpose=purpose)
    return visible


def _agreed_observations(frames):
    if not frames:
        return {}
    grouped = pd.concat(frames, ignore_index=True).groupby(["code", "date"])
    agreed = grouped.first().where(grouped.nunique().eq(1))
    return agreed.astype(object).where(agreed.notna(), None).to_dict("index")


def _legacy_observation_times(store, fixed, visible, *, codes, start, end, cutoff, purpose):
    from hetu_data.library import _LEGACY_CLOSE_FIELDS, load_library

    from hetu_quant.factors.sources import _permission_fields

    if isinstance(fixed, LibraryRef) and load_library(store, fixed).get("_migrated_daily"):
        known, _ = read_known_closes(store, fixed, codes=codes, start=start, end=end, at=cutoff, purpose=purpose)
        for row in _json_records(known):
            if (state := visible.get((row["code"], row["date"]))) is not None and row["close_raw"] == state.get(
                "close_raw"
            ) and row["published_at"]:
                state.update(revised_published_at=row["published_at"], _close_source=row)
        return
    scopes = {}
    with_reference = set()
    for table, required in (("daily_bars", {"code", "date", "close_raw"}),
                            ("knowledge_evidence", _LEGACY_CLOSE_FIELDS | {"supersedes"})):
        products, _ = _observation_products(store, fixed, str(end), table, purpose=purpose)
        scopes[table] = {}
        for owner, member, manifest in selected_snapshot_assets(store, fixed, table):
            key = str(owner.root.resolve()), member.snapshot_id
            scopes[table][key] = []
            for product in products.get(key, ()):
                allowed = _permission_fields(owner, manifest, table, product)
                if allowed is None or required <= allowed:
                    scopes[table][key].append(product)
                    if table == "daily_bars" and (allowed is None or "source_ref" in allowed):
                        with_reference.add((*key, product))
    known, _ = read_known_closes(store, fixed, codes=codes, start=start, end=end, at=cutoff, purpose=purpose,
                                 daily_products=scopes["daily_bars"], knowledge_products=scopes["knowledge_evidence"])
    for row in known.itertuples(index=False):
        if (state := visible.get((row.code, row.date))) is not None and row.close_raw == state.get("close_raw"):
            state["revised_published_at"] = row.published_at
            proof = row._asdict()
            if (row.source_root, row.snapshot_id, row.product_id) not in with_reference:
                proof.pop("source_ref", None)
            state["_close_source"] = proof


def _reopen_signal_closes(result, *, alternate_root=None):
    closes = result.get("close_evidence", ())
    if not closes:
        return
    result["close_evidence"] = []
    source = result["source"]
    try:
        cutoff = datetime.fromisoformat(result["cutoff"])
        if source["kind"] == "daily":
            root = Path(source["root"])
            if not (root / "catalog.sqlite").is_file():
                return
            codes = tuple(sorted({row["code"] for row in closes}))
            days = [date.fromisoformat(row["date"]) for row in closes]
            known, _ = read_known_closes(DataStore(root), DailyRef(root, source["root_id"], source["sequence"]),
                                         codes=codes, start=min(days), end=max(days), at=cutoff, purpose=_SIGNAL_USE)
            sources = {(row["code"], row["date"]): row for row in _json_records(known)}
        else:
            store, fixed, _ = _legacy_observation_source(result, alternate_root)
            codes = tuple(sorted({row["code"] for row in closes}))
            days = [date.fromisoformat(row["date"]) for row in closes]
            visible = {(row["code"], row["date"]): {"close_raw": row["close_raw"]} for row in closes}
            _legacy_observation_times(store, fixed, visible, codes=codes, start=min(days), end=max(days),
                                      cutoff=cutoff, purpose=_SIGNAL_USE)
            sources = {coordinate: state["_close_source"] for coordinate, state in visible.items()
                       if state.get("_close_source")}
    except (OSError, ValueError, KeyError, TypeError, SnapshotTamperedError):
        return
    for row in closes:
        proof = sources.get((row["code"], row["date"]), {})
        if proof.get("close_raw") == row["close_raw"] and proof.get("published_at"):
            values = {key: value for key, value in row.items() if key in proof and proof[key] == value}
            if "target_code" in row:
                values["target_code"] = row["target_code"]
            result["close_evidence"].append(values)


def _reopen_legacy_observations(result, *, alternate_root=None):
    observations = result["observations"]
    windows = result.pop("_observation_windows", {})
    requested = [dict(code=row["code"], date=row["date"], field=field) for row in observations
                 for field in (*_OBSERVATION_REVISION_FIELDS, "product_id", "source_ref") if row.get(field) is not None]
    evidence = {}
    history, current_windows = {}, {}
    if requested:
        try:
            evidence = _legacy_revision_evidence(result, requested, alternate_root=alternate_root)
        except (OSError, ValueError, KeyError, TypeError, SnapshotTamperedError) as error:
            result["observation_source_limit"] = str(error)
        if any(row.get(metric) is not None for row in observations for metric in _OBSERVATION_METRICS):
            history, current_windows = _legacy_metric_evidence(result, alternate_root=alternate_root, windows=windows)
    for row in observations:
        coordinate = row["code"], row["date"]
        support = evidence.get(coordinate, {})
        restricted = [f for f in _OBSERVATION_REVISION_FIELDS if row.get(f) is not None and support.get(f) != row[f]]
        restricted.extend(f for f in ("product_id", "source_ref")
                          if row.get(f) is not None and support.get(f) != row[f])
        if not support:
            restricted.extend(f for f in ("code", "date") if row.get(f) is not None)
        inputs = row.pop("_metric_inputs", {})
        for metric, (field, _) in _OBSERVATION_METRICS.items():
            if row.get(metric) is None:
                continue
            days = current_windows.get(metric, ())
            points = [history.get((coordinate[0], day), {}).get(field) for day in days]
            proved = days and all(point is not None for point in points)
            if proved and windows:
                proved = days == windows.get(metric) and points == inputs.get(metric)
            elif proved:
                proved = _observation_metric_value(metric, pd.Series(points)) == row[metric]
            if field in restricted or not proved:
                restricted.append(metric)
        if restricted:
            row.update(dict.fromkeys(restricted))
            row["restricted_fields"] = restricted
    _reopen_legacy_conflicts(result)


def _legacy_metric_evidence(result, *, alternate_root, windows):
    from hetu_data.library import _read_migrated_library, _select_revisions

    from hetu_quant.factors.sources import _permission_fields

    try:
        cutoff = result["actual_cutoff"]
        end = date.fromisoformat(cutoff)
        start = (date.fromisoformat(min(days[0] for days in windows.values())) if windows else
                 (pd.Timestamp(result["trade_date"]) - pd.DateOffset(years=1)).date())
        store, fixed, document = _legacy_observation_source(result, alternate_root)
        fields = ("date", "is_trading_day")
        if document and document.get("_migrated_daily"):
            calendar = _read_migrated_library(store, document, "calendar", codes=(), start=start, end=end,
                                             columns=fields, purpose=_OBSERVATION_USE)
        elif isinstance(fixed, SnapshotRef) and store.load_manifest(fixed).get("daily_operation"):
            calendar = store.read_range(fixed, "calendar", codes=(), start=start, end=end, columns=fields)
        else:
            products, _ = _observation_products(store, fixed, cutoff, "calendar")
            frames = []
            for owner, ref, manifest in selected_snapshot_assets(store, fixed, "calendar"):
                key = str(owner.root.resolve()), ref.snapshot_id
                for product in products.get(key, ()):
                    allowed = _permission_fields(owner, manifest, "calendar", product)
                    permitted = fields if allowed is None or set(fields) <= allowed else ("date",)
                    frame = read_scoped_product(owner, ref, "calendar", codes=(), start=start, end=end,
                                                columns=permitted, product_id=product)
                    frames.append(frame.assign(source_root=key[0], snapshot_id=key[1], product_id=product))
            calendar = pd.concat(frames, ignore_index=True).reindex(columns=(
                *fields, "source_root", "snapshot_id", "product_id",
            )) if frames else pd.DataFrame(columns=fields)
            if document and not calendar.empty:
                calendar = _select_revisions(calendar, "calendar", document["revision_selections"])
        current = _observation_windows(calendar, cutoff)
        requests = [dict(code=row["code"], date=day, field=field)
                    for metric, days in current.items() for row in result["observations"]
                    if row.get(metric) is not None
                    for day in (days[0], days[-1]) for field in (_OBSERVATION_METRICS[metric][0],)]
        if requests:
            return _legacy_revision_evidence(result, requests, alternate_root=alternate_root), current
    except (OSError, KeyError, TypeError, ValueError, SnapshotTamperedError):
        pass
    return {}, {}


def _reopen_legacy_conflicts(result):
    from hetu_data.library import _product_read_scope

    from hetu_quant.factors.sources import _permission_fields

    for gap in result["observation_gaps"]:
        original = gap.get("sources")
        if not isinstance(original, list) or not original:
            continue
        projection = []
        for witness in original:
            try:
                root = Path(witness["source_root"])
                if not root.is_dir():
                    continue
                owner = DataStore(root)
                ref = SnapshotRef(witness["snapshot_id"], root)
                key = str(owner.root.resolve()), ref.snapshot_id
                product = witness["product_id"]
                allowed, _ = _observation_products(owner, ref, gap["date"], "daily_bars")
                day = date.fromisoformat(gap["date"])
                if product not in allowed.get(key, ()) or _product_read_scope(
                    owner, product, codes=(gap["code"],), start=day, end=day,
                ) is None:
                    continue
                fields = _permission_fields(owner, owner.load_manifest(ref), "daily_bars", product)
                if fields is None or {"code", "date", gap["field"]} <= fields:
                    projection.append(witness if fields is None or "source_ref" in fields else
                                      {key: value for key, value in witness.items() if key != "source_ref"})
            except (OSError, ValueError, KeyError, TypeError, SnapshotTamperedError):
                continue
        if projection != original:
            gap["sources"] = projection
            gap["source_limit"] = "部分冲突凭据或字段当前不可查阅"


def _reopen_revisions(ref, result):
    all_changes = result.get("revision_changes", ())
    if not all_changes:
        return
    changes = [row for row in all_changes if row["field"] in _OBSERVATION_REVISION_FIELDS]
    target_changes = [row for row in all_changes if row["field"] in _TARGET_REVISION_FIELDS]
    try:
        original = _frozen_after_close(ResultRef(result["revision_of"], ref.root, "limited"))
    except (OSError, ValueError, KeyError, TypeError):
        original = {}
    if original and changes:
        _reopen_observations(original, alternate_root=result["source"]["root"])
        if limit := original.get("observation_source_limit"):
            result["revision_source_limit"] = limit
    for side, release in (("before", original), ("after", result)):
        evidence = {(row["code"], row["date"]): row for row in release.get("observations", ())}
        for change in changes:
            state = evidence.get((change["code"], change["date"]), {})
            if change[side] is not None and change[side] != state.get(change["field"]):
                change[side] = "受限"
    visible_coordinates = {(row["code"], row["date"]) for release in (original, result)
                           for row in release.get("observations", ())}
    for change in changes:
        if (change["code"], change["date"]) not in visible_coordinates:
            change["code"] = change["date"] = None
    if target_changes:
        if original:
            _reopen_target_disclosure(original)
        if (not original or original["target"].get("restricted_reason")
                or result["target"].get("restricted_reason")):
            result["revision_signal_limit"] = _TARGET_LIMIT
            result["revision_changes"] = [row for row in all_changes if row["field"] not in _TARGET_REVISION_FIELDS]


def _public_result_docs(root):
    base = Path(root) / "results"
    for path in sorted(base.glob("*/result.json")):
        if path.parent.name.startswith(".") or path.is_symlink() or path.parent.is_symlink():
            continue
        value = json.loads(path.read_text(encoding="utf-8"))
        if value.get("kind") == _RESULT_KIND and value.get("result_id") == path.parent.name:
            yield value


def _sources(store, source, tables):
    if isinstance(source, DailyRef):
        return []  # The fixed daily source and per-row provenance are recorded on the publication.
    seen = {}
    for table in tables:
        for owner, ref, manifest in selected_snapshot_assets(store, source, table):
            for entry in manifest.get("table_files", []):
                if entry["table"] != table:
                    continue
                product = entry["product_id"]
                key = str(owner.root), ref.snapshot_id, table, product
                if key in seen:
                    continue
                try:
                    sources, _ = _permission_sources(owner, manifest, table, product)
                except AccessDenied:
                    continue
                seen[key] = dict(root=key[0], snapshot_id=ref.snapshot_id, table=table, product_id=product,
                                 sources=sources, fee_class=owner.product(product).get("fee_class"))
    return list(seen.values())


def _classify_nature(marks) -> str:
    """No sample declaration anywhere stays ordinary; all sample is a sample; anything else is mixed."""
    declared = list(marks)
    sample = sum(1 for mark in declared if mark == SAMPLE_NATURE)
    if not sample:
        return ORDINARY_NATURE
    return SAMPLE_NATURE if sample == len(declared) else MIXED_NATURE


def _adopted_daily_members(store, source, trade_date: date, inputs=None) -> set:
    """Member coordinates the generation actually adopts, taken from the same production reads and scope."""
    from hetu_data.daily_read import read_daily_facts
    from hetu_data.daily_store import ACTION_ID_FIELDS

    if inputs is None:
        inputs = read_low_volatility_inputs(store, source, signal_date=trade_date)
    cutoff = inputs.cutoff
    observation_start = (pd.Timestamp(trade_date) - pd.DateOffset(years=1)).date()
    members = set()

    def adopt(table, purpose, columns, *, start, end, codes=(), as_of=None, **extra):
        result = read_daily_facts(store, source, table, codes=codes, start=start, end=end, columns=columns,
                                  purpose=purpose, as_of=as_of, attest=True, **extra)
        found = set()
        for record in result.get("attested_records", ()):
            for evidence in (record.get("field_evidence") or {}).values():
                for member in evidence.get("members", ()):
                    found.add((table, member["day"], member["sequence"], member["ordinal"]))
        return result, found

    # The signal calendar is the one read every signal attempt makes.
    members |= adopt("calendar", _SIGNAL_USE, ("date", "is_trading_day", "product_id"),
                     start=date.min, end=date.max, as_of=cutoff, calendar_market="")[1]
    # The remaining signal tables are read only after every production precondition before the
    # signal-table loop: a complete month end, 37 consecutive complete month ends and the roster.
    if inputs.month_ends and not any(gap.get("reason") in _SIGNAL_EARLY_REASONS for gap in inputs.gaps):
        for table in ("historical_securities", "knowledge_evidence", "security_status", "corporate_actions"):
            columns = tuple(TABLE_SCHEMAS[table]["columns"])
            extras = ACTION_ID_FIELDS if table == "corporate_actions" else ()
            members |= adopt(table, _SIGNAL_USE, (*columns, *extras), start=date(1900, 1, 1), end=trade_date,
                             as_of=cutoff, axis="ex_date" if table == "corporate_actions" else None)[1]
        if not inputs.market_cap.empty:
            codes = tuple(sorted(set(inputs.market_cap["code"])))
            members |= adopt("market_cap", _SIGNAL_USE, ("code", "date", "market_cap_cny"),
                             start=trade_date, end=trade_date, codes=codes, as_of=cutoff)[1]
        if not inputs.closes.empty:
            codes = tuple(sorted(set(inputs.closes["code"].dropna())))
            members |= adopt("daily_bars", _SIGNAL_USE,
                             ("code", "date", "close_raw", "product_id", "source_ref"),
                             start=date.fromisoformat(inputs.month_ends[0]), end=trade_date, codes=codes,
                             as_of=cutoff)[1]
    # The observation scope, exactly as _read_observations reads it, including its fallback start.
    observed = daily_codes(store, source, start=date(1900, 1, 1), end=trade_date)
    bars, found = adopt("daily_bars", _OBSERVATION_USE, _OBS, start=observation_start, end=trade_date,
                        codes=observed, attest_conflicts=True)
    if bars["rows"].empty and observed:
        bars, found = adopt("daily_bars", _OBSERVATION_USE, _OBS, start=date(1900, 1, 1), end=trade_date,
                            codes=observed, attest_conflicts=True)
    members |= found
    valid = bars["rows"][bars["rows"][list(_OBS[2:8])].notna().any(axis=1)]
    actual = str(valid.date.max()) if not valid.empty else None
    if actual:
        members |= adopt("calendar", _OBSERVATION_USE, ("date", "is_trading_day"),
                         start=observation_start, end=date.fromisoformat(actual))[1]
        members |= adopt("daily_bars", _OBSERVATION_USE,
                         ("code", "date", "close_raw", "product_id", "source_ref"),
                         start=date.fromisoformat(actual), end=date.fromisoformat(actual), codes=observed,
                         as_of=datetime.now(CN))[1]
    if observed:
        members |= adopt("security_status", _OBSERVATION_USE, ("code", "is_suspended"),
                         start=trade_date, end=trade_date, codes=observed)[1]
    return members


def _daily_nature(store, source, trade_date: date, inputs=None) -> str:
    """Prove the nature from the adopted root, sequence, tables, period, products and coordinates only."""
    from hetu_data.daily_read import permitted_fields, validate_ref
    from hetu_data.daily_store import scan_rows

    try:
        validate_ref(store, source)
        owner = store.current_daily_permissions()
        members = _adopted_daily_members(store, source, trade_date, inputs)
        if not members:
            return UNPROVED_NATURE
        by_table = defaultdict(dict)
        for table, day, sequence, ordinal in members:
            by_table[table].setdefault(day, set()).add((sequence, ordinal))
        marks, adopted = set(), 0
        for table, wanted in by_table.items():
            days = [day for day in wanted if day]
            rows = (scan_rows(owner, source.sequence, table, start=min(days), end=max(days))
                    if days and len(days) == len(wanted) else scan_rows(owner, source.sequence, table))
            for row in rows:
                if (row["sequence"], row["ordinal"]) not in wanted.get(row["day"], ()):
                    continue
                if not any(permitted_fields(owner, row, purpose, "read")
                           for purpose in _DAILY_NATURE_SCOPES.get(table, ())):
                    continue
                adopted += 1
                marks.add((row.get("authority") or {}).get("data_nature"))
    except (AccessDenied, OSError, ValueError, KeyError, TypeError, SnapshotTamperedError):
        return UNPROVED_NATURE
    return _classify_nature(marks) if adopted else UNPROVED_NATURE


def input_nature(store: DataStore, source: SnapshotRef | LibraryRef | DailyRef, trade_date: date, *,
                 inputs=None) -> str:
    """One determination shared by the page, the previous filter and the published label."""
    if isinstance(source, DailyRef):
        return _daily_nature(store, source, trade_date, inputs)
    try:
        documents = _sources(store, source, _SOURCE_TABLES)
    except (AccessDenied, OSError, ValueError, KeyError, TypeError, SnapshotTamperedError):
        return UNPROVED_NATURE
    if not documents:
        return UNPROVED_NATURE
    return _classify_nature({src.get("data_nature") for document in documents for src in document["sources"]})


def _saved_signal_nature(doc) -> str | None:
    """A saved candidate is eligible only while its original fixed facts support disclosure."""
    try:
        store, fixed = _reference_store(doc["source"])
        day = date.fromisoformat(doc["signal_date"])
        inputs = read_low_volatility_inputs(store, fixed, signal_date=day)
        if _signal_targets_readable(store, fixed, inputs, doc, doc["target"]["targets"]):
            return input_nature(store, fixed, day, inputs=inputs)
    except (AccessDenied, OSError, ValueError, KeyError, TypeError, SnapshotTamperedError):
        pass
    return None


def _observation_products(store, source, day, table, *, purpose=_OBSERVATION_USE):
    if isinstance(source, DailyRef):
        return {}, []  # The daily reader rechecks each fact against the requested purpose.
    products, gaps = {}, []
    for owner, ref, manifest in selected_snapshot_assets(store, source, table):
        root = str(owner.root.resolve())
        registered = {entry["product_id"] for entry in manifest["table_files"] if entry["table"] == table}
        for product in sorted(registered):
            try:
                sources, permission = _permission_sources(owner, manifest, table, product)
                uses = [entry["allowed_uses"] for entry in [permission, *sources] if "allowed_uses" in entry]
                explicit_use = table in {"calendar", "security_status", "knowledge_evidence"}
                if ((uses or not explicit_use)
                        and all(isinstance(scope, list) and purpose in scope for scope in uses)):
                    products.setdefault((root, ref.snapshot_id), []).append(product)
                    continue
                reason = "原价观察用途未许可"
            except AccessDenied as error:
                reason = str(error)
            gaps.append(dict(date=day, field=table, source_root=root, snapshot_id=ref.snapshot_id,
                             product_id=product, purpose=purpose, reason=reason))
    return products, gaps


def _read_observation_table(store, source, table, *, start, end, codes, fields, products):
    if isinstance(source, DailyRef):
        from hetu_data.daily_read import read_daily_facts

        return read_daily_facts(
            store, source, table, codes=codes, start=start, end=end, columns=fields, purpose=_OBSERVATION_USE,
        )["rows"]
    frames = []
    for owner, ref, _ in selected_snapshot_assets(store, source, table):
        key = str(owner.root.resolve()), ref.snapshot_id
        for product_id in products.get(key, ()):
            frame = read_scoped_product(owner, ref, table, codes=codes, start=start, end=end, columns=fields,
                                        product_id=product_id)
            if not frame.empty:
                frames.append(frame.assign(source_root=key[0], snapshot_id=key[1]))
    return pd.concat(frames, ignore_index=True) if frames else pd.DataFrame(columns=fields)


def _observation_bars(store, source, start, through, codes, products):
    if isinstance(source, DailyRef):
        from hetu_data.daily_read import read_daily_facts

        result = read_daily_facts(
            store, source, "daily_bars", codes=codes, start=start, end=through, columns=_OBS, purpose=_OBSERVATION_USE,
            attest_conflicts=True,
        )
        return result["rows"], result["gaps"]
    if isinstance(source, LibraryRef) and codes:
        result = query_library(store, source, codes=codes, start=start, end=through,
                               daily_products=products["daily_bars"],
                               auxiliary_products={table: products[table] for table in _OBSERVATION_AUXILIARIES})
        return result["bars"], _json_records(result["gaps"])
    return _read_observation_table(store, source, "daily_bars", start=start, end=through, codes=codes, fields=_OBS,
                                   products=products["daily_bars"]), []


def _conflicting_observation(rows, code, day, field):
    coordinates = [column for column in ("source_root", "snapshot_id", "product_id", "source_ref", field)
                   if column in rows]
    details = rows.loc[rows[field].notna(), coordinates].drop_duplicates().sort_values(coordinates)
    details = details.rename(columns={field: "value"})
    if field == "amount_cny":
        details["unit"] = "人民币元"
    return dict(code=code, date=day, field=field, reason="行情冲突", sources=_json_records(details))


def _observation_windows(calendar, day):
    documented = _calendar_flags(calendar)
    sessions = sorted(period for period, trading in documented.items() if trading and period <= day)
    windows = {}
    for metric, (_, needed) in _OBSERVATION_METRICS.items():
        recent = sessions[-needed:]
        if (len(recent) == needed and recent[-1] == day
                and set(pd.date_range(recent[0], day).strftime("%Y-%m-%d")).issubset(documented)):
            windows[metric] = recent
    return windows


def _observation_metric_value(metric, values):
    if metric == "amount_median_20d":
        return float(values.median())
    returns = values.pct_change(fill_method=None).dropna()
    return float(returns.iloc[-1] if metric == "raw_change" else returns.std(ddof=1) * (252 ** 0.5))


def _observation_metrics(bars, windows, day, codes, *, freeze_inputs=False):
    observations, gaps = [], []
    for code in codes:
        own = bars[bars.code.eq(code)]
        row = own[own.date.eq(day)]
        if row.empty:
            gaps.append(dict(code=code, date=day, field="daily_bars", reason="无行情，暂停或缺采原因待证"))
            continue
        fact = _json_records(row.iloc[:1])[0]
        for field in _OBS[2:8]:
            values = row[field].dropna().unique()
            if len(values) == 1:
                fact[field] = values[0]
            else:
                fact[field] = None
                gaps.append(_conflicting_observation(row, code, day, field) if len(values) else
                            dict(code=code, date=day, field=field, reason="原价或成交字段缺证"))
        fact["price_basis"] = "原价"
        by_date = own.groupby("date")[["close_raw", "amount_cny"]]
        counts = by_date.nunique()
        history = by_date.first().where(counts.eq(1))
        conflicts = set()
        for field, (input_field, needed) in _OBSERVATION_METRICS.items():
            missing_dates = []
            if not (recent := windows.get(field)):
                gap = dict(reason="获许可的连续交易日历不足", input_field="calendar", required_sessions=needed)
            else:
                competing = counts[input_field].reindex(recent[:-1]).gt(1)
                conflicts.update((conflict_day, input_field) for conflict_day in competing.index[competing])
                values = pd.to_numeric(history[input_field].reindex(recent), errors="coerce")
                usable = values.ge(0) if field == "amount_median_20d" else values.gt(0)
                missing_dates = values.index[~usable].tolist()
                gap = dict(reason="连续有效交易日或字段不足", input_field=input_field)
                if not missing_dates:
                    fact[field] = _observation_metric_value(field, values)
                    if freeze_inputs:
                        fact.setdefault("_metric_inputs", {})[field] = values.tolist()
            if field not in fact:
                if missing_dates:
                    gap.update(start=missing_dates[0], end=missing_dates[-1], missing_dates=missing_dates)
                gaps.append(dict(code=code, date=day, field=field, **gap))
        for conflict_day, field in sorted(conflicts):
            gaps.append(_conflicting_observation(own[own.date.eq(conflict_day)], code, conflict_day, field))
        observations.append(fact)
    return observations, gaps


def _ranking_input(store, source, purpose):
    if isinstance(source, DailyRef):
        return source
    tables = {"calendar", "daily_bars", "security_status", "corporate_actions", "boards", "memberships", "index_bars"}
    if isinstance(source, LibraryRef):
        from hetu_data.library import load_library

        refs = {(item["root"], item["snapshot_id"]) for item in load_library(store, source)["asset_snapshots"]
                if tables <= set(item["tables"])}
    else:
        refs = {(str(store.root), source.snapshot_id)}
    matched = []
    for owner, ref, manifest in selected_snapshot_assets(store, source, "daily_bars"):
        if (str(owner.root), ref.snapshot_id) not in refs or manifest.get("mode", "free") != "free":
            continue
        entries = {(r["table"], r["product_id"]) for r in manifest["table_files"] if r["table"] in tables}
        if {table for table, _ in entries} != tables:
            continue
        denied = False
        for table, product in entries:
            sources, permission = _permission_sources(owner, manifest, table, product)
            if not sources or any(purpose not in item["allowed_uses"]
                                  for item in [permission, *sources] if "allowed_uses" in item):
                denied = True
                break
        if not denied:
            matched.append(ref)
    return matched[0] if len(matched) == 1 else None


def _rankings(store, source, day, staging):
    from hetu_quant.daily_research import daily_id

    as_of = datetime.combine(day, time.max, CN)
    purpose = "ranking_current" if day == datetime.now(CN).date() else "ranking_historical"
    try:
        ref = _ranking_input(store, source, purpose)
        if ref is None:
            raise ValueError(f"{purpose} 缺少唯一获许可的配套快照、板块成员、基准或行动数据")
        # The original ranking endpoint freezes and applies its own snapshot, membership and benchmark rules.
        definition = freeze_ranking_protocol(RankingDefinition(
            as_of=as_of, cutoff=day, snapshot_id=daily_id(ref) if isinstance(ref, DailyRef) else ref.snapshot_id,
            benchmark_id="csi300_price",
            parameters={"purpose": purpose},
        ))
        ranked = run_ranking(definition, ref, staging / "ranking", as_of_boundary=True)
    except (AccessDenied, DataQualityError, SnapshotTamperedError, OSError, ValueError) as error:
        return dict(status="limited", trade_date=str(day), as_of=as_of.isoformat(), purpose=purpose,
                    limitations=[str(error)], boards=[], slots=[], cards=[], exclusions=[])
    base = ranked.root / "results" / ranked.result_id
    manifest = json.loads((base / "result.json").read_text(encoding="utf-8"))
    return dict(status=ranked.status, result_id=ranked.result_id, relative=str(base.relative_to(staging)),
                trade_date=str(day), as_of=as_of.isoformat(), purpose=purpose, sources=manifest["sources"],
                benchmark=manifest["benchmark"], limitations=manifest["limitations"], **{
                    key: _json_records(pd.read_parquet(base / f"{key}.parquet"))
                    for key in ("boards", "slots", "cards", "exclusions")
                })


def _read_observations(store, source, *, trade_date, staging):
    start = (pd.Timestamp(trade_date) - pd.DateOffset(years=1)).date()
    day = str(trade_date)
    gaps = []
    products = {table: {} for table in ("daily_bars", *_OBSERVATION_AUXILIARIES)}
    try:
        for table in products:
            products[table], denied = _observation_products(store, source, day, table)
            gaps.extend(denied)
        codes = daily_codes(store, source, start=date(1900, 1, 1), end=trade_date,
                            daily_products=products["daily_bars"])
        bars, issues = _observation_bars(store, source, start, trade_date, codes, products)
        if bars.empty and codes:
            bars, issues = _observation_bars(store, source, date(1900, 1, 1), trade_date, codes, products)
        gaps.extend(issues)
    except (AccessDenied, SnapshotTamperedError) as error:
        bars = pd.DataFrame(columns=_OBS)
        codes = ()
        gaps.append(dict(date=day, field="daily_bars", reason=str(error)))
    valid = bars[bars[list(_OBS[2:8])].notna().any(axis=1)]
    actual = str(valid.date.max()) if not valid.empty else None
    observations = []
    windows = {}
    if actual:
        try:
            calendar = _read_observation_table(store, source, "calendar", start=start, end=date.fromisoformat(actual),
                                               codes=(), fields=("date", "is_trading_day"),
                                               products=products["calendar"])
        except (AccessDenied, SnapshotTamperedError) as error:
            calendar = pd.DataFrame(columns=["date", "is_trading_day"])
            gaps.append(dict(date=day, field="calendar", reason=str(error)))
        windows = _observation_windows(calendar, actual)
        observations, observed_gaps = _observation_metrics(valid, windows, actual, codes, freeze_inputs=True)
        conflicts = {(issue.get("code"), issue.get("date"), issue["field"]) for issue in issues
                     if issue["reason"] in {"conflicting_values", "revision_cycle"}}
        gaps.extend(gap for gap in observed_gaps if gap["reason"] != "原价或成交字段缺证"
                    or (gap.get("code"), gap.get("date"), gap["field"]) not in conflicts)
        at = datetime.combine(trade_date, time(15), CN)
        try:
            knowledge_products, denied = _observation_products(store, source, actual, "knowledge_evidence")
            gaps.extend(denied)
            current, _ = read_known_closes(store, source, codes=codes, start=date.fromisoformat(actual),
                                           end=date.fromisoformat(actual), at=datetime.now(CN),
                                           daily_products=products["daily_bars"], knowledge_products=knowledge_products)
        except (AccessDenied, SnapshotTamperedError) as error:
            current = pd.DataFrame(columns=["code", "close_raw", "published_at"])
            gaps.append(dict(date=day, field="close_raw_version", reason=str(error)))
        for row in observations:
            match = current[current.code.eq(row["code"]) & current.close_raw.eq(row["close_raw"])]
            published = match.iloc[0].published_at if len(match) else None
            if published and not _public_at(published, at):
                row["revised_published_at"] = published
            elif not published:
                row["version_note"] = "原价公开时点未知"
    if actual != day:
        gaps.append(dict(date=day, field="daily_bars", reason=f"请求日行情未到，实际截止 {actual or '未知'}"))
    # A same-day known suspension is distinct from an unresolved absence.
    if codes:
        try:
            states = _read_observation_table(store, source, "security_status", start=trade_date, end=trade_date,
                                             codes=codes, fields=("code", "is_suspended"),
                                             products=products["security_status"])
            suspended = sorted({str(row.code) for row in states.itertuples()
                                if str(row.is_suspended).lower() in ("true", "1")})
        except (AccessDenied, SnapshotTamperedError) as error:
            suspended = []
            gaps.append(dict(date=day, field="security_status", reason=str(error)))
    else:
        suspended = []
    present = sorted({row["code"] for row in observations if row["date"] == day})
    return dict(actual_cutoff=actual, coverage=dict(codes=present, count=len(present), pool_size=None,
                                                    suspended=suspended,
                                                    unresolved=sorted(set(codes) - set(present) - set(suspended))),
                observations=observations, observation_gaps=gaps,
                rankings=_rankings(store, source, trade_date, staging), _observation_windows=windows)


def _target_record(target):
    fields = asdict(target)
    fields["signal_date"] = str(target.signal_date)
    fields["executable_from"] = str(target.executable_from) if target.executable_from else None
    fields["candidates"] = _json_records(target.candidates)
    fields["targets"] = _json_records(target.targets)
    fields["gaps"] = json.loads(pd.DataFrame(target.gaps).to_json(orient="records", date_format="iso"))
    return fields


def _fixed_input(source):
    if isinstance(source, DailyRef):
        return dict(kind="daily", id=f"{source.root_id}/{source.sequence}", root=str(source.root.resolve()),
                    root_id=source.root_id, sequence=source.sequence)
    if isinstance(source, LibraryRef):
        return dict(kind="library", id=source.library_id, root=str(source.root.resolve()))
    return dict(kind="snapshot", id=source.snapshot_id, root=str(source.root.resolve()))


def _previous(store, source, root, before, cutoff, *, nature: str):
    """Filter by nature first, then take one eligible original per signal day."""
    from hetu_quant.daily_research import daily_id
    saved, skipped = {}, []
    original_releases = sorted(_public_result_docs(root), key=lambda d: (d["generated_at"], d["result_id"]))
    for doc in original_releases:
        day = doc["signal_date"]
        if not (doc["strategy_id"] == STRATEGY and day and day < before
                and doc["revision_of"] is None and doc["target"]["status"] == "ready"):
            continue
        if day in saved:
            continue
        found = _saved_signal_nature(doc)
        if found != nature:
            skipped.append(f"{day} {found or '原信号依据不可核验'}")
            continue
        saved[day] = doc
    if nature not in {ORDINARY_NATURE, SAMPLE_NATURE}:
        return None, "；".join(skipped) or "本次来源性质待证或相混，无同类合格上期"
    calendar = _signal_calendar(store, source, cutoff)
    ends = [d for d in _complete_month_ends(calendar) if d < before]
    rejected = []
    for day in sorted(set(saved) | set(ends[36:]), reverse=True):
        if doc := saved.get(day):
            origin = doc["source"]
            return dict(signal_date=day, targets=doc["target"]["targets"], origin="saved", result_id=doc["result_id"],
                        computed_at=doc["generated_at"], export_allowed=doc.get("export_allowed", False),
                        data_nature=nature,
                        input=dict(kind=origin.get("kind"), id=origin.get("id"), root=origin.get("root"),
                                   root_id=origin.get("root_id"), sequence=origin.get("sequence"))), None
        date_value = date.fromisoformat(day)
        inputs = read_low_volatility_inputs(store, source, signal_date=date_value)
        historical_nature = input_nature(store, source, date_value, inputs=inputs)
        if historical_nature != nature:
            rejected.append(f"{day} {historical_nature}")
            continue
        target = build_signal_targets(inputs, date_value)
        if target.status == "ready":
            targets = _json_records(target.targets)
            return dict(signal_date=day, targets=targets, origin="recomputed", result_id=None,
                        computed_at=datetime.now(CN).isoformat(), cutoff=inputs.cutoff.isoformat(),
                        data_nature=historical_nature, _signal_basis=_signal_basis(inputs, targets),
                        source_id=(daily_id(source) if isinstance(source, DailyRef) else
                                   getattr(source, "library_id", None) or source.snapshot_id),
                        input=_fixed_input(source)), None
        rejected.append(f"{day} {target.gaps[0]['reason'] if target.gaps else target.status}")
    return None, "；".join(rejected + skipped) or "历史日历或合格信号所需证据不足"


def _target_changes(current, previous, candidates):
    old = previous["targets"] if previous else []
    matched = set()
    ranks = {row["code"]: row for row in candidates if row.get("rank") is not None}
    out = []
    for row in current:
        peers = [ref for ref in old if row["identity_id"] and ref["identity_id"] == row["identity_id"]]
        peer = peers[0] if len(peers) == 1 else None
        if peer:
            matched.add(peer["code"])
        uncertain = previous and not peer and (
            not row["identity_id"] or any(not ref["identity_id"] or ref["code"] == row["code"] for ref in old)
        )
        change = "保留" if peer else "身份待证" if uncertain else "入选"
        out.append(dict(change=change, code=row["code"], prior_code=peer["code"] if peer else None,
                        prior_weight=peer["target_weight"] if peer else None, weight=row["target_weight"],
                        reason=f"第 {row['rank']} 名，{row['reason']}" + ("；已证同一证券换码" if peer
                               and peer["code"] != row["code"] else "")))
    for row in old:
        if row["code"] in matched:
            continue
        rank = ranks.get(row["code"])
        identity_gap = not row["identity_id"] or any(not cur["identity_id"] or cur["code"] == row["code"]
                                                      for cur in current)
        out.append(dict(change="身份待证" if identity_gap else "退出", code=row["code"], prior_code=row["code"],
                        prior_weight=row["target_weight"], weight=None, reason=(
                            "两期证券身份不能确认" if identity_gap else
                            f"本期第 {rank['rank']} 名，未进入最低十分位" if rank else
                            next((x["reason"] for x in candidates if x["code"] == row["code"]), "不在本期合格池"))))
    return out


def _require_confirmed_nature(expected: str, actual: str) -> None:
    if actual == UNPROVED_NATURE or actual != expected:
        raise ValueError(f"已确认来源性质 {expected}，生成时为 {actual}。请重新核对并点击")


def generate_after_close(
    store: DataStore, source: SnapshotRef | LibraryRef | DailyRef, *, trade_date: date, output_root: Path,
    revision_of: str | None = None, expected_nature: str | None = None,
) -> ResultRef:
    """Explicit workbench operation. Publish complete results with one rename."""
    output_root = Path(output_root)
    if datetime.combine(trade_date, time(15), CN) > datetime.now(CN):
        raise ValueError("只能生成已经收盘的交易日观察")
    original = None
    if revision_of is not None:
        original = _frozen_after_close(ResultRef(revision_of, output_root, "limited"))
        if original["trade_date"] != str(trade_date) or original["strategy_id"] != STRATEGY or original["revision_of"]:
            raise ValueError("修订必须引用同日、同策略的原发布")
    if expected_nature is not None:
        store = store.current_daily_permissions()
    inputs = read_low_volatility_inputs(store, source, signal_date=trade_date)
    nature = input_nature(store, source, trade_date, inputs=inputs)
    if expected_nature is not None:
        _require_confirmed_nature(expected_nature, nature)
    result_id = f"close-{trade_date:%Y%m%d}-{uuid4().hex[:12]}"
    final = _manifest_path(output_root, result_id).parent
    final.parent.mkdir(parents=True, exist_ok=True)
    with TemporaryDirectory(prefix=".tmp-", dir=final.parent) as scratch:
        staging = Path(scratch)
        signal = build_signal_targets(inputs, trade_date)
        observations = _read_observations(store, source, trade_date=trade_date, staging=staging)
        observations["coverage"]["pool_size"] = signal.pool_size
        target = _target_record(signal)
        previous, previous_gap = _previous(store, source, output_root, str(trade_date), inputs.cutoff, nature=nature)
        status = ("limited" if signal.status in {"blocked", "calendar_unknown"} or target["gaps"]
                  or observations["observation_gaps"] or observations["rankings"]["status"] != "complete"
                  else "complete")
        if isinstance(source, DailyRef):
            origin = dict(kind="daily", id=f"{source.root_id}/{source.sequence}",
                          root_id=source.root_id, sequence=source.sequence)
        elif isinstance(source, LibraryRef):
            origin = dict(kind="library", id=source.library_id)
        else:
            origin = dict(kind="snapshot", id=source.snapshot_id)
        documents = _sources(store, source, _SOURCE_TABLES)
        export_allowed = not isinstance(source, DailyRef) and not any(
            doc["fee_class"] == "paid" or any(src.get("allow_export") is False for src in doc["sources"])
            for doc in documents
        )
        if previous and previous["origin"] == "saved":
            export_allowed &= previous["export_allowed"]
        if original is not None:
            export_allowed &= original.get("export_allowed", False)
        # Only a ready target can classify anything; the other three states persist no changes at all.
        changes = (_target_changes(target["targets"], previous, target["candidates"])
                   if target["status"] == "ready" else [])
        value = dict(kind=_RESULT_KIND, result_id=result_id, status=status, strategy_id=STRATEGY,
                     trade_date=str(trade_date), signal_date=str(trade_date) if signal.status == "ready" else None,
                     cutoff=inputs.cutoff.isoformat(), generated_at=datetime.now(CN).isoformat(), rule=_RULE,
                     source=dict(origin, root=str(store.root.resolve()), assets=documents),
                     data_nature=nature,
                     export_allowed=export_allowed, target=target, previous=previous, previous_gap=previous_gap,
                     revision_of=revision_of, changes=changes,
                     close_evidence=_json_records(inputs.closes), identity_evidence=_json_records(inputs.identities),
                     **observations)
        if value["signal_date"]:
            value["_signal_basis"] = _signal_basis(inputs, target["targets"])
            value.update(_frozen_evaluation_split(store, source, trade_date))
        if original is not None:
            value["revision_changes"] = _revision_changes(original, value)
        _publish_json(staging / "result.json", value)
        if expected_nature is not None:
            current_nature = input_nature(store.current_daily_permissions(), source, trade_date, inputs=inputs)
            _require_confirmed_nature(expected_nature, current_nature)
        staging.rename(final)
    return ResultRef(result_id, output_root, status)



def _frozen_evaluation_split(store, source, trade_date):
    """Resolve any applicable split recorded by the selected publication's frozen study."""
    from hetu_quant.data_research import _read_delivery_file

    if isinstance(source, DailyRef):
        # A standalone data publication has no preregistered split of its own.
        # The original signal's independently frozen split still governs evaluations.
        return {}

    split_definitions = []
    for owner, ref, manifest in selected_snapshot_assets(store, source, "calendar"):
        directory = owner.root / manifest.get("qualification_delivery", "research/phase2-lowvol/qualification")
        handoff = _read_delivery_file(directory, "handoff.json")
        if handoff.get("snapshot_id") != ref.snapshot_id or handoff.get("supplemented_snapshots"):
            continue
        requirements = _read_delivery_file(directory, "requirements.json", "research-requirements.json")
        split_definitions.extend(
            item["definition"] for item in requirements.get("definitions", [])
            if item["definition"].get("strategy_id") == STRATEGY
        )
    segments = set()
    applicable = False
    for definition in split_definitions:
        first = max(str(trade_date + timedelta(days=1)), str(definition["start"]))
        if first > str(definition["end"]):
            continue
        split = definition.get("protocol", {}).get("time_split", {})
        if not split:
            continue
        applicable = True
        for start, end in split.values():
            if str(start) <= first <= str(end):
                segments.add((str(start), min(str(end), str(definition["end"]))))
    if not applicable:
        return {}
    if len(segments) != 1:
        return {"evaluation_split_unproved": True}
    start, end = next(iter(segments))
    return {"evaluation_split_start": start, "evaluation_split_end": end}

def _revision_changes(original, revised):
    old = {(r["code"], r["date"]): r for r in original["observations"]}
    new = {(r["code"], r["date"]): r for r in revised["observations"]}
    changes = []
    for code, day in sorted(old.keys() | new.keys()):
        left, right = old.get((code, day), {}), new.get((code, day), {})
        for field in _OBSERVATION_REVISION_FIELDS:
            if left.get(field) != right.get(field):
                changes.append(dict(code=code, date=day, field=field, before=left.get(field), after=right.get(field)))
    old_targets = {row["code"]: row for row in original["target"]["targets"]}
    new_targets = {row["code"]: row for row in revised["target"]["targets"]}
    for code in sorted(old_targets.keys() | new_targets.keys()):
        for field in _TARGET_REVISION_FIELDS:
            left = old_targets.get(code, {}).get(field)
            right = new_targets.get(code, {}).get(field)
            if left != right:
                changes.append(dict(code=code, date=revised["trade_date"], field=field, before=left, after=right))
    return changes


def after_close_origin(root: Path, publication_id: str, signal_date: date, strategy_id: str) -> dict:
    value = read_after_close(ResultRef(publication_id, Path(root), "complete"))
    if not value["signal_date"] or str(signal_date) != value["signal_date"] or strategy_id != value["strategy_id"]:
        raise ValueError("发布版本、策略和信号日不匹配")
    if reason := value["target"].get("restricted_reason"):
        raise AccessDenied(reason)
    return value


def _evidence_path(root, kind, source_id):
    if not source_id or Path(source_id).name != source_id or source_id.startswith("."):
        raise ValueError("无效的后续证据标识")
    if kind == "simulation":
        folder, name = "backtests", "backtest.json"
    else:
        folder, name = "after-close-evaluations", "evaluation.json"
    return Path(root) / folder / source_id / name


def _simulation_signal(root, source_id, origin):
    from hetu_quant.backtest_reporting import read_backtest
    from hetu_quant.experiments import ExperimentStore

    account = read_backtest(ExperimentStore(root).get_backtest(source_id))
    manifest = account["manifest"]
    tables = account["tables"]
    definition = manifest["definition"]
    day = origin["signal_date"]
    if definition["strategy_id"] != origin["strategy_id"]:
        raise ValueError("模拟策略与所选发布不一致")
    targets = tables["targets"][tables["targets"].signal_at.astype(str).str[:10].eq(day)]
    signals = tables["signals"][tables["signals"].signal_at.astype(str).str[:10].eq(day)]
    expected = origin["target"]["targets"]
    if originating := (manifest.get("research") or {}).get("after_close_origin"):
        if originating != _origin_coordinate(origin):
            raise ValueError("模拟明确属于另一版盘后发布")
        if not _same_signal(targets, signals, expected):
            raise ValueError("模拟信号、排名或权重与所选发布不一致")
    else:
        # A legacy account only carries a snapshot ID. Require its retained input
        # files to corroborate the unique matching release before assigning it.
        bundle = Path(root) / "backtests" / source_id / "bundle"
        args = bundle / "signals.parquet", bundle / "tables" / "daily_bars.parquet"
        if not all(path.is_file() for path in args):
            raise ValueError("旧模拟缺少可核对的信号和行情输入")
        original_scores = pd.read_parquet(args[0])
        if not {"signal_at", "rank", "signal_value", "code"} <= set(original_scores.columns):
            raise ValueError("旧模拟缺少可核对的原始信号分数")
        original_scores = original_scores[original_scores.signal_at.astype(str).str[:10].eq(day)]
        bars = pd.read_parquet(args[1], columns=["code", "date", "close_raw"])
        closes = bars.groupby(["code", "date"]).close_raw.agg(lambda group: set(pd.to_numeric(group, errors="coerce")))
        matching = [doc["result_id"] for doc in _public_result_docs(root)
                    if doc["signal_date"] == day and doc["strategy_id"] == definition["strategy_id"]
                    and doc["source"]["kind"] == "snapshot" and doc["source"]["id"] == definition["snapshot_id"]
                    and _same_signal(targets, original_scores, doc["target"]["targets"])
                    and doc["close_evidence"] and all(closes.get((fact["code"], fact["date"])) == {fact["close_raw"]}
                                                      for fact in doc["close_evidence"])]
        if matching != [origin["result_id"]]:
            raise ValueError("旧模拟不能唯一对应所选盘后发布版本")
    return account


def _same_signal(targets, signals, expected):
    import math

    if (len(targets) != len(expected) or len(signals) != len(expected)
            or set(targets.code) != {r["code"] for r in expected}
            or set(signals.code) != {r["code"] for r in expected}):
        return False
    weights = targets.set_index("code").target_weight
    scores = signals.set_index("code")
    try:
        return all(math.isclose(float(weights[r["code"]]), r["target_weight"], abs_tol=1e-12)
                   and math.isclose(float(scores.loc[r["code"], "signal_value"]), r["signal_value"], abs_tol=1e-12)
                   and int(scores.loc[r["code"], "rank"]) == r["rank"] for r in expected)
    except (TypeError, ValueError):
        return False


def _origin_coordinate(origin):
    return dict(publication_id=origin["result_id"], signal_date=origin["signal_date"],
                strategy_id=origin["strategy_id"])


def link_after_close_evidence(
    output_root: Path, publication_id: str, *, signal_date: date, strategy_id: str,
    kind: Literal["simulation", "evaluation"], source_id: str,
) -> None:
    """Register only a published source whose exact signal version can be proved."""
    if kind not in {"simulation", "evaluation"}:
        raise ValueError("未知的后续证据类型")
    origin = after_close_origin(output_root, publication_id, signal_date, strategy_id)
    path = _evidence_path(output_root, kind, source_id)
    published = json.loads(path.read_text(encoding="utf-8"))
    if kind == "simulation":
        _simulation_signal(output_root, source_id, origin)
    elif (published.get("evaluation_id") != source_id or any(
        published.get(key) != value for key, value in _origin_coordinate(origin).items()
    )):
        raise ValueError("评价证据属于另一版盘后发布")
    record = {**_origin_coordinate(origin), "kind": kind, "source_id": source_id}
    directory = Path(output_root) / "after-close-evidence" / publication_id
    directory.mkdir(parents=True, exist_ok=True)
    with TemporaryDirectory(prefix=".tmp-", dir=directory) as scratch:
        candidate = Path(scratch) / "record.json"
        _publish_json(candidate, record)
        try:
            os.link(candidate, directory / f"{kind}-{source_id}.json")
        except FileExistsError:
            pass


def list_after_close_evidence(output_root: Path, publication_id: str, *, publication: dict | None = None) -> list[dict]:
    original = publication if publication is not None else read_after_close(
        ResultRef(publication_id, Path(output_root), "complete")
    )
    if original["target"].get("restricted_reason"):
        return []
    directory = Path(output_root) / "after-close-evidence" / publication_id
    records = []
    for path in sorted(directory.glob("*.json")):
        record = json.loads(path.read_text(encoding="utf-8"))
        if all(record.get(key) == value for key, value in _origin_coordinate(original).items()):
            records.append(record)
    return records


def read_after_close_evidence(output_root: Path, record: dict) -> dict:
    kind, source = record["kind"], record["source_id"]
    publication = after_close_origin(
        output_root, record["publication_id"], record["signal_date"], record["strategy_id"],
    )
    if kind == "evaluation":
        result = json.loads(_evidence_path(output_root, kind, source).read_text(encoding="utf-8"))
        if any(result.get(key) != value for key, value in _origin_coordinate(publication).items()):
            raise ValueError("评价归属不一致")
        return result
    account = _simulation_signal(output_root, source, publication)
    tables = account["tables"]
    orders = tables["orders"][tables["orders"].signal_at.astype(str).str[:10].eq(record["signal_date"])]
    trades = tables["trades"][tables["trades"].order_id.isin(orders.order_id)]
    fees = tables["costs"][tables["costs"].order_id.isin(orders.order_id)]
    execution_dates = set(trades.executed_at.astype(str).str[:10]) | set(orders.submitted_at.astype(str).str[:10])
    other = tables["costs"][tables["costs"].order_id.fillna("").eq("")
                           & tables["costs"].date.astype(str).str[:10].isin(execution_dates)]
    label_path = Path(output_root) / "backtests" / source / "factor-labels.parquet"
    labels = pd.read_parquet(label_path) if label_path.is_file() else pd.DataFrame()
    if not labels.empty:
        labels = labels[labels.signal_at.astype(str).str[:10].eq(record["signal_date"])]
    excluded = (account["evaluation"].get("factor_diagnostics") or {}).get("excluded", [])
    return dict(orders=_json_records(orders), trades=_json_records(trades), costs=_json_records(fees),
                unassigned_costs=_json_records(other), labels=_json_records(labels),
                excluded=[row for row in excluded if str(row["signal_at"])[:10] == record["signal_date"]])
