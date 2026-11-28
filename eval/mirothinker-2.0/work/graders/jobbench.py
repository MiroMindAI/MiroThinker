"""JobBench strict block-level rubric scoring and official judge wrapper (Grok 4.3).

Follows the official Job-Bench/job-bench-eval scoring rule:
- An empty ``deliverable_files`` directory scores ``0.0`` without calling the judge;
- Each rubric block earns its ``weight`` if and only if EVERY criterion in that block passes;
- Per-task score is ``round(earned / max_score, 4)``;
- Headline benchmark score is ``100 * mean(task_score)`` across all 65 Main tasks.
"""

from __future__ import annotations

import json
import subprocess
from pathlib import Path
from typing import Any

from common.stats import bootstrap_ci


def score_jobbench_blocks(rubric_blocks: list[dict[str, Any]], judged_blocks: list[dict[str, Any]]) -> dict[str, Any]:
    """Compute strict all-or-nothing block score from official judge output blocks."""
    max_score = sum(int(b.get("weight") or 0) for b in rubric_blocks)
    if max_score <= 0:
        raise ValueError("JobBench rubric max_score must be positive")
    by_idx = {i: jb for i, jb in enumerate(judged_blocks)}
    if len(judged_blocks) != len(rubric_blocks):
        raise ValueError(f"expected {len(rubric_blocks)} judged rubric blocks, got {len(judged_blocks)}")
    earned = 0
    details = []
    for idx, block in enumerate(rubric_blocks):
        weight = int(block.get("weight") or 0)
        jb = by_idx[idx]
        crit_results = jb.get("criteria_results") or jb.get("criterion_results") or []
        expected_criteria = block.get("criterion") or block.get("criteria") or []
        if isinstance(jb.get("all_passed"), bool) and not crit_results:
            all_passed = jb["all_passed"]
        else:
            if len(crit_results) != len(expected_criteria) or not crit_results:
                raise ValueError(f"block {idx}: incomplete criteria verdicts")
            all_passed = all(
                bool(c.get("passed") if "passed" in c else c.get("met"))
                for c in crit_results
                if isinstance(c, dict)
            )
        if all_passed:
            earned += weight
        details.append({"index": idx, "weight": weight, "all_passed": all_passed, "awarded": weight if all_passed else 0})
    task_score = round(earned / max_score, 4)
    return {"graded_ok": True, "score": task_score, "earned": earned, "max_score": max_score, "blocks": details}


def grade_jobbench_task(
    *,
    task_id: str,
    task_root: Path,
    deliverable_dir: Path,
    grade_dir: Path,
    judge_script: Path | None = None,
    judge_model: str = "x-ai/grok-4.3",
    judge_api_base: str = "https://openrouter.ai/api/v1",
    judge_api_key: str = "",
) -> dict[str, Any]:
    files = (
        [p for p in deliverable_dir.rglob("*") if p.is_file() and not p.is_symlink()]
        if deliverable_dir.is_dir()
        else []
    )
    if not files:
        return {"task_id": task_id, "graded_ok": True, "score": 0.0, "empty_output": True, "output_files": 0}
    rubric_doc = json.loads((task_root / "RUBRICS.json").read_text(encoding="utf-8"))
    blocks = rubric_doc.get("rubrics") or rubric_doc.get("evaluation_rubrics") or []
    grade_dir.mkdir(parents=True, exist_ok=True)
    cached = grade_dir / "eval_result" / "judge.json"
    if not cached.is_file():
        if not judge_script or not judge_script.is_file():
            raise RuntimeError(
                "JobBench grading requires --jobbench-judge-script pointing to job-bench-eval/eval/judge.py"
            )
        cached.parent.mkdir(parents=True, exist_ok=True)
        env = {
            **__import__("os").environ,
            "OPENAI_API_KEY": judge_api_key,
            "OPENROUTER_API_KEY": judge_api_key,
            "OPENAI_BASE_URL": judge_api_base,
        }
        cmd = [
            "python3",
            str(judge_script),
            "--task-dir",
            str(task_root),
            "--submission-dir",
            str(deliverable_dir),
            "--output",
            str(cached),
            "--model",
            judge_model,
        ]
        subprocess.run(cmd, check=True, env=env, timeout=1800)
    raw = json.loads(cached.read_text(encoding="utf-8"))
    if isinstance(raw, dict) and "score" in raw and isinstance(raw.get("earned"), (int, float)):
        task_score = round(float(raw["earned"]) / float(raw["max_score"]), 4)
        return {"task_id": task_id, "graded_ok": True, "score": task_score, "output_files": len(files), **raw}
    judged_blocks = raw.get("rubrics") if isinstance(raw, dict) else raw
    scored = score_jobbench_blocks(blocks, judged_blocks)
    return {"task_id": task_id, "output_files": len(files), **scored}


def aggregate_jobbench(grades: list[dict[str, Any]], planned: int) -> dict[str, Any]:
    valid = [g for g in grades if g.get("graded_ok") and g.get("score") is not None]
    scores = [float(g["score"]) for g in valid]
    complete = len(valid) == planned
    mean_val = sum(scores) / len(scores) if scores else None
    out: dict[str, Any] = {
        "benchmark": "jobbench",
        "planned_tasks": planned,
        "graded_tasks": len(valid),
        "complete": complete,
        "mean_score": mean_val if complete else None,
        "score_x100": round(100.0 * mean_val, 4) if complete and mean_val is not None else None,
        "partial_score_x100": round(100.0 * mean_val, 4) if mean_val is not None else None,
        "empty_outputs": sum(1 for g in valid if g.get("empty_output")),
    }
    if complete and len(scores) > 1:
        ci = bootstrap_ci(scores)
        out["bootstrap_95ci_x100"] = [round(100.0 * ci[0], 4), round(100.0 * ci[1], 4)]
    return out
