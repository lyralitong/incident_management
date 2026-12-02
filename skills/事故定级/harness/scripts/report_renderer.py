"""Render grading results in the mandatory user-facing report format."""

from __future__ import annotations

from datetime import datetime
from typing import Any

REPORT_FIELDS = (
    "受影响业务方：", "影响指标：", "影响指标量级：", "故障时段：", "故障时长：",
    "事故时段影响指标下跌比例：", "事故时段影响指标量占基线日总量比例：",
    "不可用时长扣除：", "定级标准：", "故障数据源：",
)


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
        return "未检出"
    parsed = datetime.fromisoformat(str(value))
    return parsed.strftime("%Y-%m-%d %H:%M:%S")


def render_incident_grading_report(result: dict[str, Any]) -> str:
    """Build a fixed-order report from structured harness fields."""
    grades = []
    for business in result.get("business_results", []):
        grade = business.get("final_grade") or business.get("highest_core_grade")
        if grade is None:
            metric_grades = [metric.get("core_grade") for metric in business.get("metrics", [])]
            grade = min(
                (item for item in metric_grades if isinstance(item, str) and item.startswith("P")),
                key=lambda item: int(item[1:]),
                default=None,
            )
        grades.append(grade)
    grades = [grade for grade in grades if isinstance(grade, str) and grade.startswith("P")]
    current_grade = min(grades, key=lambda grade: int(grade[1:])) if grades else result.get("final_grade")
    final_grade = result.get("final_grade") or (
        f"{current_grade}（按当前已获取信息）" if current_grade else "待定"
    )
    if result.get("final_grade_scope") == "available_businesses" and current_grade:
        final_grade = f"{current_grade}（按当前已获取信息）"
    lines = [
        "## 事故定级报告（智能体计算结果，供参考，最终以评审裁定为准）",
        f"**最终定级：{final_grade}**",
        "",
    ]
    for business_result in result.get("business_results") or [{}]:
        business = business_result.get("business") or "未确认"
        business_grade = business_result.get("final_grade") or business_result.get("highest_core_grade")
        if business_grade is None:
            metric_grades = [metric.get("core_grade") for metric in business_result.get("metrics", [])]
            business_grade = min(
                (item for item in metric_grades if isinstance(item, str) and item.startswith("P")),
                key=lambda item: int(item[1:]),
                default="待定",
            )
        metrics = business_result.get("metrics", [])
        if not metrics:
            factors = business_result.get("grading_factors", [])
            if factors:
                factor = factors[0]
                category = factor.get("category")
                evidence = business_result.get("evidence", [])
                standard = next((item for item in evidence if item.get("standard_url")), {})
                standard_url = factor.get("standard_url", standard.get("standard_url", ""))
                standard_title = (standard.get("standard") or {}).get("title") or "定级标准"
                facts = factor.get("reported_facts") or {}
                category_name = {"data": "数据故障", "financial_loss": "资损故障", "monitoring_alert": "监控报警异常", "core_function": "核心功能故障"}.get(category, "直接定级")
                if category == "financial_loss":
                    impact_text = f"资损金额 {factor.get('loss_amount', '待定')} {factor.get('currency', '')}".rstrip()
                elif category == "monitoring_alert":
                    impact_text = "误报固定 P7" if factor.get("grade") == "P7" else "漏报沿用被漏报业务等级"
                else:
                    impact_text = "待核实"
                duration = facts.get("duration_minutes")
                period = f"{_format_time(facts['start'])}—{_format_time(facts['end'])}（事故事实）" if facts.get("start") and facts.get("end") else "待核实"
                source = f"[事故记录]({facts['source_url']})" if facts.get("source_url") else "Cooper 定级标准及事故事实"
                deduction = "0 分钟，计算公式：不适用（按非核心指标因素定级）" if factor.get("grade") else "待定，计算公式：待定（定级因素待核实）"
                lines.extend([
                    f"受影响业务方：{business}，定级：{business_grade}",
                    f"影响指标：{facts.get('metric') or category_name}",
                    f"影响指标量级：{facts.get('impact') or impact_text}",
                    f"故障时段：{period}",
                    f"故障时长：{f'{duration} 分钟（事故事实）' if duration is not None else '待核实'}",
                    "事故时段影响指标下跌比例：不适用，同比日期：不适用",
                    "事故时段影响指标量占基线日总量比例：不适用",
                    f"不可用时长扣除：{deduction}",
                    f"定级标准：[{standard_title}]({standard_url})" if standard_url else f"定级标准：{standard_title}",
                    f"故障数据源：{source}",
                    f"标准条款：{factor.get('standard_clause') or factor.get('reason') or '待定'}；判定依据：{factor.get('reason') or '待定'}",
                    "",
                ])
                continue
            lines.extend([
                f"受影响业务方：{business}，定级：{business_grade}",
                "影响指标：未取得",
                "影响指标量级：待定",
                "故障时段：未检出",
                "故障时长：待定",
                "事故时段影响指标下跌比例：待定，同比日期：待定",
                "事故时段影响指标量占基线日总量比例：待定",
                "不可用时长扣除：待定，计算公式：待定（定级因素或责任属性未确认）",
                "定级标准：未取得",
                "故障数据源：未取得有效监控数据",
                "",
            ])
            continue
        for metric in metrics:
            window = metric.get("fault_window") or {}
            baseline = metric.get("baseline") or {}
            policy = metric.get("policy_evaluation") or {}
            standard_url = policy.get("standard_url", "")
            source = next(
                (item for item in business_result.get("evidence", [])
                 if metric.get("metric_id") and item.get("metric") == metric["metric_id"]),
                next((item for item in business_result.get("evidence", [])
                      if item.get("standard_url") == standard_url), {}),
            )
            dashboard = source.get("dashboard_url")
            standard_title = (source.get("standard") or {}).get("title") or "定级标准"
            evidence_file = result.get("evidence_file")
            evidence_index = metric.get("evidence_index") or 0
            if evidence_file and 0 < evidence_index <= len(result.get("evidence_metrics", [])):
                summary = result["evidence_metrics"][evidence_index - 1]
                source_value = (f"[分钟证据 Excel](<{evidence_file}>)（第 {evidence_index} 个指标，"
                                f"{_format_time(summary['window_start'])}—{_format_time(summary['window_end'])}）")
            else:
                source_value = "分钟证据 Excel 未生成（窗口待确认或导出未完成）"
            duration = metric.get("duration_minutes")
            grade = metric.get("core_grade") or "待定"
            unit = "单" if any(name in metric.get("metric_name", "") for name in ("接驾量", "完单量", "订单完成量")) else "待核实"
            drop_ratio = metric.get("drop_ratio")
            drop_text = f"{float(drop_ratio) * 100:.2f}%" if drop_ratio is not None else "待定"
            metric_name = metric.get("metric_name", "待确认")
            metric_label = f"[{metric_name}]({dashboard})" if dashboard else metric_name
            recovery = metric.get("recovery") or {}
            pending_recovery = recovery.get("status") in {"needs_attribution", "unconfirmed"}
            recovery_time = window.get("recovery_time") or window.get("fault_end") or window.get("valley")
            recovery_text = "待确认" if pending_recovery else _format_time(recovery_time)
            duration_text = f"{duration} 分钟" if duration is not None else "待定"
            selection_stage = baseline.get("selection_stage")
            threshold = baseline.get("close_error_threshold")
            if selection_stage == "recent":
                mode = f"前一天、前一周中最贴合，达到误差 ≤{float(threshold):.0%} 的条件"
            elif selection_stage == "expanded":
                mode = "首轮无贴合且完整的曲线，扩展至前两周和前三周后择优"
            elif baseline.get("selection_mode") == "fixed":
                mode = "人工指定"
            else:
                mode = "按事故参考时间前的 4 小时曲线相似度"
            lines.extend([
                f"受影响业务方：{business}，定级：{business_grade}",
                f"影响指标：{metric_label}",
                f"影响指标量级：影响{metric.get('metric_name', '指标')} {baseline.get('impact_units', '待定')} {unit}",
                f"故障时段：{_format_time(window.get('start'))}—{recovery_text}（截至谷底）",
                f"故障时长：{duration_text}",
                f"事故时段影响指标下跌比例：{drop_text}，同比日期：{baseline.get('selected_date', '待定')}",
                f"事故时段影响指标量占基线日总量比例：{float(baseline['daily_impact_ratio']) * 100:.2f}%" if baseline.get("daily_impact_ratio") is not None else "事故时段影响指标量占基线日总量比例：待定",
                f"不可用时长扣除：{_deduction(metric)}",
                f"定级标准：[{standard_title}]({standard_url})；核心指标路径等级 {grade}" if standard_url else f"定级标准：{standard_title}；核心指标路径等级 {grade}",
                f"故障数据源：{source_value}",
                f"计算依据：实际总量 A={baseline.get('actual_total', '待定')}；同比故障窗口总量 B={baseline.get('baseline_total', '待定')}；受影响总量 I={baseline.get('impact_units', '待定')}；基线日全天总量 C={baseline.get('daily_total', '待定')}；取数字段 {metric.get('value_field', '待定')}。",
                f"定级依据：{policy.get('reason') or '待核实'}。",
                f"故障恢复时间（谷底）：{recovery_text}；整体回升起点：{_format_time(window.get('recovery_start')) if not pending_recovery else '见候选'}；完全恢复：{_format_time(window.get('full_recovery')) if not pending_recovery else '待确认'}。",
                f"基线选择：{baseline.get('selected_date', '待定')}（{mode}）。候选比较：" + "；".join(
                    f"{item.get('date')} 4 小时曲线误差 {float(item['four_hour_curve_deviation']) * 100:.2f}%"
                    if item.get("four_hour_curve_deviation") is not None
                    else f"{item.get('date')} 不可用：{item.get('error', '数据不完整')}"
                    for item in baseline.get("candidates", [])
                ),
            ])
            if window.get("start_evidence"):
                reference_note = f"参考时间 {_format_time(window['reference_time'])}。" if window.get("reference_time") else ""
                lines.append("起点依据（实际值 / 同期基线）：" + reference_note + "；".join(
                    f"{_format_time(point['time'])} {point['value']} / {point['baseline_value']}"
                    for point in window["start_evidence"]
                ) + "。")
            phases = recovery.get("phases", [])
            for i, phase in enumerate(phases, 1):
                renewed = phase.get("decline_confirmation")
                decline = (
                    f"再次下跌 {_format_time(phase['start']['time'])}（{phase['start']['value']} / {phase['start']['baseline_value']}）"
                    f"至 {_format_time(renewed['time'])}（{renewed['value']} / {renewed['baseline_value']}）。" if renewed else ""
                )
                label = f"候选谷底 {i}" if pending_recovery or len(phases) > 1 else "谷底依据"
                detail = (
                    f"整体回升起点 {_format_time(phase['candidate_time'])}（{phase['candidate_value']} / {phase['candidate_baseline_value']}）。"
                    if phase["candidate_time"] else "整体回升未确认。"
                )
                lines.append(
                    f"- {label}（实际值 / 同期基线）：{_format_time(phase['valley_time'])}"
                    f"（{phase['valley_value']} / {phase['valley_baseline_value']}）。{decline}{detail}"
                )
                for name, points in (
                    ("再次下跌证据", phase.get("decline_evidence")),
                    ("整体回升证据", phase.get("confirmation")),
                ):
                    if points:
                        lines.append(f"  {name}（实际值 / 同期基线）：" + "；".join(
                            f"{_format_time(point['time'])} {point['value']} / {point['baseline_value']}"
                            for point in points
                        ) + "。")
            lines.append("")
    unresolved_dimensions = [
        item for item in result.get("uncertainties", [])
        if "核心功能、体验、资损、舆情" in item or "case 最终等级" in item
    ]
    if unresolved_dimensions and current_grade:
        lines.append("说明：以上等级按当前已获取的指标信息计算，未采集的其他影响维度未计入。")
    lines.extend(
        f"待处理：{item}" for item in result.get("uncertainties", [])
        if item not in unresolved_dimensions
    )
    return "\n".join(line + "  " if line.startswith(REPORT_FIELDS) else line for line in lines).rstrip()


def validate_incident_grading_report(report: str, block_count: int) -> None:
    if not report.startswith("## 事故定级报告（智能体计算结果，供参考，最终以评审裁定为准）\n**最终定级："):
        raise ValueError("定级报告缺少固定标题或首行最终定级")
    labels = [label for line in report.splitlines() for label in REPORT_FIELDS if line.startswith(label)]
    if tuple(labels) != REPORT_FIELDS * block_count:
        raise ValueError("定级报告字段组数或字段顺序不符合模板")
