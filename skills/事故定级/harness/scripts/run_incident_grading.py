#!/usr/bin/env python3
"""Run the incident-grading workflow from a JSON case file or stdin."""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

from incident_grading_adapter import AdapterError, grade_normalized_case
from report_renderer import render_incident_grading_report, validate_incident_grading_report


def main() -> int:
    parser = argparse.ArgumentParser(description="调用 Cooper 与 observe-cn 执行事故定级")
    parser.add_argument("case_file", nargs="?", help="JSON 输入文件，省略时从 stdin 读取")
    args = parser.parse_args()
    try:
        raw = Path(args.case_file).read_text(encoding="utf-8") if args.case_file else sys.stdin.read()
        case = json.loads(raw)
        if not isinstance(case, dict):
            raise ValueError("输入 JSON 顶层必须是对象")
        result = grade_normalized_case(case)
    except (OSError, json.JSONDecodeError, ValueError, AdapterError) as exc:
        result = {
            "status": "blocked",
            "final_grade": None,
            "metrics": [],
            "evidence": [],
            "policy_version": "2026-11-12",
            "uncertainties": [str(exc)],
        }
    result["report_markdown"] = render_incident_grading_report(result)
    validate_incident_grading_report(result["report_markdown"], len(result.get("business_results", [])) or 1)
    print(json.dumps(result, ensure_ascii=False, indent=2, default=str))
    return 0 if result.get("status") == "computed" else 2


if __name__ == "__main__":
    raise SystemExit(main())
