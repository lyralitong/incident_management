import json
import os
import sys
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent))

from grading_workflow import compute_result
from incident_grading_adapter import (
    AdapterError,
    MetricSpec,
    ObserveClient,
    evaluate_core_grade,
    grade_normalized_case,
    load_catalog,
    normalize_records,
    resolve_dws_wrapper,
    resolve_specs,
    _baseline_candidates_unstable,
    _candidate_baselines,
    _detect_fault_start,
)
from report_renderer import render_incident_grading_report


class FakeCooper:
    def fetch_knowledge_page(self, resource_id):
        return {"resource_id": resource_id, "content": "定级标准正文", "source": "fixture"}


class FinancialLossCooper:
    def fetch_knowledge_page(self, resource_id):
        return {
            "resource_id": resource_id,
            "content": "## 3.4 资损标准\n| P1 | 事故期间造成公司无法挽回的经济损失 600万元人民币 |\n| P2 | 事故期间造成公司无法挽回的经济损失 400万元人民币 |\n| P3 | 事故期间造成公司无法挽回的经济损失 200万元人民币 |\n| P4 | 事故期间造成公司无法挽回的经济损失 100万元人民币 |",
            "source": "fixture",
        }


class FakeObserve:
    def query_timeseries(self, metric, start, end, dimensions, granularity="MINUTE"):
        if granularity == "DAY":
            return [{"__time": start.isoformat(), "num": 144000}]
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


class NoObserve:
    def query_timeseries(self, *args, **kwargs):
        raise AssertionError("直接定级路径不应查询业务大盘")


class RenewedDeclineObserve(FakeObserve):
    def query_timeseries(self, metric, start, end, dimensions, granularity="MINUTE"):
        rows = super().query_timeseries(metric, start, end, dimensions, granularity)
        if granularity == "MINUTE":
            for row in rows:
                if row["__time"].startswith("2026-11-02"):
                    minute = row["__time"][11:16]
                    row["num"] = {"11:36": 72, "11:37": 68, "11:38": 59}.get(minute, row["num"])
        return rows


class BaselineSimilarityObserve:
    def __init__(self, matching_offset=7):
        self.matching_offset = matching_offset
        self.requested_dates = []

    def query_timeseries(self, metric, start, end, dimensions, granularity="MINUTE"):
        if granularity == "DAY":
            return [{"__time": start.isoformat(), "num": 100000}]
        self.requested_dates.append(start.date().isoformat())
        rows = []
        cursor = start
        while cursor <= end:
            day_offset = (datetime(2026, 11, 2, tzinfo=cursor.tzinfo).date() - cursor.date()).days
            if day_offset == self.matching_offset and cursor.hour < 12:
                minute = int((cursor - cursor.replace(hour=8, minute=0)).total_seconds() // 60)
                value = 100 + minute % 7
            elif cursor.hour < 12:
                value = 300 + day_offset
            else:
                value = 100
            rows.append({"__time": cursor.isoformat(), "num": value})
            cursor += timedelta(minutes=1)
        return rows


class IncidentGradingAdapterTests(unittest.TestCase):
    def test_dws_wrapper_expands_home_and_prefers_environment_override(self):
        with tempfile.TemporaryDirectory() as temporary_directory:
            with patch.dict(os.environ, {"HOME": temporary_directory, "DWS_WRAPPER": "~/custom/dws.sh"}):
                self.assertEqual(
                    resolve_dws_wrapper(),
                    Path(temporary_directory) / "custom/dws.sh",
                )

    def test_dws_wrapper_auto_detects_supported_skill_install_paths(self):
        with tempfile.TemporaryDirectory() as temporary_directory:
            wrapper = Path(temporary_directory) / ".agents/skills/smartwork-cli/smartwork-shared/assets/dws-unix.sh"
            wrapper.parent.mkdir(parents=True)
            wrapper.touch()
            with patch.dict(os.environ, {"HOME": temporary_directory}, clear=True):
                self.assertEqual(resolve_dws_wrapper(), wrapper)

    def test_normalize_records_selects_num_and_rejects_duplicate_minutes(self):
        rows, field = normalize_records([{"__time": "2026-11-02T11:20:00+08:00", "num": 12}])
        self.assertEqual(field, "num")
        self.assertEqual(rows[0]["num"], 12)
        with self.assertRaisesRegex(AdapterError, "重复分钟"):
            normalize_records([
                {"__time": "2026-11-02T11:20:00+08:00", "num": 12},
                {"__time": "2026-11-02T11:20:00+08:00", "num": 13},
            ])

    def test_normalize_records_accepts_a_single_business_named_numeric_field(self):
        rows, field = normalize_records([{"__time": "2026-11-02T11:20:00+08:00", "订单支付量": 12}])
        self.assertEqual(field, "订单支付量")
        self.assertEqual(rows[0][field], 12)

    def test_normalize_records_applies_a_requested_field_without_falling_back(self):
        rows = [{"__time": "2026-05-26T17:12:00+08:00", "num": 1, "实时完单量": 13}]
        normalized, field = normalize_records(rows, value_field="实时完单量")
        self.assertEqual(field, "实时完单量")
        self.assertEqual(normalized[0][field], 13)
        with self.assertRaisesRegex(AdapterError, "缺少指定数值字段"):
            normalize_records(rows, value_field="完单量")

    def test_observe_client_preserves_dashboard_filter_json_as_a_string(self):
        def run(command, **kwargs):
            self.assertEqual(command[:4], ["mcporter", "call", "observe-cn.woater_query_metric_timeseries", "--args"])
            self.assertEqual(json.loads(command[4]), {
                "metric": "freight_order_finish_cnt", "__time": "MINUTE",
                "startTime": "'2026-05-26 17:12:00'", "endTime": "'2026-05-26 17:13:00'",
                "extra_query": json.dumps({"freight_transport_id": "-1", "district": "'市区','郊区','全部'"},
                                          ensure_ascii=False, separators=(",", ":")),
            })
            return SimpleNamespace(stdout='[{"num":13}]', returncode=0)

        start = datetime.fromisoformat("2026-05-26T17:12:00+08:00")
        result = ObserveClient(runner=run).query_timeseries(
            "freight_order_finish_cnt", start, start + timedelta(minutes=1),
            {"freight_transport_id": "-1", "district": ["'市区'", "'郊区'", "'全部'"]},
        )
        self.assertEqual(result, [{"num": 13}])

    def test_core_policy_returns_grade_with_auditable_reason(self):
        result = evaluate_core_grade(
            business="货运", drop_ratio=0.30, duration_minutes=11,
            daily_impact_ratio=None, standard_url="https://example/standard",
            metric_name="完单量",
        )
        self.assertEqual(result["core_grade"], "P4")
        self.assertIn("下跌比例", result["reason"])

    def test_direct_data_grade_fetches_standard_without_monitoring(self):
        result = grade_normalized_case(
            {
                "incident_time": "2026-11-02 11:20:00",
                "businesses": [{
                    "business": "数据",
                    "incident_category": "data",
                    "direct_assessment": {
                        "grade": "P2", "standard_clause": "P2 数据质量影响范围条款",
                        "reason": "命中标准 P2 数据质量影响范围条款",
                        "evidence": ["受影响数据表 3 张", "下游任务延迟 40 分钟"],
                    },
                }],
            },
            cooper=FakeCooper(), observe=NoObserve(), catalog=[],
        )
        self.assertEqual(result["status"], "computed")
        self.assertEqual(result["final_grade"], "P2")
        self.assertEqual(result["business_results"][0]["grading_factors"][0]["category"], "data")

    def test_monitoring_false_positive_is_p7_and_missed_alert_inherits_grade(self):
        false_positive = grade_normalized_case(
            {"businesses": [{"business": "网约车", "incident_category": "monitoring_alert", "monitoring_alert_outcome": "false_positive"}]},
            cooper=FakeCooper(), observe=NoObserve(), catalog=[],
        )
        missed_alert = grade_normalized_case(
            {"businesses": [{"business": "网约车", "incident_category": "monitoring_alert", "monitoring_alert_outcome": "missed_alert", "inherited_business_grade": "P3"}]},
            cooper=FakeCooper(), observe=NoObserve(), catalog=[],
        )
        self.assertEqual(false_positive["final_grade"], "P7")
        self.assertEqual(missed_alert["final_grade"], "P3")

    def test_financial_loss_uses_business_standard_and_requires_amount_and_currency(self):
        result = grade_normalized_case(
            {"businesses": [{
                "business": "企业级", "incident_category": "financial_loss",
                "loss_amount": "12500", "currency": "CNY",
                "direct_assessment": {
                    "grade": "P2", "standard_clause": "P2 资损金额区间",
                    "reason": "资损金额 12500 CNY 命中企业级标准 P2 区间",
                    "evidence": ["财务核算金额 12500 CNY"],
                },
            }]},
            cooper=FakeCooper(), observe=NoObserve(), catalog=[MetricSpec(
                "企业级", "unused", "unused", "https://cooper.didichuxing.com/knowledge/1/222", "", {},
            )],
        )
        self.assertEqual(result["final_grade"], "P2")
        self.assertEqual(result["business_results"][0]["grading_factors"][0]["loss_amount"], "12500")

    def test_partial_direct_result_reports_completed_business_grade(self):
        result = grade_normalized_case(
            {"businesses": [
                {"business": "数据", "incident_category": "data", "direct_assessment": {"grade": "P2", "standard_clause": "P2 条款", "reason": "命中 P2 条款", "evidence": ["证据"]}},
                {"business": "未知业务", "incident_category": "financial_loss", "loss_amount": 500, "currency": "CNY", "direct_assessment": {"grade": "P1", "standard_clause": "P1 资损条款", "reason": "命中 P1 资损条款", "evidence": ["事实"]}},
            ]},
            cooper=FakeCooper(), observe=NoObserve(), catalog=[],
        )
        self.assertEqual(result["status"], "computed")
        self.assertEqual(result["final_grade"], "P2")
        self.assertEqual(result["final_grade_scope"], "available_businesses")

    def test_baseline_selection_expands_only_if_the_first_two_curves_are_not_close(self):
        incident = datetime(2026, 11, 2, 12, tzinfo=timezone(timedelta(hours=8)))
        reference = {
            incident - timedelta(hours=4) + timedelta(minutes=i): Decimal(100 + i % 7)
            for i in range(-10, 230)
        }
        for matching_offset, stage, best_date, dates in (
            (7, "recent", "2026-10-26", ["2026-11-01", "2026-10-26"]),
            (14, "expanded", "2026-10-19", ["2026-11-01", "2026-10-26", "2026-10-19", "2026-10-12"]),
        ):
            with self.subTest(stage=stage):
                observe = BaselineSimilarityObserve(matching_offset)
                info, _ = _candidate_baselines(
                    observe=observe,
                    spec=MetricSpec("网约车", "ride_finish", "完单量", "https://cooper.example/knowledge/1/2", "https://monitor.example", {}),
                    reference=incident, observation_end=incident + timedelta(minutes=14),
                    actual=reference, preferred_date="2026-11-01",
                )
                self.assertEqual(observe.requested_dates, dates)
                self.assertEqual(info["selection_stage"], stage)
                self.assertEqual(info["selected_date"], best_date)
                self.assertLess(float(info["selected"]["four_hour_curve_deviation"]), 0.01)

    def test_baseline_replay_accepts_partial_overlap_and_prefers_last_week_on_tie(self):
        observe = FakeObserve()
        original_query = observe.query_timeseries
        gaps = {
            "2026-11-02T07:10:00+08:00",
            "2026-11-02T11:09:00+08:00",
            "2026-10-26T08:00:00+08:00",
        }

        def with_gaps(*args, **kwargs):
            return [row for row in original_query(*args, **kwargs) if row["__time"] not in gaps]

        observe.query_timeseries = with_gaps
        result = grade_normalized_case({
            "business": "货运", "incident_time": "2026-11-02 11:20", "end_time": "2026-11-02 11:30",
            "baseline_date": "2026-11-01", "impact_metrics": ["完单量"],
        }, cooper=FakeCooper(), observe=observe, catalog=[
            MetricSpec("货运", "freight_order_finish_cnt", "完单量",
                       "https://cooper.didichuxing.com/knowledge/1/2", "https://monitor.example", {}),
        ])
        metric = result["metrics"][0]
        self.assertEqual(metric["fault_window"]["start"], "2026-11-02T11:19:00+08:00")
        baseline = metric["baseline"]
        self.assertEqual(baseline["selected_date"], "2026-10-26")
        self.assertEqual(
            [(c["curve_comparison_window"]["minute_points"], c["four_hour_curve_deviation"])
             for c in baseline["candidates"]],
            [(238, "0"), (237, "0")],
        )
        self.assertIn("同分钟配对 237/240", render_incident_grading_report(result))

    def test_baseline_error_denominator_uses_only_matched_actual_minutes(self):
        incident = datetime(2026, 11, 2, 11, 20, tzinfo=timezone(timedelta(hours=8)))
        actual = {
            incident - timedelta(minutes=250): Decimal(110),
            incident - timedelta(minutes=249): Decimal(900),
        }
        observe = FakeObserve()
        original_query = observe.query_timeseries

        def with_unmatched_minute(*args, **kwargs):
            return [row for row in original_query(*args, **kwargs) if "T07:11:00+" not in row["__time"]]

        observe.query_timeseries = with_unmatched_minute
        info, _ = _candidate_baselines(
            observe=observe, spec=MetricSpec("货运", "finish", "完单量", "", "", {}),
            reference=incident, observation_end=incident + timedelta(minutes=14), actual=actual,
        )
        self.assertEqual(info["selected"]["curve_comparison_window"]["minute_points"], 1)
        self.assertEqual(Decimal(info["selected"]["four_hour_curve_deviation"]), Decimal(10) / 110)

    def test_onset_tracks_same_minute_baseline_and_rejects_natural_decline(self):
        incident = datetime(2026, 11, 2, 12, tzinfo=timezone(timedelta(hours=8)))
        baseline = {incident + timedelta(minutes=i): Decimal(100 - (i + 11) * 2) for i in range(-11, 15)}
        with self.assertRaisesRegex(AdapterError, "相对所选基线"):
            _detect_fault_start(baseline, baseline, incident)
        actual = dict(baseline)
        for i, shortfall in enumerate((2, 5, 11, 12, 15)):
            actual[incident + timedelta(minutes=i + 1)] -= shortfall
        start, evidence, _ = _detect_fault_start(actual, baseline, incident)
        self.assertEqual(start, incident + timedelta(minutes=1))
        self.assertEqual(evidence[1]["baseline_value"], str(baseline[start]))

    def test_onset_uses_earliest_supported_drop_despite_short_rebounds(self):
        reference = datetime(2026, 4, 14, 19, 17, tzinfo=timezone(timedelta(hours=8)))
        times = [reference + timedelta(minutes=i) for i in range(-11, 15)]
        actual = dict.fromkeys(times, Decimal(5500))
        baseline = dict.fromkeys(times, Decimal(5500))
        for i, (observed, expected) in enumerate(
            zip((5351, 5254, 5312, 4869, 5127, 4607), (5525, 5429, 5660, 5392, 5473, 5438))
        ):
            actual[reference + timedelta(minutes=i)] = Decimal(observed)
            baseline[reference + timedelta(minutes=i)] = Decimal(expected)
        start, evidence, _ = _detect_fault_start(actual, baseline, reference)
        self.assertEqual(start, reference)
        self.assertEqual([int(point["value"]) for point in evidence], [5500, 5351, 5254, 5312, 4869, 5127])

    def test_onset_uses_overall_decline_without_a_fixed_low_value_threshold(self):
        reference = datetime(2026, 4, 14, 19, 17, tzinfo=timezone(timedelta(hours=8)))
        times = [reference + timedelta(minutes=i) for i in range(-11, 15)]
        baseline = dict.fromkeys(times, Decimal(100))
        actual = dict(baseline)
        actual[reference + timedelta(minutes=1)] = Decimal(92)
        with self.assertRaisesRegex(AdapterError, "明确受损起点"):
            _detect_fault_start(actual, baseline, reference)
        for i, value in enumerate((98, 99, 97, 97, 96), start=1):
            actual[reference + timedelta(minutes=i)] = Decimal(value)
        start, _, _ = _detect_fault_start(actual, baseline, reference)
        self.assertEqual(start, reference + timedelta(minutes=1))

    def test_ride_hailing_onsets_skip_preceding_normal_fluctuations(self):
        reference = datetime(2026, 5, 26, 17, 10, tzinfo=timezone(timedelta(hours=8)))
        for metric, rows in (
            ("呼叫量", [
                (47831, 48458), (48174, 48209), (47556, 47961), (46848, 47344),
                (46725, 46553), (46073, 46119), (45579, 45844), (37887, 45605),
                (18374, 45024), (20485, 44748), (21793, 44760), (23049, 44701),
            ]),
            ("完单量", [
                (28050, 28551), (28367, 28437), (28241, 28399), (28447, 28582),
                (28879, 29200), (29414, 29360), (24459, 29580), (14802, 29617),
                (15110, 30184), (15103, 30197), (15557, 30905), (15460, 31221),
            ]),
        ):
            with self.subTest(metric=metric):
                # Align both measured declines to the 17:11 sample at index seven/six.
                decline_index = 7 if metric == "呼叫量" else 6
                times = [reference + timedelta(minutes=i - decline_index + 1) for i in range(len(rows))]
                actual = {t: Decimal(row[0]) for t, row in zip(times, rows)}
                baseline = {t: Decimal(row[1]) for t, row in zip(times, rows)}
                onset, evidence, _ = _detect_fault_start(actual, baseline, reference)
                self.assertEqual(onset, reference + timedelta(minutes=1))
                self.assertEqual(datetime.fromisoformat(evidence[0]["time"]), reference)
                self.assertEqual(datetime.fromisoformat(evidence[1]["time"]), onset)

    def test_onset_noise_band_uses_paired_pre_fault_volatility(self):
        reference = datetime(2026, 5, 26, 17, 10, tzinfo=timezone(timedelta(hours=8)))
        times = [reference + timedelta(minutes=i) for i in range(-70, 15)]
        baseline = dict.fromkeys(times, Decimal(100))
        actual = {
            time: Decimal((96, 98, 100, 102, 104)[i % 5]) if i < 60 else Decimal(100)
            for i, time in enumerate(times)
        }
        for i, value in enumerate((97, 92, 88, 100, 101), start=1):
            actual[reference + timedelta(minutes=i)] = Decimal(value)
        onset, _, floor = _detect_fault_start(actual, baseline, reference)
        self.assertEqual(floor, Decimal("0.94"))
        self.assertEqual(onset, reference + timedelta(minutes=2))

    def test_onset_excludes_decline_while_actual_is_above_normal(self):
        reference = datetime(2026, 4, 14, 19, 17, tzinfo=timezone(timedelta(hours=8)))
        times = [reference + timedelta(minutes=i) for i in range(-11, 15)]
        baseline = dict.fromkeys(times, Decimal(100))
        actual = dict.fromkeys(times, Decimal(123))
        for i, value in enumerate((113, 105, 99, 95, 90, 85, 80), start=-1):
            actual[reference + timedelta(minutes=i)] = Decimal(value)
        start, evidence, _ = _detect_fault_start(actual, baseline, reference)
        self.assertEqual(start, reference + timedelta(minutes=1))
        self.assertEqual([point["value"] for point in evidence[:2]], ["105", "99"])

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

    def test_freight_under_p4_reports_p5(self):
        result = evaluate_core_grade(
            business="货运", drop_ratio=0.8008699855, duration_minutes=7,
            daily_impact_ratio=0.0072135791, standard_url="https://example/standard",
            metric_name="发单量",
        )
        self.assertEqual(result["status"], "computed")
        self.assertEqual(result["core_grade"], "P5")
        self.assertIn("下一档 P5", result["reason"])

    def test_payment_card_uses_actual_incident_day_total(self):
        inputs = {
            "business": "滴滴支付",
            "drop_ratio": Decimal("0.0606"),
            "duration_minutes": 158,
            "daily_impact_ratio": Decimal("0.001"),
            "standard_url": "https://example/payment",
            "metric_name": "绑卡成功量",
            "metric_id": "huoyan_biface_ddpay_bind_card_success_count",
            "impact_units": 575,
        }
        self.assertIsNone(evaluate_core_grade(**inputs)["core_grade"])
        result = evaluate_core_grade(**inputs, incident_day_total=68032)
        self.assertEqual(result["core_grade"], "P6")
        self.assertIn("68,032", result["reason"])
        self.assertIn("0.84519%", result["reason"])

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

    def test_catalog_matches_standard_metric_label(self):
        catalog = load_catalog()
        self.assertEqual([spec.metric_name for spec in resolve_specs("货运", ["完单量"], catalog)],
                         ["freight_order_finish_cnt"])
        self.assertEqual([spec.metric_name for spec in resolve_specs("海棠湾", ["发单数", "结束订单数"], catalog)],
                         ["huoyan_biface_htw_order_pub", "huoyan_biface_htw_order_sent"])
        specs = resolve_specs("花小猪", ["呼叫量"], catalog)
        self.assertEqual(len(specs), 1)
        self.assertEqual(specs[0].standard_metric_name, "呼叫量")
        enterprise_specs = resolve_specs("企业级", ["呼叫量"], catalog)
        self.assertEqual(len(enterprise_specs), 1)
        self.assertEqual(enterprise_specs[0].standard_metric_name, "呼叫量")
        payment_specs = resolve_specs("滴滴支付", ["绑卡成功量", "影响GMV"], catalog)
        self.assertEqual(len(payment_specs), 1)

    def test_unmapped_metric_is_retained_and_historical_expected_values_do_not_grade_it(self):
        result = grade_normalized_case(
            {
                "business": "网约车", "incident_time": "2026-11-02 11:20:00",
                "impact_metrics": ["完单量", "不存在的指标"],
                "expected": {"grade": "P0"}, "impact_ratio": "100%", "impact_of_daily_total": "10%",
            },
            cooper=FakeCooper(), observe=FakeObserve(),
            catalog=[MetricSpec("网约车", "ride_finish", "完单量",
                                "https://cooper.didichuxing.com/knowledge/1/3", "https://monitor.example/ride", {})],
        )
        self.assertEqual([item["metric_name"] for item in result["metrics"]], ["完单量", "不存在的指标"])
        self.assertEqual(result["final_grade"], "P3")
        self.assertEqual(result["metrics"][1]["status"], "blocked")
        self.assertEqual(result["status"], "computed")
        self.assertEqual(result["business_results"][0]["final_grade"], "P3")
        self.assertEqual(result["unresolved_businesses"], ["网约车"])
        self.assertIn("大盘映射", result["metrics"][1]["review_items"][0])

    def test_financial_loss_matches_parent_business_standard_and_amount(self):
        result = grade_normalized_case(
            {"businesses": [{
                "business": "网约车-出租车", "incident_category": "financial_loss",
                "loss_amount": "2802915.25", "currency": "CNY",
            }]},
            cooper=FinancialLossCooper(), observe=NoObserve(), catalog=[MetricSpec(
                "网约车", "unused", "unused", "https://cooper.didichuxing.com/knowledge/1/222", "", {},
            )],
        )
        self.assertEqual(result["final_grade"], "P3")
        self.assertIn("200万元人民币", result["business_results"][0]["grading_factors"][0]["standard_clause"])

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
        self.assertEqual(result["status"], "computed")
        self.assertEqual(result["final_grade"], "P4")
        self.assertEqual(result["final_grade_scope"], "available_businesses")
        self.assertEqual(result["metrics"][0]["core_grade"], "P4")
        self.assertEqual(result["metrics"][0]["recovery"]["candidate_time"], "2026-11-02T11:31:00+08:00")
        self.assertEqual(result["metrics"][0]["fault_window"]["start"], "2026-11-02T11:19:00+08:00")
        self.assertEqual(result["metrics"][0]["fault_window"]["recovery_start"], "2026-11-02T11:31:00+08:00")
        self.assertEqual(result["metrics"][0]["fault_window"]["fault_end"], "2026-11-02T11:30:00+08:00")
        self.assertEqual(result["metrics"][0]["fault_window"]["recovery_time"], "2026-11-02T11:30:00+08:00")
        self.assertEqual(result["metrics"][0]["duration_minutes"], 11)
        self.assertEqual(result["metrics"][0]["fault_window"]["minute_bucket_count"], 11)
        self.assertEqual(result["metrics"][0]["fault_window"]["first_affected_minute"], "2026-11-02T11:20:00+08:00")
        self.assertFalse(result["metrics"][0]["fault_window"]["window_start_inclusive"])
        self.assertEqual(result["metrics"][0]["baseline"]["actual_total"], "770")
        self.assertEqual(result["metrics"][0]["baseline"]["baseline_total"], "1100")
        self.assertEqual(result["metrics"][0]["baseline"]["selected_date"], "2026-10-26")
        self.assertEqual(result["evidence"][0]["standard"]["resource_id"], "2")
        self.assertEqual(result["business_results"][0]["final_grade"], "P4")
        self.assertIn("核心功能", result["business_results"][0]["unassessed_dimensions"])
        self.assertEqual(result["unresolved_businesses"], [])

    def test_freight_finish_retains_supported_onset_when_later_minutes_are_missing(self):
        class FreightFinishObserve:
            def query_timeseries(self, metric, start, end, dimensions, granularity="MINUTE"):
                if granularity == "DAY":
                    raise AssertionError("故障结束点未确认时不查询基线日总量")
                samples = {
                    "17:10": (41, 34), "17:11": (27, 36), "17:12": (1, 38),
                    "17:13": (1, 33), "17:14": (2, 39), "17:15": (None, 34),
                    "17:16": (3, 40), "17:17": (None, 34), "17:18": (26, 36),
                    "17:19": (75, 42),
                }
                rows = []
                cursor = start
                while cursor < end:
                    if cursor.date().isoformat() == "2026-05-26":
                        observed = (63, 84, 100, 116, 132)[cursor.minute % 5]
                        value = samples.get(cursor.strftime("%H:%M"), (observed, 100))[0]
                    else:
                        value = samples.get(cursor.strftime("%H:%M"), (100, 100))[1]
                    if value is not None:
                        rows.append({"__time": cursor.isoformat(), "num": value})
                    cursor += timedelta(minutes=1)
                return rows

        result = grade_normalized_case(
            {"business": "货运", "incident_time": "2026-05-26 17:10",
             "impact_metrics": ["完单量"], "baseline_date": "2026-05-25", "baseline_date_mode": "fixed"},
            cooper=FakeCooper(), observe=FreightFinishObserve(), catalog=[
                MetricSpec("货运", "freight_order_finish_cnt", "货运实时完单量",
                           "https://cooper.example/knowledge/1/2", "https://monitor.example", {})
            ],
        )
        metric = result["metrics"][0]
        window = metric["fault_window"]
        self.assertEqual(metric["status"], "pending")
        self.assertEqual(window["start"], "2026-05-26T17:10:00+08:00")
        self.assertEqual(window["first_affected_minute"], "2026-05-26T17:11:00+08:00")
        self.assertIn("75.00%", window["start_basis"])
        self.assertIn("实际量继续跌至 1", window["start_basis"])
        self.assertEqual(window["observation_gap"], "2026-05-26T17:15:00+08:00")
        self.assertIsNone(window["fault_end"])
        self.assertIsNone(metric["core_grade"])
        self.assertIsNone(metric["baseline"].get("impact_units"))
        gap_evidence = result["evidence"][0]["error"]
        self.assertIn("17:15、17:17 缺分钟", gap_evidence)
        self.assertIn("17:18→17:19 已观测到回升，实际量由 26 升至 75", gap_evidence)
        self.assertIn(gap_evidence, render_incident_grading_report(result))

    def test_matching_verified_dispatch_samples_preserve_window_and_p5(self):
        class DispatchObserve:
            def query_timeseries(self, metric, start, end, dimensions, granularity="MINUTE"):
                if granularity == "DAY":
                    return [{"__time": start.isoformat(), "num": 1_267_200}]
                affected = [755, 96, 95, 85, 75, 70, 60]
                rows = []
                cursor = start
                while cursor < end:
                    value = 880
                    if cursor.date().isoformat() == "2026-05-26" and cursor.hour == 17 and 11 <= cursor.minute <= 17:
                        value = affected[cursor.minute - 11]
                    if cursor.date().isoformat() == "2026-05-05" and cursor.hour == 17:
                        value = {12: 904, 17: 903}.get(cursor.minute, value)
                    rows.append({"__time": cursor.isoformat(), "num": value})
                    cursor += timedelta(minutes=1)
                return rows

        metric_id = "freight_order_create_and_dispatch_cnt"
        payloads = []
        result = grade_normalized_case(
            {"business": "货运", "incident_time": "2026-05-26 17:10", "baseline_date": "2026-05-05",
             "baseline_date_mode": "fixed", "verified_metric_values": {metric_id: {
                 "2026-05-26 17:12:00": 96, "2026-05-05 17:12:00": 904,
             }}},
            cooper=FakeCooper(), observe=DispatchObserve(), evidence_payloads=payloads, catalog=[
                MetricSpec("货运", metric_id, "货运实时发单成功量", "", "https://monitor.example", {})
            ],
        )
        self.assertEqual(result["final_grade"], "P5")
        baseline = result["metrics"][0]["baseline"]
        self.assertEqual((baseline["actual_total"], baseline["baseline_total"], baseline["impact_units"]),
                         ("1236", "6207", "4971"))
        evidence = result["evidence"][0]
        self.assertFalse(evidence.get("verified_metric_conflict"))
        self.assertEqual([point["original_value"] for point in evidence["verified_metric_values"]], ["904", "96"])
        self.assertEqual(payloads[0]["verified_comparison"][0]["impact_units"], "808")

    def test_conflicting_verified_finish_samples_produce_impact_without_mixing_curves(self):
        class FinishObserve:
            def query_timeseries(self, metric, start, end, dimensions, granularity="MINUTE"):
                if granularity != "MINUTE":
                    raise AssertionError("未确认时段时不得读取全天总量")
                rows = []
                while start < end:
                    value = 100
                    if start.hour == 17 and start.minute == 12:
                        value = 13 if start.day == 26 else 485
                    rows.append({"__time": start.isoformat(), "num": value})
                    start += timedelta(minutes=1)
                return rows

        metric_id = "freight_order_finish_cnt"
        payloads = []
        result = grade_normalized_case(
            {"business": "货运", "incident_time": "2026-05-26 17:10", "verified_metric_values": {metric_id: {
                "2026-05-26 17:12:00": 13, "2026-05-25 17:12:00": 508,
            }}}, cooper=FakeCooper(), observe=FinishObserve(), evidence_payloads=payloads, catalog=[
                MetricSpec("货运", metric_id, "货运实时完单量", "", "https://monitor.example", {})
            ],
        )
        metric = result["metrics"][0]
        evidence = result["evidence"][0]
        self.assertEqual(metric["status"], "pending")
        self.assertEqual(metric["metric_id"], metric_id)
        self.assertIsNone(metric["fault_window"]["start"])
        self.assertIn("用户确认值 508，监控 num 为 485", metric["policy_evaluation"]["reason"])
        self.assertTrue(evidence["verified_metric_conflict"])
        self.assertEqual([point["original_value"] for point in evidence["verified_metric_values"]], ["485", "13"])
        comparison = evidence["verified_comparison"][0]
        self.assertEqual(comparison["impact_units"], "495")
        self.assertEqual(f"{Decimal(comparison['drop_ratio']):.2%}", "97.44%")
        self.assertEqual(payloads, [])

    def test_confirmed_finish_field_replaces_only_verified_baseline_minute(self):
        class FinishObserve:
            def query_timeseries(self, metric, start, end, dimensions, granularity="MINUTE"):
                if granularity == "DAY":
                    return [{"__time": start.isoformat(), "num": 500_000, "order_cnt": 900_000}]
                if start.day not in {25, 26}:
                    raise AssertionError("已按指标指定基线日期，不应查询其他历史日期")
                affected = [250, 13, 10, 8, 7, 6, 5]
                rows = []
                cursor = start
                while cursor < end:
                    value = 500
                    if cursor.hour == 17:
                        if cursor.day == 26 and 11 <= cursor.minute <= 17:
                            value = affected[cursor.minute - 11]
                        if cursor.day == 25 and cursor.minute == 12:
                            value = 485
                    rows.append({"__time": cursor.isoformat(), "num": value, "order_cnt": value * 2})
                    cursor += timedelta(minutes=1)
                return rows

        metric_id = "freight_order_finish_cnt"
        payloads = []
        result = grade_normalized_case(
            {"business": "货运", "incident_time": "2026-05-26 17:10", "baseline_date": "2026-05-05",
             "metric_baseline_dates": {metric_id: "2026-05-25"}, "metric_value_fields": {metric_id: "num"},
             "verified_metric_values": {metric_id: {"2026-05-26 17:12:00": 13, "2026-05-25 17:12:00": 508}}},
            cooper=FakeCooper(), observe=FinishObserve(), evidence_payloads=payloads, catalog=[
                MetricSpec("货运", metric_id, "货运实时完单量", "", "https://monitor.example", {"freight": "all"})
            ],
        )
        metric = result["metrics"][0]
        baseline = metric["baseline"]
        self.assertEqual(metric["core_grade"], "P5")
        self.assertEqual((baseline["selected_date"], baseline["selection_mode"]), ("2026-05-25", "fixed"))
        self.assertEqual((baseline["actual_total"], baseline["baseline_total"], baseline["impact_units"], baseline["daily_total"]),
                         ("299", "3508", "3209", "500000"))
        evidence = result["evidence"][0]
        self.assertEqual(evidence["verified_metric_conflict_resolution"], "same_field_point_correction")
        self.assertEqual([point["original_value"] for point in evidence["verified_metric_values"]], ["485", "13"])
        evidence_rows = {row["__time"][11:16]: row["num"] for row in payloads[0]["baseline_records"]}
        self.assertEqual([evidence_rows[time] for time in ("17:11", "17:12", "17:13")], [500, 508, 500])

    def test_renewed_decline_before_normal_recovery_merges_into_single_disruption(self):
        case = {"business": "网约车", "incident_time": "2026-11-02 11:20",
                "end_time": "2026-11-02 11:40", "mitigation_time": "2026-11-02 11:40",
                "impact_metrics": ["完单量"]}
        clients = {"cooper": FakeCooper(), "observe": RenewedDeclineObserve(), "catalog": [
            MetricSpec("网约车", "ride_finish", "完单量", "https://cooper.example/1/2", "https://monitor.example", {})
        ]}
        result = grade_normalized_case(case, **clients)
        metric = result["metrics"][0]
        self.assertEqual(metric["recovery"]["status"], "confirmed")
        self.assertEqual([phase["valley_value"] for phase in metric["recovery"]["phases"]], ["70", "59"])
        self.assertEqual(metric["fault_window"]["recovery_time"], "2026-11-02T11:38:00+08:00")
        self.assertEqual(metric["duration_minutes"], 19)
        self.assertEqual(metric["fault_window"]["minute_bucket_count"], 19)
        self.assertEqual(result["final_grade"], "P2")
        report = render_incident_grading_report(result)
        self.assertIn("候选谷底 2", report)
        self.assertIn("11:36:00（72 / 100）", report)
        self.assertNotIn("请确认是否由故障尚未恢复引起", report)
        self.assertEqual(len(metric["recovery"]["phases"][1]["decline_evidence"]), 5)

        case["confirmed_fault_recovery"] = {"ride_finish": "2026-11-02 11:30"}
        confirmed = grade_normalized_case(case, **clients)["metrics"][0]
        self.assertEqual(confirmed["recovery"]["status"], "confirmed_by_user")
        self.assertEqual(confirmed["fault_window"]["valley"], "2026-11-02T11:30:00+08:00")
        self.assertEqual(confirmed["fault_window"]["recovery_time"], "2026-11-02T11:30:00+08:00")
        self.assertEqual(confirmed["duration_minutes"], 11)
        self.assertEqual(confirmed["baseline"]["selected_date"], metric["baseline"]["selected_date"])
        self.assertEqual(confirmed["baseline"]["baseline_total"], "1100")

    def test_mitigation_time_is_evidence_and_never_moves_the_curve_endpoint(self):
        case = {"business": "货运", "incident_time": "2026-11-02 11:20",
                "end_time": "2026-11-02 11:30", "impact_metrics": ["完单量"]}
        catalog = [MetricSpec("货运", "finish", "完单量", "https://cooper.example/knowledge/1/2",
                              "https://monitor.example", {})]
        for action in ("11:25:15", "11:30:00", "11:34:45"):
            with self.subTest(action=action):
                payloads = []
                result = grade_normalized_case(
                    {**case, "mitigation_time": f"2026-11-02 {action}"},
                    cooper=FakeCooper(), observe=FakeObserve(), catalog=catalog, evidence_payloads=payloads,
                )
                metric = result["metrics"][0]
                window = metric["fault_window"]
                self.assertTrue(window["valley"].endswith("11:30:00+08:00"))
                self.assertTrue(window["mitigation_time"].endswith(f"{action}+08:00"))
                self.assertTrue(window["fault_end"].endswith("11:30:00+08:00"))
                self.assertEqual(window["end_basis"], "curve_valley")
                self.assertEqual(metric["duration_minutes"], 11)
                self.assertEqual(metric["baseline"]["impact_units"], "330")
                self.assertEqual(payloads[0]["fault_recovery_time"], window["fault_end"])
                self.assertEqual(payloads[0]["curve_valley"], window["valley"])
                self.assertEqual(payloads[0]["first_rising_minute"], window["recovery_start"])
                self.assertEqual(payloads[0]["first_affected_minute"], window["first_affected_minute"])
                self.assertFalse(payloads[0]["window_start_inclusive"])
                report = render_incident_grading_report(result)
                self.assertIn(f"止损动作时间：2026-11-02 {action}", report)
                self.assertIn("截至回升转折点", report)

    def test_weak_recovery_keeps_a_calculated_grade_and_specific_confirmation_question(self):
        observe = RenewedDeclineObserve()
        query = observe.query_timeseries

        def with_brief_return(*args, **kwargs):
            rows = query(*args, **kwargs)
            for row in rows:
                if row["__time"] == "2026-11-02T11:35:00+08:00":
                    row["num"] = 92
            return rows

        observe.query_timeseries = with_brief_return
        result = grade_normalized_case(
            {"business": "网约车", "incident_time": "2026-11-02 11:20", "impact_metrics": ["完单量"]},
            cooper=FakeCooper(), observe=observe, catalog=[
                MetricSpec("网约车", "ride_finish", "完单量", "https://cooper.example/1/2", "https://monitor.example", {})
            ],
        )
        metric = result["metrics"][0]
        self.assertEqual(metric["recovery"]["status"], "provisional")
        self.assertEqual(metric["fault_window"]["end_status"], "provisional")
        self.assertEqual(metric["fault_window"]["fault_end"], "2026-11-02T11:38:00+08:00")
        self.assertEqual(metric["core_grade"], "P2")
        self.assertIn("故障结束时间是否为 2026-11-02 11:38", metric["review_items"][0])
        self.assertIn("59 / 100", metric["review_items"][0])
        self.assertIn("11:30", metric["review_items"][0])

    def test_new_decline_after_a_sustained_return_does_not_extend_the_window(self):
        observe = FakeObserve()
        query = observe.query_timeseries

        def with_late_dip(*args, **kwargs):
            rows = query(*args, **kwargs)
            for row in rows:
                if row["__time"].startswith("2026-11-02T12:"):
                    minute = row["__time"][11:16]
                    row["num"] = {"12:10": 80, "12:11": 75, "12:12": 61, "12:13": 72, "12:14": 86}.get(minute, row["num"])
            return rows

        observe.query_timeseries = with_late_dip
        result = grade_normalized_case(
            {"business": "网约车", "incident_time": "2026-11-02 11:20", "impact_metrics": ["完单量"]},
            cooper=FakeCooper(), observe=observe, catalog=[
                MetricSpec("网约车", "ride_finish", "完单量", "https://cooper.example/1/2", "https://monitor.example", {})
            ],
        )
        metric = result["metrics"][0]
        self.assertEqual(metric["recovery"]["status"], "confirmed")
        self.assertEqual(metric["fault_window"]["fault_end"], "2026-11-02T11:30:00+08:00")
        self.assertEqual(metric["fault_window"]["full_recovery"], "2026-11-02T11:55:00+08:00")
        self.assertEqual(len(metric["recovery"]["phases"]), 1)
        self.assertEqual(metric["review_items"], [])

    def test_daily_data_failure_preserves_minute_impact_and_evidence(self):
        observe = FakeObserve()
        query = observe.query_timeseries

        def minutes_only(*args, **kwargs):
            if kwargs.get("granularity") == "DAY":
                raise AdapterError("日级接口不可用")
            return query(*args, **kwargs)

        observe.query_timeseries = minutes_only
        payloads = []
        result = grade_normalized_case(
            {"business": "网约车", "incident_time": "2026-11-02 11:20", "impact_metrics": ["完单量"]},
            cooper=FakeCooper(), observe=observe, evidence_payloads=payloads, catalog=[
                MetricSpec("网约车", "ride_finish", "完单量", "https://cooper.example/1/2", "https://monitor.example", {})
            ],
        )
        metric = result["metrics"][0]
        self.assertEqual(metric["fault_window"]["fault_end"], "2026-11-02T11:30:00+08:00")
        self.assertEqual(metric["baseline"]["impact_units"], "330")
        self.assertEqual(metric["drop_ratio"], "0.3")
        self.assertEqual(metric["core_grade"], "P3")
        self.assertIsNone(metric["baseline"]["daily_impact_ratio"])
        self.assertIsNone(payloads[0]["baseline_day_total"])
        self.assertIn("日级接口不可用", result["evidence"][0]["error"])

    def test_short_bounce_with_descending_tail_preserves_one_unconfirmed_valley(self):
        from grading_core import detect_fault_recovery

        times = [datetime(2026, 11, 2, 12, i, tzinfo=timezone.utc) for i in range(5)]
        actual = dict(zip(times, map(Decimal, [77, 70, 71, 69, 65])))
        phases = detect_fault_recovery(actual, dict.fromkeys(times, Decimal(100)))
        self.assertEqual(len(phases), 1)
        self.assertEqual(phases[-1]["valley_time"], times[-1].isoformat())
        self.assertIsNone(phases[-1]["candidate_time"])

    def test_local_rebounds_inside_an_overall_decline_do_not_split_it(self):
        from grading_core import detect_fault_recovery

        counts = [4869, 5127, 4607, 4645, 4848, 4704, 4374, 4417, 4259, 4434, 4105, 3927,
                  4275, 3954, 4003, 4010, 4061, 3934, 4097, 3996, 4243, 4127, 4374, 4399]
        times = [datetime(2026, 4, 14, 19, 20 + i, tzinfo=timezone.utc) for i in range(len(counts))]
        actual = dict(zip(times, map(Decimal, counts)))
        phases = detect_fault_recovery(actual, dict.fromkeys(times, Decimal(5600)))
        self.assertEqual(len(phases), 1)
        self.assertEqual(phases[0]["lowest_point"]["time"], times[11].isoformat())
        self.assertEqual(phases[0]["valley_time"], times[17].isoformat())
        self.assertEqual(phases[0]["candidate_time"], times[18].isoformat())

    def test_paired_baseline_rejects_natural_decline_after_a_recovery(self):
        from grading_core import detect_fault_recovery

        times = [datetime(2026, 11, 2, 12, i, tzinfo=timezone.utc) for i in range(14)]
        actual = dict(zip(times, map(Decimal, [71, 65, 70, 75, 80, 85, 90, 88, 85, 80, 75, 70, 68, 66])))
        baseline = dict(zip(times, map(Decimal, [100] * 7 + [97, 94, 87, 80, 73, 70, 67])))
        phases = detect_fault_recovery(actual, baseline)
        self.assertEqual(len(phases), 1)
        self.assertEqual(phases[0]["valley_time"], times[1].isoformat())
        self.assertEqual(phases[0]["candidate_time"], times[2].isoformat())

    def test_missing_full_recovery_keeps_computable_core_grade(self):
        with patch("incident_grading_adapter._detect_full_recovery", side_effect=AdapterError("恢复观察窗口不足")):
            result = grade_normalized_case(
                {
                    "business": "货运", "incident_time": "2026-11-02 11:20:00",
                    "end_time": "2026-11-02 11:30:00", "baseline_date": "2026-10-26",
                    "impact_metrics": ["完单量"],
                },
                cooper=FakeCooper(), observe=FakeObserve(), catalog=[MetricSpec(
                    "货运", "freight_order_finish_cnt", "货运实时完单量",
                    "https://cooper.didichuxing.com/knowledge/1/2", "https://monitor.example", {},
                )],
            )
        self.assertEqual(result["metrics"][0]["core_grade"], "P4")
        self.assertIsNone(result["metrics"][0]["fault_window"]["full_recovery"])
        self.assertIn("恢复观察窗口不足", " ".join(result["uncertainties"]))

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
        self.assertEqual([line["metrics"][0]["baseline"]["selected_date"] for line in result["business_results"]], ["2026-10-26", "2026-10-26"])
        self.assertEqual(result["business_results"][0]["highest_core_grade"], "P5")
        self.assertEqual(result["business_results"][1]["highest_core_grade"], "P3")
        self.assertEqual(result["highest_core_grade"], "P3")
        self.assertEqual(result["final_grade"], "P3")
        self.assertEqual(result["final_grade_scope"], "available_businesses")
        self.assertEqual(result["status"], "computed")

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
        self.assertEqual(result["status"], "computed")
        self.assertIsNotNone(result["final_grade"])
        self.assertEqual(result["final_grade_scope"], "available_businesses")

    def test_fintech_is_skipped_before_catalog_and_source_access(self):
        payloads = []
        with patch("incident_grading_adapter.load_catalog") as catalog, \
                patch("incident_grading_adapter.CooperClient") as cooper, \
                patch("incident_grading_adapter.ObserveClient") as observe:
            result = grade_normalized_case({
                "business": "  FiNTECH ",
                "incident_time": "2026-10-31 04:59:59",
                "impact_metrics": ["下单量", "呼叫量", "完单量"],
                "incident_category": "financial_loss",
            }, evidence_payloads=payloads)
        catalog.assert_not_called()
        cooper.assert_not_called()
        observe.assert_not_called()
        self.assertEqual(result["status"], "skipped")
        self.assertEqual(result["adapter_status"], "skipped")
        self.assertEqual(result["final_grade_scope"], "skipped")
        self.assertIsNone(result["final_grade"])
        self.assertEqual(result["unresolved_businesses"], [])
        self.assertEqual(result["uncertainties"], [])
        self.assertEqual(payloads, [])
        branch, = result["business_results"]
        self.assertEqual(branch["business"], "Fintech")
        self.assertIn("Fintech", branch["skip_reason"])
        self.assertEqual(branch["metrics"], [])
        self.assertEqual(branch["grading_factors"], [])
        self.assertEqual(branch["evidence"], [])

    def test_unusable_metric_data_cannot_supply_a_grade(self):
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
