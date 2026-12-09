"""单份公告的字段级状态与事件覆盖说明。

字段状态只允许四种结论：「本公告未披露」「资料不足」「受限」和带原件单位的数值（含 0）。
缺键、None、同表别行的字段、单独的完整性布尔值都不能证明未披露；缺币种或单位依据时
不得显示「0 元」。公告时间、获准出处与覆盖期间按冻结截止及当前许可投影后读回。
"""

from datetime import date, timedelta

from .catalog import get_factor
from .sources import _supplementary, select_versions

UNDISCLOSED = "本公告未披露"
INSUFFICIENT = "资料不足"
RESTRICTED = "受限"
VALUE = "value"

ANNOUNCEMENT_FIELDS = ("paid",)
COVERAGE_KIND = "buyback"
_ORIGIN_KEYS = (
    "announcement_ref", "revision_id", "available_at", "published_at", "source_ref", "coordinate",
    "evidence_ref", "snapshot_id", "source_root", "product_id", "registration_product_id",
)


def _origin(row):
    return {key: row[key] for key in _ORIGIN_KEYS if row.get(key) is not None}


def _permitted(row, name):
    allowed = row.get("_workbench_allowed_fields")
    return allowed is None or name in allowed


def _basis(row, field, attribute):
    """同份原件中该字段的币种或单位依据；返回 (值, 状态)。"""
    scoped = f"{field}_{attribute}"
    evidence = (row.get("field_evidence") or {}).get(field) or {}
    if scoped in row:
        if not _permitted(row, scoped):
            return None, "restricted"
        return (row[scoped], "known") if row[scoped] else (None, "missing")
    if attribute in evidence:
        if not _permitted(row, field):
            return None, "restricted"
        return (evidence[attribute], "known") if evidence[attribute] else (None, "missing")
    return None, "missing"


def _number(value):
    return str(int(value)) if float(value).is_integer() else str(value)


def _explicit_statement(row, evidence):
    """已有字段凭据能定位公告明确表述「未披露」的原句。"""
    if not evidence:
        return None
    reference, coordinate, quoted = (
        evidence.get("announcement_ref"), evidence.get("coordinate"), evidence.get("quoted"),
    )
    if not (reference and coordinate and isinstance(quoted, str) and "未披露" in quoted):
        return None
    if row.get("announcement_ref") and reference != row["announcement_ref"]:
        return None
    return dict(announcement_ref=reference, coordinate=coordinate, quoted=quoted)


def _covering_section(row, field):
    """已核验的完整公告原件能证明该字段未载时返回该段落的原件坐标。

    完整性取自可回查的原件登记范围及实际内容：收录范围须属于同一公告引用与修订，
    每个段落须有原件坐标与结构化字段清单，且原件正文的实际字段不得落在收录范围之外。
    """
    scope = row.get("announcement_sections")
    if not isinstance(scope, dict) or not scope.get("sections"):
        return None
    if not row.get("announcement_ref") or not row.get("revision_id"):
        return None
    if scope.get("announcement_ref") != row["announcement_ref"] or scope.get("revision_id") != row["revision_id"]:
        return None
    if not row.get("coordinate") or not row.get("evidence_ref"):
        return None
    sections = scope["sections"]
    if not isinstance(sections, dict):
        return None
    declared = set()
    for section in sections.values():
        if not isinstance(section, dict) or not isinstance(section.get("coordinate"), str) or not section["coordinate"]:
            return None
        fields = section.get("fields")
        if not isinstance(fields, (list, tuple)) or not fields:
            return None
        declared.update(fields)
    body = set(row.get("_workbench_fields") or ())
    if not body <= declared:
        # 原件正文含未登记收录范围的字段：无法核实完整性。
        return None
    for name, section in sections.items():
        if field in section["fields"]:
            return dict(section=name, coordinate=section["coordinate"], fields=list(section["fields"]))
    return None


def field_status(row, field):
    """公告某一字段的四种结论之一，附单列原因与获准出处。"""
    if not _permitted(row, field):
        return dict(
            field=field, status=RESTRICTED, text=RESTRICTED,
            reasons=[{"field": field, "reason": f"{field} 字段未获准"}], basis={},
        )
    raw = row.get(field)
    if isinstance(raw, (int, float)) and not isinstance(raw, bool):
        currency, currency_state = _basis(row, field, "currency")
        unit, unit_state = _basis(row, field, "unit")
        reasons = [
            {
                "field": f"{field}_{attribute}",
                "reason": f"{field} 的{'币种' if attribute == 'currency' else '单位'}依据"
                          f"{'未获准' if state == 'restricted' else '缺证'}",
            }
            for attribute, state in (("currency", currency_state), ("unit", unit_state))
            if state != "known"
        ]
        if reasons:
            status = RESTRICTED if any(item["reason"].endswith("未获准") for item in reasons) else INSUFFICIENT
            return dict(field=field, status=status, text=status, reasons=reasons, basis=_origin(row))
        return dict(
            field=field, status=VALUE, value=raw, unit=unit, currency=currency,
            text=f"{_number(raw)} {unit}", reasons=[], basis=_origin(row),
        )
    statement = _explicit_statement(row, (row.get("field_evidence") or {}).get(field) or {})
    if statement is not None:
        return dict(field=field, status=UNDISCLOSED, text=UNDISCLOSED, reasons=[], basis=statement)
    if field in row or field in set(row.get("_workbench_fields") or ()):
        # 原件正文中存在该键但不是可核对的数值（含 None、空串）：空键与 None 不能证明未披露。
        return dict(
            field=field, status=INSUFFICIENT, text=INSUFFICIENT,
            reasons=[{"field": field, "reason": f"{field} 在原件正文中存在但不是可核对的数值"}],
            basis=_origin(row),
        )
    section = _covering_section(row, field)
    if section is not None:
        return dict(
            field=field, status=UNDISCLOSED, text=UNDISCLOSED, reasons=[],
            basis=dict(announcement_ref=row["announcement_ref"], coordinate=section["coordinate"],
                       section=section["section"]),
        )
    return dict(
        field=field, status=INSUFFICIENT, text=INSUFFICIENT,
        reasons=[{"field": field, "reason": "没有可核实的完整公告原件或明确表述"}], basis={},
    )


def _merged(intervals):
    merged = []
    for start, end in sorted(intervals):
        if merged and (start - merged[-1][1]).days <= 1:
            merged[-1][1] = max(merged[-1][1], end)
        else:
            merged.append([start, end])
    return merged


def _uncovered(intervals, day):
    """已证区间之间的空档与观察日之前的未证尾部。"""
    uncovered = []
    cursor = None
    for start, end in intervals:
        if cursor is not None and cursor < start:
            uncovered.append({"from": str(cursor), "to": str(start - timedelta(days=1))})
        if end >= day:
            return uncovered
        cursor = end + timedelta(days=1)
    if cursor is None or cursor <= day:
        uncovered.append({"from": str(cursor) if cursor is not None else None, "to": str(day)})
    return uncovered


def event_coverage(rows, trade_date):
    """同股同类且截至截止已公开的覆盖证明所载明的实际起止。

    start／end 只在已证区间连续（单区间）时表示该连续期间；存在空档或未覆盖观察日时
    status 为 partial，并由 uncovered 列出未证区间。
    """
    day = date.fromisoformat(str(trade_date))
    matching, periods = [], []
    for row in rows:
        if not row.get("code") or row.get("kind") != COVERAGE_KIND:
            continue
        try:
            start, end = (date.fromisoformat(str(row.get(key))) for key in ("start", "end"))
        except ValueError:
            continue
        if start <= min(day, end):
            matching.append(row)
            periods.append((start, end))
    if not matching:
        return dict(
            status="unknown", start=None, end=None, intervals=[], uncovered=[{"from": None, "to": str(day)}],
            reason="资料覆盖范围未知", basis=[],
        )
    intervals = _merged(periods)
    uncovered = _uncovered(intervals, day)
    single = len(intervals) == 1
    return dict(
        status="partial" if uncovered else "known",
        start=str(intervals[0][0]) if single else None,
        end=str(intervals[0][1]) if single else None,
        intervals=[{"start": str(start), "end": str(end)} for start, end in intervals],
        uncovered=uncovered,
        reason="资料覆盖范围未知" if uncovered else "",
        basis=[_origin(row) for row in matching],
    )


def announcement_rows(store, trial):
    """冻结截止与当前许可下的回购公告原件。"""
    definition = get_factor(trial.factor_id)
    rows = _supplementary(store, trial.source, definition, {"events": ()}).get("events", [])
    current = select_versions(rows, trial.cutoff, table="events")
    return {
        (row.get("code"), row.get("event_id")): row
        for row in current if row.get("kind") == COVERAGE_KIND
    }


def coverage_rows(store, trial):
    definition = get_factor(trial.factor_id)
    rows = _supplementary(store, trial.source, definition, {"event_coverage": ()}).get("event_coverage", [])
    return select_versions(rows, trial.cutoff, table="event_coverage")


def announcement_explanation(store, trial, row, *, fields=ANNOUNCEMENT_FIELDS, coverage=()):
    """公告时间、获准出处、字段状态与覆盖期间；只读已冻结事实和当前许可。"""
    return dict(
        published_at=row.get("available_at"),
        announcement_ref=row.get("announcement_ref"),
        source_ref=row.get("source_ref"),
        revision_id=row.get("revision_id"),
        coordinate=row.get("coordinate"),
        fields={field: field_status(row, field) for field in fields},
        coverage=event_coverage(
            [item for item in coverage if item.get("code") == row.get("code")], trial.trade_date
        ),
    )
