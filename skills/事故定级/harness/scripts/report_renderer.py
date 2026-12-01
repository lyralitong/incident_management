"""Render grading results in the mandatory user-facing report format."""

from __future__ import annotations

from datetime import datetime
from typing import Any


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
    lines = [
        "## 事故定级报告（智能体计算结果，供参考，最终以评审裁定为准）",
        f"**最终定级：{final_grade}**",
        "",
    ]
    for business_result in result.get("business_results", []):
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
                 if item.get("standard_url") == standard_url),
                business_result.get("evidence", [{}])[0],
            )
            dashboard = source.get("dashboard_url")
            standard_title = (source.get("standard") or {}).get("title") or "定级标准"
            data_source = f"[监控分钟级数据]({dashboard})" if dashboard else "监控分钟级数据"
            evidence_file = result.get("evidence_file")
            source_value = f"[{evidence_file}](<{evidence_file}>)" if evidence_file else f"{data_source}（尚未生成 Excel 证据文件）"
            duration = metric.get("duration_minutes")
            grade = metric.get("core_grade") or "待定"
            unit = "单" if any(name in metric.get("metric_name", "") for name in ("接驾量", "完单量", "订单完成量")) else "待核实"
            drop_ratio = metric.get("drop_ratio")
            drop_text = f"{float(drop_ratio) * 100:.2f}%" if drop_ratio is not None else "待定"
            metric_name = metric.get("metric_name", "待确认")
            metric_label = f"[{metric_name}]({dashboard})" if dashboard else metric_name
            lines.extend([
                f"受影响业务方：{business}，定级：{business_grade}",
                f"影响指标：{metric_label}",
                f"影响指标量级：影响{metric.get('metric_name', '指标')} {baseline.get('impact_units', '待定')} {unit}",
                f"故障时段：{_format_time(window.get('start'))}—{_format_time(window.get('fault_end'))}（截至谷底）",
                f"故障时长：{duration if duration is not None else '待定'} 分钟",
                f"事故时段影响指标下跌比例：{drop_text}，同比日期：{baseline.get('selected_date', '待定')}",
                f"事故时段影响指标量占基线日总量比例：{float(baseline['daily_impact_ratio']) * 100:.2f}%" if baseline.get("daily_impact_ratio") is not None else "事故时段影响指标量占基线日总量比例：待定",
                f"不可用时长扣除：待定，计算公式：待定（{(metric.get('l0s') or {}).get('reason', '责任属性待确认')}）",
                f"定级标准：[{standard_title}]({standard_url})；核心指标路径等级 {grade}" if standard_url else f"定级标准：{standard_title}；核心指标路径等级 {grade}",
                f"故障数据源：{source_value}",
                f"计算依据：实际总量 A={baseline.get('actual_total', '待定')}；同比故障窗口总量 B={baseline.get('baseline_total', '待定')}；受影响总量 I={baseline.get('impact_units', '待定')}；基线日全天总量 C={baseline.get('daily_total', '待定')}；取数字段 {metric.get('value_field', '待定')}。",
                f"开始回升：{_format_time(window.get('recovery_start'))}；谷底：{_format_time(window.get('valley'))}；完全恢复：{_format_time(window.get('full_recovery'))}。",
                f"基线选择：选择 {baseline.get('selected_date', '待定')}，规则为优先选与事故前正常水平偏差较小且数据稳定的候选。候选比较：" + "；".join(
                    f"{item.get('date')} 偏差 {float(item['normal_level_deviation']) * 100:.2f}%"
                    for item in baseline.get("candidates", []) if item.get("normal_level_deviation") is not None
                ),
                "",
            ])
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
    return "\n".join(lines).rstrip()


def validate_incident_grading_report(report: str, business_count: int) -> None:
    required = [
        "受影响业务方：", "影响指标：", "影响指标量级：", "故障时段：", "故障时长：",
        "事故时段影响指标下跌比例：", "事故时段影响指标量占基线日总量比例：",
        "不可用时长扣除：", "定级标准：", "故障数据源：",
    ]
    if not report.startswith("## 事故定级报告（智能体计算结果，供参考，最终以评审裁定为准）\n**最终定级："):
        raise ValueError("定级报告缺少固定标题或首行最终定级")
    for label in required:
        if report.count(label) < business_count:
            raise ValueError(f"定级报告字段数量不足：{label}")
