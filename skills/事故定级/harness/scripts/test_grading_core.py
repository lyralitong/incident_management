import unittest
from datetime import datetime, timedelta
from decimal import Decimal

from grading_core import (
    calculate_l0s,
    detect_fault_recovery,
    detect_recovery_start,
    fault_elapsed_minutes,
    fault_minute_points,
    phases_before_recovery,
)


class GradingCoreTests(unittest.TestCase):
    def test_recovery_candidate_is_not_delayed_by_confirmations(self):
        records = [
            {"__time": f"2026-10-12T14:{minute:02d}:00+08:00", "num": value}
            for minute, value in [(48, 9590), (49, 9675), (50, 10041), (51, 10844)]
        ]
        result = detect_recovery_start(records, "num")
        self.assertEqual(result["valley_time"], "2026-10-12T14:48:00+08:00")
        self.assertEqual(result["candidate_time"], "2026-10-12T14:49:00+08:00")
        self.assertEqual(len(result["confirmation"]), 2)

    def test_recovery_candidate_is_rejected_when_new_low_appears(self):
        records = [
            {"__time": f"2026-10-12T14:{minute:02d}:00+08:00", "num": value}
            for minute, value in [(48, 9590), (49, 9675), (50, 9500), (51, 9700), (52, 9800), (53, 9900)]
        ]
        result = detect_recovery_start(records, "num")
        self.assertEqual(result["candidate_time"], "2026-10-12T14:51:00+08:00")
        self.assertEqual(result["rejected_candidates"][0]["candidate"], "2026-10-12T14:49:00+08:00")

    def test_flat_valley_uses_last_minute_of_plateau(self):
        records = [
            {"__time": f"2026-10-12T14:{minute:02d}:00+08:00", "num": value}
            for minute, value in [(48, 9590), (49, 9590), (50, 9590), (51, 9675), (52, 10041), (53, 10844)]
        ]
        result = detect_recovery_start(records, "num")
        self.assertEqual(result["valley_time"], "2026-10-12T14:50:00+08:00")
        self.assertEqual(result["candidate_time"], "2026-10-12T14:51:00+08:00")

    def test_start_exclusive_minute_points(self):
        start = datetime.fromisoformat("2026-10-12T14:41:00+08:00")
        end = datetime.fromisoformat("2026-10-12T14:51:00+08:00")
        self.assertEqual(fault_elapsed_minutes(start, end), 10)
        self.assertEqual(fault_minute_points(start, end), 10)
        self.assertEqual(fault_elapsed_minutes(start, start), 0)
        self.assertEqual(fault_minute_points(start, start), 0)
        with self.assertRaisesRegex(ValueError, "整分钟"):
            fault_minute_points(start.replace(second=1), end)

    def test_surge_then_normal_settling_confirms_rising_turn(self):
        start = datetime.fromisoformat("2026-10-12T14:41:00+08:00")
        values = [70, 58, 55, 62, 49, 152, 131, 108, 98, 100, 102]
        times = [start + timedelta(minutes=i) for i in range(len(values))]
        phases = detect_fault_recovery(dict(zip(times, map(Decimal, values))), dict.fromkeys(times, Decimal(100)))
        self.assertEqual(phases[0]["valley_time"], times[4].isoformat())
        self.assertEqual(phases[0]["candidate_time"], times[5].isoformat())

    def test_deeper_single_minute_relapse_before_stable_recovery(self):
        start = datetime.fromisoformat("2026-05-26T17:12:00+08:00")
        samples = [
            (4349, 5085), (4560, 5264), (4532, 5292), (4616, 5301), (4645, 5388),
            (4541, 5584), (5188, 5380), (4913, 5413), (5216, 5399), (4902, 5682),
            (5243, 5417),
        ]
        times = [start + timedelta(minutes=i) for i in range(len(samples))]
        actual = {t: Decimal(value) for t, (value, _) in zip(times, samples)}
        baseline = {t: Decimal(normal) for t, (_, normal) in zip(times, samples)}
        phases = detect_fault_recovery(actual, baseline)
        self.assertEqual([p["valley_time"] for p in phases], [times[2].isoformat(), times[5].isoformat()])
        relapse = phases[-1]
        self.assertEqual(relapse["turning_point_basis"], "deeper_minute_dip")
        self.assertEqual(relapse["previous_valley"]["value"], "4532")
        self.assertEqual(relapse["previous_valley"]["baseline_value"], "5292")
        self.assertEqual(relapse["valley_value"], "4541")
        self.assertEqual(relapse["valley_baseline_value"], "5584")
        self.assertEqual(relapse["candidate_time"], times[6].isoformat())
        self.assertEqual([p["time"] for p in relapse["confirmation"]], [t.isoformat() for t in times[6:10]])

    def test_deeper_single_minute_relapse_after_stable_recovery_is_out_of_scope(self):
        start = datetime.fromisoformat("2026-05-26T17:12:00+08:00")
        values = [70, 60, 67, 75, 85] + [100] * 11 + [45, 90, 100, 100, 100]
        times = [start + timedelta(minutes=i) for i in range(len(values))]
        phases = detect_fault_recovery(dict(zip(times, map(Decimal, values))), dict.fromkeys(times, Decimal(100)))
        self.assertEqual(phases[-1]["valley_time"], times[16].isoformat())
        prior = phases_before_recovery(phases, times[5])
        self.assertEqual([p["valley_time"] for p in prior], [times[1].isoformat()])

    def test_l0s_rules_and_pending_state(self):
        result = calculate_l0s(core_grade="P2", drop_ratio=Decimal("0.4"), duration_minutes=10, factor="core_metric", responsibility="confirmed_non_third_party", business_applicable=True)
        self.assertEqual(result["minutes"], Decimal("8.0"))
        pending = calculate_l0s(core_grade="P2", drop_ratio=0.4, duration_minutes=10, factor="core_metric", responsibility=None, business_applicable=True)
        self.assertEqual(pending["status"], "pending")
        self.assertIsNone(pending["minutes"])


if __name__ == "__main__":
    unittest.main()
