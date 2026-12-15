"""Deterministic building blocks for the incident-grading domain harness.

This module deliberately contains no model calls or network requests. Adapters
fetch and normalize data; these functions validate and calculate only.
"""

from __future__ import annotations

from datetime import datetime
from decimal import Decimal, InvalidOperation
from typing import Any, Iterable

TREND_MINUTES = 5
TREND_MIN_CHANGE = Decimal("0.03")


class GradingInputError(ValueError):
    """Raised when a normalized grading input is not auditable."""


def _number(value: Any) -> Decimal:
    if isinstance(value, bool) or value is None:
        raise GradingInputError(f"指标值不是数字：{value!r}")
    try:
        result = Decimal(str(value))
    except (InvalidOperation, ValueError) as exc:
        raise GradingInputError(f"指标值不是数字：{value!r}") from exc
    if not result.is_finite() or result < 0:
        raise GradingInputError(f"指标值必须是非负有限数：{value!r}")
    return result


def _time(record: dict[str, Any]) -> datetime:
    raw = record.get("__time")
    if not isinstance(raw, str):
        raise GradingInputError("记录缺少 __time")
    return datetime.fromisoformat(raw.replace("Z", "+00:00"))


def fault_elapsed_minutes(start: datetime, end: datetime) -> int:
    """Return the elapsed time between minute-aligned endpoints."""
    if start.second or start.microsecond or end.second or end.microsecond:
        raise GradingInputError("故障端点必须按整分钟对齐")
    seconds = (end.replace(second=0, microsecond=0) - start.replace(second=0, microsecond=0)).total_seconds()
    if seconds < 0 or seconds % 60:
        raise GradingInputError("故障端点必须按分钟对齐且开始时间不晚于结束时间")
    return int(seconds // 60)


def fault_minute_points(start: datetime, end: datetime) -> int:
    """Count minute samples after the start boundary through the end."""
    return fault_elapsed_minutes(start, end)


def detect_recovery_start(
    records: Iterable[dict[str, Any]],
    value_field: str,
    start_index: int = 0,
    confirmations: int = 2,
) -> dict[str, Any] | None:
    """Find the first confirmed rise after a valley.

    The candidate is the first bucket strictly above the current valley. The
    following ``confirmations`` buckets are evidence only; they do not move the
    reported recovery time. A candidate is rejected if those buckets return to
    the valley or below it. A later lower point starts a new valley search.
    """
    rows = sorted(records, key=_time)
    if not rows or not 0 <= start_index < len(rows):
        return None
    values = [_number(row.get(value_field)) for row in rows]
    valley_index = start_index
    valley = values[valley_index]
    rejected: list[dict[str, Any]] = []
    i = valley_index + 1
    while i < len(rows):
        value = values[i]
        if value < valley:
            valley_index, valley = i, value
            i += 1
            continue
        if value == valley:
            # For a flat-bottom trough, report the last bucket in the plateau.
            valley_index = i
            i += 1
            continue
        confirmation_rows = rows[i + 1 : i + 1 + confirmations]
        if len(confirmation_rows) < confirmations:
            return None
        confirmation_values = [values[i + 1 + offset] for offset in range(confirmations)]
        if any(item <= valley for item in confirmation_values):
            rejected.append({
                "candidate": rows[i]["__time"],
                "candidate_value": str(value),
                "reason": "后续分钟重新探至谷底或更低",
            })
            i += 1
            continue
        return {
            "valley_time": rows[valley_index]["__time"],
            "valley_value": str(valley),
            "candidate_time": rows[i]["__time"],
            "candidate_value": str(value),
            "confirmation": [
                {"time": row["__time"], "value": str(values[i + 1 + offset])}
                for offset, row in enumerate(confirmation_rows)
            ],
            "rejected_candidates": rejected,
        }
    return None


def detect_fault_recovery(
    actual: dict[datetime, Decimal], baseline: dict[datetime, Decimal]
) -> list[dict[str, Any]]:
    """Confirm recovery turns, including a deeper single-minute relapse."""
    times = sorted(actual)
    values = [actual[time] for time in times]
    expected = [baseline[time] for time in times]
    ratios = [value / normal if normal > 0 else None for value, normal in zip(values, expected)]

    def point(index: int) -> dict[str, str]:
        return {"time": times[index].isoformat(), "value": str(values[index]),
                "baseline_value": str(baseline[times[index]])}

    def make_phase(
        start: int, valley: int, lowest: int, rise: int | None,
        confirmation: list[dict[str, str]], decline: list[dict[str, str]],
    ) -> dict[str, Any]:
        return {
            "start": point(start),
            "decline_confirmation": decline[-1] if decline else None,
            "decline_evidence": decline,
            "lowest_point": point(lowest),
            "valley_time": times[valley].isoformat(),
            "valley_value": str(values[valley]),
            "valley_baseline_value": str(expected[valley]),
            "candidate_time": times[rise].isoformat() if rise is not None else None,
            "candidate_value": str(values[rise]) if rise is not None else None,
            "candidate_baseline_value": str(expected[rise]) if rise is not None else None,
            "confirmation": confirmation,
        }

    def find_trend(start: int, direction: int) -> int | None:
        for i in range(start, len(times) - TREND_MINUTES + 1):
            observed = values[i:i + TREND_MINUTES]
            reference = expected[i:i + TREND_MINUTES]
            # A rapid return to normal can overshoot and settle without a
            # monotonically increasing window.
            if (
                direction > 0
                and observed[0] < reference[0] * Decimal("0.9")
                and observed[1] > observed[0]
                and observed[1] >= reference[1] * Decimal("0.95")
                and all(value >= normal * Decimal("0.9") for value, normal in zip(observed[1:], reference[1:]))
            ):
                return i
            first, last = observed[:2], observed[-2:]
            if min(direction * value for value in last) <= max(direction * value for value in first):
                continue
            change = direction * (sum(last) - sum(first))
            if change < sum(first) * TREND_MIN_CHANGE:
                continue
            if sum(direction * (b - a) >= 0 for a, b in zip(observed, observed[1:])) < 3:
                continue
            reference_first, reference_last = sum(reference[:2]), sum(reference[-2:])
            if not reference_first or not reference_last:
                continue
            if direction * (sum(last) * reference_first - sum(first) * reference_last) <= 0:
                continue
            if direction < 0 and sum(last) >= reference_last:
                continue
            return i
        return None

    phases = []
    start = 0
    decline_evidence = []
    while start < len(times):
        rise_window = find_trend(start, 1)
        # Include the middle minute of the confirming window in the trough search.
        valley_end = len(times) if rise_window is None else rise_window + TREND_MINUTES // 2 + 1
        lowest = min(range(start, valley_end), key=lambda i: (values[i], -i))
        valley = lowest
        rise = None
        confirmation = []
        next_decline = None
        if rise_window is not None:
            rise_end = rise_window + TREND_MINUTES
            # A short bounce after the lowest point can lead to another low
            # before the same phase starts to rise. Prefer the lowest subsequent
            # dip that is not undercut by the confirming rise.
            if not values[lowest] < values[lowest + 1] < values[lowest + 2]:
                later_dips = [i for i in range(lowest + 1, valley_end) if values[i] < values[i - 1]]
                if later_dips:
                    later_low = min(later_dips, key=lambda i: (values[i], -i))
                    if min(values[later_low:rise_end]) == values[later_low]:
                        valley = max(i for i in range(later_low, valley_end) if values[i] == values[later_low])
            rise = next(i for i in range(valley + 1, rise_end) if values[i] > values[valley])
            confirmation = [point(i) for i in range(rise_window, rise_end)]
            next_decline = find_trend(rise_end - 2, -1)
        phases.append(make_phase(start, valley, lowest, rise, confirmation, decline_evidence))
        next_start = len(times) if next_decline is None else next(
            i for i in range(next_decline + 1, next_decline + TREND_MINUTES) if values[i] < values[i - 1]
        )
        if rise is not None:
            # A one-minute relapse can be worse against its own baseline even
            # when its actual volume is higher than the earlier trough.
            for dip in range(rise + 1, min(next_start, len(times) - TREND_MINUTES + 1)):
                earlier_ratio, prior_ratio, dip_ratio = ratios[valley], ratios[dip - 1], ratios[dip]
                if (
                    earlier_ratio is None or prior_ratio is None or dip_ratio is None
                    or values[dip] >= values[dip - 1] or dip_ratio >= min(earlier_ratio, prior_ratio)
                ):
                    continue
                after = range(dip + 1, dip + TREND_MINUTES)
                if not all(
                    values[i] > values[dip] and ratios[i] is not None and ratios[i] > dip_ratio for i in after
                ):
                    continue
                phase = make_phase(
                    dip - 1, dip, dip, dip + 1, [point(i) for i in after], [point(dip - 1), point(dip)],
                )
                phase.update(turning_point_basis="deeper_minute_dip", previous_valley=point(valley))
                phases.append(phase)
                valley = dip
        if next_decline is None:
            break
        start = next_start
        decline_evidence = [point(i) for i in range(next_decline, next_decline + TREND_MINUTES)]
    return phases


def phases_before_recovery(
    phases: list[dict[str, Any]], full_recovery: datetime | None
) -> list[dict[str, Any]]:
    """Keep turning points through the first sustained return to normal."""
    if full_recovery is None:
        return phases
    return [phase for phase in phases if datetime.fromisoformat(phase["valley_time"]) < full_recovery]


def calculate_l0s(
    *,
    core_grade: str | None,
    drop_ratio: Decimal | float | int | None,
    duration_minutes: Decimal | float | int | None,
    factor: str | None,
    responsibility: str | None,
    business_applicable: bool,
) -> dict[str, Any]:
    """Calculate L0S using the core metric path only.

    ``pending`` is intentional when responsibility or grading factor is not
    confirmed. It must not be rendered as zero by a caller.
    """
    if not business_applicable:
        return {"status": "not_applicable", "minutes": Decimal("0"), "formula": "不适用", "reason": "业务方不在 L0S 适用范围"}
    if factor is None or responsibility is None:
        return {"status": "pending", "minutes": None, "formula": "待定", "reason": "定级因素或责任属性未确认"}
    if factor != "core_metric":
        return {"status": "not_applicable", "minutes": Decimal("0"), "formula": "不适用", "reason": "不是核心指标路径"}
    if responsibility == "third_party":
        return {"status": "not_applicable", "minutes": Decimal("0"), "formula": "不适用", "reason": "已确认第三方责任"}
    if responsibility != "confirmed_non_third_party":
        return {"status": "pending", "minutes": None, "formula": "待定", "reason": "责任属性未确认"}
    if core_grade not in {"P1", "P2", "P3"}:
        return {"status": "not_applicable", "minutes": Decimal("0"), "formula": "不适用", "reason": "核心指标路径不是 P1-P3"}
    if drop_ratio is None or duration_minutes is None:
        return {"status": "pending", "minutes": None, "formula": "待定", "reason": "缺少故障时长或实际下跌比例"}
    ratio = _number(drop_ratio)
    duration = _number(duration_minutes)
    if ratio > 1:
        raise GradingInputError("下跌比例必须使用 0 到 1 的小数")
    if core_grade == "P1":
        formula, minutes = "T", duration
    elif core_grade == "P2" and ratio >= Decimal("0.5"):
        formula, minutes = "T", duration
    elif core_grade == "P2":
        formula, minutes = "T × r × 2", duration * ratio * 2
    else:
        formula, minutes = "T × r", duration * ratio
    return {
        "status": "computed",
        "minutes": minutes,
        "formula": formula,
        "inputs": {"T": str(duration), "r": str(ratio), "core_grade": core_grade},
        "reason": "核心指标路径且已确认非第三方责任",
    }
