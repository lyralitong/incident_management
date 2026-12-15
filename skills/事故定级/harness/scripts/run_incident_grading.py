#!/usr/bin/env python3
"""Run the incident-grading workflow from a JSON case file or stdin."""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from tempfile import TemporaryDirectory

from incident_grading_adapter import POLICY_VERSION, AdapterError, grade_normalized_case
from report_html import render_incident_grading_html
from report_renderer import render_incident_grading_report, validate_incident_grading_report


def main() -> int:
    parser = argparse.ArgumentParser(description="调用 Cooper 与 observe-cn 执行事故定级")
    parser.add_argument("case_file", nargs="?", help="JSON 输入文件，省略时从 stdin 读取")
    parser.add_argument("--evidence-xlsx", type=Path, help="将可确认的曲线窗口导出并回读为一个 Excel 文件")
    parser.add_argument("--report-html", type=Path, help="生成保留红色粗体人工确认项的 HTML 报告")
    args = parser.parse_args()
    if args.report_html and args.report_html.suffix.lower() != ".html":
        parser.error("--report-html 的输出文件须使用 .html 扩展名")
    if args.report_html and args.case_file and args.report_html.resolve() == Path(args.case_file).resolve():
        parser.error("--report-html 不能覆盖输入文件")
    evidence_payloads = [] if args.evidence_xlsx else None
    try:
        raw = Path(args.case_file).read_text(encoding="utf-8") if args.case_file else sys.stdin.read()
        case = json.loads(raw)
        if not isinstance(case, dict):
            raise ValueError("输入 JSON 顶层必须是对象")
        result = grade_normalized_case(case, evidence_payloads=evidence_payloads)
    except (OSError, json.JSONDecodeError, ValueError, AdapterError) as exc:
        result = {
            "status": "blocked",
            "final_grade": None,
            "metrics": [],
            "evidence": [],
            "policy_version": POLICY_VERSION,
            "uncertainties": [str(exc)],
        }
    if evidence_payloads:
        try:
            from export_incident_evidence import export_payloads

            exported = export_payloads(evidence_payloads, args.evidence_xlsx)
            result["evidence_file"] = exported["output"]
            result["evidence_metrics"] = exported["metrics"]
        except (ImportError, ValueError, TypeError, KeyError, OSError) as exc:
            result["uncertainties"].append(f"Excel 证据导出失败：{exc}")
    result["report_markdown"] = render_incident_grading_report(result)
    businesses = result.get("business_results") or [{}]
    blocks = sum(max(1, len(business.get("metrics", []))) for business in businesses
                 if business.get("status") != "skipped")
    validate_incident_grading_report(result["report_markdown"], blocks)
    if args.report_html:
        try:
            output = args.report_html.resolve()
            output.parent.mkdir(parents=True, exist_ok=True)
            html = render_incident_grading_html(result["report_markdown"])
            with TemporaryDirectory(dir=output.parent) as staging:
                staged = Path(staging) / output.name
                staged.write_text(html, encoding="utf-8")
                if staged.read_text(encoding="utf-8") != html:
                    raise OSError("HTML 报告写入后回读不一致")
                staged.replace(output)
            result["report_html_file"] = str(output)
        except (OSError, ValueError) as exc:
            result.setdefault("uncertainties", []).append(f"HTML 报告导出失败：{exc}")
    print(json.dumps(result, ensure_ascii=False, indent=2, default=str))
    return 0 if result.get("status") in {"computed", "skipped"} else 2


if __name__ == "__main__":
    raise SystemExit(main())
