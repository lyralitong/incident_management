import unittest

from report_html import render_incident_grading_html
from report_renderer import (
    BASIS_SECTION, IMPACT_SECTION, REVIEW_SECTION, render_incident_grading_report,
    validate_incident_grading_report,
)


class ReportRendererTests(unittest.TestCase):
    def test_skipped_fintech_has_no_impact_or_review_block(self):
        fintech = {"business": "Fintech", "status": "skipped"}
        mixed = render_incident_grading_report({
            "status": "computed", "final_grade": "P2", "final_grade_scope": "all_businesses",
            "business_results": [
                fintech, {"business": "国际化外卖", "status": "computed", "final_grade": "P2",
                          "metrics": [{"metric_name": "下单量", "core_grade": "P2"}]},
            ],
        })
        validate_incident_grading_report(mixed, 1)
        self.assertIn("**最终定级：P2**", mixed)
        self.assertIn("按定级口径跳过 Fintech 影响定级。", mixed)
        self.assertNotIn("受影响业务方：Fintech", mixed)
        self.assertIn("当前无需要人工确认的事项。", mixed)

        skipped = render_incident_grading_report({"status": "skipped", "business_results": [fintech]})
        validate_incident_grading_report(skipped, 0)
        self.assertIn("**最终定级：未定级（全部业务已跳过）**", skipped)

    def test_shared_dashboard_selects_evidence_for_each_value_field(self):
        report = render_incident_grading_report({"business_results": [{
            "business": "国际化出行",
            "metrics": [
                {"metric_name": "呼叫量", "metric_id": "orders", "value_field": "call"},
                {"metric_name": "完单量", "metric_id": "orders", "value_field": "rides"},
            ],
            "evidence": [
                {"metric": "orders", "value_field": "call", "dashboard_url": "https://example/calls"},
                {"metric": "orders", "value_field": "rides", "dashboard_url": "https://example/rides"},
            ],
        }]})
        validate_incident_grading_report(report, 2)
        self.assertIn("影响指标：[呼叫量](https://example/calls)", report)
        self.assertIn("影响指标：[完单量](https://example/rides)", report)
        self.assertIn("取数字段 rides", report)

    def test_validator_rejects_reordered_fields_and_validates_empty_result(self):
        report = render_incident_grading_report({"status": "blocked"})
        validate_incident_grading_report(report, 1)
        lines = report.splitlines()
        start = next(i for i, line in enumerate(lines) if line.startswith("故障时段："))
        lines[start], lines[start + 1] = lines[start + 1], lines[start]
        with self.assertRaisesRegex(ValueError, "字段顺序"):
            validate_incident_grading_report("\n".join(lines), 1)

    def test_fixed_report_has_required_field_order_and_business_breakdown(self):
        result = {
            "status": "pending",
            "final_grade": None,
            "highest_core_grade": "P3",
            "business_results": [{
                "business": "企业级",
                "evidence": [{"metric": "pickup", "dashboard_url": "https://example/dashboard", "standard_url": "https://example/standard", "standard": {"title": "企业级标准"}}],
                "metrics": [{
                    "metric_name": "接驾量", "metric_id": "pickup", "core_grade": "P5",
                    "drop_ratio": 0.2, "duration_minutes": 5, "value_field": "order_cnt",
                    "fault_window": {"start": "2026-09-11T17:11:00+08:00", "fault_end": "2026-09-11T17:15:00+08:00", "valley": "2026-09-11T17:15:00+08:00", "recovery_start": "2026-09-11T17:16:00+08:00", "full_recovery": "2026-09-11T17:18:00+08:00", "minute_bucket_count": 5},
                    "baseline": {"impact_units": "962", "selected_date": "2026-09-04", "daily_impact_ratio": 0.001, "actual_total": "3775", "baseline_total": "4737", "daily_total": "978447", "candidates": []},
                    "policy_evaluation": {"standard_url": "https://example/standard"},
                }],
            }],
            "uncertainties": [],
        }
        report = render_incident_grading_report(result)
        validate_incident_grading_report(report, 1)
        labels = ["受影响业务方：", "影响指标：", "定级：P5", "影响指标量级：", "故障时段：", "故障时长：", "事故时段影响指标下跌比例：", "事故时段影响指标量占基线日总量比例：", "不可用时长扣除：", "定级标准：", "故障数据源："]
        positions = [report.index(label, report.index(IMPACT_SECTION)) for label in labels]
        self.assertEqual(positions, sorted(positions))
        self.assertIn("2026-09-11 17:11:00—2026-09-11 17:15:00", report)
        self.assertIn("最终定级：P5（按当前已获取信息）", report)
        self.assertIn("受影响业务方：企业级，影响指标：[接驾量](https://example/dashboard)，定级：P5", report)
        self.assertIn("故障时长：5 分钟", report)
        self.assertNotIn("分钟桶", report)

    def test_case_uses_highest_available_business_grade_when_full_grade_is_pending(self):
        report = render_incident_grading_report({
            "status": "pending",
            "final_grade": "P3",
            "final_grade_scope": "available_businesses",
            "business_results": [
                {"business": "企业级", "highest_core_grade": "P5", "metrics": []},
                {"business": "网约车", "highest_core_grade": "P3", "metrics": []},
            ],
        })
        self.assertIn("最终定级：P3（按当前已获取信息）", report)
        self.assertIn("企业级（业务方当前最高等级：P5）", report)
        self.assertIn("网约车（业务方当前最高等级：P3）", report)

    def test_computed_grade_displays_with_separate_coverage_and_metric_outcomes(self):
        report = render_incident_grading_report({
            "status": "computed", "final_grade": "P3", "final_grade_scope": "available_businesses",
            "unresolved_businesses": ["货运"],
            "business_results": [
                {
                    "business": "网约车", "status": "computed", "final_grade": "P3",
                    "unassessed_dimensions": ["核心功能", "用户体验", "资损"],
                    "metrics": [{"metric_name": "呼叫量", "core_grade": "P3"}],
                },
                {
                    "business": "货运", "status": "pending",
                    "unassessed_dimensions": ["核心功能", "用户体验", "资损"],
                    "metrics": [
                        {
                            "metric_name": "发单量", "baseline": {"impact_units": "4971"},
                            "policy_evaluation": {
                                "outcome": "not_triggered", "reason": "基础业务未达到 P1–P4。",
                            },
                        },
                        {"metric_name": "完单量", "status": "pending"},
                    ],
                },
            ],
        })
        validate_incident_grading_report(report, 3)
        self.assertIn("**最终定级：P3（按当前已获取信息）**", report)
        self.assertIn("尚有业务或指标待核验，涉及 货运。", report)
        self.assertIn("部分业务尚未评估 核心功能、用户体验、资损 等维度。", report)
        self.assertIn("网约车（业务方当前最高等级：P3）", report)
        self.assertIn("影响指标：发单量，定级：未达到基础业务定级门槛", report)
        self.assertIn("影响指标：完单量，定级：待定", report)
        self.assertIn("定级依据：基础业务未达到 P1–P4。", report)

    def test_multiple_metrics_preserve_their_grade_and_review_only_open_questions(self):
        business = {
            "business": "网约车", "status": "pending", "highest_core_grade": "P1",
            "evidence": [
                {"metric": "calls", "dashboard_url": "https://example/calls"},
                {"metric": "completed", "dashboard_url": "https://example/completed"},
                {"metric": "pickup", "dashboard_url": "https://example/pickup", "error": "403"},
            ],
            "metrics": [
                {"metric_name": "呼叫量", "metric_id": "calls", "core_grade": "P3"},
                {"metric_name": "完单量", "metric_id": "completed", "core_grade": "P1"},
                {"metric_name": "应答量", "metric_id": "answer", "recovery": {
                    "status": "needs_attribution",
                    "phases": [{
                        "valley_time": "2026-05-26T17:12:00+08:00",
                        "valley_value": "150", "valley_baseline_value": "220",
                    }],
                }},
                {"metric_name": "接驾量", "metric_id": "pickup", "status": "blocked", "uncertainties": ["403"]},
            ],
        }
        report = render_incident_grading_report({
            "status": "pending", "final_grade": "P1", "final_grade_scope": "available_businesses",
            "business_results": [business],
        })
        validate_incident_grading_report(report, 4)
        sections = report.split(REVIEW_SECTION)
        impact, remainder = sections
        review, basis = remainder.split(BASIS_SECTION)
        self.assertIn("最终定级：P1", impact)
        self.assertIn("网约车（业务方当前最高等级：P1）", impact)
        self.assertIn("影响指标：[呼叫量](https://example/calls)，定级：P3", impact)
        self.assertIn("影响指标：[完单量](https://example/completed)，定级：P1", impact)
        self.assertIn("影响指标：应答量，定级：待定", impact)
        self.assertIn('<strong style="color: #C00000;">网约车 · 应答量', review)
        self.assertNotIn("呼叫量", review)
        self.assertNotIn("403", review)
        self.assertIn("核算对象：网约车 · 接驾量", basis)
        self.assertIn("https://example/pickup", basis)
        self.assertEqual(4, basis.count("故障数据源："))
        with self.assertRaisesRegex(ValueError, "红色粗体"):
            validate_incident_grading_report(report.replace('color: #C00000;', 'color: black;'), 4)

    def test_direct_business_report_includes_standard_clause_and_financial_amount(self):
        report = render_incident_grading_report({
            "status": "computed",
            "final_grade": "P2",
            "business_results": [{
                "business": "企业级", "status": "computed", "final_grade": "P2", "metrics": [],
                "grading_factors": [{
                    "category": "financial_loss", "grade": "P2", "loss_amount": "12500",
                    "currency": "CNY", "standard_clause": "P2 资损金额区间",
                    "reason": "12500 CNY 命中 P2 区间", "standard_url": "https://example/standard",
                }],
                "evidence": [{"standard_url": "https://example/standard", "standard": {"title": "企业级标准"}}],
            }],
        })
        self.assertIn("最终定级：P2", report)
        self.assertIn("影响指标量级：资损金额 12500 CNY", report)
        self.assertIn("标准条款：P2 资损金额区间", report)

    def test_provisional_window_displays_grade_impact_and_concrete_review_questions(self):
        result = {
            "status": "pending",
            "final_grade": "P2",
            "business_results": [{
                "business": "网约车",
                "highest_core_grade": "P2",
                "metrics": [{
                    "metric_name": "完单量",
                    "core_grade": "P2",
                    "duration_minutes": 27,
                    "drop_ratio": 0.15,
                    "baseline": {
                        "impact_units": "451", "daily_impact_ratio": 0.006,
                        "actual_total": "1000", "baseline_total": "1451", "daily_total": "75000",
                    },
                    "fault_window": {
                        "start": "2026-05-26T17:10:00+08:00",
                        "first_affected_minute": "2026-05-26T17:11:00+08:00",
                        "window_start_inclusive": False,
                        "start_status": "provisional",
                        "start_basis": "实际值由 220 降至 180，同期基线 224",
                        "fault_end": "2026-05-26T17:37:00+08:00",
                        "end_status": "provisional",
                        "end_basis": "curve_valley",
                        "end_reason": "该处谷底为 150，接下来的分钟值升至 161、173",
                    },
                    "recovery": {"status": "provisional"},
                }],
            }],
        }
        report = render_incident_grading_report(result)
        validate_incident_grading_report(report, 1)
        impact, remainder = report.split(REVIEW_SECTION)
        review, basis = remainder.split(BASIS_SECTION)
        self.assertIn("受影响业务方：网约车，影响指标：完单量，定级：P2", impact)
        self.assertIn("影响指标量级：451 单", impact)
        self.assertIn("故障时段：2026-05-26 17:10:00—2026-05-26 17:37:00（暂按此时段计算，截至回升转折点）", impact)
        self.assertIn("故障开始时间是否为 2026-05-26 17:10:00", review)
        self.assertIn("故障结束时间是否为 2026-05-26 17:37:00", review)
        self.assertIn("依据：该处谷底为 150，接下来的分钟值升至 161、173", review)
        self.assertIn("故障结束：2026-05-26 17:37:00（依据：回升转折点）", basis)
        self.assertIn("首个明确受损分钟：2026-05-26 17:11:00", basis)
        self.assertIn("影响统计排除开始分钟，包含结束分钟", basis)

    def test_expanded_baseline_explains_the_three_week_date(self):
        report = render_incident_grading_report({
            "status": "pending",
            "business_results": [{"business": "货运", "metrics": [{
                "metric_name": "实时发单成功量",
                "baseline": {
                    "selected_date": "2026-05-05", "reference_date": "2026-05-26",
                    "selection_stage": "expanded", "close_error_threshold": "0.05",
                    "candidates": [
                        {"date": "2026-05-25", "four_hour_curve_deviation": "0.055"},
                        {"date": "2026-05-19", "four_hour_curve_deviation": "0.1014"},
                        {"date": "2026-05-05", "four_hour_curve_deviation": "0.0484"},
                    ],
                },
            }]}],
        })
        self.assertIn("2026-05-05（前三周，T−21 天）", report)
        self.assertIn("前一天和前一周均未达到误差 ≤5%", report)
        self.assertIn("2026-05-25（前一天，T−1 天） 误差 5.50%", report)

    def test_verified_minute_values_include_source_discrepancy_and_separate_comparison(self):
        actual_time = "2026-05-26T17:12:00+08:00"
        baseline_time = "2026-05-25T17:12:00+08:00"
        report = render_incident_grading_report({
            "status": "pending",
            "business_results": [{
                "business": "货运",
                "evidence": [{
                    "metric": "completed", "value_field": "num",
                    "dashboard_url": "https://example/completed",
                    "verified_metric_values": [
                        {"time": actual_time, "role": "actual", "value": "13", "original_value": "1", "field": "num"},
                        {"time": baseline_time, "role": "baseline", "value": "508", "original_value": "38", "field": "num"},
                    ],
                    "verified_comparison": [{
                        "actual_time": actual_time, "baseline_time": baseline_time,
                        "actual": "13", "baseline": "508", "impact_units": "495", "drop_ratio": "0.9744094488",
                    }],
                    "error": "请核对实时完单量全窗口取数口径。",
                }],
                "metrics": [{
                    "metric_name": "实时完单量", "metric_id": "completed",
                    "review_items": ["请确认监控字段 num 及对应过滤维度。"],
                }],
            }],
        })
        validate_incident_grading_report(report, 1)
        impact, remainder = report.split(REVIEW_SECTION)
        review, basis = remainder.split(BASIS_SECTION)
        self.assertIn("影响指标：[实时完单量](https://example/completed)，定级：待定", impact)
        self.assertIn("影响指标量级：待定", impact)
        self.assertNotIn("495", impact)
        self.assertIn('<strong style="color: #C00000;">货运 · 实时完单量：请确认监控字段 num', review)
        self.assertIn("2026-05-26 17:12:00（事故当天），采用 13，监控字段 num 原返回 1", basis)
        self.assertIn("2026-05-25 17:12:00（同比），采用 508，监控字段 num 原返回 38", basis)
        self.assertIn(
            "单分钟同比：事故当天 2026-05-26 17:12:00 实际 13，"
            "同比 2026-05-25 17:12:00 基线 508，影响 495，下跌 97.44%",
            basis,
        )

    def test_browser_report_keeps_red_weighted_text_and_escapes_untrusted_markup(self):
        report = render_incident_grading_report({
            "status": "pending",
            "business_results": [{
                "business": "网约车",
                "metrics": [{
                    "metric_name": "完单量",
                    "review_items": ['核对 17:37 <img src=x onerror=alert(1)>'],
                }],
            }],
        })
        report += (
            "\n[大盘](https://example.com/?id=2&view=chart)\n"
            "[Excel](</tmp/分钟证据 5 月.xlsx>)\n"
            "[不安全链接](javascript:alert(1))\n"
            "<script>alert(2)</script>"
        )
        html = render_incident_grading_html(report)
        self.assertIn('<strong class="manual-review">网约车 · 完单量：核对 17:37 &lt;img', html)
        self.assertIn(".manual-review { color: #c00000; font-weight: 700; }", html)
        self.assertIn('href="https://example.com/?id=2&amp;view=chart"', html)
        self.assertIn('href="file:///tmp/%E5%88%86%E9%92%9F', html)
        self.assertNotIn('href="javascript:', html)
        self.assertNotIn("<img", html)
        self.assertNotIn("<script", html)


if __name__ == "__main__":
    unittest.main()
