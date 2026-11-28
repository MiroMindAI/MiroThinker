"""AA-LCR (Artificial Analysis Long Context Reasoning) v1.1: 100 long-document questions (~100K tokens each).

Follows the published ArtificialAnalysis/AA-LCR v1.1 methodology:
- Documents in ``data_source_filenames`` order wrapped with ``BEGIN DOCUMENT i:`` / ``END DOCUMENT i``.
- UTF-8 filename recovery + NFC Unicode normalization when reading ``AA-LCR_extracted-text.zip``.
- Verbatim AA-LCR v1.1 equality-judge system and user prompts (graded with GPT-5.6-Luna in the technical report).
"""

from __future__ import annotations

import csv
import hashlib
import json
import re
import unicodedata
import zipfile
from pathlib import Path
from typing import Any

from common.chat_client import judge_chat
from common.stats import sha256_file

from .common import SampledBenchmark, fill

JUDGE_SYSTEM = (
    'Decide whether the CANDIDATE ANSWER is correct or incorrect against the OFFICIAL ANSWER.\n'
    'Note the following points when assessing correctness:\n'
    '\n'
    '- Numbers should still match when they are the same value written differently, e.g., a\n'
    '  percentage, a count of percentage points, and the equivalent decimal fraction are the same\n'
    '  value: 0.675, "67.5%" and "67.5 percentage points" all match. So do different scales\n'
    '  (thousand, million, bn) and different notations (thousands separators, currency symbols,\n'
    '  LaTeX markup, and numbers written as words).\n'
    '- Where the question asks for a particular format (e.g., a percentage, a number of decimal\n'
    '  places, a unit, a rounding, or an ordering) the CANDIDATE ANSWER must meet it. If the\n'
    '  question asks for no particular format, accept any equivalent form.\n'
    '- In cases where the question asks for an ordered list, a title, honorific or article added\n'
    '  to an entry in the CANDIDATE ANSWER can change where that entry sorts. Accept the ordering\n'
    '  if it is correct either with those additions or without them.\n'
    '- Grade the value the CANDIDATE ANSWER finally commits to, and it must commit to one. Values\n'
    '  reached while working, and alternatives it considers and sets aside, do not count. If it\n'
    '  offers several values without selecting one, it is incorrect even if one of them is right.\n'
    '  Hedging is fine as long as one clearly definitive answer is given.'
)

JUDGE_USER = (
    'Assess whether the following CANDIDATE ANSWER is CORRECT or INCORRECT.\n'
    'For the CANDIDATE ANSWER to be correct, it must be consistent with the OFFICIAL ANSWER.\n'
    '\n'
    'The question, for reference only: START QUESTION {question}\n'
    '\n'
    'END QUESTION\n'
    '\n'
    'The OFFICIAL ANSWER: {official_answer}\n'
    '\n'
    'END OFFICIAL ANSWER\n'
    '\n'
    'BEGIN CANDIDATE ANSWER TO ASSESS\n'
    '\n'
    '{candidate_answer}\n'
    '\n'
    'END CANDIDATE ANSWER TO ASSESS\n'
    '\n'
    'Reply as JSON, with a verdict of CORRECT or INCORRECT.'
)

VERDICT_WORD = re.compile(r"\b(INCORRECT|CORRECT)\b")


def build_prompt(docs: list[str], question: str) -> str:
    documents_text = "\n\n".join(f"BEGIN DOCUMENT {i + 1}:\n{doc}\nEND DOCUMENT {i + 1}" for i, doc in enumerate(docs))
    return (
        "BEGIN INPUT DOCUMENTS\n\n"
        + documents_text
        + "\n\nEND INPUT DOCUMENTS\n\n"
        + "Answer the following question using the input documents provided above.\n\n"
        + "START QUESTION\n\n"
        + question
        + "\n\nEND QUESTION\n"
    )


def judge_messages(question: str, gold: str, answer: str) -> list[dict[str, str]]:
    user = fill(JUDGE_USER, {"question": question, "official_answer": gold, "candidate_answer": answer})
    return [{"role": "system", "content": JUDGE_SYSTEM}, {"role": "user", "content": user}]


def parse_verdict(text: str) -> str | None:
    text = text or ""
    decoder = json.JSONDecoder()
    for m in re.finditer(r"\{", text):
        try:
            obj, _ = decoder.raw_decode(text[m.start() :])
        except ValueError:
            continue
        if isinstance(obj, dict):
            for key, value in obj.items():
                if str(key).lower() == "verdict" and str(value).strip().upper() in ("CORRECT", "INCORRECT"):
                    return str(value).strip().upper()
    words = set(VERDICT_WORD.findall(text))
    return words.pop() if len(words) == 1 else None


def _norm(name: str) -> str:
    return unicodedata.normalize("NFC", name)


def _utf8_name(name: str) -> str:
    try:
        return name.encode("cp437").decode("utf-8")
    except (UnicodeEncodeError, UnicodeDecodeError):
        return name


class Documents:
    def __init__(self, path: Path):
        self.path = path
        self._zip_names: dict[str, str] | None = None
        if path.is_file():
            with zipfile.ZipFile(path) as z:
                self._zip_names = {}
                for info in z.infolist():
                    name = info.filename if info.flag_bits & 0x800 else _utf8_name(info.filename)
                    self._zip_names[_norm(name)] = info.filename
        elif path.is_dir():
            self._root = path / "lcr" if (path / "lcr").is_dir() else path
            self._dir_names = {
                _norm(_utf8_name(str(p.relative_to(self._root)))): p
                for p in self._root.rglob("*")
                if p.is_file()
            }
        else:
            raise FileNotFoundError(f"aa_lcr: docs_file {path} not found")

    def read(self, category: str, set_id: str, filename: str) -> str:
        rel = _norm(f"{category}/{set_id}/{filename}")
        if self._zip_names is not None:
            name = self._zip_names.get("lcr/" + rel) or self._zip_names.get(rel)
            if name is None:
                raise FileNotFoundError(f"aa_lcr: {rel} not in {self.path}")
            with zipfile.ZipFile(self.path) as z:
                return z.read(name).decode("utf-8")
        p = self._dir_names.get(rel)
        if p is None:
            raise FileNotFoundError(f"aa_lcr: {rel} not under {self._root}")
        return p.read_text(encoding="utf-8")


class AaLcr(SampledBenchmark):
    name = "aa_lcr"
    pinned_version = "ArtificialAnalysis/AA-LCR v1.1 (revision 9a77ef5)"
    default_bank_sha256 = "35017aa566af1e951e20e8050691ea51cf84fac7ce4b57440edcdb5555b7e485"
    default_samples = 4
    default_max_tokens = 32768

    def __init__(self, params: dict[str, Any], judge: dict[str, Any] | None = None, dry_run: bool = False):
        default_judge = {
            "model": "gpt-5.6-luna",
            "temperature": 0.0,
            "max_tokens": 16384,
            "timeout_s": 900,
            "attempts": 3,
        }
        merged_judge = {**default_judge, **(judge or {})}
        super().__init__(params, merged_judge, dry_run=dry_run)
        self._bank: list[tuple[str, str, Any, dict[str, Any]]] | None = None
        self._question: dict[str, str] = {}
        self._category: dict[str, str] = {}

    def docs_path(self) -> Path:
        raw = self.params.get("docs_file")
        if not raw:
            raise ValueError("aa_lcr: docs_file is required (AA-LCR_extracted-text.zip or extracted directory)")
        p = Path(str(raw)).expanduser()
        if not p.exists():
            raise FileNotFoundError(f"aa_lcr: docs_file {p} not found")
        return p

    def check_requirements(self) -> None:
        self.docs_path()
        if not self.dry_run and not self.judge.get("api_base"):
            raise ValueError(
                f"{self.name}: --judge-api-base is required to grade AA-LCR with judge model {self.judge.get('model')!r}"
            )

    def questions(self) -> list[tuple[str, str, Any, dict[str, Any]]]:
        if self._bank is not None:
            return self._bank
        docs = Documents(self.docs_path())
        bank = []
        with self.path().open(encoding="utf-8", newline="") as f:
            for row in csv.DictReader(f):
                qid = f"aa_lcr-{int(row['question_id']):03d}"
                texts = [
                    docs.read(row["document_category"], row["document_set_id"], name)
                    for name in row["data_source_filenames"].split(";")
                ]
                self._question[qid] = row["question"]
                self._category[qid] = row["document_category"]
                bank.append(
                    (
                        qid,
                        build_prompt(texts, row["question"]),
                        row["answer"],
                        {"category": row["document_category"], "document_set": row["document_set_id"]},
                    )
                )
        self._bank = bank
        return bank

    def describe(self) -> dict[str, Any]:
        out = super().describe()
        try:
            p = self.docs_path()
            if p.is_file():
                out["docs_sha256"] = sha256_file(p)
        except (OSError, ValueError):
            pass
        return out

    def load_tasks(self, limit: int | None = None):
        self.questions()
        return super().load_tasks(limit=limit)

    def no_answer(self, question_id: str, gold: Any) -> dict[str, Any]:
        return {
            "score": 0.0,
            "verdict": "INCORRECT",
            "category": self._category.get(question_id),
            "judge": {"method": "skipped"},
        }

    def judge_key(self, answer: str) -> str:
        settings = {
            k: v
            for k, v in sorted(self.judge.items())
            if k not in ("api_base", "api_key", "timeout_s", "attempts", "concurrency")
        }
        return hashlib.sha256(
            json.dumps([answer, settings], ensure_ascii=False, sort_keys=True, default=str).encode("utf-8")
        ).hexdigest()

    def score_answer(self, question_id: str, answer: str, gold: Any, grade_dir: Path) -> dict[str, Any]:
        answer_sha = self.judge_key(answer)
        cache = grade_dir / "judge.json"
        if cache.is_file():
            cached = json.loads(cache.read_text(encoding="utf-8"))
            if cached.get("answer_sha256") == answer_sha:
                return cached["result"]
        judged = judge_chat(self.judge, judge_messages(self._question[question_id], str(gold), answer))
        verdict = parse_verdict(judged["text"])
        result = {
            "score": 1.0 if verdict == "CORRECT" else 0.0,
            "verdict": verdict or "INCORRECT",
            "category": self._category.get(question_id),
            "gold": gold,
            "judge": {
                "method": "llm",
                "parsed": verdict is not None,
                "reply": judged["text"][:300],
                "model": judged["model"],
                "attempt": judged["attempt"],
            },
        }
        grade_dir.mkdir(parents=True, exist_ok=True)
        cache.write_text(
            json.dumps({"answer_sha256": answer_sha, "result": result}, ensure_ascii=False, indent=2),
            encoding="utf-8",
        )
        return result

    def aggregate(self, grades: list[dict[str, Any]], planned: int) -> dict[str, Any]:
        summary = super().aggregate(grades, planned)
        valid = [g for g in grades if g.get("graded_ok") and g.get("score") is not None]
        by_cat: dict[str, list[float]] = {}
        for g in valid:
            by_cat.setdefault(str(g.get("category")), []).append(float(g["score"]))
        summary["category_accuracy"] = {k: round(sum(v) / len(v), 6) for k, v in sorted(by_cat.items())}
        summary["judge_unparsed"] = sum(1 for g in valid if (g.get("judge") or {}).get("parsed") is False)
        if summary["complete"]:
            summary["metric"] = (
                f"mean_score = accuracy over {planned} samples (avg@{summary['samples_per_question']}); "
                "also category_accuracy"
            )
        return summary
