"""Concurrent, resumable task runner shared across evaluation domains."""

from __future__ import annotations

import concurrent.futures
import dataclasses
import json
import time
from pathlib import Path
from typing import Any, Callable

from .stats import redact

TRANSIENT_FAILURES = ("model_service", "environment", "hung")


@dataclasses.dataclass
class EvalTask:
    task_id: str
    prompt: str
    inputs: list[Path] = dataclasses.field(default_factory=list)
    meta: dict[str, Any] = dataclasses.field(default_factory=dict)
    environment: dict[str, Any] = dataclasses.field(default_factory=dict)


def read_json(path: Path) -> dict | None:
    if not path.is_file():
        return None
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None


def write_json(path: Path, data: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    tmp.replace(path)


def generation_done(meta: dict | None) -> bool:
    """A task generation is reusable if it succeeded or failed with an agent-tier failure (not transient/harness)."""
    if not isinstance(meta, dict):
        return False
    failure = meta.get("failure")
    if not failure:
        return meta.get("error") is None
    return failure.get("category") not in (*TRANSIENT_FAILURES, "harness", "mismatch")


def run_batch(
    *,
    run_dir: Path,
    tasks: list[EvalTask],
    generate_fn: Callable[[EvalTask, Path], dict] | None,
    grade_fn: Callable[[EvalTask, Path, Path], dict] | None,
    aggregate_fn: Callable[[list[dict], int], dict],
    manifest_info: dict[str, Any],
    concurrency: int = 16,
    grade_concurrency: int = 16,
    max_attempts: int = 3,
    only_grade: bool = False,
    only_generate: bool = False,
) -> dict[str, Any]:
    """Execute generation and/or grading concurrently with automatic resume and transient retries."""
    run_dir = Path(run_dir).resolve()
    tasks_root = run_dir / "tasks"
    tasks_root.mkdir(parents=True, exist_ok=True)
    write_json(
        run_dir / "manifest.json",
        {
            "updated_utc": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
            "planned_tasks": len(tasks),
            "task_ids": [t.task_id for t in tasks],
            **redact(manifest_info),
        },
    )

    if not only_grade and generate_fn is not None:
        def _run_one(task: EvalTask) -> tuple[str, dict]:
            tdir = tasks_root / task.task_id
            tdir.mkdir(parents=True, exist_ok=True)
            existing = read_json(tdir / "_meta.json")
            if generation_done(existing):
                return task.task_id, existing  # type: ignore[return-value]
            last_meta: dict = {}
            for attempt in range(1, max_attempts + 1):
                # Invalidate any stale grade before re-generating
                (tdir / "_grade.json").unlink(missing_ok=True)
                last_meta = generate_fn(task, tdir)
                last_meta["attempt"] = attempt
                write_json(tdir / "_meta.json", last_meta)
                cat = (last_meta.get("failure") or {}).get("category")
                if cat not in TRANSIENT_FAILURES:
                    break
                if attempt < max_attempts:
                    time.sleep(min(30.0, 2.0**attempt))
            return task.task_id, last_meta

        done_count = 0
        with concurrent.futures.ThreadPoolExecutor(max_workers=max(1, concurrency)) as pool:
            futs = {pool.submit(_run_one, t): t for t in tasks}
            for fut in concurrent.futures.as_completed(futs):
                tid, meta = fut.result()
                done_count += 1
                status = "ok" if generation_done(meta) else f"failed({(meta.get('failure') or {}).get('category')})"
                if done_count == 1 or done_count % max(1, min(25, len(tasks) // 10 or 1)) == 0 or done_count == len(tasks):
                    print(f"[generate {done_count}/{len(tasks)}] {tid}: {status}", flush=True)

    if only_generate or grade_fn is None:
        summary = {"planned_tasks": len(tasks), "only_generate": True}
        write_json(run_dir / "summary.json", summary)
        return summary

    grades: list[dict] = []

    def _grade_one(task: EvalTask) -> dict:
        tdir = tasks_root / task.task_id
        meta = read_json(tdir / "_meta.json")
        if not generation_done(meta):
            return {"task_id": task.task_id, "graded_ok": False, "score": None, "reason": "generation_incomplete"}
        cached = read_json(tdir / "_grade.json")
        if cached and cached.get("graded_ok"):
            return cached
        grade_dir = tdir / "grading"
        try:
            grade = grade_fn(task, tdir, grade_dir)
        except Exception as exc:  # noqa: BLE001 - ungraded on transient judge failure; retried on resume
            grade = {"task_id": task.task_id, "graded_ok": False, "score": None, "error": f"{type(exc).__name__}: {exc}"}
        write_json(tdir / "_grade.json", grade)
        return grade

    with concurrent.futures.ThreadPoolExecutor(max_workers=max(1, grade_concurrency)) as pool:
        for grade in pool.map(_grade_one, tasks):
            grades.append(grade)

    summary = aggregate_fn(grades, len(tasks))
    write_json(run_dir / "summary.json", summary)
    return summary
