"""MathArena competition benchmarks: AIME 2026 (30 problems) and HMMT February 2026 (33 problems).

Both follow the OpenCompass math-verify raw-prompt protocol:
- Prompt: ``<problem>\\nRemember to put your final answer within \\\\boxed{}.``
- Sampling: ``avg@8`` with ``max_tokens=81920``, ``temperature=1.0``, ``top_p=0.95``, ``top_k=20``,
  ``presence_penalty=1.5``.
- Grading: ``math-verify`` mathematical equivalence check in an isolated child process with a 10 s
  post-import timeout (retried once on timeout so host load never turns a valid solution into 0).
"""

from __future__ import annotations

import json
import logging
import multiprocessing
import queue
from pathlib import Path
from typing import Any

from .common import SampledBenchmark

SUFFIX = "\nRemember to put your final answer within \\boxed{}."
TIMEOUT_S = 10.0
STARTUP_TIMEOUT_S = 300.0


def _verify(answer: str, gold: Any, out: Any) -> None:
    logging.getLogger("latex2sympy2_extended").setLevel(logging.ERROR)
    try:
        from latex2sympy2_extended import NormalizationConfig
        from math_verify import ExprExtractionConfig, LatexExtractionConfig, parse, verify
    except Exception as exc:  # noqa: BLE001
        out.put(("setup", f"{type(exc).__name__}: {exc}"))
        return
    out.put(("ready",))
    try:
        gold_parsed = parse(
            f"${gold}$",
            extraction_mode="first_match",
            extraction_config=[LatexExtractionConfig(), ExprExtractionConfig()],
        )
        if not gold_parsed:
            out.put(("error", f"gold {gold!r} does not parse"))
            return
        answer_parsed = parse(
            answer,
            extraction_mode="first_match",
            extraction_config=[
                LatexExtractionConfig(
                    normalization_config=NormalizationConfig(
                        nits=False,
                        malformed_operators=False,
                        basic_latex=True,
                        equations=True,
                        boxed="all",
                        units=True,
                    ),
                    boxed_match_priority=0,
                    try_extract_without_anchor=False,
                )
            ],
        )
        out.put(("ok", bool(verify(answer_parsed, gold_parsed)), str(answer_parsed), str(gold_parsed)))
    except Exception as exc:  # noqa: BLE001
        out.put(("error", f"{type(exc).__name__}: {exc}"))


def _verify_once(answer: str, gold: Any, timeout_s: float) -> dict[str, Any]:
    ctx = multiprocessing.get_context("spawn")
    results = ctx.Queue()
    proc = ctx.Process(target=_verify, args=(answer, gold, results), daemon=True)
    proc.start()
    try:
        try:
            first = results.get(timeout=STARTUP_TIMEOUT_S)
        except queue.Empty:
            raise RuntimeError(f"math-verify process did not start within {STARTUP_TIMEOUT_S}s") from None
        if first[0] == "setup":
            raise RuntimeError(f"math-verify cannot be imported: {first[1]}")
        try:
            result = results.get(timeout=timeout_s)
        except queue.Empty:
            return {"correct": False, "timed_out": True, "error": f"math-verify timed out after {timeout_s}s"}
    finally:
        if proc.is_alive():
            proc.terminate()
        proc.join()
    if result[0] == "error":
        return {"correct": False, "error": result[1]}
    return {"correct": result[1], "parsed": result[2], "gold_parsed": result[3]}


def math_verify_match(answer: str, gold: Any, timeout_s: float = TIMEOUT_S) -> dict[str, Any]:
    result = _verify_once(answer, gold, timeout_s)
    if result.get("timed_out"):
        result = {**_verify_once(answer, gold, timeout_s), "retried_after_timeout": True}
    return result


class MathArenaBenchmark(SampledBenchmark):
    id_prefix: str = "math"
    default_samples = 8
    default_max_tokens = 81920

    def check_requirements(self) -> None:
        if not self.dry_run:
            try:
                import latex2sympy2_extended  # noqa: F401
                import math_verify  # noqa: F401
            except ImportError as exc:
                raise ValueError(
                    f"{self.name}: grading needs math-verify; pip install -e '.[general]' ({exc})"
                ) from exc
        if self.path().suffix == ".parquet":
            try:
                import pyarrow.parquet  # noqa: F401
            except ImportError as exc:
                raise ValueError(f"{self.name}: reading parquet requires pyarrow; pip install -e '.[general]'") from exc

    def questions(self) -> list[tuple[str, str, Any, dict[str, Any]]]:
        path = self.path()
        if path.suffix == ".parquet":
            import pyarrow.parquet as pq

            rows = pq.read_table(path, columns=["problem_idx", "problem", "answer"]).to_pylist()
        else:
            rows = [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]
        bank = []
        for row in rows:
            idx, answer = row.get("problem_idx"), row.get("answer")
            if type(idx) is not int or not isinstance(row.get("problem"), str) or answer is None:
                raise ValueError(
                    f"{self.name}: {path}: each row needs integer problem_idx, problem, and answer (got {idx!r})"
                )
            gold = int(answer) if str(answer).strip().isdigit() else answer
            bank.append((f"{self.id_prefix}-{idx:02d}", row["problem"] + SUFFIX, gold, {"problem_idx": idx}))
        return bank

    def score_answer(self, question_id: str, answer: str, gold: Any, grade_dir: Path) -> dict[str, Any]:
        result = math_verify_match(answer, gold)
        return {"score": 1.0 if result["correct"] else 0.0, "gold": gold, **result}


class Aime2026(MathArenaBenchmark):
    name = "aime2026"
    id_prefix = "aime2026"
    pinned_version = "MathArena/aime_2026 revision 03fcf65"
    default_bank_sha256 = "bb1b02027485eb85cc45a8614a8f2cc2be9105e84d5dcc3ec554a8b0b880e0ed"


class HmmtFeb2026(MathArenaBenchmark):
    name = "hmmt_feb2026"
    id_prefix = "hmmt_feb2026"
    pinned_version = "MathArena/hmmt_feb_2026 revision 589a53f"
    default_bank_sha256 = "e5ac796cd3b58fa7b96a6a712a086fe53e89bcc9038f2f146956638be01b3ce3"
