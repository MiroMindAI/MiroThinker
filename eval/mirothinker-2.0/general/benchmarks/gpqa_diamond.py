"""GPQA Diamond: 198 four-option graduate-level questions (OpenCompass gpqa_openai_simple_evals_gen).

Options use the deterministic rotation ``['ABCD', 'BCDA', 'CDAB', 'DABC'][k % 4]`` (1-based question index).
Prompts are populated with OpenCompass's sequential ``fill()``, and grading matches the FIRST ``ANSWER: X``
(case-insensitive tag, uppercase option letter required).
"""

from __future__ import annotations

import csv
import re
from pathlib import Path
from typing import Any

from .common import SampledBenchmark, fill

TEMPLATE = (
    "Answer the following multiple choice question. The last line of your response should be of the following "
    "format: 'ANSWER: $LETTER' (without quotes) where LETTER is one of ABCD. Think step by step before "
    "answering.\n\n{question}\n\nA) {A}\nB) {B}\nC) {C}\nD) {D}"
)
ROTATIONS = ["ABCD", "BCDA", "CDAB", "DABC"]
ANSWER = re.compile(r"(?i)ANSWER\s*:\s*([A-D])")


def extract_letter(text: str) -> str:
    m = ANSWER.search(text)
    return m.group(1) if m else ""


class GpqaDiamond(SampledBenchmark):
    name = "gpqa_diamond"
    pinned_version = "idavidrein/gpqa gpqa_diamond.csv (OpenCompass parity)"
    default_bank_sha256 = "242465c0481e5cacef9c7a7c558f46e71b7eef8f733d93309d63cc907523ccab"
    default_samples = 4
    default_max_tokens = 32768

    def questions(self) -> list[tuple[str, str, Any, dict[str, Any]]]:
        bank = []
        with self.path().open(encoding="utf-8") as f:
            for row in csv.reader(f, delimiter=","):
                if row[7] == "Question":
                    continue
                k = len(bank) + 1
                options = row[8:12]  # correct answer first in CSV
                entry: dict[str, Any] = {"question": row[7]}
                for i, letter in enumerate("ABCD"):
                    entry[letter] = options[ord(ROTATIONS[k % 4][i]) - ord("A")]
                gold = next(letter for letter in "ABCD" if entry[letter] == options[0])
                entry.update({"answer": "", "subdivision": "GPQA_diamond", "idx": len(bank)})
                bank.append(
                    (
                        f"gpqa-{k:03d}",
                        fill(TEMPLATE, entry),
                        gold,
                        {"record_id": row[25] if len(row) > 25 else None},
                    )
                )
        return bank

    def score_answer(self, question_id: str, answer: str, gold: Any, grade_dir: Path) -> dict[str, Any]:
        letter = extract_letter(answer)
        return {"score": 1.0 if letter == gold else 0.0, "extracted": letter, "gold": gold}
