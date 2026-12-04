"""Coverage and evidence for a fixed daily factor trial."""

from dataclasses import dataclass

from .catalog import get_factor
from .core import parameter_identity
from .daily_inputs import preview_daily_scope, project_trial


@dataclass(frozen=True)
class CoveragePreview:
    can_submit: bool
    checks: tuple[dict, ...]


def preview_inputs(store, trial):
    scoped = preview_daily_scope(store, trial.source, trial.request, get_factor(trial.factor_id))
    checks = tuple(
        dict(table=table, field=table, state="missing" if reason else "pending",
             subject=", ".join(trial.subjects), purpose=trial.purpose,
             reason=reason or "获准产品已登记，实际行情和窗口待计算核对")
        for table, reason in scoped.items()
    )
    return CoveragePreview(any(not reason for reason in scoped.values()), checks)


def visible_evidence(store, trial, result, *, row_index=None, gap_index=None, operation="view", summary_only=False):
    if (result._source_ref != trial.source or result.factor_id != trial.factor_id
            or result.trade_date != trial.trade_date or result.cutoff != trial.cutoff
            or result.subjects != trial.subjects or parameter_identity(result.parameters) != trial.parameter_key):
        raise ValueError("结果不属于所选试算")
    if operation not in ("view", "download") or (row_index is not None and gap_index is not None):
        raise ValueError("只有一个受约束的证据位置可供查看")
    if operation == "download" and row_index is None and gap_index is None:
        return dict(permitted=False, reason="下载必须指定一条获准明细")
    return project_trial(store, trial, result, row_index=row_index, gap_index=gap_index, operation=operation,
                         summary_only=summary_only and row_index is None and gap_index is None)
