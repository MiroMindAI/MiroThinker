"""Workspace-Bench Lite rubric report validation and pass-rate aggregation."""

from __future__ import annotations

from typing import Any

PROTOCOL = "workspace-lite-rubric-v1"


def validate_rows(payload: Any, rubrics: list[Any]) -> list[dict[str, Any]]:
    """Validate complete, unique rubric-index entries and normalize boolean verdicts."""
    if not isinstance(payload, dict) or not isinstance(payload.get("rubrics"), list):
        raise ValueError("judge output did not contain a rubrics list")
    indexed: dict[int, dict[str, Any]] = {}
    for raw in payload["rubrics"]:
        if not isinstance(raw, dict):
            continue
        index = raw.get("index")
        if type(index) is not int or not 0 <= index < len(rubrics) or index in indexed:
            raise ValueError("judge returned an invalid or duplicate rubric index")
        confidence = raw.get("confidence")
        indexed[index] = {
            "index": index,
            "rubric": rubrics[index],
            "passed": raw.get("passed") if isinstance(raw.get("passed"), bool) else False,
            "confidence": float(confidence) if isinstance(confidence, (int, float)) else None,
            "evidence": raw.get("evidence") if isinstance(raw.get("evidence"), str) else "",
        }
    if len(indexed) != len(rubrics) or not rubrics:
        raise ValueError("judge must return every rubric exactly once")
    return [indexed[i] for i in range(len(rubrics))]


def validate_report(report: Any, count: int) -> tuple[int, int]:
    if not isinstance(report, dict):
        raise ValueError("judge report must be an object")
    judge = report.get("judge", {})
    if not isinstance(judge, dict):
        raise ValueError("judge metadata must be an object")
    if judge.get("success") is False or judge.get("error"):
        raise ValueError("judge reported an execution error")
    rows = validate_rows(report, [None] * count)
    passed = sum(row["passed"] for row in rows)
    if report.get("summary") != {"total": count, "passed": passed, "failed": count - passed}:
        raise ValueError("inconsistent judge summary")
    return passed, count


def summarize_grades(grades: list[dict[str, Any]], planned: int) -> dict[str, Any]:
    """Pooled rubric pass rate across all 1,850 rubric items of the 100 Workspace-Bench Lite tasks."""
    valid = [g for g in grades if g.get("graded_ok")]
    passed = sum(int(g["passed_rubrics"]) for g in valid)
    total = sum(int(g["total_rubrics"]) for g in valid)
    complete = len(valid) == planned
    rate = passed / total if total else None
    return {
        "benchmark": "workspace_bench_lite",
        "planned_tasks": planned,
        "graded_tasks": len(valid),
        "complete": complete,
        "rubric_pass_rate": rate if complete else None,
        "rubric_pass_rate_pct": round(100.0 * rate, 4) if complete and rate is not None else None,
        "partial_rubric_pass_rate": rate,
        "passed_rubrics": passed,
        "judged_rubrics": total,
        "judge_coverage": len(valid) / planned if planned else None,
        "ungraded_tasks": max(0, planned - len(valid)),
        "judge_scoring_protocol": PROTOCOL,
    }
