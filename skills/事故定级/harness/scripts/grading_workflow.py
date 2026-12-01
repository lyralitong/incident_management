"""Offline, deterministic orchestration for normalized grading evidence.

Network adapters and policy evaluators are intentionally outside this module.
They must provide normalized records and a policy evaluation before this
workflow can produce a computed result.
"""

from __future__ import annotations

from typing import Any

from grading_core import GradingInputError, calculate_l0s, detect_recovery_start

GRADE_ORDER = {f"P{i}": i for i in range(0, 10)}


def compute_metric(metric: dict[str, Any]) -> dict[str, Any]:
    required = ("metric_name", "value_field", "records", "core_grade", "drop_ratio", "duration_minutes")
    missing = [key for key in required if key not in metric]
    if missing:
        return {"status": "pending", "metric_name": metric.get("metric_name"), "uncertainties": [f"缺少字段：{', '.join(missing)}"]}
    try:
        recovery = detect_recovery_start(
            metric["records"],
            metric["value_field"],
            start_index=int(metric.get("start_index", 0)),
        )
        l0s = calculate_l0s(
            core_grade=metric["core_grade"],
            drop_ratio=metric["drop_ratio"],
            duration_minutes=metric["duration_minutes"],
            factor=metric.get("factor"),
            responsibility=metric.get("responsibility"),
            business_applicable=bool(metric.get("business_applicable", False)),
        )
    except (KeyError, TypeError, ValueError, GradingInputError) as exc:
        return {"status": "blocked", "metric_name": metric.get("metric_name"), "uncertainties": [str(exc)]}
    policy_pending = (metric.get("policy_evaluation") or {}).get("status") == "pending"
    result = {
        "status": "computed" if recovery is not None and not policy_pending else "pending",
        "metric_name": metric["metric_name"],
        "core_grade": metric["core_grade"],
        "value_field": metric.get("value_field"),
        "drop_ratio": str(metric.get("drop_ratio")),
        "duration_minutes": metric.get("duration_minutes"),
        "policy_evaluation": metric.get("policy_evaluation"),
        "fault_window": metric.get("fault_window"),
        "baseline": metric.get("baseline"),
        "recovery": recovery,
        "l0s": {key: str(value) if key == "minutes" and value is not None else value for key, value in l0s.items()},
        "uncertainties": [] if recovery is not None and not policy_pending else (
            ["观察窗口内未形成已确认的开始回升时间"] if recovery is None else
            [metric["policy_evaluation"].get("reason", "定级策略评估尚未完成")]
        ),
    }
    return result


def compute_result(case: dict[str, Any], metrics: list[dict[str, Any]], policy_version: str) -> dict[str, Any]:
    """Build the stable result envelope consumed by the report renderer."""
    computed = [compute_metric(metric) for metric in metrics]
    grades = [item["core_grade"] for item in computed if item.get("core_grade") in GRADE_ORDER]
    # P0 is more severe than P1, so the lowest numeric grade wins.
    final_grade = min(grades, key=lambda grade: GRADE_ORDER[grade]) if grades else None
    if not computed:
        status = "blocked"
    elif any(item["status"] == "blocked" for item in computed):
        status = "blocked"
    elif any(item["status"] == "pending" for item in computed):
        status = "pending"
    else:
        status = "computed"
    # Never surface a partial overall grade when one of the independently
    # evaluated metrics failed. The per-metric grades remain available for
    # diagnosis, while the top-level result stays explicitly unresolved.
    if status == "blocked":
        final_grade = None
    uncertainties = [item for result in computed for item in result.get("uncertainties", [])]
    return {
        "status": status,
        "final_grade": final_grade,
        "metrics": computed,
        "evidence": case.get("evidence", []),
        "policy_version": policy_version,
        "l0s": None,
        "uncertainties": uncertainties,
    }


def aggregate_business_results(
    business_results: list[dict[str, Any]], policy_version: str
) -> dict[str, Any]:
    """Aggregate independently graded business lines without pooling evidence."""
    if not business_results:
        return {
            "status": "blocked", "final_grade": None, "highest_core_grade": None,
            "business_results": [], "metrics": [], "evidence": [],
            "policy_version": policy_version, "l0s": None,
            "uncertainties": ["没有可汇总的业务线结果"],
        }

    states = [item.get("status", "blocked") for item in business_results]
    all_businesses_computed = all(
        state == "computed" and item.get("final_grade") in GRADE_ORDER
        for state, item in zip(states, business_results)
    )
    if all_businesses_computed:
        status = "computed"
    elif any(state == "blocked" for state in states):
        status = "blocked"
    else:
        status = "pending"

    final_grade = None
    if all_businesses_computed:
        final_grade = min(
            (item["final_grade"] for item in business_results),
            key=lambda grade: GRADE_ORDER[grade],
        )
    highest_core_grade = min(
        (
            item["highest_core_grade"]
            for item in business_results
            if item.get("highest_core_grade") in GRADE_ORDER
        ),
        key=lambda grade: GRADE_ORDER[grade],
        default=None,
    )
    metrics = [
        {"business": item.get("business", ""), **metric}
        for item in business_results
        for metric in item.get("metrics", [])
    ]
    evidence = [
        {"business": item.get("business", ""), **entry}
        for item in business_results
        for entry in item.get("evidence", [])
    ]
    uncertainties = [
        f"{item.get('business') or f'业务线{index + 1}'}：{reason}"
        for index, item in enumerate(business_results)
        for reason in item.get("uncertainties", [])
    ]
    if not all_businesses_computed:
        uncertainties.append(
            "case 最终等级仅在所有业务线分别完成评估后，取各业务线最终等级中的最高者"
        )

    return {
        "status": status,
        "final_grade": final_grade,
        "highest_core_grade": highest_core_grade,
        "business_results": business_results,
        "metrics": metrics,
        "evidence": evidence,
        "policy_version": policy_version,
        "l0s": None,
        "uncertainties": uncertainties,
    }
