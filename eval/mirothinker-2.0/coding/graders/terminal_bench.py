"""Terminal-Bench 2.1 CTRF + reward.txt verdict parser and pass-rate aggregator."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from common.stats import bootstrap_ci


def read_ctrf(path: Path) -> dict[str, Any] | None:
    try:
        summary = json.loads(path.read_text(encoding="utf-8"))["results"]["summary"]
        return {k: summary[k] for k in ("tests", "passed", "failed")}
    except (OSError, ValueError, KeyError, TypeError):
        return None


def verdict(verifier_dir: Path) -> dict[str, Any]:
    """Parse `reward.txt` + `ctrf.json` from one Terminal-Bench 2.1 verifier run.

    A run is `status == "ok"` iff `reward` is `0.0` or `1.0`, `ctrf.json` reports integer
    `tests > 0`, `passed + failed <= tests`, and `reward == 1.0` implies `failed == 0` and
    `passed == tests`.
    """
    raw = (
        (verifier_dir / "reward.txt").read_text(encoding="utf-8").strip()
        if (verifier_dir / "reward.txt").is_file()
        else ""
    )
    tests = read_ctrf(verifier_dir / "ctrf.json")
    try:
        reward = float(raw.split()[0]) if raw else None
    except ValueError:
        reward = None
    if reward is None:
        return {"status": "no_reward", "reward": None, "reward_txt": raw or None, "tests": tests}
    if tests is None:
        return {"status": "verifier_no_report", "reward": None, "reward_txt": raw, "tests": None}
    consistent = (
        reward in (0.0, 1.0)
        and all(isinstance(tests[k], int) and tests[k] >= 0 for k in tests)
        and tests["tests"] > 0
        and tests["passed"] + tests["failed"] <= tests["tests"]
        and (reward != 1.0 or (tests["failed"] == 0 and tests["passed"] == tests["tests"]))
    )
    if not consistent:
        return {"status": "invalid", "reward": None, "reward_txt": raw, "tests": tests}
    return {"status": "ok", "reward": reward, "tests": tests}


def grade_terminal_bench_task(task_id: str, verifier_dir: Path) -> dict[str, Any]:
    found = verdict(verifier_dir)
    ok = found["status"] == "ok"
    return {
        "task_id": task_id,
        "graded_ok": ok,
        "score": found["reward"] if ok else None,
        "verifier": found,
        **({} if ok else {"error": found["status"]}),
    }


def aggregate_terminal_bench(grades: list[dict[str, Any]], planned: int) -> dict[str, Any]:
    valid = [g for g in grades if g.get("graded_ok") and g.get("score") is not None]
    passed = int(sum(float(g["score"]) for g in valid))
    out: dict[str, Any] = {
        "planned_tasks": planned,
        "graded_tasks": len(valid),
        "passed": passed,
        "pass_rate": passed / planned if planned else None,
        "mean_score": (passed / planned * 100.0) if planned else None,
        "unscored": sorted(g["task_id"] for g in grades if not g.get("graded_ok")),
    }
    if planned and len(valid) == planned:
        out["bootstrap_95ci"] = bootstrap_ci([float(g["score"]) for g in valid])
    return out
