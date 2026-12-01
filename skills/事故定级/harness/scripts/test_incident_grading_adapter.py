import sys
import unittest
from datetime import datetime, timedelta
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from grading_workflow import compute_result
from incident_grading_adapter import (
    AdapterError,
    MetricSpec,
    evaluate_core_grade,
    grade_normalized_case,
    load_catalog,
    normalize_records,
    _baseline_candidates_unstable,
)


class FakeCooper:
    def fetch_knowledge_page(self, resource_id):
        return {"resource_id": resource_id, "content": "定级标准正文", "source": "fixture"}


class FakeObserve:
    def query_timeseries(self, metric, start, end, dimensions, granularity="MINUTE"):
        rows = []
        cursor = start.replace(second=0, microsecond=0)
        while cursor <= end:
            if cursor.date().isoformat() == "2026-11-02":
                offset = int((cursor - datetime(2026, 11, 2, 11, 20, tzinfo=cursor.tzinfo)).total_seconds() // 60)
                value = 100 if offset < 0 else 70 if offset <= 10 else 70 + min(offset - 10, 25)
            else:
                value = 100
            rows.append({"__time": cursor.isoformat(), "num": value})
            cursor += timedelta(minutes=1)
        return rows


class IncidentGradingAdapterTests(unittest.TestCase):
    def test_normalize_records_selects_num_and_rejects_duplicate_minutes(self):
        rows, field = normalize_records([{"__time": "2026-11-02T11:20:00+08:00", "num": 12}])
        self.assertEqual(field, "num")
        self.assertEqual(rows[0]["num"], 12)
        with self.assertRaisesRegex(AdapterError, "重复分钟"):
            normalize_records([
                {"__time": "2026-11-02T11:20:00+08:00", "num": 12},
                {"__time": "2026-11-02T11:20:00+08:00", "num": 13},
            ])

    def test_core_policy_returns_grade_with_auditable_reason(self):
        result = evaluate_core_grade(
            business="货运", drop_ratio=0.30, duration_minutes=11,
            daily_impact_ratio=None, standard_url="https://example/standard",
            metric_name="完单量",
        )
        self.assertEqual(result["core_grade"], "P4")
        self.assertIn("下跌比例", result["reason"])

    def test_enterprise_core_grade_checks_loss_units_before_p4(self):
        result = evaluate_core_grade(
            business="企业级", drop_ratio=0.20, duration_minutes=5,
            daily_impact_ratio=0.0012, daily_total=978447,
            impact_units=1147, standard_url="https://example/enterprise",
            metric_name="接驾量",
        )
        self.assertEqual(result["core_grade"], "P5")

    def test_ride_hailing_core_grade_uses_curve_drop_and_elapsed_minutes(self):
        result = evaluate_core_grade(
            business="网约车", drop_ratio=0.144, duration_minutes=2,
            daily_impact_ratio=0.00045, daily_total=36102578,
            impact_units=16431, standard_url="https://example/ride",
            metric_name="完单量",
        )
        self.assertEqual(result["core_grade"], "P3")

    def test_unmigrated_lower_grade_is_pending_not_assumed_p7(self):
        result = evaluate_core_grade(
            business="货运", drop_ratio=0.10, duration_minutes=11,
            daily_impact_ratio=None, standard_url="https://example/standard",
            metric_name="完单量",
        )
        self.assertEqual(result["status"], "pending")
        self.assertIsNone(result["core_grade"])
        self.assertIn("P5-P7", result["reason"])

    def test_expanded_baseline_accepts_stable_cluster_and_excludes_outlier(self):
        candidates = [
            {"window_mean": "30625", "normal_level_deviation": "0.1868"},
            {"window_mean": "37959", "normal_level_deviation": "0.008"},
            {"window_mean": "39473", "normal_level_deviation": "0.048"},
            {"window_mean": "39163", "normal_level_deviation": "0.04"},
        ]
        self.assertFalse(_baseline_candidates_unstable(candidates))

    def test_catalog_preserves_repeated_dashboard_dimensions(self):
        spec = next(
            spec for spec in load_catalog()
            if spec.business == "花小猪" and spec.metric_name == "huoyan_biface_kf_union_finish_order"
        )
        self.assertEqual(spec.dimensions["channel_name"], [
            "'花小猪'", "'腾讯地图'", "'百度地图'", "'同程旅行'", "'腾讯出行'",
            "'携程旅行'", "'特惠联盟'", "'全部'", "'如祺出行'",
        ])

    def test_runtime_adapter_fetches_standard_and_observe_data_then_computes(self):
        result = grade_normalized_case(
            {
                "incident_id": "fixture-1",
                "business": "货运",
                "incident_time": "2026-11-02 11:20:00",
                "end_time": "2026-11-02 11:30:00",
                "baseline_date": "2026-10-26",
                "impact_metrics": ["完单量"],
                "grading_dimensions_complete": True,
            },
            cooper=FakeCooper(), observe=FakeObserve(),
            catalog=[MetricSpec(
                business="货运", metric_name="freight_order_finish_cnt",
                display_name="货运实时完单量",
                standard_url="https://cooper.didichuxing.com/knowledge/1/2",
                dashboard_url="https://monitor.example/dashboard?freight_transport_id=-1&id=123",
                dimensions={"freight_transport_id": "-1"},
            )],
        )
        self.assertEqual(result["status"], "pending")
        self.assertIsNone(result["final_grade"])
        self.assertEqual(result["metrics"][0]["core_grade"], "P4")
        self.assertEqual(result["metrics"][0]["recovery"]["candidate_time"], "2026-11-02T11:31:00+08:00")
        self.assertEqual(result["metrics"][0]["fault_window"]["start"], "2026-11-02T11:20:00+08:00")
        self.assertEqual(result["metrics"][0]["fault_window"]["recovery_start"], "2026-11-02T11:31:00+08:00")
        self.assertEqual(result["metrics"][0]["fault_window"]["fault_end"], "2026-11-02T11:30:00+08:00")
        self.assertEqual(result["metrics"][0]["fault_window"]["minute_bucket_count"], result["metrics"][0]["duration_minutes"])
        self.assertEqual(result["metrics"][0]["baseline"]["selected_date"], "2026-10-26")
        self.assertEqual(result["evidence"][0]["standard"]["resource_id"], "2")
        self.assertIn("最终等级", " ".join(result["uncertainties"]))

    def test_multi_business_case_keeps_line_results_separate_and_selects_highest(self):
        catalog = [
            MetricSpec("企业级", "enterprise_pickup", "接驾量", "https://cooper.didichuxing.com/knowledge/1/2", "https://monitor.example/enterprise", {"city": "0"}),
            MetricSpec("网约车", "ride_finish", "完单量", "https://cooper.didichuxing.com/knowledge/1/3", "https://monitor.example/ride", {"area": "0"}),
        ]
        result = grade_normalized_case(
            {
                "incident_id": "multi-1",
                "incident_time": "2026-11-02 11:20:00",
                "timezone": "Asia/Shanghai",
                "businesses": [
                    {"business": "企业级", "impact_metrics": ["接驾量"], "end_time": "2026-11-02 11:30:00", "baseline_date": "2026-10-26", "impact_of_daily_total": 0.03},
                    {"business": "网约车", "impact_metrics": ["完单量"], "end_time": "2026-11-02 11:30:00", "baseline_date": "2026-10-19"},
                ],
            },
            cooper=FakeCooper(), observe=FakeObserve(), catalog=catalog,
        )
        self.assertEqual([line["business"] for line in result["business_results"]], ["企业级", "网约车"])
        self.assertEqual([line["metrics"][0]["metric_name"] for line in result["business_results"]], ["接驾量", "完单量"])
        self.assertEqual([line["metrics"][0]["baseline"]["selected_date"] for line in result["business_results"]], ["2026-10-26", "2026-10-19"])
        self.assertEqual(result["business_results"][0]["highest_core_grade"], "P5")
        self.assertEqual(result["business_results"][1]["highest_core_grade"], "P3")
        self.assertEqual(result["highest_core_grade"], "P3")
        self.assertIsNone(result["final_grade"])
        self.assertEqual(result["status"], "pending")

    def test_one_business_mapping_failure_does_not_skip_other_business(self):
        result = grade_normalized_case(
            {
                "incident_id": "multi-2",
                "incident_time": "2026-11-02 11:20:00",
                "timezone": "Asia/Shanghai",
                "businesses": [
                    {"business": "未登记业务", "impact_metrics": ["指标"]},
                    {"business": "网约车", "impact_metrics": ["完单量"], "end_time": "2026-11-02 11:30:00", "baseline_date": "2026-10-26"},
                ],
            },
            cooper=FakeCooper(), observe=FakeObserve(), catalog=[MetricSpec(
                business="网约车", metric_name="ride_finish", display_name="完单量",
                standard_url="https://cooper.didichuxing.com/knowledge/1/3",
                dashboard_url="https://monitor.example/ride", dimensions={"area": "0"},
            )],
        )
        self.assertEqual(result["business_results"][0]["status"], "blocked")
        self.assertEqual(result["business_results"][1]["business"], "网约车")
        self.assertEqual(result["business_results"][1]["adapter_status"], "connected")
        self.assertEqual(result["status"], "blocked")
        self.assertIsNone(result["final_grade"])

    def test_partial_metric_failure_suppresses_top_level_grade(self):
        result = compute_result(
            {"incident_id": "i-2", "evidence": []},
            [{
                "metric_name": "完单量", "value_field": "num",
                "records": [{"__time": "2026-11-02T11:20:00+08:00", "num": "bad"}],
                "core_grade": "P2", "drop_ratio": 0.5, "duration_minutes": 10,
            }, {"metric_name": "呼叫量"}],
            "2026-11-12",
        )
        self.assertEqual(result["status"], "blocked")
        self.assertIsNone(result["final_grade"])


if __name__ == "__main__":
    unittest.main()
