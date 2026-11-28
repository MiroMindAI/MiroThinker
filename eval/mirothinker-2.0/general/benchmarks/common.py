"""Shared base class and post-thinking answer extraction for General benchmarks."""

from __future__ import annotations

import hashlib
import json
from pathlib import Path
from typing import Any

from common.runner import EvalTask, read_json
from common.stats import bootstrap_ci, sha256_file


def final_answer(text: str | None, reasoning_split: bool = True, finish_reason: str | None = None) -> str:
    """Return the final message without reasoning, or '' when truncated inside thinking."""
    text = text or ""
    if reasoning_split:
        return text.strip()
    if "</think>" in text:
        return text.split("</think>")[-1].strip()
    if "<think>" in text or finish_reason == "length":
        return ""
    return text.strip()


def fill(template: str, entry: dict[str, Any]) -> str:
    """OpenCompass safe_format: replace ``{key}`` sequentially in ``entry`` iteration order.

    Required for exact parity on GPQA Diamond items whose option or stem text contains literal ``{A}``-style strings.
    """
    for key, value in entry.items():
        template = template.replace("{" + key + "}", str(value))
    return template


class SampledBenchmark:
    """Base class for single-turn sampled General benchmarks (avg@k in sample-major order)."""

    name: str = "sampled"
    pinned_version: str = "pinned dataset version"
    default_bank_sha256: str | None = None
    default_samples: int = 1
    default_max_tokens: int = 32768

    def __init__(self, params: dict[str, Any], judge: dict[str, Any] | None = None, dry_run: bool = False):
        self.params = dict(params)
        self.judge = dict(judge or {})
        self.dry_run = dry_run
        self._gold: dict[str, Any] = {}
        self._question_of: dict[str, str] = {}

    def path(self) -> Path:
        raw = self.params.get("data_file")
        if not raw:
            raise ValueError(f"{self.name}: data_file is required")
        p = Path(str(raw)).expanduser()
        if not p.is_file():
            raise FileNotFoundError(f"{self.name}: data_file {p} not found")
        return p

    def samples(self) -> int:
        n = self.params.get("samples", self.default_samples)
        if type(n) is not int or n < 1:
            raise ValueError(f"{self.name}: samples must be a positive integer, got {n!r}")
        return n

    def bank_sha256(self) -> str:
        rows = [[qid, prompt, gold] for qid, prompt, gold, _ in self.questions()]
        return hashlib.sha256(json.dumps(rows, ensure_ascii=False, default=str).encode("utf-8")).hexdigest()

    def check_requirements(self) -> None:
        """Verify optional Python packages and resources before loading questions."""

    def validate(self) -> None:
        self.path()
        self.samples()
        self.check_requirements()
        want = self.params.get("bank_sha256", self.default_bank_sha256)
        if want is not None:
            got = self.bank_sha256()
            if got != str(want).strip().lower():
                raise ValueError(
                    f"{self.name}: question bank SHA256 mismatch for {self.path()} "
                    f"(got {got}, expected {want} for {self.pinned_version}); "
                    "pass --skip-bank-check if intentionally evaluating a revised dataset file"
                )

    def describe(self) -> dict[str, Any]:
        out: dict[str, Any] = {"name": self.name, "samples": self.samples()}
        try:
            out["data_sha256"] = sha256_file(self.path())
            out["bank_sha256"] = self.bank_sha256()
        except (OSError, ValueError):
            pass
        return out

    def questions(self) -> list[tuple[str, str, Any, dict[str, Any]]]:
        raise NotImplementedError

    def load_tasks(self, limit: int | None = None) -> list[EvalTask]:
        bank = self.questions()
        ids = [q[0] for q in bank]
        if len(set(ids)) != len(ids):
            raise ValueError(f"{self.name}: duplicate question ids in {self.path()}")
        if limit is not None and limit > 0:
            bank = bank[:limit]
        n = self.samples()
        tasks: list[EvalTask] = []
        for k in range(1, n + 1):
            for qid, prompt, gold, meta in bank:
                task_id = f"{qid}_s{k}"
                self._gold[qid] = gold
                self._question_of[task_id] = qid
                tasks.append(EvalTask(task_id=task_id, prompt=prompt, meta={"question_id": qid, "sample": k, **meta}))
        return tasks

    def score_answer(self, question_id: str, answer: str, gold: Any, grade_dir: Path) -> dict[str, Any]:
        raise NotImplementedError

    def no_answer(self, question_id: str, gold: Any) -> dict[str, Any]:
        return {"score": 0.0}

    def grade(self, task: EvalTask, task_dir: Path, grade_dir: Path) -> dict[str, Any]:
        meta = read_json(task_dir / "_meta.json") or {}
        qid = self._question_of[task.task_id]
        gold = self._gold[qid]
        answer = final_answer(
            meta.get("deliverable_text"),
            reasoning_split=bool(meta.get("reasoning_split") or meta.get("reasoning_chars")),
            finish_reason=meta.get("finish_reason"),
        )
        base = {
            "task_id": task.task_id,
            "question_id": qid,
            "sample": task.meta.get("sample"),
            "graded_ok": True,
            "finish_reason": meta.get("finish_reason"),
        }
        if meta.get("error") or not answer:
            reason = (
                "generation error"
                if meta.get("error")
                else ("no final answer (cut inside the thinking)" if meta.get("finish_reason") == "length" else "empty answer")
            )
            return {**base, **self.no_answer(qid, gold), "answered": False, "reason": reason}
        return {**base, "answered": True, **self.score_answer(qid, answer, gold, grade_dir)}

    def aggregate(self, grades: list[dict[str, Any]], planned: int) -> dict[str, Any]:
        valid = [g for g in grades if g.get("graded_ok") and g.get("score") is not None]
        scores = [float(g["score"]) for g in valid]
        complete = len(valid) == planned
        summary: dict[str, Any] = {
            "benchmark": self.name,
            "planned_tasks": planned,
            "graded_tasks": len(valid),
            "grading_failures": [g["task_id"] for g in grades if not g.get("graded_ok")],
            "complete": complete,
            "mean_score": sum(scores) / len(scores) if complete and scores else None,
            "mean_score_pct": round(100.0 * sum(scores) / len(scores), 4) if complete and scores else None,
            "partial_mean_score": sum(scores) / len(scores) if scores else None,
        }
        per_question: dict[str, list[float]] = {}
        per_sample: dict[int, list[float]] = {}
        for g in valid:
            per_question.setdefault(str(g.get("question_id")), []).append(float(g["score"]))
            per_sample.setdefault(int(g.get("sample") or 1), []).append(float(g["score"]))
        n_run = max((len(v) for v in per_question.values()), default=0)
        summary["samples_per_question"] = n_run
        summary["questions"] = len(per_question)
        summary["unanswered"] = sum(1 for g in valid if g.get("answered") is False)
        summary["per_sample_mean"] = {k: round(sum(v) / len(v), 6) for k, v in sorted(per_sample.items())}
        if complete and per_question:
            question_means = [sum(v) / len(v) for v in per_question.values()]
            if len(question_means) > 1:
                summary["bootstrap_95ci"] = bootstrap_ci(question_means)
            summary["metric"] = f"mean score over {planned} samples (avg@{n_run})"
        return summary
