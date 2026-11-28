#!/usr/bin/env python3
"""Short-answer grader for Deep Research benchmarks (normalized string match + LLM equivalence judge)."""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import sys
import time
import unicodedata
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from common.chat_client import JudgeError  # noqa: E402
from common.runner import EvalTask, read_json, write_json  # noqa: E402
from common.stats import bootstrap_ci  # noqa: E402

_CJK = re.compile(r"[\u3400-\u9fff\uf900-\ufaff\U00020000-\U0002ffff]")
_MARKED = re.compile(r"<answer>(.*?)</answer>", re.DOTALL | re.IGNORECASE)

JUDGE_SYSTEM = (
    "You are a strict grader. Decide if the candidate answer is equivalent to the gold answer for the "
    'question. End your reply with ONLY compact JSON: {"correct": true|false, "why": "..."}.'
)

BENCHMARK_SPECS: dict[str, dict[str, str]] = {
    "browsecomp": {"lang": "en", "match": "match_first"},
    "browsecomp_zh": {"lang": "zh", "match": "match_first"},
    "xbench_deepsearch": {"lang": "zh", "match": "llm_only"},
    "hle": {"lang": "en", "match": "llm_only"},
}


def norm(text: str | None) -> str:
    """NFKC lowercase with punctuation and whitespace collapsed."""
    if not text:
        return ""
    text = unicodedata.normalize("NFKC", text).lower()
    text = re.sub(r"[^\w\u4e00-\u9fff]+", " ", text)
    return re.sub(r"\s+", " ", text).strip()


def has_marker(text: str | None) -> bool:
    return bool(_MARKED.search(text or ""))


def clean_answer(text: str | None) -> str:
    """Drop ``<think>`` blocks and extract the last ``<answer>`` block if present."""
    if not text:
        return ""
    stripped = re.sub(r"<think>.*?</think>", "", text, flags=re.DOTALL | re.IGNORECASE).strip()
    marked = _MARKED.findall(stripped)
    return marked[-1].strip() if marked else stripped


def match_rule(gold: str, answer: str) -> str | None:
    """Return the normalized string-match rule name that fires, or ``None``."""
    g, a = norm(gold), norm(answer)
    if not g:
        return None
    if _CJK.search(g):
        return "cjk_contains" if g in a else None
    if re.search(rf"(?<!\w){re.escape(g)}(?!\w)", a):
        return "phrase"
    tokens = g.split()
    if len(tokens) < 2:
        return None
    hits = sum(1 for t in tokens if re.search(rf"(?<!\w){re.escape(t)}(?!\w)", a))
    return "token_overlap_90" if hits / len(tokens) >= 0.9 else None


def short_match(gold: str, answer: str) -> bool:
    return match_rule(gold, answer) is not None


def parse_json_loose(text: str | None) -> dict[str, Any] | None:
    """Extract the last balanced JSON object from an LLM judge response."""
    cleaned = re.sub(r"```(?:json)?|```", "", text or "").strip()
    try:
        data = json.loads(cleaned)
        return data if isinstance(data, dict) else None
    except ValueError:
        pass
    found, depth, start = [], 0, 0
    for i, c in enumerate(cleaned):
        if c == "{":
            if depth == 0:
                start = i
            depth += 1
        elif c == "}" and depth:
            depth -= 1
            if depth == 0:
                found.append(cleaned[start : i + 1])
    for chunk in reversed(found):
        try:
            data = json.loads(chunk)
            if isinstance(data, dict):
                return data
        except ValueError:
            continue
    return None


def load_rows(path: Path) -> list[dict[str, Any]]:
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]


def parse_item(row: dict[str, Any]) -> tuple[str, str, str, dict[str, Any]]:
    """Parse ``(task_id, question, gold, meta)`` from JSONL seed or decrypted dataset rows."""
    task_id = row.get("qid") or row.get("task_id") or row.get("id")
    question = row.get("question") or row.get("prompt") or row.get("task_question")
    gold = row.get("gold_answer") if "gold_answer" in row else row.get("answer", row.get("ground_truth"))
    if not task_id or not question or gold is None or not str(gold).strip():
        raise ValueError(
            f"each JSONL row requires an id, question, and gold answer; got {json.dumps(row, ensure_ascii=False)[:200]}"
        )
    meta = {k: row[k] for k in ("source", "dataset", "lang", "topic") if row.get(k) is not None}
    if isinstance(row.get("meta"), dict):
        for key in ("topic", "category", "subject", "src_id"):
            if row["meta"].get(key) is not None:
                meta[key] = row["meta"][key]
    return str(task_id), str(question).strip(), str(gold).strip(), meta


def _sha16(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()[:16]


class ShortAnswerBenchmark:
    def __init__(
        self,
        benchmark: str,
        tasks_file: Path,
        judge: dict[str, Any] | None = None,
        dry_run: bool = False,
    ):
        if benchmark not in BENCHMARK_SPECS:
            raise ValueError(f"unknown Deep Research benchmark {benchmark!r}; expected one of {sorted(BENCHMARK_SPECS)}")
        spec = BENCHMARK_SPECS[benchmark]
        self.name = benchmark
        self.lang = spec["lang"]
        self.match = spec["match"]
        self.tasks_path = Path(tasks_file).expanduser()
        self.dry_run = dry_run
        default_judge = {
            "model": "claude-sonnet-4-6",
            "temperature": 0.0,
            "max_tokens": 4096,
            "timeout_s": 300.0,
            "attempts": 2,
        }
        self.judge = {**default_judge, **(judge or {})}
        self._gold: dict[str, str] = {}

    def validate(self) -> None:
        if not self.tasks_path.is_file():
            raise FileNotFoundError(f"{self.name}: tasks_file not found: {self.tasks_path}")
        if not self.dry_run:
            if not self.judge.get("api_base"):
                raise ValueError(
                    f"{self.name}: --judge-api-base (or JUDGE_API_BASE) is required to serve {self.judge.get('model')!r}"
                )
            if not self.judge.get("api_key"):
                raise ValueError(f"{self.name}: judge API key is required (--judge-api-key-env / JUDGE_API_KEY)")

    def load_tasks(self, limit: int | None = None) -> list[EvalTask]:
        rows = load_rows(self.tasks_path)
        if limit is not None and limit > 0:
            rows = rows[:limit]
        tasks: list[EvalTask] = []
        for row in rows:
            tid, question, gold, meta = parse_item(row)
            if tid in self._gold:
                raise ValueError(f"{self.name}: duplicate task id {tid!r} in {self.tasks_path}")
            self._gold[tid] = gold
            tasks.append(EvalTask(task_id=tid, prompt=question, meta={"lang": self.lang, **meta}))
        if not tasks:
            raise ValueError(f"{self.name}: {self.tasks_path} holds no tasks")
        return tasks

    def judge_equivalence(self, question: str, gold: str, answer: str) -> dict[str, Any]:
        api_base = str(self.judge["api_base"]).rstrip("/")
        payload = {
            "model": self.judge.get("model"),
            "temperature": float(self.judge.get("temperature", 0.0)),
            "max_tokens": int(self.judge.get("max_tokens", 4096)),
            "messages": [
                {"role": "system", "content": JUDGE_SYSTEM},
                {"role": "user", "content": f"Question: {question}\nGold: {gold}\nCandidate: {answer[:2000]}"},
            ],
        }
        headers = {
            "Content-Type": "application/json",
            "User-Agent": "openai-python/1.0",
            "Authorization": "Bearer " + str(self.judge.get("api_key") or ""),
        }
        attempts, last = int(self.judge.get("attempts", 2)), None
        for attempt in range(1, attempts + 1):
            req = urllib.request.Request(
                api_base + "/chat/completions",
                data=json.dumps(payload).encode("utf-8"),
                headers=headers,
                method="POST",
            )
            try:
                with urllib.request.urlopen(req, timeout=float(self.judge.get("timeout_s", 300))) as resp:
                    data = json.loads(resp.read())
                text = ((data.get("choices") or [{}])[0].get("message") or {}).get("content") or ""
                parsed = parse_json_loose(text)
                if parsed is None or "correct" not in parsed:
                    last = f"judge reply holds no {{\"correct\": ...}} JSON: {text[-300:]!r}"
                else:
                    return {
                        "correct": bool(parsed["correct"]),
                        "why": str(parsed.get("why", ""))[:500],
                        "model": data.get("model") or payload["model"],
                        "usage": data.get("usage"),
                        "attempt": attempt,
                    }
            except urllib.error.HTTPError as exc:
                last = f"judge HTTP {exc.code}: {exc.read()[:300]!r}"
            except (urllib.error.URLError, TimeoutError, ConnectionError, ValueError, OSError) as exc:
                last = f"judge call failed: {type(exc).__name__}: {exc}"
            if attempt < attempts:
                time.sleep(2.0 * attempt)
        raise JudgeError(last or "judge call failed")

    def grade(self, task: EvalTask, task_dir: Path, grade_dir: Path) -> dict[str, Any]:
        meta = read_json(task_dir / "_meta.json") or {}
        gold = self._gold.get(task.task_id)
        if gold is None:
            gold = next(g for tid, _, g, _ in map(parse_item, load_rows(self.tasks_path)) if tid == task.task_id)
        raw = meta.get("deliverable_text") or ""
        answer = clean_answer(raw)
        status = meta.get("status") or ("ok" if not meta.get("error") else "error")
        base = {
            "task_id": task.task_id,
            "graded_ok": True,
            "status": status,
            "answer": answer[:500],
            "answer_marker": has_marker(raw),
        }
        if meta.get("error") or status != "ok" or not answer:
            return {
                **base,
                "score": 0.0,
                "verdict": "incorrect",
                "completed": False,
                "judge": {"method": "skipped", "reason": status if status != "ok" else "empty_answer"},
            }
        rule = match_rule(gold, answer) if self.match == "match_first" else None
        if rule:
            return {
                **base,
                "score": 1.0,
                "verdict": "correct",
                "completed": True,
                "judge": {"method": "match", "rule": rule},
            }
        cache = grade_dir / "judge.json"
        if cache.is_file():
            verdict = json.loads(cache.read_text(encoding="utf-8"))
            if verdict.get("answer_sha") == _sha16(answer):
                return {**base, **verdict["result"]}
        judged = self.judge_equivalence(task.prompt, gold, answer)
        result = {
            "score": 1.0 if judged["correct"] else 0.0,
            "verdict": "correct" if judged["correct"] else "incorrect",
            "completed": True,
            "judge": {"method": "llm", **judged},
        }
        grade_dir.mkdir(parents=True, exist_ok=True)
        cache.write_text(
            json.dumps({"answer_sha": _sha16(answer), "result": result}, ensure_ascii=False, indent=2),
            encoding="utf-8",
        )
        return {**base, **result}

    def aggregate(self, grades: list[dict[str, Any]], planned: int) -> dict[str, Any]:
        valid = [g for g in grades if g.get("graded_ok") and g.get("score") is not None]
        scores = [float(g["score"]) for g in valid]
        complete = len(valid) == planned
        n_correct = sum(1 for g in valid if g.get("score") == 1.0)
        statuses: dict[str, int] = {}
        methods: dict[str, int] = {}
        rules: dict[str, int] = {}
        unmarked = 0
        for g in valid:
            st = g.get("status") or "ok"
            statuses[st] = statuses.get(st, 0) + 1
            method = (g.get("judge") or {}).get("method") or "?"
            methods[method] = methods.get(method, 0) + 1
            if method == "match":
                r = (g.get("judge") or {}).get("rule") or "?"
                rules[r] = rules.get(r, 0) + 1
            if st == "ok" and g.get("answer_marker") is False:
                unmarked += 1
        summary: dict[str, Any] = {
            "benchmark": self.name,
            "planned_tasks": planned,
            "graded_tasks": len(valid),
            "grading_failures": [g["task_id"] for g in grades if not g.get("graded_ok")],
            "complete": complete,
            "metric": "accuracy (correct / all items; unanswered items count as incorrect)",
            "n_correct": n_correct,
            "n_graded": len(valid),
            "accuracy": n_correct / len(valid) if valid else None,
            "accuracy_pct": round(100.0 * n_correct / len(valid), 4) if valid else None,
            "mean_score": sum(scores) / len(scores) if complete and scores else None,
            "partial_mean_score": sum(scores) / len(scores) if scores else None,
            "completion_rate": statuses.get("ok", 0) / len(valid) if valid else None,
            "status_counts": statuses,
            "judge_methods": methods,
            "match_rules": rules,
            "answers_without_marker": unmarked,
            "match_policy": self.match,
        }
        if complete and len(scores) > 1:
            summary["accuracy_95ci"] = bootstrap_ci(scores)
        return summary


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Grade an existing Deep Research run directory.")
    ap.add_argument("--benchmark", required=True, choices=sorted(BENCHMARK_SPECS))
    ap.add_argument("--tasks-file", required=True, help="JSONL file with question and gold answer")
    ap.add_argument("--run-dir", required=True, help="Run directory containing tasks/<id>/_meta.json")
    ap.add_argument("--judge-api-base", default=os.environ.get("JUDGE_API_BASE") or os.environ.get("OPENAI_BASE_URL"))
    ap.add_argument("--judge-api-key-env", default="JUDGE_API_KEY")
    ap.add_argument("--judge-model", default="claude-sonnet-4-6")
    ap.add_argument("--concurrency", type=int, default=16)
    args = ap.parse_args(argv)

    judge_key = os.environ.get(args.judge_api_key_env) or os.environ.get("OPENAI_API_KEY") or ""
    bench = ShortAnswerBenchmark(
        benchmark=args.benchmark,
        tasks_file=Path(args.tasks_file),
        judge={"api_base": args.judge_api_base, "api_key": judge_key, "model": args.judge_model},
    )
    bench.validate()
    tasks = bench.load_tasks()
    from common.runner import run_batch

    summary = run_batch(
        run_dir=Path(args.run_dir),
        tasks=tasks,
        generate_fn=None,
        grade_fn=bench.grade,
        aggregate_fn=bench.aggregate,
        manifest_info={"domain": "deep_research", "benchmark": args.benchmark, "judge_model": args.judge_model},
        grade_concurrency=args.concurrency,
        only_grade=True,
    )
    write_json(Path(args.run_dir) / "summary.json", summary)
    print(json.dumps(summary, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
