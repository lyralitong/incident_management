#!/usr/bin/env python3
"""Replay the first N workbook cases and publish their complete CLI grading reports."""

import argparse
import json
import re
import subprocess
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from pathlib import Path

from openpyxl import load_workbook

from report_renderer import render_incident_grading_report, validate_incident_grading_report


def text(value):
    return "" if value is None else str(value).strip()


def time_text(value):
    raw = text(value).replace("/", "-").replace("年", "-").replace("月", "-").replace("日", "")
    return datetime.fromisoformat(raw).isoformat(sep=" ") if raw else None


def by_business(value, businesses):
    raw = text(value)
    pairs = {}
    for part in re.split(r"[\n；;]", raw):
        key, delimiter, content = part.partition("：")
        if delimiter and key.strip() in businesses:
            pairs[key.strip()] = content.strip()
    return pairs or ({businesses[0]: raw} if len(businesses) == 1 else {})


def read_cases(workbook, count, overrides):
    with workbook.open("rb") as handle:
        book = load_workbook(handle, read_only=True, data_only=True)
        try:
            rows = list(book.worksheets[0].iter_rows(min_row=4, max_col=23, values_only=True))
        finally:
            book.close()
    records = []
    for row, values in enumerate(rows, 4):
        (case_id, kind, request, summary, business_cell, metrics_cell, starts, ends,
         duration, baseline, scope, users, drop, daily, standard, version, grade,
         reason, _, _, _, source, notes) = values
        if not text(case_id).startswith("internal_case_"):
            continue
        businesses = [part.strip() for part in re.split(r"[\n；;、]", text(business_cell)) if part.strip()]
        metrics_by = by_business(metrics_cell, businesses)
        starts_by = by_business(starts, businesses)
        ends_by = by_business(ends, businesses)
        baseline_by = by_business(baseline, businesses)
        inputs = []
        for business in businesses:
            metric = metrics_by.get(business, "")
            ref = time_text(starts_by.get(business))
            end = time_text(ends_by.get(business))
            item = {"business": business, "incident_time": ref, "end_time": end,
                    "impact_metrics": [m.strip() for m in re.split(r"[、,，]", metric) if m.strip() not in {"", "无", "未知"}]}
            if len(businesses) == 1 and ref:
                action = re.search(
                    r"止损(?:动作(?:时间)?|时间)\s*[：:是为]?\s*"
                    r"(?:(\d{4}[-/]\d{2}[-/]\d{2})\s+)?(\d{2}:\d{2}(?::\d{2})?)",
                    text(request),
                )
                if action:
                    action_date = action.group(1) or ref[:10]
                    item["mitigation_time"] = time_text(f"{action_date} {action.group(2)}")
            preferred = baseline_by.get(business)
            if preferred and preferred not in {"无", "未知"}:
                item["baseline_date"] = re.sub(r"-(\d)(?=-| |$)", r"-0\1", preferred.replace("/", "-"))
            loss = re.search(r"资损发生金额\s*([0-9,.]+)\s*元", text(drop))
            category = ("data" if business == "数据" else
                        "financial_loss" if loss or "影响指标：资损" in text(request) else
                        "core_function" if metric.startswith("核心指标不涉及") else None)
            if category:
                item["incident_category"] = category
                item["reported_facts"] = {"start": ref, "end": end, "duration_minutes": duration,
                                          "source_url": source, "impact": text(drop) if category == "data" else None}
                if category == "core_function":
                    item["reported_facts"].update(metric=metric.partition("；")[2] or metric, impact=text(users))
                if loss:
                    item.update(loss_amount=loss.group(1).replace(",", ""), currency="CNY")
            patch = overrides.get(case_id, {}).get(business, {})
            item.update(patch)
            inputs.append(item)
        case_input = {"incident_id": case_id, "timezone": "Asia/Shanghai",
                      "incident_time": inputs[0]["incident_time"], "businesses": inputs}
        records.append({
            "case_id": case_id, "source_row": row, "user_request": request, "case_type": kind,
            "summary": summary, "source_url": source, "source_notes": notes,
            "expected": {"grade": grade, "reason": reason, "start": starts, "end": ends,
                         "duration": duration, "baseline": baseline, "drop": drop, "daily": daily,
                         "standard": standard, "standard_version": version, "scope": scope, "users": users},
            "input": case_input,
        })
        if len(records) == count:
            break
    if len(records) != count or len({row["case_id"] for row in records}) != count:
        raise ValueError(f"评测集未找到 {count} 个不同样本")
    return records


def atomic_write(path, content):
    temp = path.with_suffix(path.suffix + ".tmp")
    temp.write_text(content, encoding="utf-8")
    temp.replace(path)
    if path.read_text(encoding="utf-8") != content:
        raise ValueError(f"回读不一致：{path}")


def blocks(result):
    businesses = result.get("business_results") or [{}]
    return sum(max(1, len(item.get("metrics", []))) for item in businesses if item.get("status") != "skipped")


def evaluate(record, workdir, rerun=False):
    case_id = record["case_id"]
    path = workdir / f"{case_id}.json"
    if path.exists():
        previous = json.loads(path.read_text(encoding="utf-8"))
        if previous["input"] != record["input"]:
            raise ValueError(f"{case_id} 的输入已变化，请使用新的运行目录")
        if not rerun:
            actual = previous["actual"]
            actual["report_markdown"] = render_incident_grading_report(actual)
            validate_incident_grading_report(actual["report_markdown"], blocks(actual))
            return previous
        previous_path = workdir / f"{case_id}.initial.json"
        if not previous_path.exists():
            atomic_write(previous_path, path.read_text(encoding="utf-8"))
    state_path = workdir / f"{case_id}.state.json"
    attempts = previous.get("attempts", []) if rerun and path.exists() else []
    result = None
    for attempt, delay in enumerate((0, 60), 1):
        if delay:
            time.sleep(delay)
        evidence_path = workdir / f"{case_id}_证据{'_复跑' if rerun else ''}{'' if attempt == 1 else '_重试'}.xlsx"
        atomic_write(state_path, json.dumps({"status": "running", "attempts": attempts, "attempt": attempt}, ensure_ascii=False))
        try:
            process = subprocess.run(
                [sys.executable, str(Path(__file__).with_name("run_incident_grading.py")),
                 "--evidence-xlsx", str(evidence_path)],
                input=json.dumps(record["input"], ensure_ascii=False), capture_output=True,
                text=True, timeout=600,
            )
            candidate = json.loads(process.stdout)
            validate_incident_grading_report(candidate["report_markdown"], blocks(candidate))
            result = candidate
            errors = candidate.get("uncertainties", [])
            attempts.append({"exit_code": process.returncode, "status": candidate["status"],
                             "errors": errors, "stderr": process.stderr})
            temporary = re.search(r"超时|timed out|Timeout|429|50[0234]|ECONN|DNS|reset by peer", "\n".join(errors), re.I)
            if not temporary:
                break
        except (subprocess.TimeoutExpired, OSError, ValueError, KeyError) as exc:
            attempts.append({"status": "failed", "error": str(exc)})
        atomic_write(state_path, json.dumps({"status": "failed", "attempts": attempts}, ensure_ascii=False))
    if result is None:
        result = {"status": "blocked", "final_grade": None, "metrics": [],
                  "business_results": [{"business": line["business"]} for line in record["input"]["businesses"]],
                  "uncertainties": [f"定级 CLI 未返回可校验报告：{attempts[-1]['error']}"]}
        result["report_markdown"] = render_incident_grading_report(result)
    validate_incident_grading_report(result["report_markdown"], blocks(result))
    combined = {**record, "actual": result, "attempts": attempts}
    if result.get("evidence_file") and not Path(result["evidence_file"]).is_file():
        raise ValueError(f"{case_id} 的 Excel 证据链接无对应文件")
    atomic_write(path, json.dumps(combined, ensure_ascii=False, default=str, indent=2))
    atomic_write(state_path, json.dumps({"status": "succeeded" if result.get("policy_version") else "failed",
                                        "grading_status": result["status"], "attempts": attempts}, ensure_ascii=False))
    print(f"{case_id} {result['status']} {reported_grade(result)}", flush=True)
    return combined


def reported_grade(result):
    if result["status"] == "skipped":
        return "已跳过"
    return result.get("final_grade") or "待定"


def comparison(record):
    expected = record["expected"]["grade"]
    actual = record["actual"]
    if actual["status"] == "skipped":
        return "按定级口径跳过本次等级对照"
    reported = actual.get("final_grade")
    if expected in {"无法判断", "待定"} and reported is None:
        return "待定方向一致"
    if expected == reported:
        if actual.get("final_grade_scope") == "available_businesses" or actual["status"] != "computed":
            return "按现有证据等级一致，覆盖范围有限"
        return "等级一致"
    return "等级不一致" if reported else "未复现预期等级"


def publish(records, file_stem, analysis):
    if set(analysis) != {row["case_id"] for row in records} or not all(text(v) for v in analysis.values()):
        raise ValueError("每条样本必须包含已复核的评测差异说明")
    lines = [f"# 故障定级评测前 {len(records)} 条执行结果", "",
             "按工作簿顺序回放。每条正文保留定级 CLI 的完整字段和顺序，评测对照单独附在报告后。",
             "业务参考时间、影响指标及观察结束时间取评测集结构化字段及显式输入补充。"
             "工作簿的基线日期保留用于对照，回放按当前基线择优规则执行。"
             "评测等级和期望理由仅用于对照。等级与证据覆盖范围分开核验。", ""]
    for i, record in enumerate(records, 1):
        actual, expected = record["actual"], record["expected"]
        label = comparison(record)
        actual["report_markdown"] = render_incident_grading_report(actual)
        validate_incident_grading_report(actual["report_markdown"], blocks(actual))
        lines.extend([f"## {i:02d} · {record['case_id']}", "", actual["report_markdown"], "",
                      "### 评测对照", "",
                      f"- 工作簿第 {record['source_row']} 行。预期等级 **{expected['grade']}**，"
                      f"本次报告等级 **{reported_grade(actual)}**，运行状态 `{actual['status']}`。**{label}**。",
                      f"- 预期依据：{' '.join(text(expected['reason']).splitlines())}",
                      f"- 差异分析：{analysis[record['case_id']]}", "", "---", ""])
    output = file_stem.with_suffix(".md")
    atomic_write(output, "\n".join(lines))
    payload = "".join(json.dumps({**record, "comparison": comparison(record), "analysis": analysis[record["case_id"]]},
                                 ensure_ascii=False, default=str) + "\n" for record in records)
    atomic_write(file_stem.with_suffix(".jsonl"), payload)
    assert all(record["actual"]["report_markdown"] in output.read_text(encoding="utf-8") for record in records)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("workbook", type=Path)
    parser.add_argument("workdir", type=Path)
    parser.add_argument("--count", type=int, default=10)
    parser.add_argument("--overrides", type=Path)
    parser.add_argument("--analysis", type=Path)
    parser.add_argument("--output", type=Path)
    parser.add_argument("--rerun", action="append", default=[], help="重新执行指定样本，保留首次回放记录")
    args = parser.parse_args()
    overrides = json.loads(args.overrides.read_text(encoding="utf-8")) if args.overrides else {}
    records = read_cases(args.workbook, args.count, overrides)
    args.workdir.mkdir(parents=True, exist_ok=True)
    with ThreadPoolExecutor(max_workers=3) as pool:
        submitted = [pool.submit(evaluate, row, args.workdir.resolve(), row["case_id"] in args.rerun) for row in records]
        results = [job.result() for job in submitted]
    if args.analysis and args.output:
        publish(results, args.output, json.loads(args.analysis.read_text(encoding="utf-8")))


if __name__ == "__main__":
    main()
