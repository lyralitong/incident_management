import unittest
from datetime import datetime
from decimal import Decimal

from incident_metric_policy import evaluate_verified_metric_policy


def evaluate(business, drop, duration, daily, when="2026-05-26T17:11:00+08:00"):
    return evaluate_verified_metric_policy(
        business=business,
        drop=Decimal(drop),
        duration=duration,
        daily=Decimal(daily) if daily is not None else None,
        fault_time=datetime.fromisoformat(when),
    )


class VerifiedMetricPolicyTests(unittest.TestCase):
    def test_haitangwan_both_order_metrics_hit_p6(self):
        for drop, duration, daily in [("0.20382", 8, "0.0020008"), ("0.25594", 5, "0.0015021")]:
            self.assertEqual(evaluate("两轮车-海棠湾", drop, duration, daily)[0], "P6")

    def test_energy_p6_threshold_compares_unrounded_ratio(self):
        grade, reason = evaluate("充电", "0.13108", 12, "0.0007729296")
        self.assertEqual(grade, "P7")
        self.assertIn("0.0773%", reason)
        self.assertEqual(evaluate("充电", "0.13", 12, "0.0008")[0], "P6")
        self.assertEqual(evaluate("充电", "0.13", 12, "0.002")[0], "P5")

    def test_unavailable_daily_denominator_does_not_become_p7(self):
        grade, reason = evaluate("充电", "0.13", 12, None)
        self.assertIsNone(grade)
        self.assertIn("基线日全天总量", reason)

    def test_freight_orders_below_p4_use_user_defined_next_grade(self):
        grade, reason = evaluate("货运", "0.80087", 7, "0.0072136")
        self.assertEqual(grade, "P5")
        self.assertIn("用户补充口径", reason)
        self.assertIn("0.7214%", reason)
        # At 1% the original P4 rule wins over the next-grade fallback.
        self.assertEqual(evaluate("货运", "0.80087", 7, "0.01")[0], "P4")

    def test_freight_missing_required_data_does_not_use_next_grade(self):
        grade, reason = evaluate("货运", "0.80087", 7, None)
        self.assertIsNone(grade)
        self.assertIn("基线日总量", reason)
        self.assertIsNone(evaluate("货运", "0", 7, "0")[0])

    def test_freight_peak_and_extra_duration_rules(self):
        self.assertEqual(evaluate("货运", "0.50", 15, "0.005", "2026-05-26T11:11:00+08:00")[0], "P2")
        self.assertEqual(evaluate("货运", "0.50", 10, "0.005", "2026-05-26T11:11:00+08:00")[0], "P3")
        self.assertEqual(evaluate("货运", "0.50", 15, "0.005")[0], "P5")
        self.assertEqual(evaluate("货运", "0.50", 15, "0.01", "2026-05-26T06:30:00+08:00")[0], "P2")
        self.assertEqual(evaluate("货运", "0.50", 15, "0.01", "2026-05-26T06:29:00+08:00")[0], "P4")

    def test_energy_dayparts_and_low_peak_downgrade(self):
        self.assertEqual(evaluate("加油", "0.50", 10, "0.04", "2026-05-26T07:39:00+08:00")[0], "P3")
        self.assertEqual(evaluate("加油", "0.50", 10, "0.04", "2026-05-26T07:40:00+08:00")[0], "P1")
        self.assertEqual(evaluate("充电", "0.50", 10, "0.04", "2026-05-26T07:40:00+08:00")[0], "P3")

    def test_other_businesses_use_their_existing_policy(self):
        self.assertIsNone(evaluate("网约车", "0.50", 10, "0.04"))
