"""Render the currently permitted projection of one factor result."""

import json
from datetime import datetime
from html import escape
from math import isfinite

import pandas as pd
import streamlit as st
from hetu_data.store import SnapshotTamperedError

from hetu_quant.factors.catalog import get_factor
from hetu_quant.factors.core import CN, MissingFact, quotation
from hetu_quant.factors.series import comparable_close_field
from hetu_quant.factors.workbench_inputs import visible_evidence
from hetu_quant.factors.workbench_selection import input_field_label
from hetu_quant.ui.factor_navigation import open_factor_evidence
from hetu_quant.ui.factor_summaries import FACTOR_EXPLANATIONS

_DATA_STATES = {"available": "可算", "partial": "部分可算", "unavailable": "缺证"}


_RATIO_UNITS = {"比例", "年化比例", "月度比例"}
_PERCENTILE_FACTORS = {
    "momentum_rank", "market_amount_percentile", "market_turnover_percentile",
    "sector_valuation_percentile", "sector_turnover_percentile", "etf_dual_momentum",
}
_SIGNAL_READINGS = {
    "sma_filter": {0: "未通过", 1: "通过"},
    "sma_cross": {-1: "向下交叉", 0: "无交叉", 1: "向上交叉"},
    "donchian_breakout": {-1: "向下突破", 0: "未突破", 1: "向上突破"},
}


_BUSINESS_GROUP_ORDER = ("行情", "市值", "股本", "公开", "实施／生效", "报告期", "判断财年")
_BUSINESS_GROUP_LABELS = {
    "行情": "实际数据日",
    "市值": "市值日期",
    "股本": "股本日期",
    "公开": "公开时点",
    "实施／生效": "事件生效日",
    "报告期": "报告期",
    "判断财年": "判断财年",
}
# 只有这些业务类型适用时，缺证才需要单独标出；无关项直接省略。
_GROUP_TABLES = {
    "行情": ("daily_bars", "index_bars"),
    "市值": ("market_cap",),
    "股本": ("shares",),
    "公开": ("events", "financial_reports"),
    "报告期": ("financial_reports",),
}
_QUOTE_FIELDS = {"close", "close_raw", "open_raw", "high_raw", "low_raw", "amount_cny", "volume_shares"}
_EVENT_PUBLIC_LABELS = {
    "buyback": "回购",
    "sale_plan": "减持",
    "actual_holding": "持股变动",
    "unlock": "解禁",
    "index_rebalance": "指数调整",
    "corporate": "公司事项",
}


def _public_time(value):
    """把公开时点写成可核对的北京时间；无法解析时按原文显示。"""
    text = str(value)
    try:
        moment = datetime.fromisoformat(text)
    except ValueError:
        return text
    if moment.tzinfo is not None:
        moment = moment.astimezone(CN)
    return moment.strftime("%Y-%m-%d %H:%M")


def _is_event(item):
    return bool(item.get("kind") or item.get("event_id"))


def _is_disclosure(item):
    period = item.get("report_period", item.get("period"))
    return isinstance(period, str) and bool(period)


def _public_basis(row):
    """公开时点对应的事件或披露类型；不是所有公开时点都能归为事项公告。"""
    labels = []
    for item in row.get("inputs") or ():
        if not isinstance(item, dict) or not _is_event(item):
            continue
        if label := _EVENT_PUBLIC_LABELS.get(item.get("kind")):
            labels.append(label)
    if labels:
        return "依据" + "、".join(dict.fromkeys(labels)) + "公告"
    if any(_is_disclosure(item) for item in row.get("inputs") or () if isinstance(item, dict)):
        return "依据财报"
    return "公开"


def _business_dates(row):
    """按行情、市值、股本、公开、实施／生效、报告期与判断财年分列该行实际采用的时点。

    只读取本期或最近可算已投影的行；覆盖边界与查询范围不是事件日，缺证不补值。
    """
    units = {group: set() for group in _BUSINESS_GROUP_ORDER}
    for item in row.get("inputs") or ():
        if not isinstance(item, dict):
            continue
        if day := item.get("date"):
            if _QUOTE_FIELDS & set(item):
                units["行情"].add(str(day))
            elif {"market_cap_cny", "market_cap"} & set(item):
                units["市值"].add(str(day))
            elif {"total_shares", "float_shares"} & set(item):
                units["股本"].add(str(day))
        for key in ("effective_date", "ex_date"):
            if item.get(key):
                units["实施／生效"].add(str(item[key]))
        period = item.get("report_period", item.get("period"))
        if isinstance(period, str) and period:
            units["报告期"].add(period)
        elif type(period) is int:
            units["判断财年"].add(str(period))
        stamp = item.get("available_at") or item.get("published_at")
        if stamp and (_is_event(item) or _is_disclosure(item)):
            units["公开"].add(_public_time(stamp))
    announcement = row.get("announcement")
    if isinstance(announcement, dict) and announcement.get("published_at"):
        units["公开"].add(_public_time(announcement["published_at"]))
    ordered = {}
    for group in _BUSINESS_GROUP_ORDER:
        values = units[group]
        if not values:
            continue
        ordered[group] = tuple(sorted(values, key=int)) if group == "判断财年" else tuple(sorted(values))
    return ordered


def _group_text(group, values):
    if group in ("公开", "报告期", "判断财年"):
        return "、".join(values)
    return _date_range(values)


def _sample_size(row, definition):
    components = row.get("components", {})
    if isinstance(components.get("eligible"), (list, tuple)):
        return len(components["eligible"])
    if definition and definition.output_shape == "截面" and type(components.get("denominator")) is int:
        return components["denominator"]
    for key in ("sample_count", "member_count", "observations", "sample_codes"):
        value = components.get(key)
        if type(value) is int:
            return value
        if isinstance(value, (list, tuple)):
            return len(value)
    if definition and definition.factor_id == "traded_amount":
        return components.get("count")
    return None


def _date_range(values):
    return "未知" if not values else min(values) if len(values) == 1 else f"{min(values)} 至 {max(values)}"


_HISTORY_SERIES = {
    "market_amount_percentile": ("历史成交额", "人民币元"),
    "market_turnover_percentile": ("历史换手率", "比例"),
    "sector_turnover_percentile": ("历史换手率", "比例"),
    "sector_valuation_percentile": ("历史估值", "倍"),
}


def _render_series(result):
    factor_id = result.get("factor_id")
    measurement, unit = _HISTORY_SERIES.get(factor_id, ("z", "标准分"))
    points = []
    for row in result["rows"]:
        components = row["components"]
        if factor_id in _HISTORY_SERIES:
            dates = components.get("dates")
            values = components.get("values")
            if dates is None:
                dates = [entry["date"] for entry in components.get("coverage", ()) if "date" in entry]
                values = components.get("history")
            series = list(zip(dates, values, strict=True)) if values is not None and len(dates) == len(values) else []
        else:
            series = [(point["date"], point["z"]) for point in components.get("scores", ())
                      if isinstance(point, dict) and "date" in point and "z" in point]
        points.extend({"date": day, measurement: value, "对象": str(row["subject"]), "单位": unit}
                      for day, value in series)
    if points:
        table = pd.DataFrame(points)
        st.caption(f"已计算的日期序列 · {measurement if measurement != 'z' else unit}（{unit}）")
        st.line_chart(table, x="date", y=measurement, color="对象")
        st.dataframe(
            table, hide_index=True,
            column_config={measurement: st.column_config.NumberColumn(format="percent")} if unit == "比例" else None,
        )


def _price_anchors(row):
    components = row["components"]
    subject = components.get("price_subject", row["subject"])
    quotes = {}
    for quote in row["inputs"]:
        value = quote.get("close")
        day = quote.get("date")
        if day and quote.get("code") == subject and type(value) in (int, float) and isfinite(value):
            quotes[day] = quote
    start, end = quotes.get(components.get("anchor")), quotes.get(components.get("end"))
    if start is None or end is None:
        return
    return start, end


def _price_anchor_gap(row):
    """按实际取价标的回读起点与终点的原报价；不可读时指出缺哪一天。"""
    components = row["components"]
    subject = components.get("price_subject", row["subject"])
    readable = {
        str(quote.get("date")) for quote in row["inputs"]
        if quote.get("code") == subject and type(quote.get("close")) in (int, float)
    }
    missing = [
        str(day) for day in (components.get("anchor"), components.get("end"))
        if day is not None and str(day) not in readable
    ]
    return f"缺 {'、'.join(missing)} 的原报价" if missing else ""


def _price_kind_and_unit(quote):
    try:
        unit = quotation(quote, comparable_close_field(quote), "unit")
    except MissingFact:
        unit = None
    proxy = (quote.get("sector_proxy") or {}).get("kind")
    if quote.get("quote_table") == "index_bars" or proxy in ("index", "weighted") or unit in ("点", "指数点", "点位"):
        return "可比指数点位", unit or "点"
    if proxy == "etf" or (isinstance(unit, str) and unit.endswith(("/股", "／股", "/份", "／份"))):
        return "可比收盘价", unit
    return "可比报价", unit


def _render_price_anchors(result, suffix):
    with st.container(key=f"factor_price_anchors{suffix}"):
        st.markdown("**实际取价**")
        for row in result["rows"]:
            if len(result["rows"]) > 1 or "price_subject" in row["components"]:
                price_subject = row["components"].get("price_subject", row["subject"])
                st.caption(f"观察对象 {row['subject']} · 取价标的 {price_subject}")
            anchors = _price_anchors(row)
            if anchors is None:
                gap = _price_anchor_gap(row)
                st.caption("取价明细缺证或当前不可见。" + (f"{gap}。" if gap else ""))
                continue
            start, end = anchors
            start_kind, start_unit = _price_kind_and_unit(start)
            end_kind, end_unit = _price_kind_and_unit(end)
            title = start_kind if start_kind == end_kind else "可比报价"
            normalized = row["components"].get("normalized_close") or {}
            start_price = str(normalized.get("start", start["close"])).removesuffix(".0")
            end_price = str(normalized.get("end", end["close"])).removesuffix(".0")
            st.table(
                pd.DataFrame([("起点", start["date"], start_price), ("终点", end["date"], end_price)],
                             columns=["用途", "数据日期", title]),
                border="horizontal", hide_index=True,
            )
            unit = normalized.get("unit") or (start_unit if start_unit and start_unit == end_unit else "待证")
            st.caption(f"{end_price} ÷ {start_price} − 1 = {row['value'] * 100:.8g}% · 取价单位 {unit}")
            if normalized:
                for quote, original_unit, label, price in ((start, start_unit, "start", start_price),
                                                           (end, end_unit, "end", end_price)):
                    if (quote["close"], original_unit) != (normalized[label], unit):
                        original = str(quote["close"]).removesuffix(".0")
                        st.caption(f"{quote['date']} · {original} {original_unit} = {price} {unit}")


def _input_button(row, attempt_id, suffix, *, primary=False, part="current"):
    index = row["row_index"]
    label = "查看本次计算依据" if primary else f"查看 {row['subject']} 的输入"
    key = f"factor_evidence_row_{index}{suffix}"
    st.button(
        label,
        key=key,
        type="tertiary" if primary else "secondary",
        on_click=open_factor_evidence,
        args=(attempt_id,),
        kwargs={"row_index": index, "part": part, "trigger": key, "trigger_text": label},
    )


_ANNOUNCEMENT_FIELD_LABELS = {"paid": "实付金额"}


def _render_announcement(result):
    """在预案行旁展示公告时间、获准出处、实付说明与覆盖期间。"""
    for row in result["rows"]:
        announcement = row.get("announcement")
        if not isinstance(announcement, dict):
            continue
        origin = announcement.get("source_ref") or announcement.get("announcement_ref") or "出处待证"
        published = announcement.get("published_at")
        if published:
            st.caption(f"公告时间 {published} · 获准出处 {origin}")
        else:
            st.caption(f"公告时间待证 · 获准出处 {origin}")
        for field, status in (announcement.get("fields") or {}).items():
            label = _ANNOUNCEMENT_FIELD_LABELS.get(field, field)
            reasons = "；".join(item["reason"] for item in status.get("reasons") or ())
            st.caption(f"{label} · {status['text']}" + (f"（{reasons}）" if reasons else ""))
        coverage = announcement.get("coverage") or {}
        if coverage.get("intervals"):
            periods = "、".join(f"{item['start']} 至 {item['end']}" for item in coverage["intervals"])
            st.caption(f"覆盖期间 {periods}")
        if coverage.get("status") != "known":
            uncovered = "、".join(
                f"{item.get('from') or '起点'} 至 {item.get('to') or '终点'}"
                for item in coverage.get("uncovered") or ()
            )
            st.caption(
                (coverage.get("reason") or "资料覆盖范围未知") + (f"（其余范围 {uncovered} 未知）" if uncovered else "")
            )


def _state_label(result, single):
    label = _DATA_STATES.get(result.get("status"), str(result.get("status") or "未知"))
    reasons = " ".join(str(gap.get("reason") or "") for gap in result.get("gaps") or ())
    if "受限" in reasons or "未获准" in reasons:
        label = f"{label} · 受限"
    value = single.get("value") if single is not None else None
    if (
        type(value) in (int, float) and value == 0
        and result.get("status") == "available" and not result.get("gaps")
    ):
        label = f"{label} · 真实零"
    return label


def _display_unit(factor_id, row):
    if factor_id in _PERCENTILE_FACTORS:
        return "分位（0–100）"
    if factor_id == "index_rebalance_change":
        return "类别" if isinstance(row["value"], str) else "百分点"
    return str(row.get("unit") or "待证")


def _display_reading(factor_id, row):
    value, unit = row["value"], row["unit"]
    if isinstance(value, str):
        return value
    if isinstance(value, bool):
        return "是" if value else "否"
    if isinstance(value, dict):
        if not value:
            return "可核对样本中无收盘涨停"
        return " · ".join(f"连续涨停 {days} 天，{value[days]} 家" for days in sorted(value, key=int))
    if signal := _SIGNAL_READINGS.get(factor_id, {}).get(value):
        return f"{signal}（{value:g}）"
    if unit in _RATIO_UNITS:
        sign = "+" if factor_id == "price_momentum" and value > 0 else ""
        return f"{sign}{value * 100:.8g}%"
    if factor_id == "index_rebalance_change":
        return f"{value * 100:.8g} 个百分点"
    return f"{value:,.8g} {_display_unit(factor_id, row)}"


def _render_context(result, single):
    rows = [single] if single is not None else list(result.get("rows") or ())
    if not rows:
        return
    definition = get_factor(result["factor_id"]) if result.get("factor_id") else None
    fields = definition.fields if definition is not None else {}
    subjects = [str(row.get("subject")) for row in rows]
    units = {_display_unit(result.get("factor_id"), row) for row in rows}
    unit = "、".join(sorted(units)) if units else "待证"
    prefix = ""
    if single is None:
        label = "、".join(subjects[:3]) + (f" 等 {len(subjects)} 个对象" if len(subjects) > 3 else "")
        prefix = f"对象 {label} · "
    # 观察日单列；实际采用的资料按业务类型分行，不取全组最大日期，也不回填观察日。
    st.caption(f"{prefix}观察日 {result['trade_date']} · 单位 {unit}")
    dated = [(row, _business_dates(row)) for row in rows]
    for group in _BUSINESS_GROUP_ORDER:
        entries = {}
        for row, dates in dated:
            values = dates.get(group)
            if not values:
                continue
            text = _group_text(group, values)
            basis = _public_basis(row) if group == "公开" else ""
            entries.setdefault((text, basis), []).append(str(row["subject"]))
        for (text, basis), names in entries.items():
            label = f"{basis} · {_BUSINESS_GROUP_LABELS[group]}" if basis else _BUSINESS_GROUP_LABELS[group]
            suffix = f"（{'、'.join(dict.fromkeys(names))}）" if single is None and len(rows) > 1 else ""
            st.caption(f"{label} {text}{suffix}")
        tables = _GROUP_TABLES.get(group)
        if group in _GROUP_TABLES and tables and set(fields) & set(tables):
            missing = [
                name for (row, dates), name in zip(dated, subjects, strict=True) if not dates.get(group)
            ]
            if missing:
                suffix = f"（{'、'.join(dict.fromkeys(missing))}）" if len(rows) > 1 else ""
                st.caption(f"{_BUSINESS_GROUP_LABELS[group]} 待证{suffix}")


def _reading_explanation(result, single):
    factor_id = result.get("factor_id")
    _, meaning = FACTOR_EXPLANATIONS.get(factor_id, ("", ""))
    if single is None:
        return meaning
    value = single["value"]
    if factor_id == "up_amount_share" and (observations := single["components"].get("observations")):
        percentage = value * 100
        amount = f"{percentage:.4g}"
        share = "约有" if percentage != float(amount) else "有"
        return (
            f"这 {len(observations)} 个交易日内，每成交 100 元，{share} {amount} 元发生在收盘上涨的日子。"
            "平盘日计入总成交额。日线成交额只能说明成交分布，无法据此判断净买入。"
        )
    if factor_id == "price_momentum":
        if value == 0:
            return "本次取价区间的起点和终点价格相同。"
        direction = "上涨" if value > 0 else "下跌"
        return f"价格在本次取价区间{direction} {abs(value) * 100:.8g}%。"
    if factor_id == "sma_filter":
        close, mean = (single["components"].get(key) for key in ("close", "mean"))
        if all(type(price) in (int, float) and isfinite(price) for price in (close, mean)):
            direction = "高于" if value == 1 else "未高于"
            window = result["parameters"]["window"]
            return f"本次可比收盘价 {close:.8g} {direction} {window} 日均线 {mean:.8g}。"
    if factor_id == "earnings_yield":
        return f"按本次采用的报告口径，每 100 元总市值对应 {value * 100:.8g} 元扣非净利润。"
    return meaning


def _render_reading_context(result):
    rows, factor_id = result["rows"], result.get("factor_id")
    if factor_id == "momentum_rank":
        components = rows[0]["components"]
        if type(count := components.get("denominator")) is int:
            scope = "按所选完整原池比较。" if components.get("scope") == "完整原池" else "只比较本次可核对的对象。"
            st.caption(f"本次有 {count} 个对象参与比较。{scope}")
    elif factor_id == "etf_dual_momentum" and len(rows) == 1:
        if type(passed := rows[0]["components"].get("passed")) is bool:
            st.caption(f"本次趋势条件{'通过' if passed else '未通过'}。")


def _render_gap_overview(gaps, has_readings):
    if not gaps:
        return
    st.markdown("**部分对象或资料缺证**" if has_readings else "**本次没有读数**")
    notices = {}
    for gap in gaps:
        subject, period, field = (gap.get(key) for key in ("subject", "period", "field"))
        if isinstance(subject, (tuple, list)):
            subject = "、".join(map(str, subject))
        if isinstance(period, (tuple, list)):
            period = " 至 ".join(dict.fromkeys(map(str, period[:1] + period[-1:])))
        key = field.rsplit(".", 1)[-1] if isinstance(field, str) else None
        label = input_field_label(key)
        reason = gap.get("reason") or "当前资料不足。"
        context = (subject, period, label if label != key else None, reason)
        notices[" · ".join(str(part) for part in context if part)] = None
    for notice in list(notices)[:2]:
        st.caption(notice)
    if len(notices) > 2:
        st.caption(f"其余 {len(notices) - 2} 项见下方缺口明细。")


def _amount_label(value):
    if not isinstance(value, (int, float)) or not isfinite(value):
        return None
    if abs(value) >= 1e8:
        return f"{value / 1e8:g} 亿元"
    if abs(value) >= 1e4:
        return f"{value / 1e4:g} 万元"
    return f"{value:g} 元"


def _render_composition(result, single, suffix):
    """占比类读数先给分子、分母与对应窗口，再给证据入口。"""
    if single is None or result.get("factor_id") != "up_amount_share":
        return
    components = single.get("components") or {}
    observations = components.get("observations") or []
    numerator, denominator = components.get("up_amount"), components.get("total_amount")
    if (
        not observations
        or not isinstance(numerator, (int, float))
        or not isinstance(denominator, (int, float))
        or not denominator
    ):
        return
    up, total = _amount_label(numerator), _amount_label(denominator)
    with st.container(key=f"factor_result_composition{suffix}"):
        st.markdown("**本次计算的分子与分母**")
        st.caption(
            f"实际计入成交额 {observations[0].get('date')} 至 {observations[-1].get('date')} · "
            f"{len(observations)} 个交易日"
        )
        st.caption(f"上涨日成交额 {up}（{numerator:,.0f} 元）")
        st.caption(f"全部成交额 {total}（{denominator:,.0f} 元）")
        upper = f"{numerator:,.2f}".removesuffix(".00")
        lower = f"{denominator:,.2f}".removesuffix(".00")
        st.caption(f"{upper} 元 ÷ {lower} 元 ≈ {single['value'] * 100:.8g}%")
        previous = observations[0].get("previous_close")
        inputs = single.get("inputs") or ()
        if inputs and (prior_day := inputs[0].get("date")) and isinstance(previous, (int, float)):
            st.caption(
                f"{prior_day} 的可比收盘价 {previous:.10g} 仅作首个涨跌比较的基准，"
                f"成交额统计从 {observations[0].get('date')} 开始。"
            )


def _render_evidence_actions(result, single, attempt_id, suffix, key_suffix, part):
    momentum = result.get("factor_id") == "price_momentum"
    if single is None or not (momentum or attempt_id):
        return
    with st.container(key=f"factor_result_actions{suffix}", horizontal=True, vertical_alignment="center"):
        if momentum:
            parameters = result["parameters"]
            months = parameters.get("months")
            duration = f"{months} 个自然月" if months else f"{parameters['window']} 个交易日"
            st.caption(f"{duration} · 跳期 {parameters.get('skip', 0)}")
        if attempt_id:
            _input_button(single, attempt_id, key_suffix, primary=True, part=part)


def _render_summary(result, single, suffix):
    status = _state_label(result, single)
    with st.container(key=f"factor_result_summary{suffix}"):
        if single is None:
            st.subheader(f"选定输入状态 · {status}")
        else:
            reading = _display_reading(result.get("factor_id"), single)
            st.html(f"""
                <div class="factor-result-header"><strong>试算结果</strong>
                  <span class="factor-result-status">{status}</span>
                </div>
                <div class="factor-result-reading">
                  <span class="factor-result-value">{escape(reading)}</span>
                  <span class="factor-result-subject">对象 {escape(str(single['subject']))}</span>
                </div>
            """)
        if result.get("rows"):
            if reading_explanation := _reading_explanation(result, single):
                st.markdown(f"**怎么读**　{reading_explanation}")
            _render_reading_context(result)
        if requested := result.get("requested_trade_date"):
            st.caption(
                f"请求日 {requested} · 实际计算日 {result['trade_date']} · 已向前采用最近有据的交易日"
            )
        _render_gap_overview(result.get("gaps") or (), bool(result.get("rows")))
        _render_context(result, single)
        source = result["source"]
        momentum = result.get("factor_id") == "price_momentum"
        if source.get("archive_replay"):
            cutoff = result["cutoff"].astimezone(CN)
            st.caption(
                f"本地档案复算 · 观察日 {result['trade_date']} · 信息截止 {cutoff:%Y-%m-%d %H:%M:%S}（北京时间）"
            )
        elif single is not None and momentum:
            name = "教学样例" if source["nature"] == "离线合成教学" else f"{source['nature']} · {source['id']}"
            cutoff = result["cutoff"].astimezone(CN)
            st.caption(f"{name} · 观察日 {result['trade_date']} · 截止 {cutoff:%H:%M}（北京时间）")
        else:
            request_label = "" if requested else f"请求日 {result['trade_date']}　"
            st.caption(
                f"{request_label}信息截止 {result['cutoff']}　{source['nature']} · {source['id']}"
            )


def render_result(result, attempt_id=None, *, archive=False, part="current"):
    # 尝试、当前／归档视图与本期／参考分别区分组件键。
    part_key = "" if part == "current" else f"_{part}"
    key_suffix = (f"_{attempt_id}" if archive else "") + part_key
    suffix = key_suffix if attempt_id else "_receipt"
    factor_id = result.get("factor_id")
    definition = get_factor(factor_id) if factor_id else None
    single = None
    if definition and definition.output_shape != "截面" and len(result["rows"]) == 1:
        row = result["rows"][0]
        value = row["value"]
        if (
            (type(value) in (int, float) and isfinite(value))
            or isinstance(value, (bool, str))
            or (definition.output_shape == "分布" and isinstance(value, dict))
        ):
            single = row
    _render_summary(result, single, suffix)
    if result.get("factor_id") == "price_momentum" and result["rows"]:
        _render_price_anchors(result, suffix)
    _render_composition(result, single, suffix)
    _render_evidence_actions(result, single, attempt_id, suffix, key_suffix, part)
    _render_announcement(result)
    if single is None:
        st.json(dict(subjects=result["subjects"], parameters=result["parameters"], source=result["source"]),
                expanded=False)
    if result["rows"]:
        rows = []
        for row in result["rows"]:
            value = row["value"]
            if isinstance(value, bool):
                value = "是" if value else "否"
            elif factor_id == "index_rebalance_change" and type(value) in (int, float):
                value *= 100  # 权重差在主卡和明细统一显示为百分点，原小数仍可在依据中核对。
            elif factor_id == "limit_streak_distribution" and isinstance(value, dict):
                value = _display_reading(factor_id, row)
            elif isinstance(value, (dict, list)):
                value = json.dumps(value, ensure_ascii=False)
            business = _business_dates(row)
            parts = row.get("components", {})
            records = {
                "对象": " / ".join(row["subject"]) if isinstance(row["subject"], tuple) else row["subject"],
                "读数": value,
                "单位": _display_unit(factor_id, row),
            }
            if factor_id == "etf_dual_momentum" and type(passed := parts.get("passed")) is bool:
                records["趋势条件"] = "通过" if passed else "未通过"
            for group in _BUSINESS_GROUP_ORDER:
                if values := business.get(group):
                    records[_BUSINESS_GROUP_LABELS[group]] = _group_text(group, values)
            records.update(
                {
                    "有效样本": _sample_size(row, definition),
                    "命中数": len(parts["matches"]) if isinstance(parts.get("matches"), (list, tuple)) else None,
                }
            )
            rows.append(records)
        table = pd.DataFrame(rows)
        ratio = all(row["unit"] in _RATIO_UNITS for row in result["rows"])
        numeric = all(value is None or type(value) in (int, float) for value in table["读数"])
        if not numeric:
            table["读数"] = table["读数"].map(lambda value: "未知" if value is None else str(value))
        details = st.expander("结果明细") if single is not None else st.container()
        details.dataframe(
            table,
            hide_index=True,
            column_config={"读数": st.column_config.NumberColumn(format="percent")} if ratio and numeric else None,
        )
        if single is not None:
            details.json(dict(subjects=result["subjects"], parameters=result["parameters"], source=result["source"]),
                         expanded=False)
        if any(row["有效样本"] is None for row in rows):
            details.caption("未给出有效样本数的输出，样本数待证。")
        summaries = []
        for row in result["rows"]:
            for field, value in row["components"].items():
                if isinstance(value, (str, bool, int, float)) or value is None:
                    summaries.append(
                        {
                            "对象": str(row["subject"]),
                            "中间量／分量": field,
                            "值": str(value) if value is not None else "未知",
                        }
                    )
        if summaries:
            with st.expander("主要中间量与分量"):
                st.dataframe(pd.DataFrame(summaries), hide_index=True)
        with st.expander("复算中间量、原始输入与出处"):
            st.json(result["rows"], expanded=False)
            if attempt_id and single is None:
                for row in result["rows"]:
                    _input_button(row, attempt_id, key_suffix, part=part)
    _render_series(result)
    if result["gaps"]:
        st.dataframe(
            pd.DataFrame(
                [{field: value for field, value in gap.items() if field != "evidence"} for gap in result["gaps"]]
            ),
            hide_index=True,
        )
        if any(gap.get("evidence") for gap in result["gaps"]):
            with st.expander("缺口与冲突原件"):
                st.json([{k: v for k, v in gap.items() if k != "gap_index"} for gap in result["gaps"]], expanded=False)
        if attempt_id:
            for gap in result["gaps"]:
                if (index := gap.get("gap_index")) is not None:
                    field = (gap.get("field") or "所需资料").rsplit(".", 1)[-1]
                    label = f"查看缺口 · {input_field_label(field)}"
                    st.button(
                        label,
                        key=f"factor_evidence_gap_{index}{key_suffix}",
                        on_click=open_factor_evidence,
                        args=(attempt_id,),
                        kwargs={
                            "gap_index": index, "part": part,
                            "trigger": f"factor_evidence_gap_{index}{key_suffix}",
                            "trigger_text": label,
                        },
                    )


def render_attempt(store, attempt, *, archive=False):
    effective = attempt.trial.for_result(attempt.result)
    try:
        projected = visible_evidence(store, effective, attempt.result)
    except SnapshotTamperedError:
        st.warning("本次试算的固定发布与原记录不一致，已暂停展示。请恢复原件后刷新，或更换数据版本。")
        return
    except (ValueError, OSError):
        st.warning("当前无法核对这次试算的来源或许可。")
        return
    if effective.trade_date != attempt.trial.trade_date:
        projected["requested_trade_date"] = attempt.trial.trade_date
    render_result(projected, attempt.id, archive=archive)
    if attempt.reference is not None:
        reference_trial, reference_result = attempt.reference
        try:
            projected_reference = visible_evidence(store, reference_trial, reference_result)
        except (ValueError, OSError, SnapshotTamperedError):
            st.warning("当前无法核对最近可算的来源或许可。")
        else:
            st.caption(f"最近可算 · 请求日 {reference_trial.trade_date} · 信息截止 {reference_trial.cutoff}")
            render_result(projected_reference, attempt.id, archive=archive, part="reference")
    elif attempt.reference_note:
        st.caption(attempt.reference_note)
    st.caption(
        f"因子定义 {attempt.trial.factor_id} v{attempt.trial.definition_version} · 计算完成 {attempt.finished_at}"
    )
