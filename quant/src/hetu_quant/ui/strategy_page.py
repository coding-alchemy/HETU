"""查找策略与只读纳入外部研究证据。"""

import json
import tempfile
from io import BytesIO
from pathlib import Path
from zipfile import BadZipFile

import pandas as pd
import streamlit as st

from hetu_quant.backtest import read_representative_approval
from hetu_quant.backtest_models import backtest_definition_from_dict
from hetu_quant.backtest_reporting import (
    read_research_handoff,
    read_research_handoff_artifact,
    research_handoff_summary,
)
from hetu_quant.strategy_catalog import (
    import_strategy_evidence,
    list_strategy_assets,
    read_strategy_asset,
    strategy_text_attachments,
)


def _render_pressure_comparisons(payload) -> None:
    for trial in payload["trials"]:
        run = payload["runs"].get(trial.get("run_id"), {})
        metrics = run.get("evaluation", {}).get("metrics", {})
        comparison = metrics.get("comparison")
        if comparison and comparison.get("purpose") == "sensitivity_vs_main":
            st.markdown(
                f"**{trial['trial_id']}**：压力账户 {comparison['candidate_return']:+.2%}，"
                f"主策略 {comparison['reference_return']:+.2%}（{comparison['reference']['run_id']}）。"
            )
        elif trial.get("trial_id") in {"final_double_costs", "final_capacity"} and metrics.get("daily_nav_gaps"):
            st.markdown(f"**{trial['trial_id']}**：逐日净值缺口，压力比较待证。")
            st.dataframe(metrics["daily_nav_gaps"], hide_index=True)
            if known := metrics.get("daily_nav_evidence"):
                st.caption("缺口日期的已知净值（人民币元）")
                st.dataframe(known, hide_index=True)
        else:
            continue
        market = metrics["market_states"]
        states = {"up": "上涨", "down": "下跌", "flat": "持平"}
        for state, values in market["states"].items():
            st.markdown(
                f"同池账户 {market['reference']['run_id']} 在市场{states[state]}月段合计 "
                f"{values['benchmark_return']:+.2%}。"
            )
        for gap in market["gaps"]:
            start, end = gap["window"]
            st.caption(f"市场状态待证（{start} 至 {end}）：{gap['reason']}。")


def _render_representative_scope(root: Path, strategy_id: str) -> None:
    verified = []
    unresolved = []
    for path in sorted((root / "research" / "representative-runs").glob("*/scope.json")):
        if not path.resolve().is_relative_to(root.resolve()):
            continue
        try:
            payload = json.loads(path.read_text(encoding="utf-8"))["definition"]
        except (OSError, ValueError, KeyError, TypeError):
            continue
        if not isinstance(payload, dict) or payload.get("strategy_id") != strategy_id:
            continue
        try:
            approval = read_representative_approval(backtest_definition_from_dict(payload), root)
        except (OSError, ValueError, KeyError, TypeError):
            unresolved.append(path.parent.name)
        else:
            verified.append(approval["submission_id"])
    if verified:
        st.caption(f"已核对的独立运行授权 {'、'.join(verified)} · 运行准入在回测页单独核对")
    elif not unresolved:
        st.caption("当前目录暂无该策略的独立运行授权。")
    if unresolved:
        st.caption(f"独立运行授权待证 {'、'.join(unresolved)}")


def render_strategy_page(root: Path, store) -> None:
    st.header("策略目录")
    rows = list_strategy_assets(root)
    filters = {}
    with st.expander("筛选策略"):
        fields = (("市场", "market"), ("假设", "hypothesis"), ("频率", "frequency"), ("研究状态", "research_status"))
        for column, (label, field) in zip(st.columns(4), fields, strict=True):
            if field == "market":
                values = {value for row in rows for value in (row["markets"] or ())}
            elif field == "research_status":
                values = {row["statuses"][field] for row in rows}
            else:
                values = {row[field] for row in rows if row[field] is not None}
            filters[field] = column.selectbox(label, [None, *sorted(values)],
                                          format_func=lambda value: value or "全部", key=f"strategy_filter_{field}")
    options = {row["strategy_id"]: row["name"] for row in list_strategy_assets(root, **filters)}
    st.caption(f"符合筛选的策略 {len(options)} 项")
    if options:
        selected = st.selectbox("选择策略", options, key="strategy_asset",
                                format_func=lambda key: options[key] or key)
        item = read_strategy_asset(root, selected)
        releases = [
            path for study in item.get("study_ids") or []
            for path in (root / "research" / study / "releases").glob("*.zip")
            if path.resolve().is_relative_to(root.resolve())
        ]
        release = st.selectbox("研究发布物", sorted(releases), index=None,
                               format_func=lambda path: path.name) if releases else None
        try:
            payload = read_research_handoff(release) if release is not None else None
        except (OSError, KeyError, ValueError, TypeError, BadZipFile) as error:
            st.error(f"研究发布 {release.name} 无法读取。{error}。可重新选择。")
            return
        header = {key: value for key, value in item.items() if key != "trials"}
        summary = item["summary"]
        if payload is not None:
            archive_summary = research_handoff_summary(release, payload, selected)
            header.update({key: item["statuses"][key] for key in ("evidence_import", "execution_adapter")})
            header.update(archive_summary)
            header["summary"] = archive_summary
            # 查看旧发布：进度与主结论仍分列，筛选依据保持当前目录。
            header["statuses"] = {**item["statuses"], **archive_summary.get("progress", {})}
            summary = archive_summary
        main = summary["statuses"]
        progress = summary.get("progress") or header["statuses"]
        with st.container(border=True, key="platform_panel_strategy"):
            st.subheader(item["name"] or selected)
            st.caption(f"{selected} · {item.get('hypothesis') or '用途待证'} · {item.get('frequency') or '频率未知'}")
            statuses = header["statuses"]
            # 有试验证据时页首只展示主结论来源；无试验记录时沿用登记状态。
            shown = main if main.get("trial_id") else statuses
            st.caption(f"研究发布 {release.name}" if release is not None else "当前目录")
            st.markdown(
                f"**主结论** {shown.get('research_conclusion', '未知')} · "
                f"经济状态 {shown.get('economic_status', '未知')} · "
                f"主试验 {shown.get('trial_id', '未知')}"
            )
            execution = main.get("execution_status")
            if not execution or execution == "unknown":
                execution = "未完成" if main.get("status") == "missing" else (
                    main.get("status") or "未知")
            st.markdown(
                f"**主试验执行状态** {execution} · 运行 {main.get('run_id') or '无'}"
            )
            if summary.get("progress_trial"):
                st.markdown(
                    f"**研究进度** 研究 {progress.get('research_status', '未知')} · "
                    f"执行 {progress.get('execution_status', '未知')} · "
                    f"对应试验 {summary['progress_trial']}"
                )
            if main.get("issue"):
                st.markdown(f"**主结论依据** {main['issue']}")
            if main.get("status") == "missing":
                st.info("该发布的最终主试验未完成，经济未评价。")
            for entry in summary.get("development_validation", ()):
                blocked = (entry.get("status") == "blocked"
                           or entry.get("research_status") == "blocked")
                label = "开发与验证受阻" if blocked else "开发与验证"
                text = (
                    f"**{label}** {entry['trial_id']} · "
                    f"研究 {entry.get('research_status', '未知')} · "
                    f"经济 {entry.get('economic_status', '未知')}"
                )
                reason = entry.get("detail") or entry.get("issue")
                if reason:
                    text += f" · 原因 {reason}"
                st.markdown(text)
            for entry in summary.get("diagnostics", ()):
                st.caption(
                    f"诊断 {entry['trial_id']} · 运行 {entry.get('run_id') or '无'} · "
                    f"状态 {entry.get('status') or '未知'} · 结论 {entry.get('research_conclusion', '未知')} · "
                    f"经济 {entry.get('economic_status', '未知')}"
                )
            failure = summary.get("latest_failure")
            if failure:
                st.caption(
                    f"最近失败 {failure['trial_id']} · 运行 {failure.get('run_id') or '无'} · "
                    f"状态 {failure.get('status') or '未知'}"
                    + (f" · {failure['detail']}" if failure.get("detail") else "")
                )
            st.caption(f"当前目录 · 证据登记 {item['statuses']['evidence_import']} · "
                       f"执行适配 {item['statuses']['execution_adapter']}")
            _render_representative_scope(root, selected)
            if item.get("missing"):
                st.caption(f"待证项 {'、'.join(item['missing'])}")
            if item["statuses"]["execution_adapter"] == "registered":
                if st.button("配置此策略", key="strategy_configure", type="primary"):
                    # 一次性意图：回测页在创建控件前核对既有草稿，冲突时先确认。
                    st.session_state.update(
                        next_page="回测", bt_view="配置回测",
                        strategy_to_backtest={
                            "strategy_id": selected,
                            "stage": "mechanism" if selected == "universe_vw" else "formal",
                        },
                    )
                    st.rerun()
            else:
                st.info("证据可读，尚无执行适配。")
        with st.expander("当前结论、资格与原始字段"):
            st.json(header)
        st.subheader("全部试验及状态")
        trials = payload["trials"] if payload is not None else item["trials"]
        if trials:
            st.dataframe(trials, hide_index=True, key="strategy_trials")
        else:
            st.caption("暂无已登记试验。")
        if payload is not None:
            _render_pressure_comparisons(payload)
            with st.expander("完整发布内容"):
                st.json(payload)
            files = [name for name in payload["manifest"]["files"] if name.startswith(("attachments/", "runs/"))
                     and Path(name).suffix in (".json", ".md", ".py", ".ipynb", ".parquet")]
            name = st.selectbox("查看发布物中的附件或轨迹", files, index=None)
            if name:
                body = read_research_handoff_artifact(release, name)
                if name.endswith(".parquet"):
                    st.dataframe(pd.read_parquet(BytesIO(body)))
                else:
                    st.code(body.decode("utf-8"), language=None)
            st.download_button("下载同一研究 ZIP", release.read_bytes(), file_name=release.name)
        attachments = strategy_text_attachments(root, item) if release is None else {}
        if attachments:
            filename = st.selectbox("查看规则、适配与研究附件", attachments, index=None, key="strategy_attachment")
            if filename is not None:
                try:
                    st.code(attachments[filename].read_text(encoding="utf-8"), language=None)
                except (OSError, ValueError) as error:
                    st.warning(f"附件无法读取：{error}")
    else:
        st.info("没有符合筛选的策略。请展开「筛选策略」调整条件。")

    with st.expander("只读导入策略证据"):
        manifest = st.file_uploader("策略证据清单", type="json", key="strategy_manifest")
        files = st.file_uploader("清单中登记的附件", accept_multiple_files=True, key="strategy_attachments")
        if st.button("登记证据", disabled=manifest is None, key="strategy_import"):
            try:
                with tempfile.TemporaryDirectory(prefix="hetu-strategy-") as tmp:
                    source = Path(tmp)
                    path = source / "manifest.json"
                    path.write_bytes(manifest.getvalue())
                    for attachment in files:
                        name = attachment.name
                        if Path(name).name != name or name == path.name or (source / name).exists():
                            raise ValueError(f"附件名不合法或重复：{name}")
                        (source / name).write_bytes(attachment.getvalue())
                    imported = import_strategy_evidence(root, path)
            except (OSError, ValueError, TypeError) as error:
                st.error(f"证据导入受限：{error}")
            else:
                st.success(f"已登记证据：{imported['name']}。附件未执行。")
