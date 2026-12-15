"""Render the four required sections from the structured grading result."""

from __future__ import annotations

import json
from datetime import date, datetime
from html import escape
from typing import Any

from grading_workflow import GRADE_ORDER

REPORT_TITLE = "## 事故定级报告（智能体计算结果，供参考，最终以评审裁定为准）"
GRADE_SECTION = "### 一、总的事故定级"
IMPACT_SECTION = "### 二、事故的影响"
REVIEW_SECTION = "### 三、待人工确认内容"
BASIS_SECTION = "### 四、计算依据"
REPORT_SECTIONS = (GRADE_SECTION, IMPACT_SECTION, REVIEW_SECTION, BASIS_SECTION)
IMPACT_FIELDS = (
    "受影响业务方：", "影响指标量级：", "故障时段：", "故障时长：",
    "事故时段影响指标下跌比例：", "事故时段影响指标量占基线日总量比例：",
    "不可用时长扣除：", "定级标准：", "故障数据源：",
)
BASIS_FIELDS = ("核算对象：", "基线选择：", "故障开始：", "故障结束：", "故障数据源：")
DIRECT_CATEGORIES = {
    "data": "数据故障", "financial_loss": "资损故障",
    "monitoring_alert": "监控报警异常", "core_function": "核心功能故障",
}
REVIEW_PREFIX = '<strong style="color: #C00000;">'
END_BASIS_LABELS = {"mitigation_time": "止损动作", "curve_valley": "回升转折点"}
BASELINE_OFFSETS = {1: "前一天", 7: "前一周", 14: "前两周", 21: "前三周"}


def _deduction(metric: dict[str, Any]) -> str:
    l0s = metric.get("l0s") or {}
    reason = l0s.get("reason") or "定级因素或责任属性未确认"
    if l0s.get("status") == "not_applicable":
        return f"0 分钟，计算公式：不适用（{reason}）"
    if l0s.get("status") == "computed" and l0s.get("minutes") is not None:
        return (f"{float(l0s['minutes']):.2f} 分钟，计算公式：{l0s['formula']}"
                f"（T={metric['duration_minutes']}，r={metric['drop_ratio']}）")
    return f"待定，计算公式：待定（{reason}）"


def _format_time(value: Any) -> str:
    if not value:
        return "待定"
    return datetime.fromisoformat(str(value)).strftime("%Y-%m-%d %H:%M:%S")


def _link(label: str, url: str | None) -> str:
    if not url:
        return label
    target = f"<{url}>" if any(char.isspace() or char in "()" for char in url) else url
    return f"[{label}]({target})"


def _percentage(value: Any) -> str:
    return f"{float(value):.2%}" if value is not None else "待定"


def _business_grade(result: dict[str, Any]) -> str | None:
    return result.get("final_grade") or result.get("highest_core_grade") or min(
        (item["core_grade"] for item in result.get("metrics", []) if item.get("core_grade") in GRADE_ORDER),
        key=GRADE_ORDER.__getitem__,
        default=None,
    )


def _metric_source(
    result: dict[str, Any], metric: dict[str, Any], evidence: list[dict[str, Any]],
) -> tuple[str, str, str, dict[str, Any]]:
    metric_id = metric.get("metric_id")
    policy = metric.get("policy_evaluation") or {}
    standard_url = policy.get("standard_url")
    matches = [item for item in evidence if metric_id and item.get("metric") == metric_id]
    value_field = metric.get("value_field")
    source = next((item for item in matches if value_field and item.get("value_field") == value_field),
                  matches[0] if matches else {})
    if not source and standard_url:
        source = next((item for item in evidence if item.get("standard_url") == standard_url and not item.get("metric")), {})
    standard_url = standard_url or source.get("standard_url")
    title = (source.get("standard") or {}).get("title")
    standard = _link(title or "定级标准", standard_url) if standard_url or title else "未取得"
    dashboard_url = source.get("dashboard_url")
    metric_label = _link(metric.get("metric_name") or "未取得", dashboard_url)
    data_source = _link("监控大盘", dashboard_url) if dashboard_url else "未取得可用监控大盘"
    evidence_index = metric.get("evidence_index") or 0
    evidence_metrics = result.get("evidence_metrics") or []
    if result.get("evidence_file") and 0 < evidence_index <= len(evidence_metrics):
        summary = evidence_metrics[evidence_index - 1]
        start, end = (_format_time(summary.get(key)) for key in ("window_start", "window_end"))
        data_source += f"；[分钟证据 Excel](<{result['evidence_file']}>)（第 {evidence_index} 个指标，{start}—{end}）"
    elif dashboard_url:
        data_source += "；分钟证据 Excel 未生成"
    if source.get("error"):
        data_source += f"；{source['error']}"
    return metric_label, standard, data_source, source


def _impact_lines(
    business: str, metric: str, grade: str | None, amount: str, period: str, duration: Any,
    drop: str, baseline_date: str, daily: str, deduction: str, standard: str, source: str,
) -> list[str]:
    return [
        f"受影响业务方：{business}，影响指标：{metric}，定级：{grade or '待定'}",
        f"影响指标量级：{amount}",
        f"故障时段：{period}",
        f"故障时长：{f'{duration} 分钟' if duration is not None else '待定'}",
        f"事故时段影响指标下跌比例：{drop}，同比日期：{baseline_date}",
        f"事故时段影响指标量占基线日总量比例：{daily}",
        f"不可用时长扣除：{deduction}",
        f"定级标准：{standard}",
        f"故障数据源：{source}",
    ]


def _baseline_basis(baseline: dict[str, Any]) -> str:
    selected_date = baseline.get("selected_date")
    if not selected_date:
        return "待定"
    reference_date = baseline.get("reference_date")

    def describe(candidate_date: str) -> str:
        if not reference_date or baseline.get("selection_mode") == "fixed":
            return candidate_date
        offset = (date.fromisoformat(reference_date) - date.fromisoformat(candidate_date)).days
        name = BASELINE_OFFSETS.get(offset)
        return f"{candidate_date}（{name}，T−{offset} 天）" if name else candidate_date

    if baseline.get("selection_mode") == "fixed":
        reason = "用户指定"
    elif baseline.get("selection_stage") == "expanded":
        threshold = baseline.get("close_error_threshold")
        gate = f"误差 ≤{float(threshold):.0%}" if threshold is not None else "贴合条件"
        reason = f"前一天和前一周均未达到{gate}，加入前两周、前三周后选误差最小的一天"
    else:
        reason = "选同分钟曲线误差最小的候选"
    candidates = []
    for item in baseline.get("candidates", []):
        candidate = describe(item["date"])
        deviation = item.get("four_hour_curve_deviation")
        if deviation is None:
            candidates.append(f"{candidate} 不可用（{item.get('error', '数据不完整')}）")
            continue
        points = item.get("curve_comparison_window") or {}
        counts = f"（同分钟配对 {points['minute_points']}/{points['expected_minute_points']}）" if points.get("expected_minute_points") else ""
        candidates.append(f"{candidate} 误差 {_percentage(deviation)}{counts}")
    comparison = f"。候选比较：{'；'.join(candidates)}" if candidates else ""
    return f"{describe(selected_date)}。{reason}{comparison}"


def _review_messages(metric: dict[str, Any]) -> list[str]:
    messages = list(metric.get("review_items") or [])
    window = metric.get("fault_window") or {}
    start = window.get("start")
    end = window.get("fault_end") or window.get("recovery_time")
    if start and window.get("start_status") == "provisional" and not any("故障开始时间" in item for item in messages):
        basis = window.get("start_basis") or "监控曲线开始低于同期基线"
        messages.append(f"故障开始时间是否为 {_format_time(start)}？本次暂按该点计算。依据：{basis.rstrip('。')}。")
    baseline = metric.get("baseline") or {}
    deviation = (baseline.get("selected") or {}).get("four_hour_curve_deviation")
    threshold = baseline.get("close_error_threshold")
    if baseline.get("selection_stage") == "expanded" and deviation is not None and threshold is not None and float(deviation) > float(threshold):
        messages.append(
            f"所选基线 {baseline['selected_date']} 的曲线误差为 {_percentage(deviation)}，"
            f"超过 {_percentage(threshold)}，请确认该日是否可作为同比基线。"
        )
    recovery = metric.get("recovery") or {}
    if end and (
        window.get("end_status") == "provisional" or recovery.get("status") == "provisional"
    ) and not any("故障结束时间" in item for item in messages):
        basis = window.get("end_reason") or "监控曲线在该处转为持续上涨"
        messages.append(f"故障结束时间是否为 {_format_time(end)}？本次暂按该点计算。依据：{basis.rstrip('。')}。")
    elif recovery.get("status") == "needs_attribution":
        valleys = "、".join(_format_time(item["valley_time"]) for item in recovery.get("phases", []))
        messages.append(f"回升后再次下跌，请确认是否由故障尚未恢复引起，并在候选谷底 {valleys} 中确认定级终点。")
    elif recovery.get("status") == "unconfirmed" and not any("故障结束时间" in item for item in messages):
        messages.append("故障结束时间：观察窗口内未找到有持续上涨证据的转折点，请确认指标从持续下跌转为回升的分钟。")
    return messages


def _metric_calculation(
    metric: dict[str, Any], business: str, source: str, evidence: dict[str, Any],
) -> list[str]:
    window = metric.get("fault_window") or {}
    baseline = metric.get("baseline") or {}
    recovery = metric.get("recovery") or {}
    name = metric.get("metric_name") or "未取得"
    start = _format_time(window.get("start"))
    reference = window.get("reference_time")
    reference_note = f"（参考时间 {_format_time(reference)}）" if reference else ""
    end = _format_time(window.get("recovery_time") or window.get("fault_end"))
    end_basis = END_BASIS_LABELS.get(window.get("end_basis"))
    end_note = f"（依据：{end_basis}）" if end_basis else ""
    lines = [
        f"核算对象：{business} · {name}",
        f"基线选择：{_baseline_basis(baseline)}",
        f"故障开始：{start}{reference_note}",
        f"故障结束：{end}{end_note}",
        f"故障数据源：{source}",
    ]
    if metric.get("metric_id"):
        fields = [f"监控指标 ID {metric['metric_id']}"]
        if evidence.get("value_field"):
            fields.append(f"取数字段 {evidence['value_field']}")
        if "dimensions" in evidence:
            fields.append(f"过滤维度 {json.dumps(evidence['dimensions'], ensure_ascii=False, sort_keys=True)}")
        lines.append(f"取数依据：{'；'.join(fields)}。")
    for point in evidence.get("verified_metric_values", []):
        role = "事故当天" if point["role"] == "actual" else "同比"
        original = point["original_value"]
        monitor_value = "缺失" if original is None else original
        field = f"监控字段 {point['field']} " if point.get("field") else "监控"
        lines.append(
            f"用户核验分钟值：{_format_time(point['time'])}（{role}），"
            f"采用 {point['value']}，{field}原返回 {monitor_value}。"
        )
    for comparison in evidence.get("verified_comparison", []):
        lines.append(
            f"单分钟同比：事故当天 {_format_time(comparison['actual_time'])} 实际 {comparison['actual']}，"
            f"同比 {_format_time(comparison['baseline_time'])} 基线 {comparison['baseline']}，"
            f"影响 {comparison['impact_units']}，下跌 {_percentage(comparison['drop_ratio'])}。"
        )
    if window.get("first_affected_minute"):
        lines.append(f"首个明确受损分钟：{_format_time(window['first_affected_minute'])}。")
    if window.get("start_evidence"):
        points = "；".join(
            f"{_format_time(point['time'])} {point['value']} / {point['baseline_value']}"
            for point in window["start_evidence"]
        )
        lines.append(f"起点依据（实际值 / 同期基线）：{points}。")
    if window.get("start_basis"):
        lines.append(f"起点采用理由：{window['start_basis'].rstrip('。')}。")
    if window.get("end_reason"):
        lines.append(f"终点采用理由：{window['end_reason'].rstrip('。')}。")
    if window.get("mitigation_time"):
        lines.append(f"止损动作时间：{_format_time(window['mitigation_time'])}。")
    for index, phase in enumerate(recovery.get("phases", []), 1):
        valley = _format_time(phase["valley_time"])
        recovery_start = _format_time(phase.get("candidate_time"))
        phase_detail = (
            f"候选谷底 {index} {valley}（{phase['valley_value']} / {phase['valley_baseline_value']}）"
            f"，转折后首个上涨分钟 {recovery_start}"
        )
        if phase.get("decline_confirmation"):
            start_point, end_point = phase["start"], phase["decline_confirmation"]
            beginning = _format_time(start_point["time"])
            ending = _format_time(end_point["time"])
            phase_detail += (
                f"，再次下跌 {beginning}（{start_point['value']} / {start_point['baseline_value']}）"
                f"—{ending}（{end_point['value']} / {end_point['baseline_value']}）"
            )
        previous = phase.get("previous_valley")
        if phase.get("turning_point_basis") == "deeper_minute_dip" and previous:
            previous_ratio = float(previous["value"]) / float(previous["baseline_value"])
            current_ratio = float(phase["valley_value"]) / float(phase["valley_baseline_value"])
            phase_detail += (
                f"，较前一转折 {_format_time(previous['time'])} 的同期比 {_percentage(previous_ratio)}"
                f"继续降至 {_percentage(current_ratio)}，随后回升"
            )
        lowest = phase.get("lowest_point") or {}
        if lowest.get("time") and lowest["time"] != phase["valley_time"]:
            phase_detail += f"，首次最低点 {_format_time(lowest['time'])} 后未持续回升"
        lines.append(f"曲线依据（实际值 / 同期基线）：{phase_detail}。")
    if window.get("full_recovery"):
        lines.append(f"完全恢复：{_format_time(window['full_recovery'])}。")
    if "actual_total" in baseline:
        lines.append(
            f"计算依据：实际 A={baseline['actual_total']}；同比 B={baseline['baseline_total']}；"
            f"影响 I={baseline['impact_units']}；基线日总量 C={baseline['daily_total']}。"
            f"下跌比例=(B−A)/B，累计占比=I/C，取数字段 {metric.get('value_field', '待定')}。"
        )
        if window.get("window_start_inclusive") is False or window.get("first_affected_minute"):
            lines.append("故障时长按结束时间减开始时间计算，影响统计排除开始分钟，包含结束分钟。")
        elif window.get("end_status"):
            lines.append("故障时长按结束时间减开始时间计算，影响量汇总覆盖起止分钟。")
    policy_reason = (metric.get("policy_evaluation") or {}).get("reason")
    if policy_reason:
        lines.append(f"定级依据：{policy_reason.rstrip('。')}。")
    reviews = metric.get("review_items") or []
    extra = [message for message in metric.get("recovery_uncertainties", []) if message not in reviews]
    if extra:
        lines.append(f"观察限制：{'；'.join(extra)}。")
    return lines


def _render_factor(
    business: str, factor: dict[str, Any], evidence: list[dict[str, Any]], grade: str | None,
) -> tuple[list[str], list[str]]:
    facts = factor.get("reported_facts") or {}
    category = factor.get("category")
    name = facts.get("metric") or DIRECT_CATEGORIES.get(category, "直接定级")
    amount = facts.get("impact") or "待核实"
    if category == "financial_loss" and not facts.get("impact"):
        value = factor.get("loss_amount")
        amount = f"资损金额 {value if value is not None else '待定'} {factor.get('currency') or ''}".rstrip()
    if category == "monitoring_alert" and not facts.get("impact") and grade:
        amount = factor.get("reason") or "待核实"
    standard_url = factor.get("standard_url")
    std = next((item for item in evidence if item.get("standard_url") == standard_url), {})
    standard = _link((std.get("standard") or {}).get("title") or "定级标准", standard_url)
    source = _link("事故事实证据", facts["source_url"]) if facts.get("source_url") else "本次提供的事故事实及定级标准"
    start, end = (_format_time(facts.get(key)) for key in ("start", "end"))
    deduction = "0 分钟（非核心指标定级）" if grade else "待定（定级因素待核实）"
    impact = _impact_lines(
        business, name, grade, amount, f"{start}—{end}", facts.get("duration_minutes"),
        "不适用", "不适用", "不适用", deduction, standard, source,
    )
    basis = [
        f"核算对象：{business} · {name}",
        "基线选择：不适用",
        f"故障开始：{start}",
        f"故障结束：{end}",
        f"故障数据源：{source}",
        f"标准条款：{factor.get('standard_clause') or '待定'}",
        f"定级依据：{factor.get('reason') or '待定'}",
    ]
    return impact, basis


def _append_block(section: list[str], block: list[str]) -> None:
    section.extend([*(line + "  " for line in block), ""])


def render_incident_grading_report(result: dict[str, Any]) -> str:
    """Use the case, business and metric grades at their own levels."""
    all_businesses = result.get("business_results") or [{}]
    businesses = [item for item in all_businesses if item.get("status") != "skipped"]
    grade = result.get("final_grade")
    if grade is None and "final_grade_scope" not in result:
        grade = min(
            (value for item in businesses if (value := _business_grade(item)) in GRADE_ORDER),
            key=GRADE_ORDER.__getitem__,
            default=None,
        )
    unresolved_businesses = result.get("unresolved_businesses") or []
    unassessed_dimensions = list(dict.fromkeys(
        dimension for item in businesses for dimension in (item.get("unassessed_dimensions") or [])
    ))
    provisional = grade and (
        result.get("status") == "pending"
        or result.get("final_grade_scope") == "available_businesses"
        or unresolved_businesses
        or unassessed_dimensions
    )
    total = f"{grade}（按当前已获取信息）" if provisional else grade or "待定"
    if result.get("status") == "skipped":
        total = "未定级（全部业务已跳过）"
    summary = [REPORT_TITLE, "", GRADE_SECTION, "", f"**最终定级：{total}**", ""]
    skipped = list(dict.fromkeys(item['business'] for item in all_businesses if item.get("status") == "skipped" and item.get("business")))
    if skipped:
        summary.extend([f"按定级口径跳过 {'、'.join(skipped)} 影响定级。", ""])
    if unresolved_businesses:
        unresolved = "、".join(name or "未确认业务方" for name in unresolved_businesses)
        summary.extend([f"尚有业务或指标待核验，涉及 {unresolved}。", ""])
    if unassessed_dimensions:
        summary.extend([f"部分业务尚未评估 {'、'.join(unassessed_dimensions)} 等维度。", ""])

    impact = [IMPACT_SECTION, ""]
    review = [REVIEW_SECTION, ""]
    basis = [BASIS_SECTION, ""]
    if not businesses:
        impact.extend(["本次无需要核算的业务指标。", ""])
        basis.append("本次无指标取数或计算记录。")
    seen_review = set()
    for item in businesses:
        business = item.get("business") or "未确认"
        business_grade = _business_grade(item) or "待定"
        partial = item.get("status") != "computed" or business in unresolved_businesses or item.get("unassessed_dimensions")
        grade_label = "业务方当前最高等级" if partial else "业务方定级"
        impact.extend([f"#### {business}（{grade_label}：{business_grade}）", ""])
        metrics = item.get("metrics") or []
        evidence = item.get("evidence") or []
        if not metrics and item.get("grading_factors"):
            block, calculation = _render_factor(business, item["grading_factors"][0], evidence, item.get("final_grade"))
            _append_block(impact, block)
            _append_block(basis, calculation)
            continue
        if not metrics:
            reasons = item.get("uncertainties") or result.get("uncertainties") or []
            metrics = [{"metric_name": "未取得", "uncertainties": reasons}]
        for metric in metrics:
            name, standard, source, provenance = _metric_source(result, metric, evidence)
            window = metric.get("fault_window") or {}
            baseline = metric.get("baseline") or {}
            reasons = metric.get("uncertainties") or []
            if reasons and not metric.get("policy_evaluation") and not provenance.get("error"):
                source += f"；{'；'.join(reasons)}"
            start = _format_time(window.get("start"))
            end = _format_time(window.get("recovery_time") or window.get("fault_end"))
            end_basis = END_BASIS_LABELS.get(window.get("end_basis"))
            window_notes = [f"截至{end_basis}"] if end_basis and end != "待定" else []
            recovery = metric.get("recovery") or {}
            if end != "待定" and (
                "provisional" in (window.get("start_status"), window.get("end_status"), recovery.get("status"))
            ):
                window_notes.insert(0, "暂按此时段计算")
            period = f"{start}—{end}" + (f"（{'，'.join(window_notes)}）" if window_notes else "")
            amount = baseline.get("impact_units", "待定")
            if amount != "待定" and any(word in metric.get("metric_name", "") for word in ("订单", "完单", "发单", "接驾")):
                amount = f"{amount} 单"
            duration = metric.get("duration_minutes", window.get("duration_minutes"))
            metric_grade = metric.get("core_grade")
            if not metric_grade and (metric.get("policy_evaluation") or {}).get("outcome") == "not_triggered":
                metric_grade = "未达到基础业务定级门槛"
            _append_block(impact, _impact_lines(
                business, name, metric_grade, amount, period, duration,
                _percentage(metric.get("drop_ratio")), baseline.get("selected_date", "待定"),
                _percentage(baseline.get("daily_impact_ratio")), _deduction(metric), standard, source,
            ))
            _append_block(basis, _metric_calculation(metric, business, source, provenance))
            for message in _review_messages(metric):
                entry = f"{business} · {metric.get('metric_name') or '未取得'}：{message}"
                if entry not in seen_review:
                    review.append(f"- {REVIEW_PREFIX}{escape(entry)}</strong>")
                    seen_review.add(entry)
    if not seen_review:
        review.append("当前无需要人工确认的事项。")
    return "\n".join([*summary, *impact, *review, "", *basis]).rstrip()


def validate_incident_grading_report(report: str, block_count: int) -> None:
    lines = report.splitlines()
    if not lines or lines[0] != REPORT_TITLE or not any(line.startswith("**最终定级：") for line in lines[:6]):
        raise ValueError("定级报告缺少固定标题或总体定级")
    if tuple(line for line in lines if line in REPORT_SECTIONS) != REPORT_SECTIONS:
        raise ValueError("定级报告分节或顺序不符合模板")
    impact = lines[lines.index(IMPACT_SECTION) + 1:lines.index(REVIEW_SECTION)]
    labels = tuple(label for line in impact for label in IMPACT_FIELDS if line.startswith(label))
    if labels != IMPACT_FIELDS * block_count:
        raise ValueError("事故影响字段组数或字段顺序不符合模板")
    headings = [line for line in impact if line.startswith(IMPACT_FIELDS[0])]
    if any("，影响指标：" not in line or "，定级：" not in line for line in headings):
        raise ValueError("事故影响缺少指标名称或指标等级")
    review = lines[lines.index(REVIEW_SECTION) + 1:lines.index(BASIS_SECTION)]
    if any(not line.startswith(f"- {REVIEW_PREFIX}") or not line.endswith("</strong>") for line in review if line.strip() and line != "当前无需要人工确认的事项。"):
        raise ValueError("待人工确认事项须用红色粗体")
    basis = lines[lines.index(BASIS_SECTION) + 1:]
    labels = tuple(label for line in basis for label in BASIS_FIELDS if line.startswith(label))
    if labels != BASIS_FIELDS * block_count:
        raise ValueError("计算依据字段组数或字段顺序不符合模板")
