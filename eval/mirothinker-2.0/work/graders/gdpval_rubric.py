"""Single-model rubric scorer and macro aggregator for GDPval tasks."""

from __future__ import annotations

import json
from typing import Any

from common.stats import bootstrap_ci


def validate_rows(rows: Any, expected_ids: set[str]) -> dict[str, bool]:
    """Strict rubric completeness and boolean verdict check."""
    if not isinstance(rows, list):
        raise ValueError("Verdicts must be a JSON array")
    result: dict[str, bool] = {}
    for row in rows:
        if not isinstance(row, dict):
            raise ValueError("Each verdict must be an object")
        rid, holds = row.get("rubric_item_id"), row.get("holds")
        if rid not in expected_ids:
            raise ValueError(f"Unknown criterion: {rid!r}")
        if rid in result:
            raise ValueError(f"Duplicate criterion: {rid}")
        if type(holds) is not bool:
            raise ValueError(f"Non-boolean verdict: {rid}")
        if not isinstance(row.get("reasoning"), str) or not row["reasoning"].strip():
            raise ValueError(f"Missing reasoning: {rid}")
        result[rid] = holds
    missing = expected_ids - result.keys()
    if missing:
        raise ValueError(f"Missing {len(missing)} criteria")
    return result


def score(task: dict[str, Any], rows: Any) -> dict[str, Any]:
    """Deterministic signed-weight rubric score for one GDPval task."""
    rubric = json.loads(task["rubric_json"]) if isinstance(task["rubric_json"], str) else list(task["rubric_json"])
    ids = {r["rubric_item_id"] for r in rubric}
    if len(ids) != len(rubric):
        raise ValueError("Duplicate rubric IDs in dataset")
    verdicts = validate_rows(rows, ids)
    possible = sum(r["score"] for r in rubric if r["score"] > 0)
    if possible <= 0:
        raise ValueError("Nonpositive rubric maximum")
    earned = sum(r["score"] for r in rubric if verdicts[r["rubric_item_id"]])
    raw_pct = earned / possible
    return {
        "task_id": task["task_id"],
        "graded_ok": True,
        "earned": earned,
        "possible": possible,
        "score_pct": raw_pct,
        "clip0_score_pct": max(0.0, raw_pct),
        "score": max(0.0, raw_pct),
        "num_criteria": len(rubric),
        "missing_verdicts": 0,
        "items": [
            {
                **r,
                "holds": verdicts[r["rubric_item_id"]],
                "awarded": r["score"] if verdicts[r["rubric_item_id"]] else 0,
            }
            for r in rubric
        ],
    }


def aggregate_gdpval_rubric(grades: list[dict[str, Any]], planned: int) -> dict[str, Any]:
    """Aggregate both clip-0 macro (headline rubric metric, ``100 * mean(max(0, score_pct))``) and raw macro."""
    valid = [g for g in grades if g.get("graded_ok") and g.get("score_pct") is not None]
    raw_scores = [float(g["score_pct"]) for g in valid]
    clip0_scores = [max(0.0, s) for s in raw_scores]
    total_earned = sum(float(g.get("earned", 0.0)) for g in valid)
    total_possible = sum(float(g.get("possible", 0.0)) for g in valid)
    complete = len(valid) == planned
    out: dict[str, Any] = {
        "benchmark": "gdpval_rubric",
        "planned_tasks": planned,
        "graded_tasks": len(valid),
        "complete": complete,
        "clip0_macro_score": round(100.0 * sum(clip0_scores) / len(clip0_scores), 4) if clip0_scores else None,
        "raw_macro_score": round(100.0 * sum(raw_scores) / len(raw_scores), 4) if raw_scores else None,
        "weighted_score": round(100.0 * total_earned / total_possible, 4) if total_possible > 0 else None,
    }
    if complete and len(clip0_scores) > 1:
        ci = bootstrap_ci(clip0_scores)
        out["clip0_bootstrap_95ci"] = [round(100.0 * ci[0], 4), round(100.0 * ci[1], 4)]
    return out
