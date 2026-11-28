"""MMLU-Pro: 12,032 test questions with up to 10 options (OpenCompass mmlu_pro_0shot_cot_gen, 0-shot CoT).

Primary metric: overall micro accuracy across all 12,032 items (``mean_score``), plus 14 per-category
accuracies and ``category_macro_mean``.
"""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any

from common.runner import EvalTask

from .common import SampledBenchmark, fill

TEMPLATE = (
    "Answer the following multiple choice question. The last line of your response should be of the following "
    "format: 'ANSWER: $LETTER' (without quotes) where LETTER is one of Options(e.g. one of ABCDEFGHIJKLMNOP). "
    "Think step by step before answering.\n\nQuestion:\n\n{question}\n\nOptions:\n\n{options_str}"
)
CHOICES = "ABCDEFGHIJKLMNOP"
ANSWER = re.compile(r"(?i)ANSWER\s*:\s*([A-P])")


def options_str(options: list[str]) -> str:
    return "".join(f"{CHOICES[i]}. {opt}\n" for i, opt in enumerate(options) if opt != "N/A").strip()


class MmluPro(SampledBenchmark):
    name = "mmlu_pro"
    pinned_version = "TIGER-Lab/MMLU-Pro revision 5ba04ec"
    default_bank_sha256 = "3811077def771d665e42d10fea7342233f17b8e2dcbe292043b869599a08a001"
    default_samples = 1
    default_max_tokens = 32768

    def check_requirements(self) -> None:
        try:
            import pyarrow.parquet  # noqa: F401
        except ImportError as exc:
            raise ValueError(f"{self.name}: reading parquet requires pyarrow; pip install -e '.[general]'") from exc

    def questions(self) -> list[tuple[str, str, Any, dict[str, Any]]]:
        import pyarrow.parquet as pq

        rows = pq.read_table(self.path(), columns=["question_id", "question", "options", "answer", "category"]).to_pylist()
        return [
            (
                f"mmlu-pro-{r['question_id']}",
                fill(TEMPLATE, {"question": r["question"], "options_str": options_str(r["options"])}),
                r["answer"],
                {"category": r["category"]},
            )
            for r in rows
        ]

    def score_answer(self, question_id: str, answer: str, gold: Any, grade_dir: Path) -> dict[str, Any]:
        m = ANSWER.search(answer)
        letter = m.group(1) if m else ""
        return {"score": 1.0 if letter == gold else 0.0, "extracted": letter, "gold": gold}

    def grade(self, task: EvalTask, task_dir: Path, grade_dir: Path) -> dict[str, Any]:
        return {**super().grade(task, task_dir, grade_dir), "category": task.meta.get("category")}

    def aggregate(self, grades: list[dict[str, Any]], planned: int) -> dict[str, Any]:
        summary = super().aggregate(grades, planned)
        by_cat: dict[str, list[float]] = {}
        for g in grades:
            if g.get("graded_ok") and g.get("score") is not None:
                by_cat.setdefault(str(g.get("category")), []).append(float(g["score"]))
        summary["category_accuracy"] = {c: round(sum(v) / len(v), 6) for c, v in sorted(by_cat.items())}
        summary["category_macro_mean"] = (
            sum(sum(v) / len(v) for v in by_cat.values()) / len(by_cat)
            if summary["complete"] and by_cat
            else None
        )
        summary["metric"] = (
            "mean_score = overall micro accuracy (official MMLU-Pro); "
            "category_macro_mean = plain mean of the 14 category accuracies"
        )
        return summary
