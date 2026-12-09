"""Register immutable collections of existing snapshots and read bounded selections."""

from __future__ import annotations

import json
import math
from datetime import UTC, date, datetime
from hashlib import sha256
from pathlib import Path
from tempfile import TemporaryDirectory
from uuid import uuid4

import duckdb
import pandas as pd

from hetu_data.archive import (
    _BAR_FIELDS,
    ARCHIVE_COLUMNS,
    _archive_query_details,
    _new_exception_bar_issues,
    _primary_status_keys,
    _resolve_archive_source_differences,
    _valid_archive_bars,
    _valid_archive_ohlcv,
    filter_bars,
)
from hetu_data.locking import worker_lock
from hetu_data.models import DailyRef, LibraryRef, SnapshotRef
from hetu_data.store import TABLE_SCHEMAS, DataStore, SnapshotTamperedError, _sha256, query_column

_PROVENANCE = ("source_root", "snapshot_id")
_LEGACY_CLOSE_FIELDS = {"table_name", "record_key", "revision_id", "evidence_ref",
                        "sha256", "verified", "published_at"}
_SUMMARY = ("library_id", "previous_library_id", "created_at", "status", "source_policy", "sources")
_OBSERVATION_LABELS = {
    "status_unresolved": "primary_status_unresolved",
    "amount_missing": "primary_amount_missing",
    "invalid_ohlc": "primary_invalid_ohlc",
}


def _manifest_path(store, ref):
    root = store.root.resolve()
    if ref.root.resolve() != root:
        raise ValueError("library belongs to another data root")
    path = root / "libraries" / ref.library_id / "manifest.json"
    if path.resolve() != path:
        raise ValueError("invalid library manifest path")
    return path


def load_library(store, ref):
    if ref.root.resolve() != store.root.resolve():
        from hetu_data.daily_migration import migrated_library

        if document := migrated_library(store, ref):
            return document
    document = json.loads(_manifest_path(store, ref).read_text(encoding="utf-8"))
    if document["library_id"] != ref.library_id or Path(document["root"]).resolve() != ref.root.resolve():
        raise SnapshotTamperedError("library identity does not match its reference")
    return document


def list_libraries(store, *, on_unreadable=None):
    output = []
    for path in sorted((store.root / "libraries").glob("*/manifest.json")):
        if path.parent.name.startswith("."):
            continue
        try:
            ref = LibraryRef(path.parent.name, store.root)
            summary = _manifest_path(store, ref).with_name("summary.json")
            if summary.is_file() and not summary.is_symlink():
                document = json.loads(summary.read_text(encoding="utf-8"))
                if document["library_id"] != ref.library_id:
                    raise SnapshotTamperedError("library summary does not match its reference")
            else:
                document = load_library(store, ref)
            output.append({key: document[key] for key in _SUMMARY})
        except (OSError, KeyError, TypeError, ValueError, SnapshotTamperedError) as error:
            if on_unreadable is None:
                raise
            on_unreadable(path.parent.name, error)
    return output


def _asset_owner(store, asset):
    root = Path(asset["root"]).resolve(strict=True)
    config = Path(asset["config_path"]) if asset.get("config_path") else None
    return store if root == store.root.resolve() and config is None else DataStore(root, config_path=config)


def _locked_asset(store, asset):
    owner = _asset_owner(store, asset)
    ref = SnapshotRef(asset["snapshot_id"], owner.root)
    if Path(ref.snapshot_id).name != ref.snapshot_id or ref.snapshot_id.startswith("."):
        raise ValueError("invalid snapshot identifier")
    base = (owner.root / "snapshots" / ref.snapshot_id).resolve()
    path = base / "manifest.json"
    if base.parent != (owner.root / "snapshots").resolve() or path.resolve() != path:
        raise ValueError("invalid snapshot reference")
    if not path.is_file() or (
        asset.get("manifest_sha256") is not None and _sha256(path) != asset["manifest_sha256"]
    ):
        raise SnapshotTamperedError(f"locked snapshot manifest mismatch: {path}")
    return owner, ref, owner.load_manifest(ref)


def _safe_evidence(owner, evidence_ref):
    path = (owner.root / evidence_ref).resolve()
    return path if path.is_relative_to(owner.root.resolve()) and path.is_file() else None


def archive_source_policy(document):
    """只接受发布时锁定、明确限定原价档案用途及差异范围的依据。"""
    if document.get("_migrated_daily"):
        return document["_migrated_archive_policy"]
    policy = document["source_policy"]
    product, ref, digest = (policy.get(key) for key in ("primary_product_id", "basis_ref", "basis_sha256"))
    if not (product and ref and digest):
        return None
    roots = {source["root"] for source in document["sources"] if source["product_id"] == product}
    for root in sorted(roots):
        try:
            folder = Path(root).resolve()
            path = (folder / ref).resolve()
            if not path.is_relative_to(folder):
                continue
            raw = path.read_bytes()
            if sha256(raw).hexdigest() != digest:
                continue
            scope = json.loads(raw)
            if (
                scope.get("purpose") != "daily_archive" or scope.get("primary_product_id") != product
                or not isinstance(scope.get("basis"), str) or not scope["basis"].strip()
                or date.fromisoformat(scope["start"]) > date.fromisoformat(scope["end"])
            ):
                return None
            for field in ("codes", "compared_product_ids", "fields"):
                if not isinstance(scope[field], list) or not scope[field] or not all(
                    isinstance(value, str) and value for value in scope[field]
                ):
                    return None
            if product in scope["compared_product_ids"] or not set(scope["fields"]) <= set(_BAR_FIELDS):
                return None
            if "object_days" in scope:
                exact = scope["object_days"]
                if not isinstance(exact, dict) or not exact:
                    return None
                for key, evidence in exact.items():
                    code, day = key.split("/")
                    if (code not in scope["codes"] or not scope["start"] <= day <= scope["end"]
                            or date.fromisoformat(day).isoformat() != day or not isinstance(evidence, dict)):
                        return None
                    if entry := evidence.get("volume_equivalence"):
                        shares, observed = entry["shares"], entry["observed_by_product"]
                        if (type(shares) is not int or shares < 0
                                or set(observed) != {product, *scope["compared_product_ids"]}
                                or any(not isinstance(v, list) or not v or any(
                                    type(n) not in (int, float) or not math.isfinite(n) or round(n) != shares
                                    for n in v
                                ) for v in observed.values())):
                            return None
            if "observation_days" in scope:
                observations = scope["observation_days"]
                if product != "ts_a_daily" or not isinstance(observations, dict) or not observations:
                    return None
                for key, label in observations.items():
                    code, day = key.split("/")
                    if (not code or date.fromisoformat(day).isoformat() != day
                            or label not in _OBSERVATION_LABELS):
                        return None
            if rule := scope.get("archive_status_rule"):
                if (product != "ts_a_daily" or not isinstance(rule["target_id"], str) or not rule["target_id"]
                        or date.fromisoformat(rule["start"]) > date.fromisoformat(rule["end"])
                        or not isinstance(rule["object_days"], dict)):
                    return None
                for key, causes in rule["object_days"].items():
                    code, day = key.split("/")
                    if (not code or date.fromisoformat(day).isoformat() != day
                            or not rule["start"] <= day <= rule["end"] or not isinstance(causes, list)
                            or not causes or not all(isinstance(cause, str) and cause for cause in causes)):
                        return None
                exceptions = rule.get("accepted_exceptions", {})
                if not isinstance(exceptions, dict) or not exceptions.keys() <= rule["object_days"].keys() or any(
                    not isinstance(entry, dict) or not isinstance(entry.get("decision_ref"), str)
                    or not entry["decision_ref"] for entry in exceptions.values()
                ):
                    return None
            return dict(scope, basis_ref=ref)
        except (OSError, ValueError, AttributeError, KeyError, TypeError):
            continue
    return None


def _exception_scope(policy):
    rule = (policy or {}).get("archive_status_rule", {})
    if rule.get("accepted_exceptions"):
        return tuple(rule[key] for key in ("target_id", "start", "end", "accepted_exceptions"))
    return None


def _accepted_exception_sources(store, document, scope):
    """Keep the original registrations when the same decision is carried forward."""
    origin = document
    # Older libraries did not save the registration scope alongside the decision.
    while "accepted_exception_sources" not in origin and (parent := origin["previous_library_id"]):
        ref = LibraryRef(parent, store.root)
        path = _manifest_path(store, ref)
        if not path.is_file():
            break
        summary = path.with_name("summary.json")
        ancestor = json.loads(summary.read_text(encoding="utf-8")) if summary.is_file() else load_library(store, ref)
        if _exception_scope(archive_source_policy(ancestor)) != scope:
            break
        origin = ancestor
    if "accepted_exception_sources" not in origin:
        if "asset_snapshots" not in origin:
            origin = load_library(store, LibraryRef(origin["library_id"], store.root))
        return _daily_registrations(origin)
    return {tuple(source) for source in origin["accepted_exception_sources"]}


def _daily_registrations(document):
    roots = {(a["root"], a["snapshot_id"]): a.get("original_root", a["root"])
             for a in document["asset_snapshots"]}
    standard = {(roots[row["root"], row["snapshot_id"]], row["snapshot_id"], row["product_id"], False)
                for row in document["table_files"] if row["table"] == "daily_bars"}
    raw = {(a.get("original_root", a["root"]), a["snapshot_id"], "cn_a_daily", True)
           for a in document["asset_snapshots"] if "cn_a_daily" in a.get("raw_products", ())}
    return standard | raw


def _validated_revision(store, revision, assets, *, inherited_origins=None):
    keys = ("root", "product_id", "table", "superseded_snapshot_id", "selected_snapshot_id",
            "codes", "start", "end", "evidence_ref")
    try:
        rule = {key: revision[key] for key in keys}
        rule["root"] = str(Path(rule["root"]).resolve())
        old_key = rule["root"], rule["superseded_snapshot_id"]
        new_key = rule["root"], rule["selected_snapshot_id"]
        old, new = assets[old_key], assets[new_key]
        if old == new or not set(rule["codes"]) and "code" in TABLE_SCHEMAS[rule["table"]]["columns"]:
            return None
        if date.fromisoformat(rule["start"]) > date.fromisoformat(rule["end"]):
            return None
        owner, _, manifest = _locked_asset(store, new)
        path = _safe_evidence(owner, rule["evidence_ref"])
        if path is None:
            return None
        for asset in (old, new):
            _, _, doc = _locked_asset(store, asset)
            if rule["table"] not in asset["tables"] or not any(
                row["product_id"] == rule["product_id"] and row["table"] == rule["table"]
                for row in doc["table_files"]
            ):
                return None
        try:
            evidence = json.loads(path.read_text(encoding="utf-8"))
        except (UnicodeError, ValueError):
            evidence = {}
        # A detached revision must bind both snapshots, product, table, dates and code scope.
        if isinstance(evidence, dict) and all(
            evidence.get(key) == rule[key] for key in keys if key not in ("root", "evidence_ref")
        ):
            expected_roots = {rule["root"]}
            if inherited_origins:
                origin = inherited_origins.get(old_key)
                if origin and origin == inherited_origins.get(new_key):
                    expected_roots.add(origin)
            if evidence.get("root") in expected_roots:
                return rule
        refresh = manifest.get("calendar_refresh", {}).get(rule["product_id"], {})
        if (rule["table"] == "calendar" and rule["superseded_snapshot_id"] in refresh.get("supersedes", ())
                and refresh["start"] <= rule["start"] <= rule["end"] <= refresh["end"]):
            return rule
    except (KeyError, TypeError, ValueError):
        return None
    return None


def publish_library(store, *, asset_snapshots, previous=None):
    prior = load_library(store, previous) if previous else {}
    assets = {}
    entries, sources, rules = {}, {}, []
    policy = prior.get("source_policy", {"primary_product_id": None, "basis_ref": None})
    prior_assets = prior.get("asset_snapshots", ())
    for index, original in enumerate((*prior_assets, *asset_snapshots)):
        asset = json.loads(json.dumps(dict(original), default=str))
        asset["root"] = str(Path(asset["root"]).resolve())
        if asset.get("config_path"):
            asset["config_path"] = str(Path(asset["config_path"]).resolve())
        asset.setdefault("config_path", None)
        if "tables" not in asset:
            raise ValueError("asset must declare registered tables")
        owner, ref, manifest = _locked_asset(store, asset)
        source_dir = owner.root / "snapshots" / ref.snapshot_id
        asset["manifest_sha256"] = _sha256(source_dir / "manifest.json")
        key = asset["root"], ref.snapshot_id
        if key in assets:
            prior_asset = assets[key]
            if prior_asset["config_path"] != asset["config_path"]:
                raise ValueError("conflicting configuration for the same snapshot")
            asset["tables"] = sorted(set(prior_asset["tables"]) | set(asset["tables"]))
            asset["raw_products"] = sorted(
                set(prior_asset.get("raw_products", ())) | set(asset.get("raw_products", ()))
            )
        assets[key] = asset
        mode = manifest.get("mode", "free")
        for item in manifest.get("table_files", ()):
            if item["table"] not in asset["tables"]:
                continue
            target = (source_dir / item["path"]).resolve()
            if not target.is_relative_to(source_dir.resolve()):
                raise ValueError("registered file escapes its snapshot")
            pid = item["product_id"]
            owner.check_access(mode, owner.product(pid), operation="read")
            provenance = dict(root=asset["root"], snapshot_id=ref.snapshot_id, product_id=pid,
                              mode=mode, manifest_sha256=asset["manifest_sha256"])
            sources[(*key, pid)] = provenance
            entries[str(target)] = dict(**provenance, config_path=asset["config_path"], table=item["table"],
                                        path=item["path"], sha256=item["sha256"], partition=item.get("partition", ""))
        rules.extend(original.get("revision_selections", ()))
        candidate = original.get("source_policy", {})
        if candidate.get("primary_product_id") and (*key, candidate["primary_product_id"]) in sources:
            basis = _safe_evidence(owner, candidate.get("basis_ref") or ".")
            if basis and index >= len(prior_assets):
                policy = dict(primary_product_id=candidate["primary_product_id"], basis_ref=candidate["basis_ref"],
                              basis_sha256=_sha256(basis))
    inherited_rules = prior.get("revision_selections", ())
    origins = {(asset["root"], asset["snapshot_id"]): asset.get("original_root")
               for asset in prior.get("asset_snapshots", ())}
    rules.extend(inherited_rules)
    revisions, unproved_revision = [], False
    for rule in rules:
        verified = _validated_revision(
            store, rule, assets, inherited_origins=origins if rule in inherited_rules else None,
        )
        if verified is None:
            unproved_revision = True
        elif verified not in revisions:
            revisions.append(verified)
    if policy["primary_product_id"] not in {source["product_id"] for source in sources.values()}:
        policy = {"primary_product_id": None, "basis_ref": None}
    library_id = f"lib-{uuid4().hex}"
    ref = LibraryRef(library_id, store.root.resolve())
    document = dict(library_id=library_id, root=str(ref.root),
                    previous_library_id=previous.library_id if previous else None,
                    created_at=datetime.now(UTC).isoformat(),
                    status="readable" if policy["primary_product_id"] and not unproved_revision else "limited",
                    asset_snapshots=list(assets.values()), table_files=list(entries.values()),
                    revision_selections=revisions, source_policy=policy, sources=list(sources.values()))
    if scope := _exception_scope(archive_source_policy(document)):
        origin = prior if prior and _exception_scope(archive_source_policy(prior)) == scope else document
        registrations = (_accepted_exception_sources(store, origin, scope) if origin is prior
                         else _daily_registrations(document))
        document["accepted_exception_sources"] = sorted(registrations)
    with worker_lock(store.root, reentrant=True):
        target = _manifest_path(store, ref)
        target.parent.parent.mkdir(parents=True, exist_ok=True)
        with TemporaryDirectory(prefix=".publish-", dir=target.parent.parent) as scratch:
            staging = Path(scratch) / "library"
            staging.mkdir()
            (staging / "manifest.json").write_text(json.dumps(document, ensure_ascii=False), encoding="utf-8")
            (staging / "summary.json").write_text(
                json.dumps({key: document[key] for key in _SUMMARY}, ensure_ascii=False), encoding="utf-8"
            )
            staging.rename(target.parent)
    return ref


def revision_replacements(revisions, table):
    return {
        (rule["root"], rule["selected_snapshot_id"], rule["product_id"])
        for rule in revisions if rule["table"] == table
    }


def _select_revisions(frame, table, revisions, *, match_fields=(), replacement_witness=None):
    clock = next((key for key in ("date", "ex_date") if key in frame), None)
    if clock is None or frame.empty:
        return frame
    keep = pd.Series(True, index=frame.index)
    for rule in revisions:
        if rule["table"] != table:
            continue
        mask = frame.source_root.eq(rule["root"]) & frame.product_id.eq(rule["product_id"])
        mask &= frame[clock].between(rule["start"], rule["end"])
        if "code" in frame:
            mask &= frame.code.isin(rule["codes"])
        replacement = mask & frame.snapshot_id.eq(rule["selected_snapshot_id"])
        if replacement_witness is not None:
            replacement &= frame[replacement_witness].eq(True)
        selected = frame[replacement]
        keys = ["code", clock] if "code" in frame else [clock]
        keys.extend(match_fields)
        selected_keys = set(selected[keys].itertuples(index=False, name=None))
        old = frame[mask & frame.snapshot_id.eq(rule["superseded_snapshot_id"])]
        superseded = [index for index, key in zip(old.index, old[keys].itertuples(index=False, name=None), strict=True)
                      if key in selected_keys]
        keep.loc[superseded] = False
    return frame.loc[keep]


def _relevant(entry, codes, start, end):
    parts = dict(piece.split("=", 1) for piece in entry["partition"].split("|") if "=" in piece)
    span = parts.get("month") or parts.get("year")
    if "range" in parts:
        left, separator, right = parts["range"].partition("_")
        if separator and len(left) == len(right) == 10 and (right < start.isoformat() or left > end.isoformat()):
            return False
    return (not codes or not parts.get("code") or parts["code"] in codes) and (
        not span or start.isoformat()[:len(span)] <= span <= end.isoformat()[:len(span)]
    )


def _product_read_scope(owner, product_id, *, codes, start, end):
    """Intersect an authorized product's requested objects and dates with its current grant."""
    if owner.product(product_id).get("fee_class") == "paid":
        grant = owner._grant(product_id) or {}
        left, right = grant.get("start"), grant.get("end")
        if not left or not right:
            return None
        start, end = max(start, date.fromisoformat(left)), min(end, date.fromisoformat(right))
        if codes is not None:
            markets = set(grant.get("markets", ()))
            codes = tuple(code for code in grant.get("codes", ())
                          if code.rsplit(".", 1)[-1] in markets and (not codes or code in codes))
            if not codes:
                return None
    return (codes, start, end) if start <= end else None


def read_scoped_product(owner, ref, name, *, codes, start, end, columns, product_id):
    has_code = "code" in TABLE_SCHEMAS[name]["columns"]
    scope = _product_read_scope(owner, product_id, codes=codes if has_code else None, start=start, end=end)
    if scope is None or (has_code and not codes):
        return pd.DataFrame(columns=columns)
    codes, start, end = scope
    return owner.read_range(ref, name, codes=codes or (), start=start, end=end, columns=columns, product_id=product_id)


def _read_library_range(
    store, manifest, name, *, codes, start, end, columns, product_id=None, products_by_asset=None, browse_limits=None,
    browse_fields=None, project=False,
):
    schema = TABLE_SCHEMAS.get(name)
    if not schema or not columns or not set(columns).issubset((*schema["columns"], *_PROVENANCE)):
        raise ValueError("unknown table or column")
    if start > end:
        raise ValueError("start must not exceed end")
    if manifest.get("_migrated_daily"):
        return _read_migrated_library(store, manifest, name, codes=codes, start=start, end=end,
                                      columns=columns, product_id=product_id, products_by_asset=products_by_asset)
    frames = []
    masked_replacements = (
        revision_replacements(manifest["revision_selections"], name)
        if browse_fields is not None and name == "calendar" else set()
    )
    eligible = {
        (row["root"], row["snapshot_id"]) for row in manifest["table_files"]
        if row["table"] == name and (product_id is None or row["product_id"] == product_id)
        and _relevant(row, codes, start, end)
    }
    for asset in manifest["asset_snapshots"]:
        key = asset["root"], asset["snapshot_id"]
        if key not in eligible:
            continue
        products = ((product_id,) if products_by_asset is None else
                    tuple(pid for pid in products_by_asset.get(key, ()) if product_id is None or pid == product_id))
        if not products:
            continue
        owner, ref, _ = _locked_asset(store, asset)
        for pid in products:
            read_columns = tuple(schema["columns"])
            coordinates = {"product_id", "source_ref", *_PROVENANCE}
            readable = True
            if browse_fields is not None:
                allowed = browse_fields.get((*key, name, pid))
                readable = allowed is not None and set(columns) - coordinates <= allowed
                if not readable and (allowed is None or (*key, pid) not in masked_replacements):
                    continue
            if not readable:
                read_columns = ("date", "product_id")
            elif project or browse_fields is not None:
                revision_keys = {"code", "date", "ex_date"}
                read_columns = tuple(field for field in read_columns if field in coordinates | revision_keys
                                     or field in columns)
            if products_by_asset is None:
                frame = owner.read_range(ref, name, codes=codes, start=start, end=end,
                                         columns=read_columns, product_id=pid)
            else:
                requested_codes, left, right = (browse_limits or {}).get((*key, name, pid), (codes, start, end))
                if "code" in schema["columns"]:
                    requested_codes = tuple(code for code in requested_codes if code in codes)
                if left > right:
                    continue
                frame = read_scoped_product(owner, ref, name, codes=requested_codes, start=left, end=right,
                                            columns=read_columns, product_id=pid)
            if not frame.empty:
                frames.append(frame.assign(
                    source_root=str(owner.root.resolve()), snapshot_id=ref.snapshot_id, _readable=readable,
                ))
    if not frames:
        return pd.DataFrame({
            column: pd.Series(dtype="float64" if query_column(name, column).startswith("TRY_CAST") else "object")
            for column in columns
        })
    merged = _select_revisions(pd.concat(frames, ignore_index=True), name, manifest["revision_selections"])
    merged = merged.loc[merged["_readable"]]
    for asset in manifest["asset_snapshots"]:
        if asset.get("original_root"):
            relocated = merged.source_root.eq(asset["root"]) & merged.snapshot_id.eq(asset["snapshot_id"])
            merged.loc[relocated, "source_root"] = asset["original_root"]
    fact_columns = [c for c in schema["columns"] if c != "source_ref" and c in merged]
    order = [column for column in ("code", "date", "ex_date", "product_id", *_PROVENANCE, "source_ref")
             if column in merged]
    return merged.drop_duplicates(fact_columns).sort_values(order).reindex(columns=columns).reset_index(drop=True)


def _read_migrated_library(store, document, table, *, codes, start, end, columns, product_id=None,
                           products_by_asset=None, as_of=None, purpose="daily_archive", close_products=None,
                           attest_closes=False):
    from hetu_data.daily_read import _known_at, _within, permitted_fields
    from hetu_data.daily_store import _DISCLOSURES, legacy_operation, operation_receipt, operation_rows

    store = store.current_daily_permissions()
    schema = TABLE_SCHEMAS[table]
    candidates, witnesses = [], []
    for asset in document["asset_snapshots"]:
        if table not in asset["tables"]:
            continue
        root, snapshot = asset["root"], asset["snapshot_id"]
        old = SnapshotRef(snapshot, Path(root))
        operation = legacy_operation(store, old)
        if not operation:
            raise SnapshotTamperedError("a member of the original library is unavailable in the daily root")
        receipt = operation_receipt(store, operation)
        proofs = {}
        products = None if close_products is None else close_products.get((root, snapshot), ())
        if attest_closes and "knowledge_evidence" in asset["tables"]:
            for proof in operation_rows(store, receipt, "knowledge_evidence"):
                values = proof["values"]
                if proof.get("legacy_close_claims"):
                    proofs.setdefault(values["record_key"], []).append(proof)
        scope = {} if table in _DISCLOSURES else {"start": start, "end": end}
        for row in operation_rows(store, receipt, table, codes=codes, product_id=product_id, **scope):
            values = row["values"]
            if products_by_asset is not None and values["product_id"] not in products_by_asset.get(
                (root, snapshot), ()
            ):
                continue
            if not _within(row, None, str(start), str(end)):
                continue
            matches = []
            for proof in proofs.get(f"{values.get('code')}|{values.get('date')}|close_raw", ()):
                if any(_close_matches(values, claim) for claim in proof["legacy_close_claims"]):
                    stamp = datetime.fromisoformat(proof["values"]["published_at"])
                    if stamp.tzinfo is not None:
                        matches.append((stamp, proof))
            known = [(stamp, proof) for stamp, proof in matches if as_of is None or stamp <= as_of]
            if not (known if matches else _known_at(row, as_of)):
                continue
            keys = tuple(field for field in ("code", "date", "ex_date", "product_id") if field in schema["columns"])
            witnesses.append({key: values.get(key) for key in keys} | {"source_root": root, "snapshot_id": snapshot})
            fields = permitted_fields(store, row, purpose, "read")
            candidate = {key: values.get(key) for key in (*schema["columns"], "available_at") if key in fields}
            if "available_at" in fields:
                candidate["published_at"] = values.get("available_at")
            if "close_raw" in fields and known:
                allowed = [(stamp, proof["values"]["evidence_ref"]) for stamp, proof in known
                           if (products is None or proof["values"]["product_id"] in products)
                           and _LEGACY_CLOSE_FIELDS <= permitted_fields(store, proof, purpose, "read")]
                if allowed:
                    stamp, evidence = max(allowed)
                    candidate.update(published_at=stamp.isoformat(), evidence_ref=evidence)
            if fields:
                candidate.update(source_root=asset.get("original_root", root), snapshot_id=snapshot)
            candidates.append(candidate)
    if not witnesses:
        return pd.DataFrame(columns=columns)
    effective = _select_revisions(pd.DataFrame(witnesses), table, document["revision_selections"])
    rows = [candidates[index] for index in effective.index if candidates[index]]
    facts = [key for key in schema["columns"] if key != "source_ref"]
    if attest_closes:
        facts.extend(["published_at", "evidence_ref"])
    frame = pd.DataFrame(rows).reindex(columns=tuple(dict.fromkeys((*facts, *columns))))
    return frame.drop_duplicates(facts).loc[:, list(columns)].reset_index(drop=True)


def _archive_factor_aliases(store, document, policy=None):
    policy = archive_source_policy(document) if policy is None else policy
    pointer = (policy or {}).get("archive_factor_aliases")
    if not pointer:
        return {}
    path = _safe_evidence(store, pointer["evidence_ref"])
    if path is None or _sha256(path) != pointer["sha256"]:
        raise SnapshotTamperedError("archive factor alias evidence missing or changed")
    rule = json.loads(path.read_bytes())
    if rule.get("use") != "archive_factor_observation_only" or rule.get("product_id") != "ts_adj_factor_day":
        raise ValueError("invalid archive factor observation scope")
    return rule


def _read_archive_factors(store, document, *, codes, start, end, columns, product_id):
    allowed = (*TABLE_SCHEMAS["adjustment_factors"]["columns"], *_PROVENANCE, "supplier_code")
    if not codes or not columns or not set(columns).issubset(allowed):
        raise ValueError("archive factor observations require explicit codes and supported columns")
    rule = _archive_factor_aliases(store, document)
    aliases = {}
    suppliers = set()
    if product_id in (None, "ts_adj_factor_day"):
        for code in codes:
            for supplier, days in rule.get("date_keys", {}).get(code, {}).items():
                for day in days:
                    if start.isoformat() <= day <= end.isoformat():
                        key = (code, day)
                        if key in aliases and aliases[key] != supplier:
                            raise ValueError("conflicting archive factor aliases")
                        aliases[key] = supplier
                        suppliers.add(supplier)
    factors = _read_library_range(store, document, "adjustment_factors", codes=tuple(set(codes) | suppliers),
                                  start=start, end=end, columns=allowed[:-1])
    factors["supplier_code"] = factors.code
    native = factors[factors.code.isin(codes)]
    present = set(native[["code", "date"]].itertuples(index=False, name=None))
    mapped = []
    if aliases:
        by_supplier = factors[factors.code.isin(suppliers)].groupby(["code", "date"], sort=False)
        for (code, day), supplier in aliases.items():
            key = (supplier, day)
            if (code, day) in present or key not in by_supplier.groups:
                continue
            group = by_supplier.get_group(key)
            values = pd.to_numeric(group.adj_factor, errors="coerce")
            origin = group[group.product_id.eq("ts_adj_factor_day")]
            if len(origin) and values.nunique(dropna=False) == 1 and 0 < values.iat[0] < float("inf"):
                mapped.append(origin.iloc[:1].assign(code=code))
    result = pd.concat([native, *mapped], ignore_index=True) if mapped else native
    if product_id is not None:
        result = result[result.product_id.eq(product_id)]
    return result.sort_values(["code", "date", "product_id"]).loc[:, list(columns)].reset_index(drop=True)


def read_library_range(store, ref, name, *, codes, start, end, columns, product_id=None, archive_factors=False):
    if isinstance(ref, DailyRef):
        from hetu_data.daily_read import read_daily_facts

        return read_daily_facts(
            store, ref, name, codes=codes, start=start, end=end, columns=columns,
            purpose="daily_archive", product_id=product_id,
        )["rows"]
    document = load_library(store, ref)
    if archive_factors:
        if name != "adjustment_factors":
            raise ValueError("archive factor aliases apply only to adjustment factors")
        return _read_archive_factors(store, document, codes=codes, start=start, end=end, columns=columns,
                                     product_id=product_id)
    return _read_library_range(store, document, name, codes=codes, start=start, end=end, columns=columns,
                               product_id=product_id)


def _archive_query_primary_bars(bars, gaps, policy, differences):
    discarded = []
    protected = gaps[gaps.reason.eq("conflicting_trade_evidence")]
    for code, frame in bars[bars.code.isin(policy["codes"])].groupby("code"):
        values = frame[_BAR_FIELDS]
        valid = _valid_archive_bars(values)
        conflicts = frame.groupby("date")[_BAR_FIELDS].nunique(dropna=False).gt(1).any(axis=1)
        for row in protected[protected.code.eq(code)].itertuples(index=False):
            conflicts.loc[conflicts.index.to_series().between(row.start, row.end).to_numpy()] = False
        chosen = []
        _resolve_archive_source_differences(frame, values, valid, conflicts, code, policy, chosen)
        for result in chosen:
            matches = frame[frame.date.eq(result["date"])]
            primary = matches[matches.product_id.eq(result["primary_product_id"])]
            first = primary.index[0]
            discarded.extend(matches.index.difference([first]))
            if result["canonical_volume_shares"] is not None:
                bars.loc[first, "volume_shares"] = result["canonical_volume_shares"]
        differences.extend(chosen)
    return bars.drop(index=discarded).reset_index(drop=True)


def _select_archive_observations(bars, policy):
    """Select a source observation for display; the strict audit still reads all evidence."""
    scope = policy["observation_days"]
    hits = (bars.code + "/" + bars.date).isin(scope)
    dropped, quality, explanations = [], [], []
    for (code, day), frame in bars.loc[hits].groupby(["code", "date"], sort=False):
        label = scope[f"{code}/{day}"]
        primary = frame[frame.product_id.eq(policy["primary_product_id"])]
        values = primary[_BAR_FIELDS].drop_duplicates()
        selected = False
        if len(values) == 1:
            row = values.iloc[0]
            if label == "status_unresolved":
                selected = all(math.isfinite(value) for value in row) and bool(_valid_archive_bars(values).iat[0])
            elif label == "amount_missing" and values.amount_cny.isna().iat[0]:
                selected = all(math.isfinite(value) for value in row.iloc[:-1]) and bool(
                    _valid_archive_ohlcv(values).iat[0]
                )
        if selected:
            dropped.extend(frame.index.difference(primary.index[:1]))
        invalid = label == "invalid_ohlc" and len(values) == 1 and not _valid_archive_ohlcv(values).iat[0]
        reason = (
            _OBSERVATION_LABELS[label] if selected or invalid else "primary_observation_unavailable"
        )
        quality.append(dict(code=code, start=day, end=day, reason=reason))
        explanations.append(dict(
            code=code, date=day, reason=reason, basis_ref=policy["basis_ref"], primary_selected=selected,
            alternative_rows=frame.drop(index=primary.index[:1]).to_dict("records") if selected else [],
        ))
    return bars.drop(index=dropped).reset_index(drop=True), pd.DataFrame(quality), explanations


def _filter_daily(rows, columns, predicates):
    required = tuple(dict.fromkeys(("code", "date", "product_id", "source_ref", *rows.columns)))
    return filter_bars(rows.reindex(columns=required), columns=columns, predicates=predicates).loc[:, list(columns)]


def query_library(store, ref, *, codes, start, end, markets=(), columns=ARCHIVE_COLUMNS, predicates=(),
                  daily_products=None, auxiliary_products=None, browse_limits=None, browse_fields=None,
                  _scoped_bars=None, operation="read"):
    """Query registered rows, optionally limiting tables to selected products per (root, snapshot ID)."""
    if start > end:
        raise ValueError("start must not exceed end")
    if not codes or set(markets) - {"SH", "SZ", "BJ"}:
        raise ValueError("an explicit code selection and valid markets are required")
    if isinstance(ref, DailyRef):
        from hetu_data.daily_read import daily_quote_coverage, read_daily_facts

        if any(scope is not None for scope in (daily_products, auxiliary_products, browse_limits, browse_fields,
                                               _scoped_bars)):
            raise ValueError("use an explicit daily product selection for daily reads")
        selected = tuple(code for code in codes if not markets or code.rsplit(".", 1)[-1] in markets)
        selection = dict(root_id=ref.root_id, sequence=ref.sequence, root=str(ref.root),
                         codes=selected, markets=markets, start=str(start), end=str(end), columns=columns,
                         purpose="daily_archive", predicates=predicates)
        if not selected:
            return dict(selection=selection, bars=pd.DataFrame(columns=columns), gaps=pd.DataFrame(),
                        sources=[], status="limited", coverage={"actual": 0})
        requested = tuple(dict.fromkeys([*columns, "code", "date", *(entry["field"] for entry in predicates)]))
        result = read_daily_facts(store, ref, "daily_bars", codes=selected, start=start, end=end,
                                  columns=requested, purpose="daily_archive", operation=operation,
                                  required_fields=tuple(entry["field"] for entry in predicates))
        coverage, gaps = daily_quote_coverage(store, ref, selected, start, end, result, operation=operation)
        return dict(selection=selection, bars=_filter_daily(result["rows"], columns, predicates),
                    gaps=pd.DataFrame(gaps), sources=result["sources"], coverage=coverage,
                    status="limited" if any(gap["reason"] != "suspended" for gap in gaps) else "complete")
    selection = json.loads(json.dumps(dict(library_id=ref.library_id, root=str(ref.root.resolve()), codes=codes,
                                           markets=markets, start=start.isoformat(), end=end.isoformat(),
                                           columns=columns, predicates=predicates)))
    if daily_products is not None:
        selection["daily_products"] = [[root, snapshot, sorted(products)]
                                       for (root, snapshot), products in sorted(daily_products.items())]
    if auxiliary_products is not None:
        selection["auxiliary_products"] = {
            table: [[root, snapshot, sorted(products)] for (root, snapshot), products in sorted(assets.items())]
            for table, assets in sorted(auxiliary_products.items())
        }
    manifest = load_library(store, ref)
    selected = tuple(code for code in codes if not markets or code.rsplit(".", 1)[-1] in markets)

    def read(table, fields, product_id=None, *, subjects=None):
        codes_to_read = selected if subjects is None else subjects
        if not codes_to_read:
            return pd.DataFrame(columns=fields)
        products = daily_products if table == "daily_bars" else (auxiliary_products or {}).get(table)
        return _read_library_range(
            store, manifest, table, codes=codes_to_read, start=start, end=end, columns=fields,
            product_id=product_id, products_by_asset=products, browse_limits=browse_limits, browse_fields=browse_fields,
            project=table == "securities",
        )

    bars = read("daily_bars", (*ARCHIVE_COLUMNS, *_PROVENANCE)) if _scoped_bars is None else _scoped_bars
    policy = archive_source_policy(manifest)
    source_exit_rule = bool(policy and policy.get("tushare_delist_date_exclusive") is True)
    policy_days = policy.get("object_days", ()) if policy else ()
    rule = policy.get("archive_status_rule", {}) if policy else {}
    scoped_status_days = rule.get("object_days", ())
    eligible = _primary_status_keys(bars, rule)
    exceptions = rule.get("accepted_exceptions", {})
    accepted = {}
    field_issues = _new_exception_bar_issues(
        bars, exceptions, lambda: _accepted_exception_sources(store, manifest, _exception_scope(policy)),
    )
    for key, evidence in exceptions.items():
        code, day = key.split("/")
        if code in selected and selection["start"] <= day <= selection["end"]:
            rows = bars.loc[bars.code.eq(code) & bars.date.eq(day)]
            if not rows.product_id.eq("ts_a_daily").any() and len(rows[_BAR_FIELDS].drop_duplicates()) <= 1:
                accepted[code, day] = dict(evidence, code=code, date=day,
                                           decision_ref=str(store.root / evidence["decision_ref"]))
    gaps, auxiliary_limits = _archive_query_details(
        read, bars, selected, start, end, policy_days=policy_days, primary_status_keys=eligible,
        scoped_status_days=scoped_status_days, accepted_keys=accepted,
        tushare_delist_date_exclusive=source_exit_rule,
    )
    differences = []
    if policy and "object_days" in policy and not auxiliary_limits:
        bars = _archive_query_primary_bars(bars, gaps, policy, differences)
        if differences:
            gaps, auxiliary_limits = _archive_query_details(
                read, bars, selected, start, end, policy_days=policy_days, primary_status_keys=eligible,
                scoped_status_days=scoped_status_days, accepted_keys=accepted,
                tushare_delist_date_exclusive=source_exit_rule,
            )
    status_differences = []
    if rule:
        unresolved = []
        discarded = []
        eligible_rows = {
            key: frame for key, frame in bars.groupby(["code", "date"], sort=False) if key in eligible
        }
        for key, causes in rule["object_days"].items():
            code, day = key.split("/")
            if code not in selected or not selection["start"] <= day <= selection["end"]:
                continue
            if (code, day) in eligible:
                frame = eligible_rows[code, day]
                primary = frame[frame.product_id.eq("ts_a_daily")].index[0]
                discarded.extend(frame.index.difference([primary]))
                status_differences.append(dict(code=code, date=day, causes=causes, basis_ref=policy["basis_ref"],
                                               target_id=rule["target_id"],
                                               evidence_ref=str(store.root / rule["evidence_ref"])
                                               if rule.get("evidence_ref") else None,
                                               rows=frame.to_dict("records")))
            elif (code, day) not in accepted:
                existing = gaps.code.eq(code) & gaps.start.le(day) & gaps.end.ge(day)
                if not (existing & gaps.reason.eq("conflicting_trade_evidence")).any():
                    unresolved.append(dict(code=code, start=day, end=day, reason="conflicting_trade_evidence"))
        if unresolved:
            gaps = pd.concat([gaps, pd.DataFrame(unresolved)], ignore_index=True)
        bars = bars.drop(index=discarded).reset_index(drop=True)
    if field_issues:
        gaps = pd.concat([gaps, pd.DataFrame([
            dict(code=code, start=day, end=day, reason="invalid_bar_fields") for code, day in sorted(field_issues)
        ])], ignore_index=True)
    has_blocking_gap = gaps.reason.isin(
        ("conflicting_bars", "conflicting_trade_evidence", "invalid_bar_fields", "exit_boundary_unknown")
    ).any()
    observations = []
    if policy and "observation_days" in policy:
        display = {key: label for key, label in policy["observation_days"].items()
                   if tuple(key.split("/")) not in eligible}
        bars, observation_gaps, observations = _select_archive_observations(
            bars, dict(policy, observation_days=display),
        )
        if not observation_gaps.empty:
            gaps = pd.concat([gaps, observation_gaps], ignore_index=True)
    status = "limited" if has_blocking_gap or auxiliary_limits or observations else manifest["status"]
    filtered = filter_bars(bars, columns=tuple(c for c in columns if c not in _PROVENANCE), predicates=predicates)
    provenance = list(_PROVENANCE)
    if _scoped_bars is not None and "_quote_source" in bars:
        provenance.append("_quote_source")
    return dict(selection=selection, status=status, bars=filtered.join(bars[provenance]),
                gaps=gaps, auxiliary_limits=auxiliary_limits, sources=manifest["sources"],
                source_differences=differences, primary_observations=observations,
                status_differences=status_differences,
                accepted_exceptions=[entry for key, entry in accepted.items() if key not in field_issues],
                prior_status_acceptances=[entry for key, entry in accepted.items() if key in field_issues])


def _sql_nodes(value):
    if isinstance(value, dict):
        yield value
        for child in value.values():
            yield from _sql_nodes(child)
    elif isinstance(value, list):
        for child in value:
            yield from _sql_nodes(child)


def query_library_sql(store, selection, sql, parameters=()):
    if "root_id" in selection:
        from hetu_data.daily_read import read_daily_facts

        ref = DailyRef(Path(selection["root"]), selection["root_id"], selection["sequence"])
        requested = tuple(selection["columns"])
        predicates = tuple(selection.get("predicates", ()))
        fields = tuple(dict.fromkeys([*requested, *(item["field"] for item in predicates)]))
        result = read_daily_facts(
            store, ref, "daily_bars", codes=tuple(selection["codes"]),
            start=date.fromisoformat(selection["start"]), end=date.fromisoformat(selection["end"]),
            columns=fields, purpose=selection.get("purpose", "daily_archive"),
            required_fields=tuple(entry["field"] for entry in predicates),
        )
        bars = _filter_daily(result["rows"], requested, predicates)
    else:
        ref = LibraryRef(selection["library_id"], Path(selection["root"]))
        daily_products = None
        if "daily_products" in selection:
            daily_products = {(root, snapshot): products for root, snapshot, products in selection["daily_products"]}
        auxiliary_products = None
        if "auxiliary_products" in selection:
            auxiliary_products = {table: {(root, snapshot): products for root, snapshot, products in assets}
                                  for table, assets in selection["auxiliary_products"].items()}
        selected = query_library(store, ref, codes=tuple(selection["codes"]), markets=tuple(selection["markets"]),
                                 start=date.fromisoformat(selection["start"]), end=date.fromisoformat(selection["end"]),
                                 columns=tuple(selection["columns"]), predicates=tuple(selection["predicates"]),
                                 daily_products=daily_products, auxiliary_products=auxiliary_products)
        bars = selected["bars"]
    config = dict(enable_external_access=False, autoload_known_extensions=False, autoinstall_known_extensions=False)
    with duckdb.connect(config=config) as conn:
        try:
            statement, = conn.extract_statements(sql)
            if statement.type != duckdb.StatementType.SELECT:
                raise ValueError("library SQL accepts one SELECT")
            tree = json.loads(conn.execute("SELECT json_serialize_sql(?)", [sql]).fetchone()[0])
        except (ValueError, duckdb.Error) as error:
            raise ValueError("library SQL accepts one SELECT") from error
        tables = [node for node in _sql_nodes(tree) if node.get("type") in ("BASE_TABLE", "TABLE_FUNCTION")]
        if tree.get("error") or not tables or any(
            table.get("table_name", "").casefold() != "daily_bars"
            or table.get("schema_name") or table.get("catalog_name")
            for table in tables
        ):
            raise ValueError("library SQL may only read the selected daily_bars")
        conn.register("daily_bars", bars)
        return conn.execute(sql, parameters).df()


def selected_snapshot_assets(store, source, table):
    """Yield locked owners, snapshots and manifests for a registered table."""
    if isinstance(source, SnapshotRef):
        if (source.root.resolve() != store.root.resolve() or Path(source.snapshot_id).name != source.snapshot_id
                or source.snapshot_id.startswith(".")):
            raise ValueError("invalid snapshot selection")
        yield store, source, store.load_manifest(source)
        return
    for asset in load_library(store, source)["asset_snapshots"]:
        if table in asset["tables"]:
            yield _locked_asset(store, asset)


def _close_evidence(owner, ref, document, *, products, start, end):
    table = "knowledge_evidence"
    if not any(row["table"] == table for row in document["table_files"]) or products == ():
        return {}
    if products is None:
        frame = owner.read_table(ref, table)
    else:
        columns = tuple(TABLE_SCHEMAS[table]["columns"])
        frame = pd.concat([
            read_scoped_product(owner, ref, table, codes=(), start=start, end=end, columns=columns, product_id=product)
            for product in products
        ], ignore_index=True)
    grouped, registrations = {}, {}
    closes = frame.table_name.eq("daily_bars") & frame.record_key.astype(str).str.endswith("|close_raw")
    for row in frame[closes].itertuples(index=False):
        if str(row.verified).lower() in ("1", "true"):
            key = str(row.evidence_ref), str(row.sha256)
            registrations.setdefault(key, []).append(row)
    for key, rows in registrations.items():
        versions = {(str(row.record_key), str(row.revision_id)) for row in rows}
        originals = _read_close_attestations(owner, *key, record_versions=versions)
        for row in rows:
            for fact in originals.get((str(row.record_key), str(row.revision_id)), ()):
                if fact.get("published_at") == row.published_at:
                    grouped.setdefault(str(row.record_key), []).append((row, fact))
    return grouped


def _read_close_attestations(owner, name, digest, *, record_versions, project_value=None, metadata_only=False):
    if Path(name).name != name or name.startswith("."):
        return {}
    path = _safe_evidence(owner, f"evidence/{name}")
    if path is None or not path.is_relative_to((owner.root / "evidence").resolve()):
        return {}
    try:
        raw = path.read_bytes()
        if sha256(raw).hexdigest() != digest:
            return {}
        data = json.loads(raw)
        rows = data.get("records", [data])
        result = {}
        for row in rows:
            version = row["record_key"], row["revision_id"]
            if version not in record_versions:
                continue
            if metadata_only:
                row = {key: row[key] for key in ("product_id", "source_ref", "published_at") if key in row}
            elif project_value is not None and isinstance(row.get("value"), dict):
                row = dict(row, value=project_value(row["value"]))
            result.setdefault(version, []).append(row)
        return result
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        return {}


def _prefer_documented_close(eligible, code, day, policy):
    if policy and len({r["close_raw"] for r in eligible}) > 1 and (
        code in policy["codes"] and policy["start"] <= day <= policy["end"]
        and "close_raw" in policy["fields"]
        and {r["product_id"] for r in eligible} <= {policy["primary_product_id"], *policy["compared_product_ids"]}
    ):
        return [r for r in eligible if r["product_id"] == policy["primary_product_id"]] or eligible
    return eligible


def _close_matches(quote, claim):
    try:
        price = float(quote.get("close_raw"))
    except (TypeError, ValueError):
        return False
    return (
        claim.get("product_id") == quote.get("product_id")
        and claim.get("value") == price
        and ("source_ref" not in claim or claim["source_ref"] == quote.get("source_ref"))
    )


def read_known_closes(
    store: DataStore, source: SnapshotRef | LibraryRef | DailyRef, *, codes: tuple[str, ...],
    start: date, end: date, at: datetime, daily_products=None, knowledge_products=None, purpose="daily_archive",
    operation="read",
) -> tuple[pd.DataFrame, pd.DataFrame]:
    """Read proven closes, with separate optional product grants for prices and their attestations."""
    if at.tzinfo is None or start > end:
        raise ValueError("invalid close evidence window or timezone")
    columns = ["code", "date", "close_raw", "product_id", "source_ref", "snapshot_id",
               "published_at", "evidence_ref", "source_root"]
    from hetu_data.daily_store import legacy_operation, operation_receipt, operation_rows

    legacy = legacy_operation(store, source) if isinstance(source, SnapshotRef) else None
    if operation != "read" and not isinstance(source, DailyRef) and legacy is None:
        raise ValueError("a download projection requires a fixed daily selection")
    if isinstance(source, DailyRef) or legacy is not None:
        from hetu_data.daily_read import project_daily_rows, read_daily_facts

        if legacy is None:
            result = read_daily_facts(
                store, source, "daily_bars", codes=codes, start=start, end=end,
                columns=tuple(columns[:5]), purpose=purpose, as_of=at, attest=True, operation=operation,
            )
            source_root, snapshot_id = str(source.root), str(source.sequence)
        else:
            receipt = operation_receipt(store, legacy)
            rows = operation_rows(store, receipt, "daily_bars", codes=codes, start=start, end=end)
            source_root, snapshot_id = str(source.root.resolve()), source.snapshot_id
            if daily_products is not None:
                allowed = daily_products.get((source_root, snapshot_id), ())
                rows = [row for row in rows if row["values"]["product_id"] in allowed]
            result = project_daily_rows(
                store.current_daily_permissions(), "daily_bars", rows, tuple(columns[:5]), purpose, operation, at,
                attest=True,
            )
        records = []
        for row in result["attested_records"]:
            if row.get("close_raw") is None:
                continue
            witnesses = row["field_evidence"]["close_raw"]["sources"]
            known_times = [item["published_at"] for item in witnesses if item.get("published_at")]
            records.append(dict(row, published_at=max(known_times, key=datetime.fromisoformat) if known_times else None,
                                source_root=source_root, snapshot_id=snapshot_id))
        gaps = pd.DataFrame(result["gaps"], columns=["code", "date", "field", "reason", "sources"])
        return pd.DataFrame(records, columns=columns), gaps
    documents = load_library(store, source) if isinstance(source, LibraryRef) else {}
    if documents.get("_migrated_daily"):
        bars = _read_migrated_library(store, documents, "daily_bars", codes=codes, start=start, end=end,
                                      columns=columns, as_of=at, products_by_asset=daily_products, purpose=purpose,
                                      close_products=knowledge_products, attest_closes=True)
        facts, gaps = [], []
        policy = archive_source_policy(documents)
        for (code, day), rows in bars.dropna(subset=["code", "date"]).groupby(["code", "date"]):
            eligible = rows.dropna(subset=["close_raw"]).sort_values(["published_at", "snapshot_id"]).to_dict("records")
            known = _prefer_documented_close(eligible, code, day, policy)
            if len({item["close_raw"] for item in known}) == 1:
                facts.append(known[-1])
            else:
                gaps.append(dict(code=code, date=day, field="close_raw",
                                 reason="conflicting_original_close" if len(known) else "original_close_unproved",
                                 source_refs=sorted(set(rows.source_ref.dropna()))))
        return pd.DataFrame(facts, columns=columns), pd.DataFrame(
            gaps, columns=("code", "date", "field", "reason", "source_refs"),
        )
    knowledge_assets = {(item["root"], item["snapshot_id"]) for item in documents.get("asset_snapshots", [])
                        if "knowledge_evidence" in item["tables"]}
    observed, versioned = {}, []
    for owner, ref, manifest in selected_snapshot_assets(store, source, "daily_bars"):
        key = str(owner.root.resolve()), ref.snapshot_id
        products = (None,) if daily_products is None else daily_products.get(key, ())
        frames = [
            owner.read_range(ref, "daily_bars", codes=codes, start=start, end=end,
                             columns=tuple(columns[:5]), product_id=product)
            if daily_products is None else read_scoped_product(owner, ref, "daily_bars", codes=codes, start=start,
                                                               end=end, columns=tuple(columns[:5]), product_id=product)
            for product in products
        ]
        frames = [frame for frame in frames if not frame.empty]
        if not frames:
            continue
        frame = pd.concat(frames, ignore_index=True)
        registered = not documents or key in knowledge_assets
        products = None if knowledge_products is None else tuple(knowledge_products.get(key, ()))
        evidence = _close_evidence(owner, ref, manifest, products=products, start=start, end=end) if registered else {}
        for bar in frame.itertuples(index=False):
            coordinate = str(bar.code), str(bar.date)
            observed.setdefault(coordinate, set()).add(str(bar.source_ref))
            for proof, fact in evidence.get("|".join((*coordinate, "close_raw")), ()):
                if not _close_matches(bar._asdict(), fact):
                    continue
                try:
                    stamp = datetime.fromisoformat(str(proof.published_at))
                except ValueError:
                    continue
                if stamp.tzinfo is None or not math.isfinite(bar.close_raw) or bar.close_raw <= 0:
                    continue
                versioned.append(dict(**bar._asdict(), published_at=stamp.isoformat(),
                                      evidence_ref=proof.evidence_ref, snapshot_id=ref.snapshot_id,
                                      source_root=str(owner.root.resolve()), revision_id=str(proof.revision_id),
                                      supersedes=str(proof.supersedes)))
    known, future = {}, {}
    for row in versioned:
        stamp = datetime.fromisoformat(row["published_at"])
        target = known if stamp <= at else future
        target.setdefault((str(row["code"]), str(row["date"])), []).append(row)
    policy = archive_source_policy(documents) if documents else None
    facts, gaps = [], []
    for (code, day), sources in sorted(observed.items()):
        eligible = known.get((code, day), [])
        superseded = {(r["source_root"], r["product_id"], r["supersedes"]) for r in eligible if r["supersedes"]}
        eligible = [r for r in eligible
                    if (r["source_root"], r["product_id"], r["revision_id"]) not in superseded]
        if len(eligible) > 1 and documents.get("revision_selections"):
            eligible = _select_revisions(pd.DataFrame(eligible), "daily_bars",
                                         documents["revision_selections"]).to_dict("records")
        eligible = _prefer_documented_close(eligible, code, day, policy)
        if eligible and len({r["close_raw"] for r in eligible}) == 1:
            facts.append(max(eligible, key=lambda row: (datetime.fromisoformat(row["published_at"]),
                                                         row["snapshot_id"], row["evidence_ref"])))
            continue
        gap = dict(code=code, date=day, field="close_raw", source_refs=sorted(sources),
                   reason="conflicting_original_close" if eligible else "original_close_unproved")
        if later := future.get((code, day)):
            revision = max(later, key=lambda row: datetime.fromisoformat(row["published_at"]))
            gap.update(revised_value=revision["close_raw"], revised_published_at=revision["published_at"])
        gaps.append(gap)
    gap_columns = ["code", "date", "field", "reason", "source_refs", "revised_value", "revised_published_at"]
    return pd.DataFrame(facts, columns=columns), pd.DataFrame(gaps, columns=gap_columns)


def daily_codes(store, source, *, start: date, end: date, daily_products=None) -> tuple[str, ...]:
    """Discover available codes only within the selected, readable daily partitions."""
    if isinstance(source, DailyRef):
        from hetu_data.daily_read import read_daily_facts

        rows = read_daily_facts(store, source, "daily_bars", codes=(), start=start, end=end,
                               columns=("code", "date"), purpose="daily_archive")["rows"]
        return tuple(sorted(rows["code"].dropna().unique()))
    codes = set()
    for owner, ref, manifest in selected_snapshot_assets(store, source, "daily_bars"):
        key = str(owner.root.resolve()), ref.snapshot_id
        if daily_products is not None:
            for product_id in daily_products.get(key, ()):
                scope = _product_read_scope(owner, product_id, codes=(), start=start, end=end)
                if scope is None:
                    continue
                allowed, left, right = scope
                paths = owner._range_files(ref, "daily_bars", codes=allowed or None, start=left, end=right,
                                           product_id=product_id)
                if not paths:
                    continue
                sql = ("SELECT DISTINCT code FROM read_parquet(?, union_by_name=true)"
                       " WHERE product_id = ? AND date BETWEEN ? AND ?")
                params = [paths, product_id, left.isoformat(), right.isoformat()]
                if allowed:
                    sql += " AND code IN (SELECT unnest(?))"
                    params.append(list(allowed))
                with duckdb.connect() as connection:
                    codes.update(code for code, in connection.execute(sql, params).fetchall() if code is not None)
            continue
        paths = owner._range_files(ref, "daily_bars", start=start, end=end)
        if not paths:
            continue
        with duckdb.connect() as connection:
            frame = connection.execute(
                "SELECT DISTINCT code, product_id FROM read_parquet(?, union_by_name=true) WHERE date BETWEEN ? AND ?",
                [paths, start.isoformat(), end.isoformat()],
            ).df()
        for product_id, group in frame.groupby("product_id"):
            product = owner.product(product_id)
            owner.check_access(manifest.get("mode", "free"), product, operation="read")
            if product.get("fee_class") == "paid":
                grant = owner._grant(product_id) or {}
                if not {str(code) for code in group.code} <= set(grant.get("codes", ())):
                    # The actual bounded read enforces row and time grants.
                    group = group[group.code.isin(grant.get("codes", ()))]
            codes.update(group.code.dropna().astype(str))
    return tuple(sorted(codes))
