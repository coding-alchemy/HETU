"""Configuration shared by the factor form and its session runs."""

import json
from dataclasses import dataclass, replace
from datetime import date, datetime

from hetu_data.models import DailyRef, LibraryRef, SnapshotRef

from .catalog import get_factor
from .core import FactorRequest, TeachingSource, close_cutoff, parameter_identity, require, resolve_request
from .cross_section import component_requests
from .series import mainland_weekend


@dataclass(frozen=True)
class FrozenTrial:
    source: TeachingSource | SnapshotRef | LibraryRef | DailyRef
    factor_id: str
    definition_version: str
    purpose: str
    subjects: tuple[str, ...]
    trade_date: date
    cutoff: datetime
    parameter_key: str
    archive_replay: bool = False

    @property
    def request(self) -> FactorRequest:
        return FactorRequest(
            self.factor_id, self.subjects, self.trade_date, self.cutoff, json.loads(self.parameter_key),
            archive_replay=self.archive_replay,
        )

    def for_result(self, result):
        """Recover the effective date for evidence while keeping the submitted request intact."""
        if getattr(result, "requested_trade_date", None) == self.trade_date:
            return replace(self, trade_date=result.trade_date, cutoff=result.cutoff)
        return self


def build_trial(source: TeachingSource | SnapshotRef | LibraryRef | DailyRef, request: FactorRequest) -> FrozenTrial:
    definition = get_factor(request.factor_id)
    require(request.cutoff.utcoffset() is not None, "cutoff", "信息截止须带时区")
    if request.archive_replay:
        from .archive_inputs import archive_supports

        require(isinstance(source, LibraryRef) and archive_supports(definition),
                "source", "本次档案复算需要选择固定日线库")
        require(request.cutoff >= close_cutoff(request.trade_date) or mainland_weekend(request),
                "cutoff", "复算版本早于观察日收盘")
    subjects = tuple(request.subjects)
    if "配对" in definition.subject_kind:
        require(
            len(subjects) == 2 and all(subjects) and subjects[0] != subjects[1],
            "subjects",
            "请选择不同的第一腿和第二腿",
        )
    else:
        require(
            bool(subjects) and all(isinstance(code, str) and code.strip() for code in subjects),
            "subjects",
            "请选择适用对象",
        )
        require(len(set(subjects)) == len(subjects), "subjects", "请先移除重复的规范代码")
    query = resolve_request(definition, request)
    parameters = query.parameters
    if query.factor_id == "robust_cross_section_z" and parameters["component"] == "traded_amount":
        if "component_parameters" in parameters or parameters["mode"] != definition.defaults["mode"]:
            # Apply the form's mode alias when freezing a new trial. Archived receipts replay their exact input.
            component = {
                **get_factor("traded_amount").defaults,
                "mode": parameters["mode"],
                **parameters.get("component_parameters", {}),
            }
            parameters.update(mode=component["mode"], component_parameters=component)
    component_requests(query)
    if source.root is not None:
        source = replace(source, root=source.root.expanduser().resolve())
    return FrozenTrial(
        source,
        query.factor_id,
        definition.version,
        definition.purpose,
        subjects,
        query.trade_date,
        query.cutoff,
        parameter_identity(query.parameters),
        archive_replay=query.archive_replay,
    )
