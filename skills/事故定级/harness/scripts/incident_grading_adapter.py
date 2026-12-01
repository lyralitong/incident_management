"""Runtime adapters for the incident-grading harness.

The deterministic harness receives normalized records.  This module is the
small runtime boundary that obtains those records from the configured local
CLI clients, validates them, evaluates the versioned core-metric rules, and
then delegates all window and L0S calculations to ``grading_workflow``.
"""

from __future__ import annotations

import json
import hashlib
import re
import subprocess
from dataclasses import dataclass
from datetime import datetime, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any, Callable, Iterable
from urllib.parse import parse_qsl, urlparse
from zoneinfo import ZoneInfo

from grading_core import detect_recovery_start, fault_minute_points
from grading_workflow import aggregate_business_results, compute_result


TZ = ZoneInfo("Asia/Shanghai")
VALUE_FIELDS = ("order_cnt", "num", "y")
POLICY_VERSION = "2026-12-01"
HARNESS_ROOT = Path(__file__).resolve().parents[1]
DEFAULT_POLICY = HARNESS_ROOT / "policies" / "incident-grading-policy.md"
SHARED_DWS = Path("/Users/didi/.agents/skills/smartwork-cli/smartwork-shared/assets/dws-unix.sh")


class AdapterError(RuntimeError):
    """A recoverable or auditable external adapter failure."""


@dataclass(frozen=True)
class MetricSpec:
    business: str
    metric_name: str
    display_name: str
    standard_url: str
    dashboard_url: str
    dimensions: dict[str, str]


def _run(command: list[str], *, timeout: int = 45, runner: Callable[..., Any] | None = None) -> str:
    execute = runner or subprocess.run
    try:
        result = execute(command, capture_output=True, text=True, timeout=timeout, check=False)
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise AdapterError(f"外部命令执行失败：{' '.join(command[:3])}：{exc}") from exc
    if result.returncode != 0:
        detail = (result.stderr or result.stdout or "").strip()
        raise AdapterError(f"外部命令返回 {result.returncode}：{detail[:500]}")
    return result.stdout


def _json_output(raw: str) -> Any:
    try:
        return json.loads(raw)
    except json.JSONDecodeError as exc:
        raise AdapterError(f"MCP 返回不是合法 JSON：{raw[:300]}") from exc


class CooperClient:
    """Read-only Cooper client through the installed dws wrapper."""

    def __init__(self, *, runner: Callable[..., Any] | None = None, wrapper: Path = SHARED_DWS):
        self.runner = runner
        self.wrapper = wrapper

    def fetch_knowledge_page(self, resource_id: str) -> dict[str, Any]:
        if not resource_id or not str(resource_id).isdigit():
            raise AdapterError(f"Cooper resource_id 无效：{resource_id!r}")
        if not self.wrapper.exists():
            raise AdapterError(f"找不到 dws wrapper：{self.wrapper}")
        raw = _run(
            ["bash", str(self.wrapper), "--output", "json", "doc", "fetch", str(resource_id), "--app", "knowledge"],
            runner=self.runner,
        )
        envelope = _json_output(raw)
        if envelope.get("ok") is not True:
            raise AdapterError(f"Cooper 读取失败：{envelope.get('error')}")
        return {"resource_id": str(resource_id), "content": envelope.get("data", ""), "source": "cooper.dws.doc.fetch"}


class ObserveClient:
    """Read-only observe-cn client through mcporter."""

    def __init__(self, *, runner: Callable[..., Any] | None = None, mcporter: str = "mcporter"):
        self.runner = runner
        self.mcporter = mcporter

    def query_timeseries(
        self,
        metric: str,
        start: datetime,
        end: datetime,
        dimensions: dict[str, str] | None = None,
        granularity: str = "MINUTE",
    ) -> list[dict[str, Any]]:
        if end < start:
            raise AdapterError("取数结束时间早于开始时间")
        extra = json.dumps(dimensions or {}, ensure_ascii=False, separators=(",", ":"))
        args = [
            self.mcporter,
            "call",
            "observe-cn.woater_query_metric_timeseries",
            f"metric={metric}",
            f"__time={granularity}",
            f"startTime='{start.astimezone(TZ).strftime('%Y-%m-%d %H:%M:%S')}'",
            f"endTime='{end.astimezone(TZ).strftime('%Y-%m-%d %H:%M:%S')}'",
            f"extra_query={extra}",
        ]
        payload = _json_output(_run(args, runner=self.runner))
        if isinstance(payload, dict) and payload.get("ok") is False:
            raise AdapterError(f"observe-cn 查询失败：{payload.get('error')}")
        if not isinstance(payload, list):
            raise AdapterError("observe-cn 返回不是记录数组")
        return payload


def normalize_records(records: Iterable[dict[str, Any]]) -> tuple[list[dict[str, Any]], str]:
    """Select the dashboard value field and validate unique minute records."""
    rows = list(records)
    if not rows or not all(isinstance(row, dict) for row in rows):
        raise AdapterError("监控返回为空或不是对象记录数组")
    value_field = next((field for field in VALUE_FIELDS if any(field in row for row in rows)), None)
    if value_field is None:
        raise AdapterError(f"监控返回缺少数值字段，现有字段：{sorted({key for row in rows for key in row})}")
    normalized: list[dict[str, Any]] = []
    seen: set[str] = set()
    for row in rows:
        raw_time = row.get("__time")
        if not isinstance(raw_time, str):
            raise AdapterError("监控记录缺少 __time")
        parsed = datetime.fromisoformat(raw_time.replace("Z", "+00:00"))
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=TZ)
        parsed = parsed.astimezone(TZ).replace(second=0, microsecond=0)
        key = parsed.isoformat()
        if key in seen:
            raise AdapterError(f"监控返回存在重复分钟：{key}")
        seen.add(key)
        value = row.get(value_field)
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            raise AdapterError(f"监控指标值不是数字：{value!r}")
        if value < 0:
            raise AdapterError(f"监控指标值不能为负数：{value!r}")
        normalized.append({"__time": parsed.isoformat(), value_field: value})
    normalized.sort(key=lambda row: row["__time"])
    return normalized, value_field


def _parse_standard_id(url: str) -> str | None:
    value = url or ""
    knowledge = re.search(r"/knowledge/([0-9]+)/([0-9]+)", value)
    if knowledge:
        return knowledge.group(2)
    match = re.search(r"/(?:didocs|docs2/document)/([0-9]+)", value)
    return match.group(1) if match else None


def _standard_summary(document: dict[str, Any]) -> dict[str, Any]:
    content = document.get("content", "")
    title = next((line.lstrip("#* ").strip() for line in content.splitlines() if line.startswith("# ")), "")
    return {
        "resource_id": document.get("resource_id"),
        "title": title,
        "source": document.get("source"),
        "content_sha256": hashlib.sha256(content.encode("utf-8")).hexdigest(),
    }


def _parse_dimensions(dashboard_url: str) -> dict[str, Any]:
    parsed = urlparse(dashboard_url)
    query = parsed.query
    if not query and "?" in parsed.fragment:
        query = parsed.fragment.split("?", 1)[1]
    grouped: dict[str, list[str]] = {}
    for key, value in parse_qsl(query, keep_blank_values=True):
        if key not in {"id", "__time"}:
            grouped.setdefault(key, []).append(value)
    return {key: values[0] if len(values) == 1 else values for key, values in grouped.items()}


def load_catalog(policy_path: Path = DEFAULT_POLICY) -> list[MetricSpec]:
    """Parse the maintained mapping tables from the policy source."""
    if not policy_path.exists():
        raise AdapterError(f"找不到定级政策文件：{policy_path}")
    lines = policy_path.read_text(encoding="utf-8").splitlines()
    business = ""
    standard_url = ""
    specs: list[MetricSpec] = []
    for line in lines:
        heading = re.match(r"^###\s+(.+?)\s*$", line)
        if heading:
            business = heading.group(1).strip()
            standard_url = ""
            continue
        standard = re.search(r"定级标准：.*?(https?://[^\s|)]+)", line)
        if standard:
            standard_url = standard.group(1)
            continue
        if not line.startswith("|") or line.count("|") < 5:
            continue
        cells = [cell.strip() for cell in line.strip().strip("|").split("|")]
        if len(cells) < 4 or cells[0] in {"定级标准指标", "---"}:
            continue
        display_name = re.sub(r"<[^>]+>", "", cells[1]).strip()
        metric_name = re.sub(r"<[^>]+>", "", cells[2]).strip()
        dashboard_url = re.sub(r"<[^>]+>", "", cells[3]).strip()
        if not metric_name or not dashboard_url.startswith("http") or metric_name in {"无", "无（需人工核实）"}:
            continue
        specs.append(MetricSpec(business, metric_name, display_name, standard_url, dashboard_url, _parse_dimensions(dashboard_url)))
    return specs


def _metric_matches(spec: MetricSpec, requested: str) -> bool:
    normalized = requested.replace("完成订单数", "完成量").replace("结束订单数", "完成量")
    aliases = {normalized, normalized.replace("完成", "完单"), normalized.replace("完单", "完成")}
    aliases.update({normalized.replace("完成", "成单"), normalized.replace("成单", "完成")})
    aliases.update(alias.replace("订单", "") for alias in list(aliases))
    labels = {spec.display_name, spec.metric_name}
    labels.update(label.replace("订单", "") for label in list(labels))
    aliases.update(alias.rstrip("量数") for alias in list(aliases))
    labels.update(label.replace("发单", "").rstrip("量数") for label in list(labels))
    return any(alias and label and (alias in label or label in alias) for alias in aliases for label in labels)


def normalize_baseline_date(value: str) -> str:
    """Accept a date or an Excel-style midnight datetime for baseline_date."""
    parsed = datetime.fromisoformat(str(value))
    return parsed.date().isoformat()


def resolve_specs(business: str, requested_metrics: list[str], catalog: list[MetricSpec]) -> list[MetricSpec]:
    specs = [spec for spec in catalog if spec.business == business]
    if not specs:
        raise AdapterError(f"未找到业务方映射：{business}")
    if not requested_metrics:
        return specs
    selected = [spec for spec in specs if any(_metric_matches(spec, metric) for metric in requested_metrics)]
    if not selected:
        raise AdapterError(f"业务方 {business} 未找到影响指标映射：{requested_metrics}")
    return selected


def _ratio(value: Any) -> Decimal | None:
    if value in (None, ""):
        return None
    if isinstance(value, str):
        value = value.strip().replace("%", "")
        if not value:
            return None
        result = Decimal(value)
        return result / 100 if result > 1 else result
    result = Decimal(str(value))
    return result / 100 if result > 1 else result


def _as_time(value: Any, field_name: str) -> datetime:
    if not isinstance(value, str) or not value.strip():
        raise AdapterError(f"缺少有效时间：{field_name}")
    parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=TZ)
    return parsed.astimezone(TZ)


def _record_map(records: list[dict[str, Any]], value_field: str) -> dict[datetime, Decimal]:
    return {
        datetime.fromisoformat(row["__time"]): Decimal(str(row[value_field]))
        for row in records
    }


def _continuous_values(
    values: dict[datetime, Decimal], start: datetime, end: datetime
) -> list[Decimal]:
    first = start.replace(second=0, microsecond=0)
    last = end.replace(second=0, microsecond=0)
    count = int((last - first).total_seconds() // 60) + 1
    if count < 1:
        raise AdapterError("时间窗口结束早于开始")
    selected = []
    for offset in range(count):
        timestamp = first + timedelta(minutes=offset)
        if timestamp not in values:
            raise AdapterError(f"分钟数据缺失：{timestamp.isoformat()}")
        selected.append(values[timestamp])
    return selected


def _detect_fault_start(
    records: list[dict[str, Any]], value_field: str, reference_time: datetime
) -> tuple[datetime, Decimal, Decimal]:
    """Find first sustained downturn near the supplied incident-time anchor."""
    values = _record_map(records, value_field)
    reference = reference_time.replace(second=0, microsecond=0)
    normal_values = _continuous_values(
        values, reference - timedelta(minutes=30), reference - timedelta(minutes=1)
    )
    normal_level = sum(normal_values) / Decimal(len(normal_values))
    if normal_level <= 0:
        raise AdapterError("事故前 30 分钟正常水平为 0，无法识别故障开始")
    first = reference - timedelta(minutes=10)
    last = reference + timedelta(minutes=10)
    cursor = first
    while cursor <= last:
        previous = values.get(cursor - timedelta(minutes=1))
        current = values.get(cursor)
        next_one = values.get(cursor + timedelta(minutes=1))
        next_two = values.get(cursor + timedelta(minutes=2))
        if None not in (previous, current, next_one, next_two):
            turned_down = current < previous and current < normal_level
            later_confirmed = next_one <= normal_level * Decimal("0.9") and next_two <= normal_level * Decimal("0.9")
            if turned_down and later_confirmed:
                return cursor, normal_level, normal_level
        cursor += timedelta(minutes=1)
    raise AdapterError("事故时间前后 10 分钟内未找到持续下跌的首个分钟桶")


def _detect_full_recovery(
    records: list[dict[str, Any]], value_field: str, normal_level: Decimal, fault_start: datetime
) -> datetime:
    values = _record_map(records, value_field)
    cursor = fault_start.replace(second=0, microsecond=0)
    last = max(values)
    while cursor <= last:
        current = values.get(cursor)
        if current is not None and current >= normal_level * Decimal("0.95"):
            confirmation_end = cursor + timedelta(minutes=10)
            if confirmation_end <= last and all(
                values.get(cursor + timedelta(minutes=offset)) is not None
                and values[cursor + timedelta(minutes=offset)] >= normal_level * Decimal("0.9")
                for offset in range(1, 11)
            ):
                return cursor
        cursor += timedelta(minutes=1)
    raise AdapterError("观察窗口内未找到恢复至正常水平 95% 且后续 10 分钟不低于 90% 的分钟桶")


def _candidate_baselines(
    *,
    observe: ObserveClient,
    spec: MetricSpec,
    value_field: str,
    fault_start: datetime,
    recovery_start: datetime,
    normal_level: Decimal,
    actual_total: Decimal,
    preferred_date: str | None = None,
) -> tuple[dict[str, Any], list[Decimal], Decimal]:
    """Compare yesterday and last-week baselines, expanding when unstable."""
    durations = fault_minute_points(fault_start, recovery_start)
    if durations < 0:
        raise AdapterError("曲线识别的回升时间早于故障开始时间")
    offsets = [1, 7]
    preferred_day = normalize_baseline_date(preferred_date) if preferred_date else None
    preferred_offset = (fault_start.date() - datetime.fromisoformat(preferred_day).date()).days if preferred_day else None
    if preferred_offset is not None:
        if preferred_offset <= 0:
            raise AdapterError("baseline_date 必须早于事故日期")
        if preferred_offset not in offsets:
            offsets.append(preferred_offset)
    candidates: list[dict[str, Any]] = []

    def fetch_candidate(day_offset: int) -> dict[str, Any]:
        day = (fault_start.date() - timedelta(days=day_offset)).isoformat()
        baseline_start = fault_start - timedelta(days=day_offset)
        baseline_end = recovery_start - timedelta(days=day_offset)
        raw = observe.query_timeseries(
            spec.metric_name, baseline_start, baseline_end + timedelta(minutes=1), spec.dimensions
        )
        rows, field = normalize_records(raw)
        values = _record_map(rows, field)
        window_values = _continuous_values(values, baseline_start, baseline_end)
        day_start = datetime.combine(baseline_start.date(), datetime.min.time(), tzinfo=TZ)
        daily_raw = observe.query_timeseries(
            spec.metric_name, day_start, day_start + timedelta(days=1), spec.dimensions, granularity="DAY"
        )
        daily_rows, daily_field = normalize_records(daily_raw)
        daily_values = [Decimal(str(row[daily_field])) for row in daily_rows]
        daily_total = sum(daily_values)
        if daily_total <= 0:
            raise AdapterError(f"候选基线 {day} 全天总量为 0")
        baseline_total = sum(window_values)
        drop_total = max(baseline_total - actual_total, Decimal("0"))
        normal_deviation = abs((baseline_total / Decimal(len(window_values))) - normal_level) / normal_level
        return {
            "date": day,
            "value_field": field,
            "window_total": str(baseline_total),
            "window_mean": str(baseline_total / Decimal(len(window_values))),
            "normal_level_deviation": str(normal_deviation),
            "daily_total": str(daily_total),
            "daily_impact_ratio": str(drop_total / daily_total),
            "values": window_values,
        }

    for offset in offsets:
        try:
            candidates.append(fetch_candidate(offset))
        except (AdapterError, ValueError, TypeError) as exc:
            candidates.append({"date": (fault_start.date() - timedelta(days=offset)).isoformat(), "error": str(exc)})
    if _baseline_candidates_unstable(candidates):
        for offset in (14, 21):
            if offset in offsets:
                continue
            try:
                candidates.append(fetch_candidate(offset))
            except (AdapterError, ValueError, TypeError) as exc:
                candidates.append({"date": (fault_start.date() - timedelta(days=offset)).isoformat(), "error": str(exc)})
    usable = [item for item in candidates if "error" not in item]
    if not usable:
        raise AdapterError("四个候选日期均无法形成完整基线")
    if len(candidates) == 4 and _baseline_candidates_unstable(candidates):
        raise AdapterError("前一天、上周、上两周和上三周候选仍不稳定或数据不完整")
    selected = next((item for item in usable if item["date"] == preferred_day), None)
    if selected is None:
        selected = min(usable, key=lambda item: Decimal(item["normal_level_deviation"]))
    selected_values = selected.pop("values")
    for item in candidates:
        item.pop("values", None)
    return {"selected_date": selected["date"], "candidates": candidates, "selected": selected}, selected_values, Decimal(selected["daily_impact_ratio"])


def _baseline_candidates_unstable(candidates: list[dict[str, Any]]) -> bool:
    usable = [item for item in candidates if "error" not in item]
    if len(usable) < 2:
        return True
    if any("error" in item for item in candidates):
        return True
    tolerance = Decimal("0.2")
    if len(usable) == 2:
        deviations = [Decimal(item["normal_level_deviation"]) for item in usable]
        means = [Decimal(item["window_mean"]) for item in usable]
        pair_deviation = (max(means) - min(means)) / min(means)
        return all(value > tolerance for value in deviations) or pair_deviation > tolerance

    qualifying = sorted(
        Decimal(item["window_mean"])
        for item in usable
        if Decimal(item["normal_level_deviation"]) <= tolerance
    )
    for left in range(len(qualifying)):
        for right in range(left + 1, len(qualifying)):
            if (qualifying[right] - qualifying[left]) / qualifying[left] <= tolerance:
                return False
    return True


# These thresholds are the executable core-metric subset of the current
# Cooper standards.  The source URL and policy version remain attached to each
# evaluation, so adding a threshold requires a deliberate policy revision.
CORE_RULES: dict[str, dict[str, list[tuple[str, Decimal | None, int | None, Decimal | None]]]] = {
    "货运": {"default": [("P1", Decimal("0.50"), 20, Decimal("0.04")), ("P2", Decimal("0.40"), 20, Decimal("0.03")), ("P3", Decimal("0.20"), 30, Decimal("0.02")), ("P4", Decimal("0.25"), 10, Decimal("0.01"))]},
    "代驾": {"default": [("P1", Decimal("0.50"), 10, Decimal("0.02")), ("P2", Decimal("0.20"), 15, Decimal("0.01")), ("P3", Decimal("0.10"), 6, Decimal("0.005")), ("P4", Decimal("0.05"), 10, Decimal("0.0025"))]},
    "花小猪": {"default": [("P1", Decimal("0.50"), 10, Decimal("0.005")), ("P2", Decimal("0.20"), 15, Decimal("0.0025")), ("P3", Decimal("0.10"), 2, Decimal("0.0015")), ("P4", Decimal("0.02"), 1, Decimal("0.005"))]},
    "企业级": {"default": [("P1", Decimal("0.50"), 10, Decimal("0.02")), ("P2", Decimal("0.20"), 15, Decimal("0.01")), ("P3", Decimal("0.20"), 5, Decimal("0.005")), ("P4", Decimal("0.10"), 1, None)]},
    "能源-加油": {"default": [("P1", Decimal("0.50"), 10, Decimal("0.04")), ("P2", Decimal("0.30"), 15, Decimal("0.03")), ("P3", Decimal("0.15"), 20, Decimal("0.02")), ("P4", None, None, Decimal("0.005"))]},
    "能源-充电": {"default": [("P1", Decimal("0.50"), 10, Decimal("0.04")), ("P2", Decimal("0.30"), 15, Decimal("0.03")), ("P3", Decimal("0.15"), 20, Decimal("0.02")), ("P4", None, None, Decimal("0.005"))]},
    "国际化出行": {"default": [("P1", Decimal("0.50"), 10, Decimal("0.01")), ("P2", Decimal("0.20"), 15, Decimal("0.005")), ("P3", Decimal("0.10"), 5, Decimal("0.0025"))]},
    "网约车": {"default": [("P1", Decimal("0.50"), 10, Decimal("0.02")), ("P2", Decimal("0.20"), 15, Decimal("0.01")), ("P3", Decimal("0.10"), 5, Decimal("0.005"))]},
}


def evaluate_core_grade(
    *,
    business: str,
    drop_ratio: Any,
    duration_minutes: int,
    daily_impact_ratio: Any,
    standard_url: str,
    metric_name: str,
    impact_units: Any = None,
    daily_total: Any = None,
    low_peak: bool = False,
) -> dict[str, Any]:
    drop = _ratio(drop_ratio) or Decimal("0")
    daily = _ratio(daily_impact_ratio) or Decimal("0")
    units = Decimal(str(impact_units)) if impact_units is not None else None
    day_total = Decimal(str(daily_total)) if daily_total is not None else None

    if business == "企业级":
        day_volume_eligible = day_total is not None and day_total >= Decimal("100000")
        conditions = [
            ("P1", (not low_peak and drop >= Decimal("0.50") and duration_minutes >= 10 and units is not None and units >= 20000) or (day_volume_eligible and daily >= Decimal("0.02"))),
            ("P2", (not low_peak and drop >= Decimal("0.20") and duration_minutes >= 15 and units is not None and units >= 10000) or (not low_peak and drop >= Decimal("0.50") and duration_minutes >= 5 and units is not None and units >= 10000) or (day_volume_eligible and daily >= Decimal("0.01"))),
            ("P3", (not low_peak and drop >= Decimal("0.20") and duration_minutes >= 5 and units is not None and units >= 5000) or (day_volume_eligible and daily >= Decimal("0.005"))),
            ("P4", not low_peak and drop >= Decimal("0.10") and duration_minutes >= 1 and units is not None and units >= 2500),
            ("P5", not low_peak and drop >= Decimal("0.10") and duration_minutes >= 1),
            ("P6", not low_peak and drop >= Decimal("0.10") and duration_minutes < 1),
        ]
        for grade, matched in conditions:
            if matched:
                return {"status": "computed", "core_grade": grade, "reason": f"企业级核心指标条件命中；下跌比例 {drop:.4f}，持续 {duration_minutes} 分钟，下跌量 {units if units is not None else '未知'}，全天总量 {day_total if day_total is not None else '未知'}，累计比例 {daily:.4f}", "standard_url": standard_url, "metric_name": metric_name, "policy_version": POLICY_VERSION}
        if day_total is None:
            return {"status": "pending", "core_grade": None, "reason": "企业级标准含全天累计影响条件，但基线日全天总量未取得", "standard_url": standard_url, "metric_name": metric_name, "policy_version": POLICY_VERSION}
        return {"status": "computed", "core_grade": "P7", "reason": "未命中企业级核心指标 P1-P6 条件", "standard_url": standard_url, "metric_name": metric_name, "policy_version": POLICY_VERSION}

    if business == "网约车":
        day_volume_eligible = day_total is not None and day_total >= Decimal("100000")
        conditions = [
            ("P1", (not low_peak and drop >= Decimal("0.50") and duration_minutes >= 10) or (low_peak and drop >= Decimal("0.50") and duration_minutes >= 60) or (day_volume_eligible and daily >= Decimal("0.005"))),
            ("P2", (not low_peak and drop >= Decimal("0.20") and duration_minutes >= 15) or (not low_peak and drop >= Decimal("0.50") and duration_minutes >= 5) or (low_peak and drop >= Decimal("0.50") and 30 <= duration_minutes < 60) or (day_volume_eligible and daily >= Decimal("0.0025"))),
            ("P3", (not low_peak and drop >= Decimal("0.10") and duration_minutes > 1) or (low_peak and drop >= Decimal("0.50") and 10 <= duration_minutes < 30) or (day_volume_eligible and daily >= Decimal("0.0015"))),
            ("P4", not low_peak and ((Decimal("0.02") <= drop < Decimal("0.10")) or (drop >= Decimal("0.10") and duration_minutes <= 1))),
        ]
        for grade, matched in conditions:
            if matched:
                return {"status": "computed", "core_grade": grade, "reason": f"网约车核心指标条件命中；下跌比例 {drop:.4f}，持续 {duration_minutes} 分钟，累计比例 {daily:.4f}", "standard_url": standard_url, "metric_name": metric_name, "policy_version": POLICY_VERSION}
        if day_total is None:
            return {"status": "pending", "core_grade": None, "reason": "网约车标准含全天累计影响条件，但基线日全天总量未取得", "standard_url": standard_url, "metric_name": metric_name, "policy_version": POLICY_VERSION}
        return {"status": "computed", "core_grade": "P7", "reason": "未命中网约车核心指标 P1-P6 条件", "standard_url": standard_url, "metric_name": metric_name, "policy_version": POLICY_VERSION}

    rules = CORE_RULES.get(business, {}).get("default")
    if not rules:
        return {"status": "pending", "core_grade": None, "reason": "该业务尚未迁移为机器可执行核心指标规则", "standard_url": standard_url}
    for grade, drop_threshold, duration_threshold, daily_threshold in rules:
        drop_hit = drop_threshold is not None and drop >= drop_threshold and (duration_threshold is None or duration_minutes >= duration_threshold)
        daily_hit = daily_threshold is not None and daily >= daily_threshold
        if drop_hit or daily_hit:
            reasons = []
            if drop_hit: reasons.append(f"下跌比例 {drop:.4f} 命中 {drop_threshold}，持续 {duration_minutes} 分钟")
            if daily_hit: reasons.append(f"累计影响比例 {daily:.4f} 命中 {daily_threshold}")
            return {"status": "computed", "core_grade": grade, "reason": "；".join(reasons), "standard_url": standard_url, "metric_name": metric_name, "policy_version": POLICY_VERSION}
    return {"status": "pending", "core_grade": None, "reason": "未命中已迁移的 P1-P4 条件；P5-P7 条款尚未迁移，不能推断等级", "standard_url": standard_url, "metric_name": metric_name, "policy_version": POLICY_VERSION}


def _grade_single_business(case: dict[str, Any], *, cooper: CooperClient, observe: ObserveClient, catalog: list[MetricSpec]) -> dict[str, Any]:
    """Run one business line through its own mapping, evidence and rules."""
    business = case.get("business")
    incident_raw = case.get("incident_time")
    if not isinstance(business, str) or not business.strip() or not isinstance(incident_raw, str):
        return {"status": "blocked", "final_grade": None, "metrics": [], "evidence": [], "policy_version": POLICY_VERSION, "uncertainties": ["缺少 business 或 incident_time"]}
    incident = _as_time(incident_raw, "incident_time")
    requested = case.get("impact_metrics") or []
    try:
        specs = resolve_specs(business, requested, catalog)
    except AdapterError as exc:
        return {"status": "blocked", "final_grade": None, "metrics": [], "evidence": [], "policy_version": POLICY_VERSION, "uncertainties": [str(exc)]}
    metrics: list[dict[str, Any]] = []
    evidence: list[dict[str, Any]] = []
    for spec in specs:
        standard_id = _parse_standard_id(spec.standard_url)
        try:
            standard = cooper.fetch_knowledge_page(standard_id) if standard_id else {"content": "", "resource_id": None}
            restore_hint = case.get("recovery_time")
            observation_hint = restore_hint or case.get("end_time")
            observation_end = _as_time(observation_hint, "observation_end") if observation_hint else incident + timedelta(hours=3)
            if observation_end < incident:
                raise AdapterError("recovery_time 早于 incident_time")
            raw_records = observe.query_timeseries(
                spec.metric_name,
                incident - timedelta(minutes=60),
                observation_end + timedelta(minutes=61),
                spec.dimensions,
            )
            records, value_field = normalize_records(raw_records)
            fault_start, normal_level, _ = _detect_fault_start(records, value_field, incident)
            start_index = next(
                index for index, row in enumerate(records)
                if datetime.fromisoformat(row["__time"]) >= fault_start
            )
            recovery = detect_recovery_start(records, value_field, start_index=start_index)
            if recovery is None:
                raise AdapterError("观察窗口内没有经后续 2 个分钟桶确认的开始回升时间")
            recovery_start = _as_time(recovery["candidate_time"], "曲线开始回升时间")
            # The graded fault interval ends at the observed valley bucket.
            # The first rise is retained separately as the mitigation signal.
            fault_end = _as_time(recovery["valley_time"], "曲线谷底时间")
            full_recovery = _detect_full_recovery(records, value_field, normal_level, fault_start)
            reported_mitigation = case.get("mitigation_time")
            if reported_mitigation:
                reported = _as_time(reported_mitigation, "mitigation_time")
                difference = abs((reported - recovery_start).total_seconds()) / 60
                if difference > 10:
                    raise AdapterError(f"开始止损时间与曲线候选相差 {difference:.0f} 分钟，超过 10 分钟，需确认")
            if restore_hint:
                reported_restore = _as_time(restore_hint, "recovery_time")
                difference = abs((reported_restore - full_recovery).total_seconds()) / 60
                if difference > 10:
                    raise AdapterError(f"完全恢复时间与曲线识别相差 {difference:.0f} 分钟，超过 10 分钟，需确认")

            actual_values = _continuous_values(_record_map(records, value_field), fault_start, fault_end)
            actual_total = sum(actual_values)
            duration = fault_minute_points(fault_start, fault_end)
            baseline_info, baseline_values, daily_ratio = _candidate_baselines(
                observe=observe,
                spec=spec,
                value_field=value_field,
                fault_start=fault_start,
                recovery_start=fault_end,
                normal_level=normal_level,
                actual_total=actual_total,
                preferred_date=str(case["baseline_date"]) if case.get("baseline_date") else None,
            )
            baseline_total = sum(baseline_values)
            if baseline_total <= 0:
                raise AdapterError("選定基線窗口總量為 0，不能計算下跌比例")
            daily_total = Decimal(baseline_info["selected"]["daily_total"])
            drop_ratio = max((baseline_total - actual_total) / baseline_total, Decimal("0"))
            impact_units = max(baseline_total - actual_total, Decimal("0"))
            policy = evaluate_core_grade(
                business=business,
                drop_ratio=drop_ratio,
                duration_minutes=duration,
                daily_impact_ratio=daily_ratio,
                daily_total=daily_total,
                impact_units=impact_units,
                low_peak=0 <= fault_start.hour < 6,
                standard_url=spec.standard_url,
                metric_name=spec.display_name,
            )
            metric_result = {"metric_name": spec.display_name, "metric_id": spec.metric_name, "records": records, "value_field": value_field, "start_index": start_index, "core_grade": policy["core_grade"], "drop_ratio": drop_ratio, "duration_minutes": duration, "factor": "core_metric", "responsibility": case.get("responsibility"), "business_applicable": bool(case.get("business_applicable", True)), "policy_evaluation": policy, "fault_window": {"start": fault_start.isoformat(), "fault_end": fault_end.isoformat(), "valley": recovery["valley_time"], "recovery_start": recovery_start.isoformat(), "full_recovery": full_recovery.isoformat(), "duration_minutes": duration, "minute_bucket_count": duration, "normal_level": str(normal_level), "recovery_candidate_value": recovery["candidate_value"], "recovery_confirmation": recovery["confirmation"]}, "baseline": {**baseline_info, "value_field": value_field, "actual_total": str(actual_total), "baseline_total": str(baseline_total), "impact_units": str(impact_units), "daily_total": str(daily_total), "daily_impact_ratio": str(daily_ratio)}}
            metrics.append(metric_result)
            if policy["status"] != "computed":
                metric_result["policy_pending"] = policy["reason"]
            evidence.append({"source": "observe-cn.woater_query_metric_timeseries", "metric": spec.metric_name, "standard": _standard_summary(standard), "standard_url": spec.standard_url, "dashboard_url": spec.dashboard_url, "dimensions": spec.dimensions, "value_field": value_field, "baseline_selection": baseline_info})
        except (AdapterError, ValueError, TypeError) as exc:
            evidence.append({"source": "adapter", "metric": spec.metric_name, "dashboard_url": spec.dashboard_url, "error": str(exc)})
    result = compute_result({"incident_id": case.get("incident_id"), "evidence": evidence}, metrics, POLICY_VERSION)
    adapter_errors = [item["error"] for item in evidence if item.get("source") == "adapter"]
    result["adapter_status"] = "connected" if evidence and not adapter_errors else "partial" if evidence else "blocked"
    if adapter_errors:
        result["uncertainties"].extend(adapter_errors)
    if metrics:
        result["status"] = "pending"
        result["final_grade"] = None
        result["uncertainties"].append("当前结果只计算核心指标路径；核心功能、体验、资损、舆情及政府侧等适用维度尚未评估，因此不能作为事故最终等级")
    return result


def _highest_grade(grades: Iterable[Any]) -> str | None:
    valid = [grade for grade in grades if grade in {f"P{i}" for i in range(10)}]
    return min(valid, key=lambda grade: int(grade[1:])) if valid else None


def _business_result(business: str, result: dict[str, Any]) -> dict[str, Any]:
    metric_grades = [metric.get("core_grade") for metric in result.get("metrics", [])]
    return {
        "business": business,
        "status": result.get("status", "blocked"),
        "final_grade": result.get("final_grade"),
        "highest_core_grade": _highest_grade(metric_grades),
        "metrics": result.get("metrics", []),
        "evidence": result.get("evidence", []),
        "uncertainties": result.get("uncertainties", []),
        "adapter_status": result.get("adapter_status"),
    }


def grade_normalized_case(case: dict[str, Any], *, cooper: CooperClient | None = None, observe: ObserveClient | None = None, catalog: list[MetricSpec] | None = None) -> dict[str, Any]:
    """Grade each business independently, then select the highest business grade."""
    cooper = cooper or CooperClient()
    observe = observe or ObserveClient()
    catalog = catalog or load_catalog()

    business_inputs = case.get("businesses")
    if business_inputs is None:
        business_inputs = [{key: value for key, value in case.items() if key != "businesses"}]
        business_inputs[0]["business"] = case.get("business")
        is_legacy_single_business = True
    else:
        is_legacy_single_business = False

    if not isinstance(business_inputs, list) or not business_inputs:
        return {
            "status": "blocked", "final_grade": None, "highest_core_grade": None,
            "business_results": [], "metrics": [], "evidence": [],
            "policy_version": POLICY_VERSION,
            "uncertainties": ["businesses 必须是至少包含一条业务线对象的数组"],
        }

    business_results: list[dict[str, Any]] = []
    for index, business_input in enumerate(business_inputs):
        if not isinstance(business_input, dict):
            business_results.append(_business_result("", {
                "status": "blocked", "final_grade": None, "metrics": [], "evidence": [],
                "uncertainties": [f"businesses[{index}] 必须是对象"],
            }))
            continue
        business = business_input.get("business")
        merged_case = {**case, **business_input}
        merged_case.pop("businesses", None)
        merged_case["business"] = business
        try:
            result = _grade_single_business(merged_case, cooper=cooper, observe=observe, catalog=catalog)
        except (AdapterError, ValueError, TypeError) as exc:
            result = {
                "status": "blocked", "final_grade": None, "metrics": [], "evidence": [],
                "policy_version": POLICY_VERSION, "uncertainties": [str(exc)],
            }
        business_results.append(_business_result(str(business or ""), result))

    result = aggregate_business_results(business_results, POLICY_VERSION)
    if is_legacy_single_business:
        result["adapter_status"] = business_results[0].get("adapter_status") if business_results else "blocked"
    return result

