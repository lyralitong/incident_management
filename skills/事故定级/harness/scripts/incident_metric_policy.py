"""Evaluate core-metric thresholds verified against each business standard."""

from __future__ import annotations

from datetime import datetime, timedelta
from decimal import Decimal
from zoneinfo import ZoneInfo


# Each row is (grade, cumulative ratio, alternative decline-and-duration rules).
# Cooper 两轮车定级标准 §二，2024-06-06 修订。
BICYCLE = (
    ("P1", Decimal("0.03"), ((Decimal("0.50"), 10),)),
    ("P2", Decimal("0.02"), ((Decimal("0.20"), 15),)),
    ("P3", Decimal("0.015"), ((Decimal("0.15"), 20),)),
    ("P4", Decimal("0.01"), ()),
    ("P5", Decimal("0.005"), ()),
    ("P6", Decimal("0.001"), ()),
)
# Cooper 能源定级标准 §二、§三，2026-01-19 起执行。
ENERGY = (
    ("P1", Decimal("0.04"), ((Decimal("0.50"), 10),)),
    ("P2", Decimal("0.03"), ((Decimal("0.30"), 15),)),
    ("P3", Decimal("0.02"), ((Decimal("0.15"), 20),)),
    ("P4", Decimal("0.005"), ()),
    ("P5", Decimal("0.002"), ()),
    ("P6", Decimal("0.0008"), ()),
)
# Cooper 货运定级标准 §1.1–1.2，2026-03-01 修订。
FREIGHT = (
    ("P1", Decimal("0.04"), ((Decimal("0.50"), 20),)),
    ("P2", Decimal("0.03"), ((Decimal("0.40"), 20), (Decimal("0.50"), 15))),
    ("P3", Decimal("0.02"), ((Decimal("0.20"), 30), (Decimal("0.50"), 10))),
    ("P4", Decimal("0.01"), ((Decimal("0.25"), 10),)),
)

BICYCLE_NAMES = {"海棠湾", "黑马", "两轮车-海棠湾", "两轮车-黑马"}
ENERGY_LOW_PEAK = {"加油": (0, 460), "能源-加油": (0, 460), "充电": (60, 480), "能源-充电": (60, 480)}
SHANGHAI = ZoneInfo("Asia/Shanghai")


def _minute(value: datetime | None) -> int | None:
    if value is None:
        return None
    local = value.astimezone(SHANGHAI) if value.tzinfo else value
    return local.hour * 60 + local.minute


def evaluate_verified_metric_policy(
    *,
    business: str,
    drop: Decimal,
    duration: int,
    daily: Decimal | None,
    fault_time: datetime | None = None,
    fault_end: datetime | None = None,
    mitigation_time: datetime | None = None,
    low_peak: bool | None = None,
) -> tuple[str | None, str] | None:
    """Return the core-metric grade and evidence, or None for another policy."""
    minute = _minute(fault_time)
    downgrade = False
    uncertain_peak = False
    if business in BICYCLE_NAMES:
        rules = BICYCLE
        duration_allowed = not (minute >= 1380 or minute < 360) if minute is not None else not low_peak
    elif business in ENERGY_LOW_PEAK:
        rules = ENERGY
        low_from, low_until = ENERGY_LOW_PEAK[business]
        if minute is None:
            downgrade = bool(low_peak)
        else:
            downgrade = low_from <= minute < low_until
            mitigation = _minute(mitigation_time)
            if downgrade and mitigation is not None and not low_from <= mitigation < low_until:
                downgrade = False
            elif downgrade and mitigation is None and fault_end is not None:
                uncertain_peak = fault_end - fault_time >= timedelta(minutes=low_until - minute)
        duration_allowed = not downgrade
    elif business == "货运":
        rules = FREIGHT
        duration_allowed = (390 <= minute < 1260) if minute is not None else not low_peak
        if minute is not None and not 600 <= minute < 720:
            if daily is not None and daily < Decimal("0.01"):
                duration_allowed = False
            elif daily is None and duration_allowed:
                return None, "货运非高峰期需日累计影响占比判断是否只按累计影响定级，缺少该指标基线日总量。"
    else:
        return None

    for grade, daily_threshold, duration_rules in rules:
        reason = ""
        if daily is not None and daily >= daily_threshold:
            reason = f"核心指标累计影响占比 {daily:.4%} 达到 {daily_threshold:.2%} 门槛"
        elif duration_allowed:
            for drop_threshold, minutes in duration_rules:
                if drop >= drop_threshold and duration >= minutes:
                    reason = f"下跌比例 {drop:.2%} 达到 {drop_threshold:.0%}，持续 {duration} 分钟达到 {minutes} 分钟门槛"
                    break
        if reason:
            if uncertain_peak:
                return None, f"{reason}，但跨过能源低峰边界，需实际开始止损时间确认是否降两级。"
            if downgrade:
                return f"P{min(int(grade[1:]) + 2, 7)}", f"{reason}，按能源低峰规则降两级"
            return grade, reason

    if daily is None:
        return None, "缺少该指标基线日全天总量，P5-P7 等依赖累计影响占比或其他维度的条款尚无法核验。"
    if business == "货运":
        if duration <= 0 or (drop <= 0 and daily <= 0):
            return None, "未证实有货运基础业务指标损失，无法应用 P5 降档口径。"
        daypart_reason = ""
        if minute is not None and not 600 <= minute < 720 and daily < Decimal("0.01"):
            daypart_reason = "该时段为非高峰期且累计低于 1%，基础业务项按累计影响定级。"
        return "P5", (
            f"货运基础业务指标下跌 {drop:.2%}、持续 {duration} 分钟、累计影响占比 {daily:.4%}，未达到 P1–P4。"
            f"{daypart_reason}"
            "按用户补充口径，基础业务指标未达到 P4 时取下一档 P5。"
        )
    return "P7", f"核心指标累计影响占比 {daily:.4%} 低于 P6 门槛 {rules[-1][1]:.2%}，也未命中更高等级的下降及持续时长条件"
