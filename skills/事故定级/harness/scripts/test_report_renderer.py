import unittest

from report_renderer import render_incident_grading_report, validate_incident_grading_report


class ReportRendererTests(unittest.TestCase):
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
            "final_grade": None,
            "business_results": [
                {"business": "企业级", "highest_core_grade": "P5", "metrics": []},
                {"business": "网约车", "highest_core_grade": "P3", "metrics": []},
            ],
        })
        self.assertIn("最终定级：P3（按当前已获取信息）", report)
        self.assertIn("受影响业务方：企业级，定级：P5", report)
        self.assertIn("受影响业务方：网约车，定级：P3", report)


if __name__ == "__main__":
    unittest.main()
