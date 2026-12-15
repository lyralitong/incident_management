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
    if metric.get("status") == "blocked":
        return metric.copy()
    required = ("metric_name", "value_field", "core_grade", "drop_ratio", "duration_minutes")
    if "recovery" not in metric:
        required += ("records",)
    missing = [key for key in required if key not in metric]
    if missing:
        return {"status": "pending", "metric_name": metric.get("metric_name"), "uncertainties": [f"缺少字段：{', '.join(missing)}"]}
    try:
        recovery = metric.get("recovery")
        if "recovery" not in metric:
            recovery = detect_recovery_start(
                metric["records"], metric["value_field"],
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
    policy = metric.get("policy_evaluation") or {}
    grade = metric["core_grade"]
    graded = grade in GRADE_ORDER and policy.get("status") != "pending"
    uncertainties = []
    if not graded:
        reason = policy.get("reason") or "当前证据未得出指标等级"
        if recovery is None and not policy.get("reason"):
            reason = "观察窗口内未形成已确认的开始回升时间"
        uncertainties.append(reason)
    result = {
        "status": "computed" if graded else "pending",
        "metric_name": metric["metric_name"],
        "metric_id": metric.get("metric_id"),
        "evidence_index": metric.get("evidence_index"),
        "core_grade": grade if graded else None,
        "value_field": metric.get("value_field"),
        "drop_ratio": str(metric["drop_ratio"]) if metric["drop_ratio"] is not None else None,
        "duration_minutes": metric.get("duration_minutes"),
        "policy_evaluation": metric.get("policy_evaluation"),
        "fault_window": metric.get("fault_window"),
        "baseline": metric.get("baseline"),
        "recovery": recovery,
        "review_items": metric.get("review_items", []),
        "recovery_uncertainties": metric.get("recovery_uncertainties", []),
        "l0s": {key: str(value) if key == "minutes" and value is not None else value for key, value in l0s.items()},
        "uncertainties": uncertainties,
    }
    return result


def compute_result(case: dict[str, Any], metrics: list[dict[str, Any]], policy_version: str) -> dict[str, Any]:
    """Build the stable result envelope consumed by the report renderer."""
    computed = [compute_metric(metric) for metric in metrics]
    grades = [item["core_grade"] for item in computed if item.get("status") == "computed"]
    final_grade = min(grades, key=GRADE_ORDER.__getitem__, default=None)
    if final_grade is not None:
        status = "computed"
    elif not computed or any(item["status"] == "blocked" for item in computed):
        status = "blocked"
    else:
        status = "pending"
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

    included = [(index, item) for index, item in enumerate(business_results) if item.get("status") != "skipped"]
    available_grades = [item.get("final_grade") or item.get("highest_core_grade") for _, item in included]
    final_grade = min(
        (grade for grade in available_grades if grade in GRADE_ORDER),
        key=GRADE_ORDER.__getitem__,
        default=None,
    )
    unresolved_businesses = [
        item.get("business", "")
        for (_, item), grade in zip(included, available_grades)
        if grade not in GRADE_ORDER or any(
            metric.get("status") in {"pending", "blocked"} for metric in item.get("metrics", [])
        )
    ]
    limited_scope = bool(unresolved_businesses) or any(
        item.get("unassessed_dimensions") or item.get("status") != "computed"
        for _, item in included
    )
    if not included:
        status = "skipped"
    elif final_grade is not None:
        status = "computed"
    elif any(item.get("status") == "pending" for _, item in included):
        status = "pending"
    else:
        status = "blocked"

    highest_core_grade = min(
        (
            item["highest_core_grade"]
            for _, item in included
            if item.get("highest_core_grade") in GRADE_ORDER
        ),
        key=lambda grade: GRADE_ORDER[grade],
        default=None,
    )
    metrics = [
        {"business": item.get("business", ""), **metric}
        for _, item in included
        for metric in item.get("metrics", [])
    ]
    evidence = [
        {"business": item.get("business", ""), **entry}
        for _, item in included
        for entry in item.get("evidence", [])
    ]
    uncertainties = [
        f"{item.get('business') or f'业务线{index + 1}'}：{reason}"
        for index, item in included
        for reason in item.get("uncertainties", [])
    ]
    grading_factors = [
        {"business": item.get("business", ""), **factor}
        for _, item in included
        for factor in item.get("grading_factors", [])
    ]
    if included and final_grade is None:
        uncertainties.append("现有证据尚未命中可用的定级条款")

    scope = "skipped" if not included else "all_businesses"
    if final_grade and limited_scope:
        scope = "available_businesses"
    return {
        "status": status,
        "final_grade": final_grade,
        "highest_core_grade": highest_core_grade,
        "business_results": business_results,
        "metrics": metrics,
        "grading_factors": grading_factors,
        "evidence": evidence,
        "policy_version": policy_version,
        "l0s": None,
        "uncertainties": uncertainties,
        "unresolved_businesses": unresolved_businesses,
        "final_grade_scope": scope,
    }
