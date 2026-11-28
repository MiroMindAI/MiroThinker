"""IFBench: 294 prompts with verifiable output constraints (OpenCompass IFBench_gen).

Evaluated with the vendored IFBench instruction checkers (``ifbench_lib``) in strict and loose modes.
Reports the four OpenCompass accuracies (prompt/instruction-level x strict/loose) and their four-way
mean ``score`` (``score_pct`` on the 0-100 scale).
"""

from __future__ import annotations

import copy
import json
import threading
from pathlib import Path
from typing import Any

from ..common import SampledBenchmark

NLTK_RESOURCES = ("tokenizers/punkt_tab", "corpora/stopwords", "taggers/averaged_perceptron_tagger_eng")
_CHECK_LOCK = threading.Lock()


def check(row: dict[str, Any], answer: str) -> tuple[list[bool], list[bool]]:
    from .ifbench_lib.evaluation_lib import (
        InputExample,
        test_instruction_following_loose,
        test_instruction_following_strict,
    )

    kwargs = [{k: v for k, v in kw.items() if v is not None} for kw in copy.deepcopy(row["kwargs"])]
    inp = InputExample(
        key=row["key"],
        instruction_id_list=row["instruction_id_list"],
        prompt=row["prompt"],
        kwargs=kwargs,
    )
    with _CHECK_LOCK:
        strict = test_instruction_following_strict(inp, answer).follow_instruction_list
        loose = test_instruction_following_loose(inp, answer).follow_instruction_list
    return list(map(bool, strict)), list(map(bool, loose))


def sample_score(strict: list[bool], loose: list[bool]) -> float:
    return (all(strict) + sum(strict) / len(strict) + all(loose) + sum(loose) / len(loose)) / 4


class IFBench(SampledBenchmark):
    name = "ifbench"
    pinned_version = "allenai/IFBench data/IFBench_test.jsonl revision 8a66c06 (294 prompts)"
    default_bank_sha256 = "bf30c7c3f0db07d8aadbfc79e8418e8e484fb672030dd2bec09ab841b90997cb"
    default_samples = 4
    default_max_tokens = 32768

    def check_requirements(self) -> None:
        if self.dry_run:
            return
        try:
            import emoji  # noqa: F401
            import nltk
            import syllapy  # noqa: F401
        except ImportError as exc:
            raise ValueError(
                f"{self.name}: checkers require nltk, emoji, and syllapy; pip install -e '.[general]' ({exc})"
            ) from exc
        missing = []
        for resource in NLTK_RESOURCES:
            try:
                nltk.data.find(resource)
            except LookupError:
                missing.append(resource)
        if missing:
            raise ValueError(
                f"{self.name}: missing NLTK resources {missing} (search path {nltk.data.path}); "
                "run: python -c \"import nltk; [nltk.download(x) for x in ('punkt_tab','stopwords','averaged_perceptron_tagger_eng')]\""
            )

    def questions(self) -> list[tuple[str, str, Any, dict[str, Any]]]:
        bank = []
        for line in self.path().read_text(encoding="utf-8").splitlines():
            if line.strip():
                row = json.loads(line)
                bank.append((f"ifbench-{row['key']}", row["prompt"], row, {"instructions": row["instruction_id_list"]}))
        return bank

    def score_answer(self, question_id: str, answer: str, gold: Any, grade_dir: Path) -> dict[str, Any]:
        strict, loose = check(gold, answer)
        return {
            "score": sample_score(strict, loose),
            "strict": strict,
            "loose": loose,
            "instructions": gold["instruction_id_list"],
        }

    def no_answer(self, question_id: str, gold: Any) -> dict[str, Any]:
        n = len(gold["instruction_id_list"])
        return {
            "score": 0.0,
            "strict": [False] * n,
            "loose": [False] * n,
            "instructions": gold["instruction_id_list"],
        }

    def aggregate(self, grades: list[dict[str, Any]], planned: int) -> dict[str, Any]:
        summary = super().aggregate(grades, planned)
        valid = [g for g in grades if g.get("graded_ok") and g.get("strict") is not None]
        if not valid:
            return summary
        metrics = {}
        for mode in ("strict", "loose"):
            metrics[f"prompt_level_{mode}"] = sum(all(g[mode]) for g in valid) / len(valid)
            metrics[f"inst_level_{mode}"] = sum(sum(g[mode]) for g in valid) / sum(len(g[mode]) for g in valid)
        prefix = "" if summary["complete"] else "partial_"
        summary.update({prefix + k: round(v, 6) for k, v in metrics.items()})
        pooled = sum(metrics.values()) / 4
        summary["score"] = pooled if summary["complete"] else None
        summary["score_pct"] = round(100.0 * pooled, 4) if summary["complete"] else None
        summary["metric"] = (
            "score = mean of prompt/instruction-level strict/loose accuracy over all samples (OpenCompass IFBench score)"
        )
        return summary
