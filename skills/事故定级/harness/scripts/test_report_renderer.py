import unittest

from report_renderer import render_incident_grading_report, validate_incident_grading_report


class ReportRendererTests(unittest.TestCase):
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
        labels = ["受影响业务方：", "影响指标：", "影响指标量级：", "故障时段：", "故障时长：", "事故时段影响指标下跌比例：", "事故时段影响指标量占基线日总量比例：", "不可用时长扣除：", "定级标准：", "故障数据源："]
        positions = [report.index(label) for label in labels]
        self.assertEqual(positions, sorted(positions))
        self.assertIn("2026-09-11 17:11:00—2026-09-11 17:15:00", report)
        self.assertIn("最终定级：P5（按当前已获取信息）", report)
        self.assertIn("受影响业务方：企业级，定级：P5", report)
        self.assertIn("影响指标：[接驾量](https://example/dashboard)", report)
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
        self.assertIn("受影响业务方：企业级，定级：P5", report)
        self.assertIn("受影响业务方：网约车，定级：P3", report)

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


if __name__ == "__main__":
    unittest.main()
