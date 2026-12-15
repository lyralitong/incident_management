import unittest

from grading_workflow import aggregate_business_results, compute_result


class GradingWorkflowTests(unittest.TestCase):
    def test_case_aggregate_uses_highest_completed_business_grade(self):
        result = aggregate_business_results(
            [
                {"business": "企业级", "status": "computed", "final_grade": "P3", "highest_core_grade": "P3", "metrics": [{"metric_name": "接驾量"}], "evidence": [{"source": "enterprise"}], "uncertainties": []},
                {"business": "网约车", "status": "computed", "final_grade": "P1", "highest_core_grade": "P1", "metrics": [{"metric_name": "完单量"}], "evidence": [{"source": "ride"}], "uncertainties": []},
            ],
            "test-policy",
        )
        self.assertEqual(result["status"], "computed")
        self.assertEqual(result["final_grade"], "P1")
        self.assertEqual(result["highest_core_grade"], "P1")
        self.assertEqual([item["business"] for item in result["metrics"]], ["企业级", "网约车"])
        self.assertEqual([item["business"] for item in result["evidence"]], ["企业级", "网约车"])

    def test_case_keeps_highest_completed_grade_when_business_is_unresolved(self):
        result = aggregate_business_results(
            [
                {"business": "企业级", "status": "computed", "final_grade": "P3", "highest_core_grade": "P3", "metrics": [], "evidence": [], "uncertainties": []},
                {"business": "网约车", "status": "pending", "final_grade": None, "highest_core_grade": None, "metrics": [], "evidence": [], "uncertainties": ["基线待定"]},
            ],
            "test-policy",
        )
        self.assertEqual(result["status"], "computed")
        self.assertEqual(result["final_grade"], "P3")
        self.assertEqual(result["final_grade_scope"], "available_businesses")
        self.assertEqual(result["unresolved_businesses"], ["网约车"])
        self.assertIn("网约车：基线待定", result["uncertainties"])

    def test_skipped_business_does_not_contribute_grades_or_limit_scope(self):
        skipped = {
            "business": "Fintech", "status": "skipped", "final_grade": "P0",
            "highest_core_grade": "P0", "metrics": [{"metric_name": "下单量"}],
            "evidence": [{"source": "fixture"}], "uncertainties": ["指标待确认"],
            "grading_factors": [{"category": "core_metric"}],
        }
        assessed = {"business": "企业级", "status": "computed", "final_grade": "P3", "highest_core_grade": "P3"}
        result = aggregate_business_results([skipped, assessed], "test-policy")
        self.assertEqual(result["business_results"], [skipped, assessed])
        self.assertEqual(result["final_grade"], "P3")
        self.assertEqual(result["highest_core_grade"], "P3")
        self.assertEqual(result["final_grade_scope"], "all_businesses")
        self.assertEqual(result["unresolved_businesses"], [])
        self.assertEqual(result["metrics"], [])
        self.assertEqual(result["evidence"], [])
        self.assertEqual(result["grading_factors"], [])
        self.assertEqual(result["uncertainties"], [])

    def test_case_keeps_pending_attribution_when_another_business_is_blocked(self):
        result = aggregate_business_results(
            [
                {"business": "花小猪", "status": "pending", "uncertainties": ["再次下跌待确认"]},
                {"business": "代驾", "status": "blocked", "uncertainties": ["监控无数据"]},
            ],
            "test-policy",
        )
        self.assertEqual(result["status"], "pending")
        self.assertIsNone(result["final_grade"])
        self.assertIn("花小猪：再次下跌待确认", result["uncertainties"])
        self.assertIn("代驾：监控无数据", result["uncertainties"])

    def test_a_blocked_metric_does_not_clear_a_verified_grade(self):
        result = compute_result(
            {},
            [
                {
                    "metric_name": "完单量", "value_field": "num", "core_grade": "P3",
                    "drop_ratio": 0.2, "duration_minutes": 8, "recovery": {"status": "confirmed"},
                },
                {"metric_name": "呼叫量", "status": "blocked", "uncertainties": ["监控无数据"]},
            ],
            "test-policy",
        )
        self.assertEqual(result["status"], "computed")
        self.assertEqual(result["final_grade"], "P3")
        self.assertEqual(result["uncertainties"], ["监控无数据"])

    def test_result_envelope_is_stable_and_uses_highest_grade(self):
        records = [
            {"__time": f"2026-10-12T14:{minute:02d}:00+08:00", "num": value}
            for minute, value in [(48, 9590), (49, 9675), (50, 10041), (51, 10844)]
        ]
        result = compute_result(
            {"incident_id": "i-1", "evidence": [{"source": "fixture"}]},
            [
                {
                    "metric_name": "完单量",
                    "value_field": "num",
                    "records": records,
                    "start_index": 0,
                    "core_grade": "P2",
                    "drop_ratio": 0.4,
                    "duration_minutes": 10,
                    "factor": "core_metric",
                    "responsibility": "confirmed_non_third_party",
                    "business_applicable": True,
                },
                {
                    "metric_name": "呼叫量",
                    "value_field": "num",
                    "records": records,
                    "start_index": 0,
                    "core_grade": "P1",
                    "drop_ratio": 0.7,
                    "duration_minutes": 10,
                    "factor": "core_metric",
                    "responsibility": "confirmed_non_third_party",
                    "business_applicable": True,
                },
            ],
            "2026-11-12",
        )
        self.assertEqual(result["status"], "computed")
        self.assertEqual(result["final_grade"], "P1")
        self.assertEqual(result["policy_version"], "2026-11-12")
        self.assertEqual(result["metrics"][0]["recovery"]["candidate_time"], "2026-10-12T14:49:00+08:00")


if __name__ == "__main__":
    unittest.main()
