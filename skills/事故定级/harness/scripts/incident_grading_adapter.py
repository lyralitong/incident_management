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
from dataclasses import dataclass, field
from datetime import datetime, time, timedelta
from decimal import Decimal, InvalidOperation
from pathlib import Path
from statistics import median
from typing import Any, Callable, Iterable
from urllib.parse import parse_qsl, urlparse
from zoneinfo import ZoneInfo

from grading_core import detect_fault_recovery, fault_elapsed_minutes, fault_minute_points, phases_before_recovery
from grading_workflow import aggregate_business_results, compute_result
from incident_metric_policy import evaluate_verified_metric_policy


TZ = ZoneInfo("Asia/Shanghai")
VALUE_FIELDS = ("order_cnt", "num", "y")
POLICY_VERSION = "2026-12-14.8"
BASELINE_CLOSE_ERROR = Decimal("0.05")
MIN_ONSET_RATIO_NOISE = Decimal("0.01")
HARNESS_ROOT = Path(__file__).resolve().parents[1]
DEFAULT_POLICY = HARNESS_ROOT / "policies" / "incident-grading-policy.md"
WRAPPER_RELATIVE_PATH = Path("skills/smartwork-cli/smartwork-shared/assets/dws-unix.sh")
DIRECT_STANDARD_URLS = {
    "数据": "https://cooper.didichuxing.com/knowledge/2204014852542/2205505734124",
    "监控报警异常": "https://cooper.didichuxing.com/knowledge/2204014852542/2205505701775",
}
GRADE_VALUES = {f"P{i}" for i in range(10)}
PAYMENT_DAILY_THRESHOLDS = {
    "huoyan_biface_ddpay_bind_card_success_count": ("0.25", "0.15", "0.10", "0.05", "0.025", "0.005"),
    "ddpay_success_count": ("0.10", "0.05", "0.025", "0.015", "0.01", "0.002"),
}
VERIFIED_METRIC_LABELS = {
    "货运": {"发单数", "结束订单数"},
    "两轮车-海棠湾": {"发单数", "结束订单数"},
    "两轮车-黑马": {"发单数", "结束订单数"},
    "能源-加油": {"订单支付量", "放行量"},
    "能源-充电": {"订单创建量"},
}
BUSINESS_ALIASES = {
    "黑马": "两轮车-黑马",
    "海棠湾": "两轮车-海棠湾",
    "加油": "能源-加油",
    "充电": "能源-充电",
}


class AdapterError(RuntimeError):
    """A recoverable or auditable external adapter failure."""


class FaultStartNotFound(AdapterError):
    """The curve does not support a start near the user-provided reference."""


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
    dimensions: dict[str, str | list[str]]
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
        dimensions: dict[str, str | list[str]] | None = None,
        granularity: str = "MINUTE",
    ) -> list[dict[str, Any]]:
        if end < start:
            raise AdapterError("取数结束时间早于开始时间")
        # Woater expects repeated dashboard literals as a comma-separated
        # expression inside its filter string.
        filters = {
            key: ",".join(value) if isinstance(value, list) else value
            for key, value in (dimensions or {}).items()
        }
        query = {
            "metric": metric,
            "__time": granularity,
            "startTime": f"'{start.astimezone(TZ).strftime('%Y-%m-%d %H:%M:%S')}'",
            "endTime": f"'{end.astimezone(TZ).strftime('%Y-%m-%d %H:%M:%S')}'",
            "extra_query": json.dumps(filters, ensure_ascii=False, separators=(",", ":")),
        }
        args = [
            self.mcporter,
            "call",
            "observe-cn.woater_query_metric_timeseries",
            "--args",
            json.dumps(query, ensure_ascii=False),
        ]
        payload = _json_output(_run(args, runner=self.runner))
        if isinstance(payload, dict) and payload.get("ok") is False:
            raise AdapterError(f"observe-cn 查询失败：{payload.get('error')}")
        if not isinstance(payload, list):
            raise AdapterError("observe-cn 返回不是记录数组")
        return payload


def normalize_records(
    records: Iterable[dict[str, Any]], *, value_field: str | None = None,
) -> tuple[list[dict[str, Any]], str]:
    """Select the dashboard value field and validate unique minute records."""
    rows = list(records)
    if not rows or not all(isinstance(row, dict) for row in rows):
        raise AdapterError("监控返回为空或不是对象记录数组")
    if value_field is not None and any(value_field not in row for row in rows):
        raise AdapterError(f"监控记录缺少指定数值字段：{value_field}")
    if value_field is None:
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


def _parse_dimensions(dashboard_url: str) -> dict[str, str | list[str]]:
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


def _resolve_metric_inputs(
    business: str, requested_metrics: list[str], catalog: list[MetricSpec]
) -> list[tuple[str, MetricSpec | None, str | None]]:
    catalog_business = BUSINESS_ALIASES.get(business, business)
    specs = [spec for spec in catalog if spec.business == catalog_business]
    if not specs and "-" in catalog_business:
        parent_business = catalog_business.split("-", 1)[0].strip()
        specs = [spec for spec in catalog if spec.business == parent_business]
    if not specs and not requested_metrics:
        raise AdapterError(f"未找到业务方映射：{business}")

    selected = []
    seen = set()
    for name in dict.fromkeys(requested_metrics or [spec.metric_name for spec in specs]):
        exact = [spec for spec in specs if name in {spec.standard_metric_name, spec.metric_name, spec.display_name}]
        candidates = exact or [spec for spec in specs if _metric_matches(spec, name)]
        matches = {}
        for spec in candidates:
            dimensions = json.dumps(spec.dimensions, ensure_ascii=False, sort_keys=True)
            matches.setdefault((spec.metric_name, dimensions), spec)
        if not matches:
            selected.append((name, None, "未找到可自动取数的大盘映射"))
        elif len(matches) > 1 and requested_metrics:
            choices = "、".join(f"{spec.display_name}（{spec.metric_name}）" for spec in matches.values())
            selected.append((name, None, f"匹配到多个大盘，请确认采用：{choices}"))
        else:
            for key, spec in matches.items():
                if key not in seen:
                    selected.append((name, spec, None))
                    seen.add(key)
    return selected


def resolve_specs(business: str, requested_metrics: list[str], catalog: list[MetricSpec]) -> list[MetricSpec]:
    specs = [spec for _, spec, _ in _resolve_metric_inputs(business, requested_metrics, catalog) if spec is not None]
    if not specs:
        raise AdapterError(f"业务方 {business} 未找到影响指标映射：{requested_metrics}")
    return specs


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


@dataclass
class VerifiedMetricValues:
    """Keep the user-confirmed points and the raw samples they replace."""

    reference: datetime
    values: dict[datetime, Decimal]
    requested_field: str | None = None
    originals: dict[datetime, tuple[Decimal | None, str]] = field(default_factory=dict)

    @classmethod
    def from_case(cls, case: dict[str, Any], metric_id: str, reference: datetime) -> VerifiedMetricValues:
        raw_values = case.get("verified_metric_values", {})
        if not isinstance(raw_values, dict) or not isinstance(raw_values.get(metric_id, {}), dict):
            raise AdapterError("verified_metric_values 必须为指标 ID 到分钟数值映射的对象")
        fields = case.get("metric_value_fields", {})
        if not isinstance(fields, dict):
            raise AdapterError("metric_value_fields 必须为指标 ID 到数值字段的映射")
        requested_field = fields.get(metric_id)
        if requested_field is not None and (not isinstance(requested_field, str) or not requested_field.strip()):
            raise AdapterError(f"{metric_id} 的指定数值字段必须是非空字符串")
        values = {}
        for raw_time, raw_value in raw_values.get(metric_id, {}).items():
            timestamp = _as_time(raw_time, "用户确认的指标分钟")
            if timestamp.second or timestamp.microsecond or timestamp in values:
                raise AdapterError(f"用户确认的指标分钟必须精确到分钟且唯一：{raw_time}")
            if not isinstance(raw_value, (int, float, Decimal)) or isinstance(raw_value, bool):
                raise AdapterError(f"用户确认的指标值必须为数字：{raw_time}")
            value = Decimal(str(raw_value))
            if not value.is_finite() or value < 0:
                raise AdapterError(f"用户确认的指标值必须为有限非负数：{raw_time}")
            values[timestamp] = value
        return cls(reference, values, requested_field.strip() if requested_field else None)

    def apply(
        self, records: dict[datetime, Decimal], value_field: str, start: datetime, end: datetime,
    ) -> None:
        for timestamp, value in self.values.items():
            if start <= timestamp <= end:
                self.originals.setdefault(timestamp, (records.get(timestamp), value_field))
                records[timestamp] = value

    @property
    def conflicts(self) -> list[datetime]:
        return [
            timestamp for timestamp, (original, _) in self.originals.items()
            if original is not None and original != self.values[timestamp]
        ]

    @property
    def same_source_confirmed(self) -> bool:
        """Require an explicit monitor field plus a matching incident-minute anchor."""
        return self.requested_field is not None and any(
            timestamp.date() == self.reference.date()
            and observed_field == self.requested_field
            and original == self.values[timestamp]
            for timestamp, (original, observed_field) in self.originals.items()
        )

    def write_evidence(self, source: dict[str, Any]) -> None:
        if not self.values:
            return
        actual_by_minute = {}
        baseline_values = []
        samples = []
        for timestamp, value in sorted(self.values.items()):
            original, observed_field = self.originals.get(timestamp, (None, self.requested_field or "未确认"))
            is_baseline = timestamp.date() < self.reference.date()
            if is_baseline:
                baseline_values.append((timestamp, value))
            else:
                actual_by_minute[timestamp.time()] = (timestamp, value)
            samples.append({
                "time": timestamp.isoformat(), "value": str(value),
                "original_value": str(original) if original is not None else None,
                "field": observed_field, "role": "baseline" if is_baseline else "actual",
            })
        comparisons = []
        for timestamp, baseline in baseline_values:
            if timestamp.time() not in actual_by_minute:
                continue
            actual_time, actual = actual_by_minute[timestamp.time()]
            impact = max(baseline - actual, Decimal(0))
            comparisons.append({
                "actual_time": actual_time.isoformat(), "baseline_time": timestamp.isoformat(),
                "actual": str(actual), "baseline": str(baseline), "impact_units": str(impact),
                "drop_ratio": str(impact / baseline) if baseline > 0 else None,
            })
        source.update(verified_metric_values=samples, verified_comparison=comparisons)
        if self.conflicts:
            source["verified_metric_conflict"] = True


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


def _normal_ratio_floor(
    actual: dict[datetime, Decimal], baseline: dict[datetime, Decimal], reference: datetime
) -> Decimal:
    """Estimate a lower bound for normal minute-to-minute variation."""
    earliest = reference - timedelta(minutes=70)
    latest = reference - timedelta(minutes=11)
    ratios = [
        actual[t] / baseline[t]
        for t in actual.keys() & baseline.keys()
        if earliest <= t <= latest and baseline[t] > 0
    ]
    if len(ratios) < 5:
        return 1 - MIN_ONSET_RATIO_NOISE

    center = median(ratios)
    variability = median(abs(ratio - center) for ratio in ratios)
    return min(center, Decimal(1)) - max(3 * variability, MIN_ONSET_RATIO_NOISE)


def _detect_fault_start(
    actual: dict[datetime, Decimal], baseline: dict[datetime, Decimal], reference: datetime
) -> tuple[datetime, list[dict[str, str]], Decimal]:
    """Return the first demonstrably affected minute, its evidence and noise floor."""
    minute = timedelta(minutes=1)
    ratio_floor = _normal_ratio_floor(actual, baseline, reference)
    candidates = {}
    for offset in range(-10, 11):
        cursor = reference + offset * minute
        previous = cursor - minute
        points = []
        for i in range(6):
            point = previous + i * minute
            if point not in actual or baseline.get(point, 0) <= 0:
                break
            points.append(point)
        if len(points) < 3:
            continue
        ratios = [actual[t] / baseline[t] for t in points]
        values = [actual[t] for t in points]
        if values[1] >= values[0] or ratios[1] >= ratios[0]:
            continue
        lower_points = sum(a < values[0] and b < ratios[0] for a, b in zip(values[1:], ratios[1:]))
        sustained_decline = (
            len(points) == 6
            and lower_points >= 3
            and sum(values[-2:]) < sum(values[:2])
            and sum(ratios[-2:]) < min(sum(ratios[:2]), 2)
        )
        below_normal = ratios[1] <= ratio_floor and (sustained_decline or ratios[2] <= ratio_floor)
        # With noisy low-volume metrics, an abrupt two-step drop may cross the
        # lower bound only at the second bad sample. Count the first step only
        # when its deficit and deterioration both exceed half the noise band.
        half_band = (1 - ratio_floor) / 2
        sharp_two_step_drop = (
            ratios[1] < 1 - half_band
            and ratios[0] - ratios[1] > half_band
            and ratios[2] < min(ratios[1], ratio_floor)
            and values[2] < values[1]
        )
        if below_normal or sharp_two_step_drop:
            candidates[offset] = points
    if not candidates:
        raise FaultStartNotFound("事故时间前后 10 分钟内未找到相对所选基线的明确受损起点")
    chosen = next((offset for offset in candidates if offset >= 0), max(candidates))
    # Only trace back along a continuous affected interval. Small residuals
    # inside the normal band cannot borrow evidence from a later steep fall.
    for offset in candidates:
        if offset >= chosen:
            break
        if all(
            t in actual and baseline.get(t, 0) > 0 and actual[t] / baseline[t] <= ratio_floor
            for t in (reference + i * minute for i in range(offset, chosen + 1))
        ):
            chosen = offset
            break
    return reference + chosen * minute, [
        {"time": t.isoformat(), "value": str(actual[t]), "baseline_value": str(baseline[t])}
        for t in candidates[chosen]
    ], ratio_floor


def _detect_full_recovery(
    actual: dict[datetime, Decimal], baseline: dict[datetime, Decimal], fault_end: datetime
) -> datetime:
    for time in sorted(actual):
        if time <= fault_end or baseline.get(time, 0) <= 0 or actual[time] < baseline[time] * Decimal("0.95"):
            continue
        following = [time + timedelta(minutes=i) for i in range(1, 11)]
        if all(t in actual and baseline.get(t, 0) > 0 and actual[t] >= baseline[t] * Decimal("0.9") for t in following):
            return time
    raise AdapterError("观察窗口内未找到恢复至同期基线 95% 且后续 10 分钟不低于同期基线 90% 的分钟桶")


def _select_recovery(
    phases: list[dict[str, Any]], actual: dict[datetime, Decimal], baseline: dict[datetime, Decimal],
    full_recovery: datetime | None, confirmed_time: str | None, observation_gap: datetime | None,
) -> tuple[dict[str, Any], list[dict[str, Any]], str, str]:
    """Use the last supported turning point in the disruption, with evidence."""
    relevant = phases_before_recovery(phases, full_recovery)
    if confirmed_time is not None:
        confirmed = next((item for item in phases if item["valley_time"] == confirmed_time), None)
        if confirmed is None:
            raise AdapterError(f"人工确认的故障恢复时间 {confirmed_time} 不在监控识别的候选谷底中")
        if confirmed not in relevant:
            relevant = [*relevant, confirmed]
        return confirmed, relevant, "confirmed_by_user", "用户已确认采用该回升转折点。"

    supported = [item for item in relevant if item["candidate_time"] is not None]
    if not supported:
        return relevant[-1], relevant, "unconfirmed", "观察窗口内未形成有实际上涨证据的回升转折，故障结束时间待定。"
    selected = supported[-1]
    if relevant[-1] != selected:
        return selected, relevant, "provisional", "采用最近一个有持续回升证据的转折点，之后仍有下跌且未见支持其转折的回升。"
    if observation_gap is not None and full_recovery is None:
        return selected, relevant, "provisional", f"转折后已观察到回升，但 {observation_gap:%H:%M} 监控缺分钟，未能继续核验是否再跌。"
    if len(supported) > 1:
        previous_valley = _as_time(supported[-2]["valley_time"], "前一处转折")
        selected_valley = _as_time(selected["valley_time"], "采用的转折")
        if any(
            baseline[time] > 0 and value >= baseline[time] * Decimal("0.9")
            for time, value in actual.items() if previous_valley < time < selected_valley
        ):
            return selected, relevant, "provisional", "前次反弹一度接近同期正常量，随后再次下跌，暂按后一个有持续回升证据的转折点计算。"
        return selected, relevant, "confirmed", "中途反弹未回到同期正常水平，随后继续受损，采用同轮下跌后持续回升的最后转折。"
    return selected, relevant, "confirmed", "采用实际量由下跌或低位转为持续上涨的转折点。"


def _recovery_gap_note(
    actual: dict[datetime, Decimal], baseline: dict[datetime, Decimal], gap: datetime, observation_end: datetime
) -> str:
    """Report nearby missing samples and observed values without joining segments."""
    minute = timedelta(minutes=1)
    limit = min(observation_end, gap + 10 * minute)
    missing = []
    first_rise = ""
    for offset in range((limit - gap) // minute + 1):
        time = gap + offset * minute
        if time not in actual or time not in baseline:
            missing.append(time.strftime("%H:%M"))
            continue
        previous = time - minute
        if not first_rise and previous in actual and baseline.get(previous, 0) > 0 and baseline[time] > 0:
            if actual[time] > actual[previous] and actual[time] * baseline[previous] > actual[previous] * baseline[time]:
                first_rise = (
                    f"缺口后 {previous:%H:%M}→{time:%H:%M} 已观测到回升，实际量由 "
                    f"{actual[previous]} 升至 {actual[time]}，同期基线分别为 {baseline[previous]} 和 {baseline[time]}。"
                )
    return f"连续观测在 {'、'.join(missing)} 缺分钟。{first_rise}缺口内的转折点无法确认。"


def _candidate_baselines(
    *,
    observe: ObserveClient,
    spec: MetricSpec,
    reference: datetime,
    observation_end: datetime,
    actual: dict[datetime, Decimal],
    preferred_date: str | None = None,
    fixed_baseline: bool = False,
    value_field: str | None = None,
    verified: VerifiedMetricValues | None = None,
) -> tuple[dict[str, Any], dict[datetime, Decimal]]:
    """Select a same-time baseline before detecting any fault-window endpoints."""
    requested_day = normalize_baseline_date(preferred_date) if preferred_date else None
    if requested_day is not None:
        if datetime.fromisoformat(requested_day).date() >= reference.date():
            raise AdapterError("baseline_date 必须早于事故日期")
    if fixed_baseline and requested_day is None:
        raise AdapterError("固定基线模式需要指定 baseline_date")
    offsets = [(reference.date() - datetime.fromisoformat(requested_day).date()).days] if fixed_baseline else [1, 7, 14, 21]
    last_week = (reference.date() - timedelta(days=7)).isoformat()
    reference_end = reference - timedelta(minutes=11)
    reference_start = reference_end - timedelta(minutes=239)
    reference_values = {time: value for time, value in actual.items() if reference_start <= time <= reference_end}
    if not reference_values:
        raise AdapterError("故障前 4 小时没有可用于基线比较的实际分钟数据")
    candidates: list[dict[str, Any]] = []
    aligned_curves: dict[str, dict[datetime, Decimal]] = {}
    for offset in offsets:
        shift = timedelta(days=offset)
        day = (reference - shift).date().isoformat()
        try:
            start, end = reference_start - shift, observation_end - shift
            rows, field = normalize_records(observe.query_timeseries(
                spec.metric_name, start, end + timedelta(minutes=1), spec.dimensions,
            ), value_field=value_field)
            values = _record_map(rows, field)
            if verified is not None:
                verified.apply(values, field, start, end)
            aligned = {time + shift: value for time, value in values.items()}
            paired = sorted(reference_values.keys() & aligned.keys())
            if not paired:
                raise AdapterError("故障前 4 小时无可配对的同分钟数据")
            reference_total = sum(reference_values[time] for time in paired)
            if reference_total <= 0:
                raise AdapterError("可配对分钟的实际值总量为 0，无法计算基线误差")
            _continuous_values(aligned, reference_end + timedelta(minutes=1), observation_end)
            deviation = sum(abs(aligned[time] - reference_values[time]) for time in paired) / reference_total
            candidates.append({
                "date": day,
                "value_field": field,
                "four_hour_curve_deviation": str(deviation),
                "curve_comparison_window": {
                    "start": (reference_start - shift).isoformat(),
                    "end": (reference_end - shift).isoformat(),
                    "minute_points": len(paired),
                    "expected_minute_points": 240,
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
            0 if item["date"] == last_week else 1,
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


def _record_unqueried_verified_samples(
    observe: ObserveClient, spec: MetricSpec, verified: VerifiedMetricValues,
) -> None:
    """Verify outstanding anchors without adding dates to the baseline search."""
    for timestamp in verified.values.keys() - verified.originals.keys():
        try:
            rows, value_field = normalize_records(observe.query_timeseries(
                spec.metric_name, timestamp, timestamp + timedelta(minutes=1), spec.dimensions,
            ), value_field=verified.requested_field)
        except (AdapterError, ValueError, TypeError):
            continue
        verified.apply(_record_map(rows, value_field), value_field, timestamp, timestamp)


def _verified_curves(
    verified: VerifiedMetricValues, baseline_date: str | None, earliest: datetime, observation_end: datetime,
) -> tuple[dict[str, Any], dict[datetime, Decimal], dict[datetime, Decimal], str]:
    """Build both sides from supplied samples when raw data conflicts."""
    reference = verified.reference
    eligible_dates = {(reference.date() - timedelta(days=days)).isoformat() for days in (1, 7, 14, 21)}
    if baseline_date is not None:
        eligible_dates = {baseline_date}
    actual = {t: value for t, value in verified.values.items() if reference.date() <= t.date() and earliest <= t <= observation_end}
    historical = {t: value for t, value in verified.values.items() if t.date().isoformat() in eligible_dates}
    historical_dates = {t.date() for t in historical}
    if len(historical_dates) != 1:
        raise AdapterError("用户确认值未提供唯一的可比基线日期")
    baseline_day = historical_dates.pop()
    shift = reference.date() - baseline_day
    aligned = {t + shift: value for t, value in historical.items()}
    value_field = "用户确认分钟值"
    selected = {"date": baseline_day.isoformat(), "value_field": value_field}
    selection = {
        "selected_date": selected["date"], "reference_date": reference.date().isoformat(),
        "selection_mode": "verified_samples", "selection_stage": "verified_samples",
        "candidates": [selected], "selected": selected,
    }
    return selection, actual, aligned, value_field


def _verified_window_reason(verified: VerifiedMetricValues, error: str) -> str:
    disagreements = "、".join(
        f"{timestamp:%m-%d %H:%M} 用户确认值 {verified.values[timestamp]}，监控 {verified.originals[timestamp][1]} 为 {verified.originals[timestamp][0]}"
        for timestamp in sorted(verified.conflicts)
    )
    return f"用户确认值与当前监控取数不一致（{disagreements}）。{error}。请确认与用户分钟值一致的监控口径及连续分钟数据。"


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
    "代驾": {"default": [("P1", Decimal("0.50"), 10, Decimal("0.02")), ("P2", Decimal("0.20"), 15, Decimal("0.01")), ("P3", Decimal("0.10"), 6, Decimal("0.005")), ("P4", Decimal("0.05"), 10, Decimal("0.0025"))]},
    "花小猪": {"default": [("P1", Decimal("0.50"), 10, Decimal("0.005")), ("P2", Decimal("0.20"), 15, Decimal("0.0025")), ("P3", Decimal("0.10"), 2, Decimal("0.0015")), ("P4", Decimal("0.02"), 1, Decimal("0.005"))]},
    "企业级": {"default": [("P1", Decimal("0.50"), 10, Decimal("0.02")), ("P2", Decimal("0.20"), 15, Decimal("0.01")), ("P3", Decimal("0.20"), 5, Decimal("0.005")), ("P4", Decimal("0.10"), 1, None)]},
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
    metric_id: str | None = None,
    standard_metric_name: str | None = None,
    fault_time: datetime | None = None,
    fault_end: datetime | None = None,
    mitigation_time: datetime | None = None,
    incident_day_total: Any = None,
) -> dict[str, Any]:
    drop = _ratio(drop_ratio) or Decimal("0")
    measured_daily = _ratio(daily_impact_ratio)
    daily = measured_daily or Decimal("0")
    units = Decimal(str(impact_units)) if impact_units is not None else None
    day_total = Decimal(str(daily_total)) if daily_total is not None else None

    evidence = {"standard_url": standard_url, "metric_name": metric_name, "policy_version": POLICY_VERSION}
    supported_labels = VERIFIED_METRIC_LABELS.get(BUSINESS_ALIASES.get(business, business))
    if standard_metric_name and supported_labels and standard_metric_name not in supported_labels:
        return {**evidence, "status": "pending", "core_grade": None,
                "reason": "该监控指标不对应标准的订单量判级条款，需用适用的功能或体验证据核定"}
    verified = evaluate_verified_metric_policy(
        business=business, drop=drop, duration=duration_minutes, daily=measured_daily,
        low_peak=low_peak, fault_time=fault_time, fault_end=fault_end,
        mitigation_time=mitigation_time,
    )
    if verified is not None:
        grade, reason = verified
        return {**evidence, "status": "computed" if grade else "pending", "core_grade": grade, "reason": reason}

    if business == "滴滴支付" and metric_id in PAYMENT_DAILY_THRESHOLDS:
        if incident_day_total is None or units is None or Decimal(str(incident_day_total)) <= 0:
            return {**evidence, "status": "pending", "core_grade": None,
                    "reason": "支付标准按事故当天同指标全天总量判级，当前尚未取得可用的事故日全天数据"}
        denominator = Decimal(str(incident_day_total))
        share = units / denominator
        thresholds = map(Decimal, PAYMENT_DAILY_THRESHOLDS[metric_id])
        match = next(((level, limit) for level, limit in enumerate(thresholds, 1) if share >= limit), None)
        if match is None:
            level = 7
            criterion = f"低于 P6 门槛 {Decimal(PAYMENT_DAILY_THRESHOLDS[metric_id][-1]):.2%}，仅评估核心指标"
        else:
            level, limit = match
            criterion = f"达到 P{level} 门槛 {limit:.2%}"
        low_peak_end = mitigation_time or fault_end
        if (fault_time is not None and low_peak_end is not None and fault_time.date() == low_peak_end.date()
                and time(1) <= fault_time.time() <= low_peak_end.time() < time(6) and match is not None):
            level = min(level + 2, 7)
            criterion += f"，低峰期降两级后为 P{level}"
        return {**evidence, "status": "computed", "core_grade": f"P{level}",
                "grading_daily_total": str(denominator), "grading_daily_ratio": str(share),
                "reason": f"支付标准 2.2 条款 6，影响 {units:,} ÷ 事故日全天 {denominator:,} = {share:.5%}，{criterion}"}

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

    rules = CORE_RULES.get(BUSINESS_ALIASES.get(business, business), {}).get("default")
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
        selections = _resolve_metric_inputs(business, requested, catalog)
    except AdapterError as exc:
        return {"status": "blocked", "final_grade": None, "metrics": [], "evidence": [], "policy_version": POLICY_VERSION, "uncertainties": [str(exc)]}
    metrics: list[dict[str, Any]] = []
    evidence: list[dict[str, Any]] = []
    for name, spec, mapping_error in selections:
        if spec is None:
            metrics.append({
                "metric_name": name, "status": "blocked", "uncertainties": [mapping_error],
                "review_items": [f"{mapping_error}，请确认可用监控指标。"],
            })
            continue

        source = {
            "source": "observe-cn.woater_query_metric_timeseries", "metric": spec.metric_name,
            "dashboard_url": spec.dashboard_url, "standard_url": spec.standard_url,
            "dimensions": spec.dimensions,
        }
        evidence.append(source)
        window = {
            "reference_time": incident.replace(second=0, microsecond=0).isoformat(),
            "start": None, "fault_end": None, "recovery_time": None, "valley": None,
            "recovery_start": None, "full_recovery": None, "duration_minutes": None, "minute_bucket_count": None,
        }
        baseline_info: dict[str, Any] = {}
        verified = None
        try:
            reference = incident.replace(second=0, microsecond=0)
            verified = VerifiedMetricValues.from_case(case, spec.metric_name, reference)
            standard_id = _parse_standard_id(spec.standard_url)
            standard = cooper.fetch_knowledge_page(standard_id) if standard_id else {"content": "", "resource_id": None}
            source["standard"] = _standard_summary(standard)
            reported_mitigation = case.get("mitigation_time")
            mitigation = _as_time(reported_mitigation, "mitigation_time") if reported_mitigation else None
            mitigation_bucket = mitigation.replace(second=0, microsecond=0) if mitigation else None
            restore_hint = case.get("recovery_time")
            observation_hint = restore_hint or case.get("end_time")
            observation_end = _as_time(observation_hint, "observation_end") if observation_hint else incident + timedelta(hours=3)
            if observation_end < incident:
                raise AdapterError("recovery_time 早于 incident_time")
            observation_end = observation_end.replace(second=0, microsecond=0)
            if observation_hint:
                observation_end += timedelta(hours=1)
            if mitigation_bucket is not None:
                observation_end = max(observation_end, mitigation_bucket + timedelta(minutes=10))
            earliest = reference - timedelta(hours=4, minutes=10)
            metric_baseline_dates = case.get("metric_baseline_dates", {})
            if not isinstance(metric_baseline_dates, dict):
                raise AdapterError("metric_baseline_dates 必须为指标 ID 到基线日期的映射")
            metric_baseline_date = metric_baseline_dates.get(spec.metric_name)
            if metric_baseline_date is not None and (not isinstance(metric_baseline_date, str) or not metric_baseline_date.strip()):
                raise AdapterError(f"{spec.metric_name} 的基线日期必须是日期字符串")
            preferred_date = metric_baseline_date or (str(case["baseline_date"]) if case.get("baseline_date") else None)
            fixed_baseline = metric_baseline_date is not None or case.get("baseline_date_mode") == "fixed"
            raw_error = None
            try:
                raw_records = observe.query_timeseries(
                    spec.metric_name, earliest, observation_end + timedelta(minutes=1), spec.dimensions,
                )
                records, value_field = normalize_records(raw_records, value_field=verified.requested_field)
                source["value_field"] = value_field
                values = {t: value for t, value in _record_map(records, value_field).items() if t <= observation_end}
                verified.apply(values, value_field, earliest, observation_end)
                baseline_info, aligned_baseline = _candidate_baselines(
                    observe=observe, spec=spec, reference=reference, observation_end=observation_end,
                    actual=values, preferred_date=preferred_date, fixed_baseline=fixed_baseline,
                    value_field=verified.requested_field, verified=verified,
                )
            except (AdapterError, ValueError, TypeError) as exc:
                raw_error = exc
            _record_unqueried_verified_samples(observe, spec, verified)
            verified.write_evidence(source)
            verified_only = bool(verified.conflicts) and not verified.same_source_confirmed
            if verified.conflicts and verified.same_source_confirmed and raw_error is None:
                source["verified_metric_conflict_resolution"] = "same_field_point_correction"
            if verified_only:
                raw_date = baseline_info.get("selected_date")
                if raw_date:
                    source["monitor_baseline_selection"] = baseline_info
                baseline_info, values, aligned_baseline, value_field = _verified_curves(
                    verified, normalize_baseline_date(preferred_date) if fixed_baseline and preferred_date else None,
                    earliest, observation_end,
                )
                paired_count = len(values.keys() & aligned_baseline.keys())
                if paired_count < 3:
                    raise AdapterError(f"只有 {paired_count} 对用户确认的同分钟值，无法判定故障开始、结束和完整时段影响量")
            elif raw_error is not None:
                raise raw_error
            source.update(value_field=value_field, baseline_selection=baseline_info)
            first_affected, start_evidence, ratio_floor = _detect_fault_start(values, aligned_baseline, reference)
            fault_start = first_affected - timedelta(minutes=1)
            first, second = start_evidence[:2]
            start_status = "provisional" if abs((first_affected - reference).total_seconds()) == 600 else "confirmed"
            affected_ratio = Decimal(second["value"]) / Decimal(second["baseline_value"])
            if affected_ratio <= ratio_floor:
                onset_reason = f"触及或低于正常波动下界 {ratio_floor:.2%}，并有后续受损样本支持"
            else:
                third = start_evidence[2]
                next_ratio = Decimal(third["value"]) / Decimal(third["baseline_value"])
                onset_reason = (
                    f"已明显走弱，下一分钟实际量继续跌至 {third['value']}，"
                    f"为同期基线的 {next_ratio:.2%}，低于正常波动下界 {ratio_floor:.2%}"
                )
            start_basis = (
                f"{first_affected:%H:%M} 为首个明确受损分钟，实际量从 {first['value']} 降至 {second['value']}，"
                f"该分钟为同期基线的 {affected_ratio:.2%}，{onset_reason}。故障开始按前一分钟 {fault_start:%H:%M} 记录。"
            )
            window.update(start=fault_start.isoformat(), first_affected_minute=first_affected.isoformat(),
                          window_start_inclusive=False, start_evidence=start_evidence,
                          start_status=start_status, start_basis=start_basis)
            affected_curve = {}
            cursor = first_affected
            while cursor <= observation_end and cursor in values and cursor in aligned_baseline:
                affected_curve[cursor] = values[cursor]
                cursor += timedelta(minutes=1)
            observation_gap = cursor if cursor <= observation_end else None
            phases = detect_fault_recovery(affected_curve, aligned_baseline)
            confirmation = case.get("confirmed_fault_recovery", {})
            if not isinstance(confirmation, dict):
                raise AdapterError("confirmed_fault_recovery 必须是指标 ID 到谷底分钟的映射")
            confirmed_time = confirmation.get(spec.metric_name)
            if confirmed_time is not None:
                confirmed_time = _as_time(confirmed_time, "人工确认的故障恢复时间").isoformat()

            recovery_uncertainties = []
            try:
                first_valley = _as_time(phases[0]["valley_time"], "首次曲线谷底")
                full_recovery = _detect_full_recovery(affected_curve, aligned_baseline, first_valley)
            except AdapterError as exc:
                full_recovery = None
                recovery_uncertainties.append(str(exc))
            selected_phase, relevant, end_status, end_reason = _select_recovery(
                phases, affected_curve, aligned_baseline, full_recovery, confirmed_time, observation_gap,
            )
            recovery = {
                **selected_phase, "phases": relevant, "observation_end": max(affected_curve).isoformat(),
                "status": end_status,
            }
            window["mitigation_time"] = mitigation.isoformat() if mitigation is not None else None
            window.update(end_status=end_status, end_reason=end_reason,
                          observation_gap=observation_gap.isoformat() if observation_gap else None)
            review_items = []
            if start_status == "provisional":
                review_items.append(f"故障开始时间是否为 {fault_start:%Y-%m-%d %H:%M}？本次采用该点。{start_basis}首个明确受损分钟位于搜索边界。")

            metric_result = {
                "metric_name": spec.display_name, "metric_id": spec.metric_name,
                "value_field": value_field, "factor": "core_metric",
                "responsibility": case.get("responsibility"),
                "business_applicable": bool(case.get("business_applicable", True)),
                "fault_window": window, "baseline": baseline_info, "recovery": recovery,
                "review_items": review_items,
            }
            if end_status == "unconfirmed":
                lowest = _as_time(recovery["valley_time"], "已观测低点")
                if observation_gap is not None:
                    source["error"] = _recovery_gap_note(values, aligned_baseline, observation_gap, observation_end)
                    end_reason = source["error"]
                    window["end_reason"] = end_reason
                if verified_only:
                    end_reason = _verified_window_reason(verified, end_reason.rstrip("。"))
                    source["error"] = end_reason
                    window["end_reason"] = end_reason
                    review_items.append(end_reason)
                review_items.append(
                    f"故障结束时间：连续观测内低点 {lowest:%Y-%m-%d %H:%M} 的实际量 / 同期基线为 "
                    f"{recovery['valley_value']} / {recovery['valley_baseline_value']}。"
                    "请确认何时开始持续回升。"
                )
                metric_result.update(
                    core_grade=None, drop_ratio=None, duration_minutes=None,
                    policy_evaluation={
                        "status": "pending", "reason": end_reason, "standard_url": spec.standard_url,
                    },
                )
                metrics.append(metric_result)
                continue

            valley = _as_time(selected_phase["valley_time"], "曲线谷底时间")
            endpoint_basis = "curve_valley"
            fault_end = valley
            recovery_start = _as_time(selected_phase["candidate_time"], "曲线开始回升时间") if selected_phase["candidate_time"] else None
            if end_status == "provisional":
                alternatives = [phase for phase in relevant if phase != selected_phase and phase["candidate_time"]][-1:]
                alternative_times = "、".join(f"{_as_time(phase['valley_time'], '备选转折'):%H:%M}" for phase in alternatives)
                alternative_note = f"另一处有回升证据的转折为 {alternative_times}。" if alternatives else ""
                review_items.append(
                    f"故障结束时间是否为 {fault_end:%Y-%m-%d %H:%M}？本次按该点定级。"
                    f"该点实际量 / 同期基线为 {recovery['valley_value']} / {recovery['valley_baseline_value']}，"
                    f"首个上涨分钟 {recovery_start:%H:%M} 为 {recovery['candidate_value']} / {recovery['candidate_baseline_value']}。"
                    f"{end_reason}{alternative_note}"
                )
            if full_recovery is not None and full_recovery <= fault_end:
                try:
                    full_recovery = _detect_full_recovery(affected_curve, aligned_baseline, fault_end)
                except AdapterError as exc:
                    full_recovery = None
                    recovery_uncertainties.append(str(exc))
            if mitigation is not None:
                difference = abs((mitigation - fault_end).total_seconds()) / 60
                if difference > 10:
                    review_items.append(f"止损时间 {mitigation:%H:%M} 与采用的故障结束 {fault_end:%H:%M} 相差 {difference:.0f} 分钟，请核对止损时间。")
            if restore_hint:
                reported_restore = _as_time(restore_hint, "recovery_time")
                if full_recovery is None:
                    recovery_uncertainties.append("曲线未确认完全恢复时间，已保留用户提供时间并继续计算可判定等级")
                else:
                    difference = abs((reported_restore - full_recovery).total_seconds()) / 60
                    if difference > 10:
                        review_items.append(f"提供的完全恢复时间 {reported_restore:%H:%M} 与曲线 {full_recovery:%H:%M} 相差 {difference:.0f} 分钟，请确认恢复时间。")

            duration = fault_elapsed_minutes(fault_start, fault_end)
            window.update(
                fault_end=fault_end.isoformat(), recovery_time=fault_end.isoformat(),
                valley=valley.isoformat(), end_basis=endpoint_basis, recovery_start=recovery_start.isoformat() if recovery_start else None,
                full_recovery=full_recovery.isoformat() if full_recovery else None,
                duration_minutes=duration, minute_bucket_count=fault_minute_points(fault_start, fault_end),
                recovery_candidate_value=recovery["candidate_value"],
                recovery_confirmation=recovery["confirmation"],
            )
            actual_total = sum(_continuous_values(values, first_affected, fault_end))
            baseline_total = sum(_continuous_values(aligned_baseline, first_affected, fault_end))
            if baseline_total <= 0:
                raise AdapterError("选定基线窗口总量为 0，不能计算下跌比例")
            day_start = _as_time(baseline_info["selected_date"], "基线日期")
            drop_ratio = max((baseline_total - actual_total) / baseline_total, Decimal("0"))
            impact_units = max(baseline_total - actual_total, Decimal("0"))
            daily_total = None
            daily_ratio = None
            if verified_only:
                source["error"] = "已使用用户确认的连续分钟数据，基线日全天总量仍需核对同口径取数。"
                recovery_uncertainties.append(source["error"])
            else:
                try:
                    daily_rows, daily_field = normalize_records(observe.query_timeseries(
                        spec.metric_name, day_start, day_start + timedelta(days=1), spec.dimensions,
                        granularity="DAY",
                    ), value_field=verified.requested_field)
                    total = _record_map(daily_rows, daily_field).get(day_start, Decimal("0"))
                    if total <= 0:
                        raise AdapterError(f"所选基线 {baseline_info['selected_date']} 全天总量缺失或为 0")
                    daily_total = total
                    daily_ratio = impact_units / daily_total
                except (AdapterError, ValueError, TypeError) as exc:
                    source["error"] = f"基线日总量取数失败：{exc}"
                    recovery_uncertainties.append(source["error"])
            incident_day_total = None
            if not verified_only and business == "滴滴支付" and spec.metric_name in PAYMENT_DAILY_THRESHOLDS:
                if first_affected.date() == fault_end.date():
                    incident_day = first_affected.replace(hour=0, minute=0, second=0, microsecond=0)
                    try:
                        rows, field = normalize_records(observe.query_timeseries(
                            spec.metric_name, incident_day, incident_day + timedelta(days=1),
                            spec.dimensions, granularity="DAY",
                        ), value_field=verified.requested_field)
                        incident_day_total = _record_map(rows, field).get(incident_day)
                        if incident_day_total is None or incident_day_total <= 0:
                            raise AdapterError("事故日全天指标总量缺失或为零")
                        source["grading_day_total"] = {
                            "date": incident_day.date().isoformat(), "value_field": field,
                            "value": str(incident_day_total), "granularity": "DAY",
                        }
                    except (AdapterError, ValueError, TypeError) as exc:
                        recovery_uncertainties.append(f"事故日全天指标取数失败：{exc}")
                else:
                    recovery_uncertainties.append("跨日支付累计判级需要与各事故日期对应的影响量和日总量")
            policy = evaluate_core_grade(
                business=business,
                drop_ratio=drop_ratio,
                duration_minutes=duration,
                daily_impact_ratio=daily_ratio,
                daily_total=daily_total,
                impact_units=impact_units,
                low_peak=0 <= first_affected.hour < 6,
                standard_url=spec.standard_url,
                metric_name=spec.display_name,
                metric_id=spec.metric_name, standard_metric_name=spec.standard_metric_name,
                fault_time=first_affected, fault_end=fault_end, mitigation_time=mitigation,
                incident_day_total=incident_day_total,
            )
            metric_result.update(
                core_grade=policy["core_grade"], drop_ratio=drop_ratio, duration_minutes=duration,
                policy_evaluation=policy, review_items=review_items,
                recovery_uncertainties=[*recovery_uncertainties, *review_items],
                baseline={
                    **baseline_info, "value_field": value_field, "actual_total": str(actual_total),
                    "baseline_total": str(baseline_total), "impact_units": str(impact_units),
                    "daily_total": str(daily_total) if daily_total is not None else "待定",
                    "daily_impact_ratio": str(daily_ratio) if daily_ratio is not None else None,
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
                    "first_affected_minute": window["first_affected_minute"], "window_start_inclusive": False,
                    "curve_valley": valley.isoformat(), "mitigation_time": window["mitigation_time"], "fault_end_basis": endpoint_basis,
                    "first_rising_minute": window["recovery_start"], "start_status": start_status, "end_status": end_status,
                    "baseline_date": baseline_info["selected_date"], "reference_date": baseline_info["reference_date"],
                    "baseline_day_total": daily_total, "source": spec.dashboard_url, "standard_url": spec.standard_url,
                    "grading_day_total": source.get("grading_day_total"),
                    "verified_metric_values": source.get("verified_metric_values", []),
                    "verified_comparison": source.get("verified_comparison", []),
                    "filters": spec.dimensions, "incident_value_field": value_field, "baseline_value_field": baseline_field,
                    "incident_records": [{"__time": t.isoformat(), value_field: value}
                                         for t, value in values.items() if first <= t <= last],
                    "baseline_records": [{"__time": (t + shift).isoformat(), baseline_field: value}
                                         for t, value in aligned_baseline.items() if first <= t <= last],
                })
                metric_result["evidence_index"] = len(evidence_payloads)
            metrics.append(metric_result)
        except (AdapterError, ValueError, TypeError) as exc:
            if verified is not None and verified.conflicts and not verified.same_source_confirmed:
                reason = _verified_window_reason(verified, str(exc).rstrip("。"))
                source["error"] = reason
                metrics.append({
                    "metric_name": spec.display_name, "metric_id": spec.metric_name,
                    "factor": "core_metric", "value_field": source.get("value_field"),
                    "core_grade": None, "drop_ratio": None, "duration_minutes": None, "recovery": None,
                    "fault_window": window, "baseline": {},
                    "policy_evaluation": {"status": "pending", "reason": reason, "standard_url": spec.standard_url},
                    "review_items": [reason],
                })
                continue
            source["error"] = str(exc)
            review_items = []
            if isinstance(exc, FaultStartNotFound):
                review_items.append(f"{exc}，请核对故障参考时间或指标是否受影响。")
            metrics.append({
                "metric_name": spec.display_name, "metric_id": spec.metric_name,
                "status": "blocked", "fault_window": window, "baseline": baseline_info,
                "uncertainties": [str(exc)], "review_items": review_items,
            })
        finally:
            if verified is not None and "verified_metric_values" not in source:
                verified.write_evidence(source)
    result = compute_result({"incident_id": case.get("incident_id"), "evidence": evidence}, metrics, POLICY_VERSION)
    result["uncertainties"].extend(
        uncertainty
        for metric in metrics
        for uncertainty in metric.get("recovery_uncertainties", [])
    )
    states = {metric["status"] for metric in result["metrics"]}
    if states - {"blocked"}:
        result["adapter_status"] = "partial" if "blocked" in states else "connected"
        result["unassessed_dimensions"] = ["核心功能", "体验", "资损", "舆情", "政府侧"]
    else:
        result["adapter_status"] = "blocked"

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
    summary = {
        "business": business,
        "status": result.get("status", "blocked"),
        "final_grade": result.get("final_grade"),
        "highest_core_grade": _highest_grade(metric_grades),
        "metrics": result.get("metrics", []),
        "grading_factors": result.get("grading_factors", []),
        "evidence": result.get("evidence", []),
        "unassessed_dimensions": result.get("unassessed_dimensions", []),
        "uncertainties": result.get("uncertainties", []),
        "adapter_status": result.get("adapter_status"),
    }
    if result.get("skip_reason"):
        summary["skip_reason"] = result["skip_reason"]
    return summary


def grade_normalized_case(case: dict[str, Any], *, cooper: CooperClient | None = None, observe: ObserveClient | None = None, catalog: list[MetricSpec] | None = None, evidence_payloads: list[dict[str, Any]] | None = None) -> dict[str, Any]:
    """Grade each business independently, then select the highest business grade."""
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
        if isinstance(business, str) and business.strip().casefold() == "fintech":
            business_results.append(_business_result("Fintech", {
                "status": "skipped", "adapter_status": "skipped",
                "skip_reason": "按用户指定口径跳过 Fintech 影响定级",
            }))
            continue
        merged_case = {**case, **business_input}
        merged_case.pop("businesses", None)
        merged_case["business"] = business
        try:
            cooper = cooper or CooperClient()
            observe = observe or ObserveClient()
            catalog = catalog or load_catalog()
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

