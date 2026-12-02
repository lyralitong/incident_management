"""Runtime adapters for the incident-grading harness.

The deterministic harness receives normalized records.  This module is the
small runtime boundary that obtains those records from the configured local
CLI clients, validates them, evaluates the versioned core-metric rules, and
then delegates all window and L0S calculations to ``grading_workflow``.
"""

from __future__ import annotations

import json
import hashlib
import os
import re
import subprocess
from dataclasses import dataclass
from datetime import datetime, timedelta
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Any, Callable, Iterable
from urllib.parse import parse_qsl, urlparse
from zoneinfo import ZoneInfo

from grading_core import detect_fault_recovery, fault_minute_points
from grading_workflow import aggregate_business_results, compute_result


TZ = ZoneInfo("Asia/Shanghai")
VALUE_FIELDS = ("order_cnt", "num", "y")
POLICY_VERSION = "2026-12-02.3"
BASELINE_CLOSE_ERROR = Decimal("0.05")
HARNESS_ROOT = Path(__file__).resolve().parents[1]
DEFAULT_POLICY = HARNESS_ROOT / "policies" / "incident-grading-policy.md"
WRAPPER_RELATIVE_PATH = Path("skills/smartwork-cli/smartwork-shared/assets/dws-unix.sh")
DIRECT_STANDARD_URLS = {
    "数据": "https://cooper.didichuxing.com/knowledge/2204014852542/2205505734124",
    "监控报警异常": "https://cooper.didichuxing.com/knowledge/2204014852542/2205505701775",
}
GRADE_VALUES = {f"P{i}" for i in range(10)}


class AdapterError(RuntimeError):
    """A recoverable or auditable external adapter failure."""


def resolve_dws_wrapper(wrapper: str | Path | None = None) -> Path:
    """Resolve the dws wrapper from an explicit value, environment, or install paths."""
    if wrapper is not None:
        return Path(wrapper).expanduser()

    configured = os.environ.get("DWS_WRAPPER", "").strip()
    if configured:
        return Path(configured).expanduser()

    home = Path.home()
    candidates = [
        home / ".agents" / WRAPPER_RELATIVE_PATH,
        home / ".codex" / WRAPPER_RELATIVE_PATH,
    ]
    for candidate in candidates:
        if candidate.is_file():
            return candidate
    return candidates[0]


@dataclass(frozen=True)
class MetricSpec:
    business: str
    metric_name: str
    display_name: str
    standard_url: str
    dashboard_url: str
    dimensions: dict[str, str]
    standard_metric_name: str = ""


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

    def __init__(self, *, runner: Callable[..., Any] | None = None, wrapper: str | Path | None = None):
        self.runner = runner
        self.wrapper = resolve_dws_wrapper(wrapper)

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
        shared_fields = set.intersection(*(set(row) for row in rows)) - {"__time"}
        numeric_fields = [
            field for field in shared_fields
            if all(
                isinstance(row.get(field), (int, float)) and not isinstance(row.get(field), bool)
                for row in rows
            )
        ]
        if len(numeric_fields) == 1:
            value_field = numeric_fields[0]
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


def _financial_loss_grade(content: str, amount: Any, currency: Any) -> tuple[str | None, str, str]:
    """Match a CNY loss amount against explicit P-grade amount thresholds."""
    if str(currency or "").upper() not in {"CNY", "RMB", "人民币", "元"}:
        return None, "", "资损币种不是人民币，无法直接套用人民币门槛"
    try:
        loss = Decimal(str(amount))
    except (InvalidOperation, ValueError, TypeError):
        return None, "", "资损金额不是有效数字"
    if not loss.is_finite() or loss < 0:
        return None, "", "资损金额必须为非负数字"

    # The Cooper export can contain revision-history mentions of "3.4 资损标准"
    # before the live section. Scan explicit P-grade table rows with CNY amounts.
    section = content
    thresholds: list[tuple[int, Decimal, str]] = []
    for row in re.findall(r"\|\s*P([0-9])\s*[^|]*\|([^\n]+)", section):
        grade_number, description = row
        amount_match = re.search(r"([0-9]+(?:\.[0-9]+)?)\s*万?\s*元", description)
        if not amount_match:
            continue
        threshold = Decimal(amount_match.group(1))
        if "万" in amount_match.group(0):
            threshold *= Decimal("10000")
        thresholds.append((int(grade_number), threshold, description.replace("<br>", " ").strip()))
    matched = [item for item in thresholds if loss >= item[1]]
    if not matched:
        return None, "", "资损标准中没有可匹配的人民币金额门槛，或金额未达到任何门槛"
    grade_number, threshold, clause = min(matched, key=lambda item: item[0])
    return f"P{grade_number}", clause, f"资损金额 {loss} 元达到 {threshold} 元门槛"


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
        specs.append(MetricSpec(
            business, metric_name, display_name, standard_url, dashboard_url,
            _parse_dimensions(dashboard_url),
            re.sub(r"<[^>]+>", "", cells[0]).strip(),
        ))
    return specs


def _metric_matches(spec: MetricSpec, requested: str) -> bool:
    if requested in {spec.standard_metric_name, spec.metric_name, spec.display_name}:
        return True
    normalized = requested.replace("完成订单数", "完成量").replace("结束订单数", "完成量")
    aliases = {normalized, normalized.replace("完成", "完单"), normalized.replace("完单", "完成")}
    aliases.update({normalized.replace("完成", "成单"), normalized.replace("成单", "完成")})
    aliases.update(alias.replace("订单", "") for alias in list(aliases))
    labels = {
        spec.standard_metric_name.replace("结束订单数", "完单量"),
        spec.metric_name,
    }
    display_name = re.split(r"[(（]", spec.display_name, maxsplit=1)[0]
    if display_name and display_name not in {"无", "待核实"}:
        labels.add(display_name)
    if not spec.standard_metric_name:
        labels.add(spec.display_name)
    labels.update(label.replace("订单", "") for label in list(labels))
    aliases.update(alias.rstrip("量数") for alias in list(aliases))
    labels.update(label.replace("发单", "").rstrip("量数") for label in list(labels))
    return any(alias and label and (alias in label or label in alias) for alias in aliases for label in labels)


def normalize_baseline_date(value: str) -> str:
    """Accept a date or an Excel-style midnight datetime for baseline_date."""
    parsed = datetime.fromisoformat(str(value))
    return parsed.date().isoformat()


def resolve_specs(business: str, requested_metrics: list[str], catalog: list[MetricSpec]) -> list[MetricSpec]:
    business_aliases = {
        "黑马": "两轮车-黑马",
        "海棠湾": "两轮车-海棠湾",
        "加油": "能源-加油",
        "充电": "能源-充电",
    }
    catalog_business = business_aliases.get(business, business)
    specs = [spec for spec in catalog if spec.business == catalog_business]
    if not specs and "-" in catalog_business:
        parent_business = catalog_business.split("-", 1)[0].strip()
        specs = [spec for spec in catalog if spec.business == parent_business]
    if not specs:
        raise AdapterError(f"未找到业务方映射：{business}")
    if not requested_metrics:
        return specs
    selected = []
    for metric in requested_metrics:
        exact = [spec for spec in specs if metric in {spec.standard_metric_name, spec.metric_name, spec.display_name}]
        selected.extend(exact or [spec for spec in specs if _metric_matches(spec, metric)])
    unique_specs: dict[tuple[str, str], MetricSpec] = {}
    for spec in selected:
        dimensions = json.dumps(spec.dimensions, ensure_ascii=False, sort_keys=True)
        unique_specs.setdefault((spec.metric_name, dimensions), spec)
    selected = list(unique_specs.values())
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
    actual: dict[datetime, Decimal], baseline: dict[datetime, Decimal], reference: datetime
) -> tuple[datetime, list[dict[str, str]]]:
    """Find the first drop after the supplied anchor that leads into an overall decline."""
    minute = timedelta(minutes=1)
    first, last = reference - 10 * minute, reference + 10 * minute
    _continuous_values(actual, first - minute, last + 4 * minute)
    _continuous_values(baseline, first - minute, last + 4 * minute)
    # Use the anchor as the first comparison point, then check the anchor itself
    # and the earlier half of the search window if no later start is supported.
    for offset in (*range(1, 11), 0, *range(-10, 0)):
        cursor = reference + offset * minute
        previous = cursor - minute
        points = [previous + i * minute for i in range(6)]
        if any(baseline[t] <= 0 for t in points):
            continue
        ratios = [actual[t] / baseline[t] for t in points]
        values = [actual[t] for t in points]
        if values[1] >= values[0] or ratios[1] >= ratios[0]:
            continue
        lower_points = sum(a < values[0] and b < ratios[0] for a, b in zip(values[1:], ratios[1:]))
        if (
            lower_points >= 3
            and sum(values[-2:]) < sum(values[:2])
            and sum(ratios[-2:]) < min(sum(ratios[:2]), 2)
        ):
            return cursor, [
                {"time": t.isoformat(), "value": str(actual[t]), "baseline_value": str(baseline[t])}
                for t in points
            ]
    raise AdapterError("事故时间前后 10 分钟内未找到相对所选基线的总体下跌起点")


def _detect_full_recovery(
    actual: dict[datetime, Decimal], baseline: dict[datetime, Decimal], fault_end: datetime
) -> datetime:
    for time in sorted(actual):
        if time <= fault_end or baseline[time] <= 0 or actual[time] < baseline[time] * Decimal("0.95"):
            continue
        following = [time + timedelta(minutes=i) for i in range(1, 11)]
        if all(t in actual and baseline[t] > 0 and actual[t] >= baseline[t] * Decimal("0.9") for t in following):
            return time
    raise AdapterError("观察窗口内未找到恢复至同期基线 95% 且后续 10 分钟不低于同期基线 90% 的分钟桶")


def _candidate_baselines(
    *,
    observe: ObserveClient,
    spec: MetricSpec,
    reference: datetime,
    observation_end: datetime,
    actual: dict[datetime, Decimal],
    preferred_date: str | None = None,
    fixed_baseline: bool = False,
) -> tuple[dict[str, Any], dict[datetime, Decimal]]:
    """Select a same-time baseline before detecting any fault-window endpoints."""
    preferred_day = normalize_baseline_date(preferred_date) if preferred_date else None
    if preferred_day is not None:
        if datetime.fromisoformat(preferred_day).date() >= reference.date():
            raise AdapterError("baseline_date 必须早于事故日期")
    if fixed_baseline and preferred_day is None:
        raise AdapterError("固定基线模式需要指定 baseline_date")
    offsets = [(reference.date() - datetime.fromisoformat(preferred_day).date()).days] if fixed_baseline else [1, 7, 14, 21]
    reference_end = reference - timedelta(minutes=11)
    reference_start = reference_end - timedelta(minutes=239)
    reference_values = _continuous_values(actual, reference_start, reference_end)
    reference_total = sum(reference_values)
    if reference_total <= 0:
        raise AdapterError("故障前 4 小时曲线均值为 0，无法比较候选基线相似度")
    candidates: list[dict[str, Any]] = []
    aligned_curves: dict[str, dict[datetime, Decimal]] = {}
    for offset in offsets:
        shift = timedelta(days=offset)
        day = (reference - shift).date().isoformat()
        try:
            rows, field = normalize_records(observe.query_timeseries(
                spec.metric_name, reference_start - shift,
                observation_end - shift + timedelta(minutes=1), spec.dimensions,
            ))
            values = _record_map(rows, field)
            curve = _continuous_values(values, reference_start - shift, reference_end - shift)
            aligned = {time + shift: value for time, value in values.items()}
            _continuous_values(aligned, reference_end, observation_end)
            deviation = sum(abs(b - a) for a, b in zip(reference_values, curve)) / reference_total
            candidates.append({
                "date": day,
                "value_field": field,
                "four_hour_curve_deviation": str(deviation),
                "curve_comparison_window": {
                    "start": (reference_start - shift).isoformat(),
                    "end": (reference_end - shift).isoformat(),
                    "minute_points": len(curve),
                },
            })
            aligned_curves[day] = aligned
        except (AdapterError, ValueError, TypeError) as exc:
            candidates.append({"date": day, "error": str(exc)})
        if offset == 7 and not fixed_baseline and any(
            "four_hour_curve_deviation" in item
            and Decimal(item["four_hour_curve_deviation"]) <= BASELINE_CLOSE_ERROR
            for item in candidates
        ):
            break
    usable = [item for item in candidates if "error" not in item]
    if not usable:
        details = "；".join(f"{item['date']}：{item['error']}" for item in candidates)
        raise AdapterError(f"没有可用的历史基线候选：{details}")
    selected = min(
        usable,
        key=lambda item: (
            Decimal(item["four_hour_curve_deviation"]),
            0 if item["date"] == preferred_day else 1,
            -datetime.fromisoformat(item["date"]).toordinal(),
        ),
    )
    return {
        "selected_date": selected["date"], "reference_date": reference.date().isoformat(),
        "selection_mode": "fixed" if fixed_baseline else "closest_curve",
        "selection_stage": "fixed" if fixed_baseline else "recent" if len(candidates) == 2 else "expanded",
        "close_error_threshold": str(BASELINE_CLOSE_ERROR),
        "candidates": candidates, "selected": selected,
    }, aligned_curves[selected["date"]]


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


def _grade_single_business(case: dict[str, Any], *, cooper: CooperClient, observe: ObserveClient, catalog: list[MetricSpec], evidence_payloads: list[dict[str, Any]] | None = None) -> dict[str, Any]:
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
            reference = incident.replace(second=0, microsecond=0)
            observation_end = observation_end.replace(second=0, microsecond=0)
            if observation_hint:
                observation_end += timedelta(hours=1)
            raw_records = observe.query_timeseries(
                spec.metric_name,
                reference - timedelta(hours=4, minutes=10),
                observation_end + timedelta(minutes=1),
                spec.dimensions,
            )
            records, value_field = normalize_records(raw_records)
            values = {t: value for t, value in _record_map(records, value_field).items() if t <= observation_end}
            baseline_info, aligned_baseline = _candidate_baselines(
                observe=observe, spec=spec, reference=reference, observation_end=observation_end,
                actual=values,
                preferred_date=str(case["baseline_date"]) if case.get("baseline_date") else None,
                fixed_baseline=case.get("baseline_date_mode") == "fixed",
            )
            evidence.append({
                "source": "observe-cn.woater_query_metric_timeseries", "metric": spec.metric_name,
                "standard": _standard_summary(standard), "standard_url": spec.standard_url,
                "dashboard_url": spec.dashboard_url, "dimensions": spec.dimensions,
                "value_field": value_field, "baseline_selection": baseline_info,
            })
            fault_start, start_evidence = _detect_fault_start(values, aligned_baseline, reference)
            _continuous_values(values, fault_start, observation_end)
            affected_curve = {t: v for t, v in values.items() if fault_start <= t <= observation_end}
            phases = detect_fault_recovery(affected_curve, aligned_baseline)
            selected_phase = phases[0]
            confirmation = case.get("confirmed_fault_recovery", {})
            if not isinstance(confirmation, dict):
                raise AdapterError("confirmed_fault_recovery 必须是指标 ID 到谷底分钟的映射")
            confirmed_time = confirmation.get(spec.metric_name)
            if confirmed_time is not None:
                confirmed_time = _as_time(confirmed_time, "人工确认的故障恢复时间").isoformat()
                selected_phase = next((phase for phase in phases if phase["valley_time"] == confirmed_time), None)
                if selected_phase is None:
                    raise AdapterError(f"人工确认的故障恢复时间 {confirmed_time} 不在监控识别的候选谷底中")

            recovery = {
                **selected_phase, "phases": phases, "observation_end": observation_end.isoformat(),
                "status": "confirmed",
            }
            window = {
                "reference_time": reference.isoformat(), "start": fault_start.isoformat(),
                "start_evidence": start_evidence,
                "fault_end": None, "recovery_time": None, "valley": None, "recovery_start": None,
                "full_recovery": None, "duration_minutes": None, "minute_bucket_count": None,
            }
            pending_reason = None
            if len(phases) > 1 and confirmed_time is None:
                recovery["status"] = "needs_attribution"
                pending_reason = "整体回升后再次呈下降趋势，请确认是否由故障尚未恢复引起，以及采用哪个候选谷底"
            elif selected_phase["candidate_time"] is None:
                recovery["status"] = "unconfirmed"
                pending_reason = "观察窗口内未形成经后续数据确认的谷底，故障恢复时间待定"
            elif confirmed_time is not None:
                recovery["status"] = "confirmed_by_user"

            metric_result = {
                "metric_name": spec.display_name, "metric_id": spec.metric_name,
                "value_field": value_field, "factor": "core_metric",
                "responsibility": case.get("responsibility"),
                "business_applicable": bool(case.get("business_applicable", True)),
                "fault_window": window, "baseline": baseline_info, "recovery": recovery,
            }
            if pending_reason:
                metric_result.update(
                    core_grade=None, drop_ratio=None, duration_minutes=None,
                    policy_evaluation={
                        "status": "pending", "reason": pending_reason, "standard_url": spec.standard_url,
                    },
                )
                metrics.append(metric_result)
                continue

            fault_end = _as_time(selected_phase["valley_time"], "故障恢复时间")
            recovery_start = _as_time(selected_phase["candidate_time"], "曲线开始回升时间")
            recovery_uncertainties = []
            try:
                full_recovery = _detect_full_recovery(affected_curve, aligned_baseline, fault_end)
            except AdapterError as exc:
                full_recovery = None
                recovery_uncertainties.append(str(exc))
            reported_mitigation = case.get("mitigation_time")
            if reported_mitigation:
                reported = _as_time(reported_mitigation, "mitigation_time")
                difference = abs((reported - recovery_start).total_seconds()) / 60
                if difference > 10:
                    recovery_uncertainties.append(f"开始止损时间与曲线候选相差 {difference:.0f} 分钟，超过 10 分钟")
            if restore_hint:
                reported_restore = _as_time(restore_hint, "recovery_time")
                if full_recovery is None:
                    recovery_uncertainties.append("曲线未确认完全恢复时间，已保留用户提供时间并继续计算可判定等级")
                else:
                    difference = abs((reported_restore - full_recovery).total_seconds()) / 60
                    if difference > 10:
                        recovery_uncertainties.append(f"完全恢复时间与曲线识别相差 {difference:.0f} 分钟，超过 10 分钟")

            actual_total = sum(_continuous_values(values, fault_start, fault_end))
            duration = fault_minute_points(fault_start, fault_end)
            baseline_total = sum(_continuous_values(aligned_baseline, fault_start, fault_end))
            if baseline_total <= 0:
                raise AdapterError("选定基线窗口总量为 0，不能计算下跌比例")
            day_start = _as_time(baseline_info["selected_date"], "基线日期")
            daily_rows, daily_field = normalize_records(observe.query_timeseries(
                spec.metric_name, day_start, day_start + timedelta(days=1), spec.dimensions,
                granularity="DAY",
            ))
            daily_total = _record_map(daily_rows, daily_field).get(day_start, Decimal("0"))
            if daily_total <= 0:
                raise AdapterError(f"所选基线 {baseline_info['selected_date']} 全天总量缺失或为 0")
            drop_ratio = max((baseline_total - actual_total) / baseline_total, Decimal("0"))
            impact_units = max(baseline_total - actual_total, Decimal("0"))
            daily_ratio = impact_units / daily_total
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
            window.update(
                fault_end=fault_end.isoformat(), recovery_time=fault_end.isoformat(),
                valley=fault_end.isoformat(), recovery_start=recovery_start.isoformat(),
                full_recovery=full_recovery.isoformat() if full_recovery else None,
                duration_minutes=duration, minute_bucket_count=duration,
                recovery_candidate_value=recovery["candidate_value"],
                recovery_confirmation=recovery["confirmation"],
            )
            metric_result.update(
                core_grade=policy["core_grade"], drop_ratio=drop_ratio, duration_minutes=duration,
                policy_evaluation=policy, recovery_uncertainties=recovery_uncertainties,
                baseline={
                    **baseline_info, "value_field": value_field, "actual_total": str(actual_total),
                    "baseline_total": str(baseline_total), "impact_units": str(impact_units),
                    "daily_total": str(daily_total), "daily_impact_ratio": str(daily_ratio),
                },
            )
            if evidence_payloads is not None:
                first = fault_start - timedelta(minutes=10)
                last = fault_end + timedelta(minutes=10)
                shift = day_start.date() - reference.date()
                baseline_field = baseline_info["selected"]["value_field"]
                evidence_payloads.append({
                    "business": business, "metric_name": spec.display_name, "metric_id": spec.metric_name,
                    "unit": "单" if any(word in spec.display_name for word in ("订单", "完单", "发单", "接驾")) else "按监控指标口径",
                    "incident_start": fault_start.isoformat(), "fault_recovery_time": fault_end.isoformat(),
                    "baseline_date": baseline_info["selected_date"], "reference_date": baseline_info["reference_date"],
                    "baseline_day_total": daily_total, "source": spec.dashboard_url, "standard_url": spec.standard_url,
                    "filters": spec.dimensions, "incident_value_field": value_field, "baseline_value_field": baseline_field,
                    "incident_records": [{"__time": t.isoformat(), value_field: value}
                                         for t, value in values.items() if first <= t <= last],
                    "baseline_records": [{"__time": (t + shift).isoformat(), baseline_field: value}
                                         for t, value in aligned_baseline.items() if first <= t <= last],
                })
                metric_result["evidence_index"] = len(evidence_payloads)
            metrics.append(metric_result)
        except (AdapterError, ValueError, TypeError) as exc:
            evidence.append({"source": "adapter", "metric": spec.metric_name, "dashboard_url": spec.dashboard_url, "error": str(exc)})
    result = compute_result({"incident_id": case.get("incident_id"), "evidence": evidence}, metrics, POLICY_VERSION)
    result["uncertainties"].extend(
        uncertainty
        for metric in metrics
        for uncertainty in metric.get("recovery_uncertainties", [])
    )
    adapter_errors = [item["error"] for item in evidence if item.get("source") == "adapter"]
    result["adapter_status"] = "connected" if evidence and not adapter_errors else "partial" if evidence else "blocked"
    if adapter_errors:
        result["uncertainties"].extend(adapter_errors)
    if metrics:
        result["status"] = "pending"
        result["final_grade"] = None
        result["uncertainties"].append("当前结果只计算核心指标路径；核心功能、体验、资损、舆情及政府侧等适用维度尚未评估，因此不能作为事故最终等级")
    return result


def _direct_business_result(
    case: dict[str, Any], *, cooper: CooperClient, catalog: list[MetricSpec]
) -> dict[str, Any]:
    """Grade data, financial-loss, and monitoring-alert cases without metrics."""
    business = case.get("business")
    category = case.get("incident_category")
    assessment = case.get("direct_assessment") or {}
    if category not in {"data", "financial_loss", "monitoring_alert", "core_function"}:
        return {"status": "blocked", "final_grade": None, "metrics": [], "grading_factors": [], "evidence": [], "uncertainties": ["不支持此直接定级类别"]}

    if category == "data":
        standard_url = DIRECT_STANDARD_URLS["数据"]
    elif category == "monitoring_alert":
        standard_url = DIRECT_STANDARD_URLS["监控报警异常"]
    else:
        business_aliases = {
            "黑马": "两轮车-黑马",
            "海棠湾": "两轮车-海棠湾",
            "加油": "能源-加油",
            "充电": "能源-充电",
        }
        catalog_business = business_aliases.get(business, business)
        business_specs = [spec for spec in catalog if spec.business == catalog_business]
        if not business_specs and isinstance(catalog_business, str) and "-" in catalog_business:
            parent_business = catalog_business.split("-", 1)[0].strip()
            business_specs = [spec for spec in catalog if spec.business == parent_business]
        standard_url = business_specs[0].standard_url if business_specs else ""
        if not standard_url:
            return {"status": "pending", "final_grade": None, "metrics": [], "grading_factors": [], "evidence": [], "uncertainties": [f"无法取得 {business or '该业务'} 的资损定级标准"]}

    standard_id = _parse_standard_id(standard_url)
    try:
        standard = cooper.fetch_knowledge_page(standard_id) if standard_id else None
    except AdapterError as exc:
        return {"status": "pending", "final_grade": None, "metrics": [], "grading_factors": [], "evidence": [], "uncertainties": [f"读取定级标准失败：{exc}"]}
    if not standard or not str(standard.get("content", "")).strip():
        return {"status": "pending", "final_grade": None, "metrics": [], "grading_factors": [], "evidence": [], "uncertainties": ["定级标准正文为空，不能直接判级"]}

    evidence = [{"source": "cooper.dws.doc.fetch", "standard": _standard_summary(standard), "standard_url": standard_url}]
    uncertainties: list[str] = []
    if category == "monitoring_alert":
        outcome = case.get("monitoring_alert_outcome")
        if outcome == "false_positive":
            grade = "P7"
            reason = "监控报警误报，按监控报警异常标准固定定为 P7"
        elif outcome == "missed_alert":
            grade = case.get("inherited_business_grade")
            reason = "监控漏报沿用被漏报业务事故等级"
            if grade not in GRADE_VALUES:
                grade = None
                uncertainties.append("监控漏报尚未提供已确认的被漏报业务等级")
        else:
            grade = None
            reason = "监控报警异常类型未确认"
            uncertainties.append("monitoring_alert_outcome 必须为 false_positive 或 missed_alert")
        if grade and outcome == "missed_alert":
            evidence.append({"source": "inherited_business_grade", "grade": grade, "reason": case.get("inherited_business_grade_reason", "按被漏报业务等级继承")})
    else:
        grade = assessment.get("grade")
        reason = assessment.get("reason", "")
        standard_clause = assessment.get("standard_clause", "")
        facts = assessment.get("evidence")
        if category == "financial_loss":
            amount = case.get("loss_amount")
            currency = case.get("currency")
            if amount is None or not isinstance(currency, str) or not currency.strip():
                uncertainties.append("资损定级缺少资损金额或币种")
            else:
                try:
                    parsed_amount = Decimal(str(amount))
                    if not parsed_amount.is_finite() or parsed_amount < 0:
                        raise ValueError
                except (InvalidOperation, ValueError, TypeError):
                    uncertainties.append("资损金额必须为非负数字")
                else:
                    if grade not in GRADE_VALUES:
                        derived_grade, derived_clause, derived_reason = _financial_loss_grade(
                            str(standard.get("content", "")), amount, currency
                        )
                        if derived_grade:
                            grade = derived_grade
                            standard_clause = derived_clause
                            reason = derived_reason
                            facts = [f"确认资损金额 {amount} {currency}"]
                        else:
                            uncertainties.append(derived_reason)
            evidence.append({"source": "reported_financial_loss", "amount": amount, "currency": currency})
        if grade not in GRADE_VALUES:
            uncertainties.append("缺少按定级标准判断的有效等级（P0-P9）")
            grade = None
        if not isinstance(reason, str) or not reason.strip():
            uncertainties.append("缺少命中的标准条款和定级原因")
            grade = None
        if not isinstance(standard_clause, str) or not standard_clause.strip():
            uncertainties.append("缺少可核对的定级标准具体条款")
            grade = None
        if not isinstance(facts, list) or not facts or not all(isinstance(item, str) and item.strip() for item in facts):
            uncertainties.append("缺少支持定级结论的事实证据")
            grade = None
        elif category == "data":
            evidence.append({"source": "incident_facts", "facts": facts, "standard_clause": standard_clause})
        else:
            evidence.append({"source": "incident_facts", "facts": facts, "standard_clause": standard_clause, "loss_amount": case.get("loss_amount"), "currency": case.get("currency")})

    factor = {
        "category": category,
        "grade": grade,
        "reason": reason,
        "standard_clause": standard_clause if category in {"data", "financial_loss"} else None,
        "standard_url": standard_url,
        "loss_amount": case.get("loss_amount") if category == "financial_loss" else None,
        "currency": case.get("currency") if category == "financial_loss" else None,
        "reported_facts": case.get("reported_facts"),
    }
    return {
        "status": "computed" if grade and not uncertainties else "pending",
        "final_grade": grade if not uncertainties else None,
        "highest_core_grade": grade,
        "metrics": [],
        "grading_factors": [factor],
        "evidence": evidence,
        "uncertainties": uncertainties,
        "adapter_status": "connected",
    }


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
        "grading_factors": result.get("grading_factors", []),
        "evidence": result.get("evidence", []),
        "uncertainties": result.get("uncertainties", []),
        "adapter_status": result.get("adapter_status"),
    }


def grade_normalized_case(case: dict[str, Any], *, cooper: CooperClient | None = None, observe: ObserveClient | None = None, catalog: list[MetricSpec] | None = None, evidence_payloads: list[dict[str, Any]] | None = None) -> dict[str, Any]:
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
            if merged_case.get("incident_category") in {"data", "financial_loss", "monitoring_alert", "core_function"}:
                result = _direct_business_result(merged_case, cooper=cooper, catalog=catalog)
            else:
                result = _grade_single_business(merged_case, cooper=cooper, observe=observe, catalog=catalog, evidence_payloads=evidence_payloads)
        except (AdapterError, ValueError, TypeError) as exc:
            result = {
                "status": "blocked", "final_grade": None, "metrics": [], "grading_factors": [], "evidence": [],
                "policy_version": POLICY_VERSION, "uncertainties": [str(exc)],
            }
        business_results.append(_business_result(str(business or ""), result))

    result = aggregate_business_results(business_results, POLICY_VERSION)
    if is_legacy_single_business:
        result["adapter_status"] = business_results[0].get("adapter_status") if business_results else "blocked"
    return result

