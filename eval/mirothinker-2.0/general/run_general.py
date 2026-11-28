#!/usr/bin/env python3
"""Run and grade single-turn General benchmarks (AIME 2026, HMMT Feb 2026, GPQA, IFBench, AA-LCR, MMLU-Pro)."""

from __future__ import annotations

import argparse
import json
import os
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from common.chat_client import ChatError, ModelEndpoint, post_chat, preflight_endpoint  # noqa: E402
from common.runner import EvalTask, run_batch  # noqa: E402
from general.benchmarks import BENCHMARKS  # noqa: E402


def generate_chat_task(
    task: EvalTask,
    task_dir: Path,
    endpoint: ModelEndpoint,
    sampling: dict,
    timeout_s: float = 7200.0,
) -> dict:
    control = task_dir / "control"
    control.mkdir(parents=True, exist_ok=True)
    for stale in ("request.json", "response.json"):
        (control / stale).unlink(missing_ok=True)
    payload = {
        "model": endpoint.name,
        "messages": [{"role": "user", "content": task.prompt}],
        **sampling,
    }
    wire = json.loads(json.dumps(payload))
    (control / "request.json").write_text(json.dumps(wire, ensure_ascii=False, indent=2), encoding="utf-8")
    problems = [
        f"{k}={wire.get(k)!r} on wire, expected {v!r}" for k, v in sampling.items() if wire.get(k) != v
    ]
    check = {
        "ok": not problems,
        "problems": problems,
        "sampling_on_wire": {k: wire.get(k) for k in sampling},
        "system_prompt": wire["messages"][0]["role"] == "system",
    }
    started = time.monotonic()
    try:
        reply = post_chat(endpoint, payload, timeout=timeout_s)
    except ChatError as exc:
        return {
            "error": str(exc),
            "failure": {"category": exc.category, "detail": str(exc)[:300]},
            "deliverable_text": "",
            "usage": {},
            "llm_http_requests": 1,
            "offered_tools": [],
            "harness_check": check,
            "elapsed_s": round(time.monotonic() - started, 3),
        }
    (control / "response.json").write_text(json.dumps(reply, ensure_ascii=False, indent=2), encoding="utf-8")
    choice = reply["choices"][0]
    message = choice["message"]
    content = message.get("content") or ""
    has_reasoning_field = ("reasoning_content" in message and message["reasoning_content"] is not None) or (
        "reasoning" in message and message["reasoning"] is not None
    )
    reasoning = message.get("reasoning_content") or message.get("reasoning") or ""
    check["served_model"] = reply.get("model")
    return {
        "error": None,
        "failure": None,
        "deliverable_text": content,
        "finish_reason": choice.get("finish_reason"),
        "reasoning_split": has_reasoning_field,
        "reasoning_chars": len(reasoning),
        "usage": reply.get("usage") or {},
        "llm_http_requests": 1,
        "steps": 1,
        "offered_tools": [],
        "harness_check": check,
        "elapsed_s": round(time.monotonic() - started, 3),
    }


HF_DEFAULT_SOURCES: dict[str, dict[str, str]] = {
    "aime2026": {
        "repo_id": "MathArena/aime_2026",
        "filename": "data/train-00000-of-00001.parquet",
        "revision": "03fcf65",
    },
    "hmmt_feb2026": {
        "repo_id": "MathArena/hmmt_feb_2026",
        "filename": "data/train-00000-of-00001.parquet",
        "revision": "589a53f",
    },
    "gpqa_diamond": {
        "repo_id": "Idavidrein/gpqa",
        "filename": "gpqa_diamond.csv",
        "revision": "main",
    },
    "mmlu_pro": {
        "repo_id": "TIGER-Lab/MMLU-Pro",
        "filename": "data/test-00000-of-00001.parquet",
        "revision": "5ba04ec",
    },
    "ifbench": {
        "repo_id": "allenai/IFBench",
        "filename": "data/IFBench_test.jsonl",
        "revision": "8a66c06",
    },
    "aa_lcr": {
        "repo_id": "ArtificialAnalysis/AA-LCR",
        "filename": "AA-LCR_Dataset.csv",
        "docs_filename": "extracted_text/AA-LCR_extracted-text.zip",
        "revision": "9a77ef5",
    },
}


GENERAL_SAMPLING: dict[str, float | int] = {
    "temperature": 1.0,
    "top_p": 0.95,
    "top_k": 20,
    "min_p": 0.0,
    "presence_penalty": 1.5,
    "repetition_penalty": 1.0,
}


def resolve_default_files(benchmark: str, data_path: str | None) -> tuple[str, str | None]:
    docs_file = os.environ.get("AA_LCR_DOCS_FILE")
    data_file = data_path
    if data_path and Path(data_path).is_dir():
        root = Path(data_path)
        spec_name = Path(HF_DEFAULT_SOURCES[benchmark]["filename"]).name
        cand = root / spec_name
        data_file = str(cand if cand.is_file() else root / HF_DEFAULT_SOURCES[benchmark]["filename"])
        if benchmark == "aa_lcr" and not docs_file:
            for rel in ("extracted_text/AA-LCR_extracted-text.zip", "AA-LCR_extracted-text.zip", "extracted_text"):
                if (root / rel).exists():
                    docs_file = str(root / rel)
                    break

    if data_file and (benchmark != "aa_lcr" or docs_file):
        return data_file, docs_file

    spec = HF_DEFAULT_SOURCES[benchmark]
    from huggingface_hub import hf_hub_download

    resolved_data = data_file or hf_hub_download(
        repo_id=spec["repo_id"],
        filename=spec["filename"],
        revision=spec["revision"],
        repo_type="dataset",
    )
    resolved_docs = docs_file
    if benchmark == "aa_lcr" and not resolved_docs:
        resolved_docs = hf_hub_download(
            repo_id=spec["repo_id"],
            filename=spec["docs_filename"],
            revision=spec["revision"],
            repo_type="dataset",
        )
    return resolved_data, resolved_docs


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--benchmark", required=True, choices=sorted(BENCHMARKS), help="General benchmark name")
    ap.add_argument(
        "--data",
        "--data-file",
        "--data-path",
        dest="data",
        default=None,
        help="Local dataset file or directory (downloads from Hugging Face when omitted)",
    )
    ap.add_argument("--output-dir", required=True, help="Run output directory (resumable)")
    ap.add_argument("--api-base", default=os.environ.get("OPENAI_BASE_URL", "http://127.0.0.1:8000/v1"))
    ap.add_argument("--model", default="miromind-ai/MiroThinker-2.0-preview", help="Served model ID")
    ap.add_argument("--concurrency", type=int, default=32, help="Concurrent generation requests")
    ap.add_argument("--limit", type=int, default=None, help="Evaluate only the first N questions")
    ap.add_argument("--samples", type=int, default=None, help="Override runs k per question (avg@k)")
    ap.add_argument("--only-generate", action="store_true")
    ap.add_argument("--only-grade", action="store_true")
    args = ap.parse_args(argv)

    cls = BENCHMARKS[args.benchmark]
    data_file, docs_file = resolve_default_files(args.benchmark, args.data)
    params: dict = {"data_file": data_file}
    if docs_file:
        params["docs_file"] = docs_file
    if args.samples is not None:
        params["samples"] = args.samples
    if os.environ.get("SKIP_BANK_CHECK") == "1":
        params["bank_sha256"] = None

    judge_cfg: dict = {}
    if args.benchmark == "aa_lcr":
        judge_cfg = {
            "api_base": os.environ.get("JUDGE_API_BASE") or os.environ.get("OPENAI_BASE_URL"),
            "api_key": os.environ.get("JUDGE_API_KEY") or os.environ.get("OPENAI_API_KEY") or "",
            "model": os.environ.get("JUDGE_MODEL", "gpt-5.6-luna"),
            "temperature": 0.0,
            "max_tokens": 16384,
        }

    bench = cls(params=params, judge=judge_cfg, dry_run=args.only_generate)
    bench.validate()
    tasks = bench.load_tasks(limit=args.limit)

    sampling = {**GENERAL_SAMPLING, "max_tokens": cls.default_max_tokens}
    endpoint = ModelEndpoint(
        name=args.model,
        api_base=args.api_base,
        api_key=os.environ.get("OPENAI_API_KEY") or "EMPTY",
    )

    if os.environ.get("PREFLIGHT_ENDPOINT") == "1" and not args.only_grade:
        report = preflight_endpoint(endpoint, sampling)
        print("Preflight OK:", json.dumps(report, ensure_ascii=False), flush=True)

    summary = run_batch(
        run_dir=Path(args.output_dir),
        tasks=tasks,
        generate_fn=(
            None
            if args.only_grade
            else lambda task, tdir: generate_chat_task(task, tdir, endpoint, sampling, timeout_s=7200.0)
        ),
        grade_fn=bench.grade,
        aggregate_fn=bench.aggregate,
        manifest_info={
            "domain": "general",
            "benchmark": bench.describe(),
            "model": {"name": endpoint.name, "api_base": endpoint.api_base},
            "sampling": sampling,
        },
        concurrency=args.concurrency,
        grade_concurrency=min(args.concurrency, 16),
        max_attempts=3,
        only_grade=args.only_grade,
        only_generate=args.only_generate,
    )
    print(json.dumps(summary, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
