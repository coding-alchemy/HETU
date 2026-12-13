"""03.3 只读导出：已发布结果转 ZIP（定义／来源／限制 JSON、各表 CSV、研究卡 Markdown）。

导出不重新计算、不改动已发布产物；改变导出路径只产生新的导出文件。
"""

from __future__ import annotations

import json
import zipfile
from copy import deepcopy
from datetime import datetime
from pathlib import Path
from tempfile import TemporaryDirectory

import pandas as pd

from hetu_quant.models import ResultRef


def _cards_markdown(cards: pd.DataFrame) -> str:
    lines = ["# 研究卡", ""]
    for _, row in cards.iterrows():
        group = str(row["group_id"]) if str(row["group_id"]) else "板块"
        lines.append(f"## {row['entity_id']}（{group}）")
        lines.append(f"- Gate 状态：{row['gate_state']}")
        lines.append(f"- 入选依据（原值／贡献）：{row['rationale']}")
        lines.append(f"- 反方解释：{row['counter_evidence']}")
        lines.append(f"- 缺口与限制：{row['limitations']}")
        lines.append(f"- 下一项核验：{row['next_check']}")
        lines.append(f"- 线索状态：{row['clue_types']}")
        lines.append("")
    return "\n".join(lines)


_EXPORT_DENIAL = "该盘后结果含未获导出许可的输入"


def _daily_download_scopes(release, ranking):
    from hetu_quant.backtest_data import SIGNAL_LOOKBACK_MONTHS, _signal_cutoff, _warmup_start
    from hetu_quant.data import PURPOSE_TABLES

    day = release["trade_date"]

    def signal_scope(day, cutoff, identities, *, check_all=False):
        codes = {row["code"] for row in identities}
        start = str(_warmup_start(day, SIGNAL_LOOKBACK_MONTHS))
        yield "calendar", "low_volatility_preparation", start, day, (), None, cutoff
        if codes or check_all:
            for table in ("daily_bars", "historical_securities", "corporate_actions", "security_status", "market_cap",
                          "knowledge_evidence"):
                yield table, "low_volatility_preparation", day if table == "market_cap" else start, day, codes, (
                    None), cutoff

    identities = release.get("identity_evidence", ())
    if release.get("signal_date") or identities:
        yield from signal_scope(day, datetime.fromisoformat(release["cutoff"]), identities)
    previous = release.get("previous") or {}
    if previous.get("origin") == "recomputed":
        previous_day = previous["signal_date"]
        prior_basis = previous.get("_signal_basis") or {}
        yield from signal_scope(previous_day, datetime.fromisoformat(previous.get("cutoff")
                                                                    or _signal_cutoff(previous_day)),
                                prior_basis.get("identities", ()), check_all=not prior_basis)
    if ranking:
        purpose = release["rankings"]["purpose"]
        cutoff = datetime.fromisoformat(release["rankings"]["as_of"])
        years = ranking["parameters"]["calendar_boundaries"]["background_years"]
        start = str((pd.Timestamp(day) - pd.DateOffset(years=int(years), days=15)).date())
        products = {item["product_id"] for item in ranking["sources"]}
        for table in (*PURPOSE_TABLES[purpose], "corporate_actions", "theme_library", "financial_reports"):
            yield table, purpose, start, day, (), products, cutoff


def _require_daily_observation_download(release):
    from hetu_quant.after_close import _reopen_coverage_and_identity, _reopen_daily_observations

    projection = deepcopy(release)
    _reopen_daily_observations(projection, operation="download")
    _reopen_coverage_and_identity(projection, operation="download")
    if (any(row.get("restricted_fields") for row in projection["observations"])
            or any(gap.get("source_limit") for gap in projection["observation_gaps"])
            or projection["coverage"] != release["coverage"]):
        raise PermissionError(_EXPORT_DENIAL)
    for original, visible in zip(release["identity_evidence"], projection["identity_evidence"], strict=False):
        if any(visible.get(field) != value for field, value in original.items() if value not in (None, "")):
            raise PermissionError(_EXPORT_DENIAL)
    if len(projection["identity_evidence"]) != len(release["identity_evidence"]):
        raise PermissionError(_EXPORT_DENIAL)


def _require_daily_download(store, fixed, release, ranking):
    from hetu_data.daily_read import _known_at, _within, permitted_fields, validate_ref
    from hetu_data.daily_store import scan_rows

    from hetu_quant.backtest_data import _SIGNAL_USE

    validate_ref(store, fixed)
    store = store.current_daily_permissions()
    _require_daily_observation_download(release)
    used = bool(release["observations"] or release["coverage"]["suspended"]
                or any(gap.get("sources") for gap in release["observation_gaps"]))
    for table, purpose, start, end, codes, products, cutoff in _daily_download_scopes(release, ranking):
        # Registration keys carry the object and its business coordinate separately from the disclosure clock.
        registered = table == "knowledge_evidence"
        scope = {} if registered else {"start": start, "end": end, "codes": tuple(sorted(codes))}
        for row in scan_rows(store, fixed.sequence, table, **scope):
            values = row["values"]
            if products is not None and values["product_id"] not in products:
                continue
            if registered:
                key = str(values.get("record_key", "")).split("|")
                if codes and key[0] not in codes:
                    continue
                if len(key) > 1 and not start <= key[1] <= end:
                    continue
            elif not _within(row, None, start, end):
                continue
            if not _known_at(row, cutoff):
                continue
            authority = row.get("authority") or {}
            if "allowed_uses" in authority and purpose not in authority["allowed_uses"]:
                continue
            readable = permitted_fields(store, row, purpose, "read")
            # Readback has checked the frozen signal basis. Rows outside the signal grant
            # cannot have supplied its evidence and have no download obligation.
            if purpose == _SIGNAL_USE and not readable:
                continue
            required = {field for field, value in values.items() if value is not None}
            if required:
                used = True
                if not required <= readable & permitted_fields(store, row, purpose, "download"):
                    raise PermissionError(_EXPORT_DENIAL)
    if not used:
        raise PermissionError(_EXPORT_DENIAL)


def _legacy_bar_download_fields(release, asset, ranking):
    # Observations, their history and conflicts are checked by reopening the fixed
    # inputs with their own field grants. An observation can combine several bars.
    fields = {"code", "date", "product_id"}
    if release.get("close_evidence") or release.get("signal_date"):
        fields.update(("close_raw", "source_ref"))
    if (ranking and ranking["snapshot_id"] == asset["snapshot_id"]
            and any(item["product_id"] == asset["product_id"] for item in ranking["sources"])):
        # Historical ranking packages do not record whether the stored price-return
        # series or the raw-close reconstruction supplied each ranked stock.
        fields.update(("close_raw", "close_price_return", "amount_cny", "source_ref"))
    return fields


def _require_source_download(release, ranking):
    from hetu_data.models import DailyRef
    from hetu_data.store import TABLE_SCHEMAS

    from hetu_quant.backtest_data import _permission_sources
    from hetu_quant.data import DataStore
    from hetu_quant.models import SnapshotRef

    source = release["source"]
    root = Path(source["root"])
    if not root.is_dir():
        raise PermissionError(_EXPORT_DENIAL)
    if source["kind"] == "daily":
        fixed = DailyRef(root, source["root_id"], source["sequence"])
        return _require_daily_download(DataStore(root), fixed, release, ranking)
    if not source.get("assets"):
        raise PermissionError(_EXPORT_DENIAL)
    for asset in source["assets"]:
        owner_path = Path(asset["root"])
        if not owner_path.is_dir():
            raise PermissionError(_EXPORT_DENIAL)
        owner = DataStore(owner_path)
        fixed = SnapshotRef(asset["snapshot_id"], owner_path)
        product = asset["product_id"]
        metadata, permission = _permission_sources(owner, owner.load_manifest(fixed), asset["table"], product)
        declarations = [owner.product(product).get("permission") or {}, permission, *metadata]
        if (owner.product(product).get("fee_class") == "paid"
                and not any(item.get("allow_export") is True or "download" in item.get("allowed_operations", ())
                            for item in declarations)):
            raise PermissionError(_EXPORT_DENIAL)
        fields = (_legacy_bar_download_fields(release, asset, ranking) if asset["table"] == "daily_bars"
                  else set(TABLE_SCHEMAS[asset["table"]]["columns"]))
        if any(item.get("allow_export") is False
               or ("allowed_fields" in item and not fields <= set(item["allowed_fields"]))
               or ("allowed_operations" in item and "download" not in item["allowed_operations"])
               for item in declarations):
            raise PermissionError(_EXPORT_DENIAL)


def _nested_ranking(root, release):
    if not (relative := release["rankings"].get("relative")):
        return None, None
    result_dir = root / "results" / release["result_id"]
    directory = (result_dir / relative).resolve()
    if not directory.is_relative_to(result_dir.resolve()):
        raise ValueError("invalid nested ranking path")
    definition = json.loads((directory / "result.json").read_text(encoding="utf-8"))
    if (definition["result_id"] != release["rankings"]["result_id"]
            or definition["sources"] != release["rankings"]["sources"]):
        raise ValueError("nested ranking does not belong to this publication")
    return directory, definition


def require_after_close_download(result, *, display=None):
    from contextlib import nullcontext

    from hetu_data.library import _open_libraries, library_read_scope

    from hetu_quant.after_close import _frozen_after_close, _reopen_legacy_observations, read_after_close

    scope = nullcontext() if _open_libraries.get() is not None else library_read_scope()
    with scope:
        if display is None:
            display = read_after_close(result)
        _require_visible_observations(display)
        frozen = _frozen_after_close(result)
        queue = [frozen]
        checked = set()
        while queue:
            release = queue.pop()
            identifier = release["result_id"]
            if identifier in checked:
                continue
            checked.add(identifier)
            _, ranking = _nested_ranking(result.root, release)
            _require_source_download(release, ranking)
            if release is not frozen and release["source"]["kind"] != "daily":
                _reopen_legacy_observations(release)
                _require_visible_observations(release)
            for dependency in (release.get("revision_of"), (release.get("previous") or {}).get("result_id")):
                if dependency:
                    queue.append(_frozen_after_close(ResultRef(dependency, result.root, "limited")))

        return display


def _require_visible_observations(display):
    if ((display.get("previous") or {}).get("restricted_reason")
            or display["target"].get("restricted_reason") or display.get("revision_signal_limit")) or any(
        row.get("restricted_fields") for row in display["observations"]
    ) or any(
        gap.get("source_limit") for gap in display["observation_gaps"]
    ) or any("受限" in (row["before"], row["after"]) for row in display.get("revision_changes", ())):
        raise PermissionError(_EXPORT_DENIAL)


def after_close_export_manifest(result):
    display = require_after_close_download(result)
    display["export_allowed"] = True
    return display


def deferred_result_download(result):
    """Re-authorize and build the selected ZIP at the actual download request."""
    with TemporaryDirectory(prefix="hetu-export-") as directory:
        return export_result(result, Path(directory)).read_bytes()


def export_result(result: ResultRef, destination: Path) -> Path:
    """把 ``results/<result_id>/`` 的已发布产物导出为 ZIP，返回 ZIP 路径。

    ``destination`` 为目录时写入 ``<result_id>.zip``；只读已发布资产。
    """
    result_dir = result.root / "results" / result.result_id
    manifest_path = result_dir / "result.json"
    if not manifest_path.exists():
        raise FileNotFoundError(f"result manifest missing: {result.result_id}")
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    destination = Path(destination)
    zip_path = (
        destination
        if destination.suffix == ".zip"
        else destination / f"{result.result_id}.zip"
    )
    zip_path.parent.mkdir(parents=True, exist_ok=True)
    if manifest.get("kind") == "after_close":
        manifest = after_close_export_manifest(result)
        with zipfile.ZipFile(zip_path, "w", zipfile.ZIP_DEFLATED) as archive:
            archive.writestr("result.json", json.dumps(manifest, ensure_ascii=False, indent=2))
            source, definition = _nested_ranking(result.root, manifest)
            if source:
                for name in sorted(definition["tables"]):
                    if not name.isidentifier():
                        raise ValueError("invalid nested ranking table")
                    path = source / f"{name}.parquet"
                    if path.is_symlink():
                        raise ValueError("invalid nested ranking table path")
                    archive.writestr(f"ranking/{name}.csv", pd.read_parquet(path).to_csv(index=False))
        return zip_path
    with zipfile.ZipFile(zip_path, "w", zipfile.ZIP_DEFLATED) as zf:
        zf.writestr(
            "definition.json",
            json.dumps(manifest["definition"], ensure_ascii=False, indent=2),
        )
        zf.writestr(
            "sources.json",
            json.dumps(manifest["sources"], ensure_ascii=False, indent=2),
        )
        zf.writestr(
            "limitations.json",
            json.dumps(manifest["limitations"], ensure_ascii=False, indent=2),
        )
        for name in manifest["tables"]:
            table_path = result_dir / f"{name}.parquet"
            if not table_path.exists():
                raise FileNotFoundError(f"result table missing: {name}")
            frame = pd.read_parquet(table_path)
            zf.writestr(f"{name}.csv", frame.to_csv(index=False))
        cards_path = result_dir / "cards.parquet"
        cards = pd.read_parquet(cards_path) if cards_path.exists() else pd.DataFrame()
        zf.writestr("cards.md", _cards_markdown(cards))
    return zip_path
