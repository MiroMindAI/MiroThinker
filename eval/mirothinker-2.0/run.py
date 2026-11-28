#!/usr/bin/env python3
"""Unified evaluation entry point for MiroThinker-2.0 preview across all 16 benchmarks."""

from __future__ import annotations

import argparse
import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

# (domain, canonical_benchmark_id, summary)
BENCHMARK_REGISTRY: dict[str, tuple[str, str]] = {
    # Coding
    "terminal_bench_2_1": ("coding", "Terminal-Bench 2.1 (89 tasks)"),
    "swe_pro_v2": ("coding", "SWE-bench Pro v2.0.0 (642 tasks)"),
    "swe_verified": ("coding", "SWE-bench Verified (500 tasks)"),
    # Work
    "gdpval": ("work", "GDPval gold subset (220 tasks)"),
    "jobbench": ("work", "JobBench main split (65 tasks)"),
    "workspace_bench_lite": ("work", "Workspace-Bench Lite (100 tasks)"),
    # Deep Research
    "browsecomp": ("deep_research", "BrowseComp full (1,266 tasks)"),
    "browsecomp_zh": ("deep_research", "BrowseComp-ZH full (289 tasks)"),
    "xbench_deepsearch": ("deep_research", "xBench-DeepSearch 2510 (100 tasks)"),
    "hle": ("deep_research", "HLE text-only (2,158 tasks)"),
    # General
    "aime2026": ("general", "AIME 2026 (30 tasks, avg@8)"),
    "hmmt_feb2026": ("general", "HMMT February 2026 (33 tasks, avg@8)"),
    "gpqa_diamond": ("general", "GPQA Diamond (198 tasks, avg@4)"),
    "ifbench": ("general", "IFBench full (294 tasks, avg@4)"),
    "aa_lcr": ("general", "AA-LCR v1.1 (100 tasks, avg@4)"),
    "mmlu_pro": ("general", "MMLU-Pro full (12,032 tasks, avg@1)"),
}

ALIASES: dict[str, str] = {
    "terminal_bench": "terminal_bench_2_1",
    "tb21": "terminal_bench_2_1",
    "swebench_pro": "swe_pro_v2",
    "swe_bench_pro": "swe_pro_v2",
    "swebench_verified": "swe_verified",
    "swe_bench_verified": "swe_verified",
    "workspace_bench": "workspace_bench_lite",
    "xbench": "xbench_deepsearch",
    "aime": "aime2026",
    "hmmt": "hmmt_feb2026",
    "gpqa": "gpqa_diamond",
}


def resolve_benchmark(name: str) -> tuple[str, str]:
    key = name.strip().lower().replace("-", "_")
    if "/" in key:
        key = key.split("/", 1)[1]
    key = ALIASES.get(key, key)
    if key not in BENCHMARK_REGISTRY:
        valid = ", ".join(BENCHMARK_REGISTRY)
        raise SystemExit(f"Unknown benchmark {name!r}. Supported benchmarks: {valid}")
    return key, BENCHMARK_REGISTRY[key][0]


def print_benchmarks() -> None:
    current_domain = None
    for bench, (domain, desc) in BENCHMARK_REGISTRY.items():
        if domain != current_domain:
            if current_domain is not None:
                print()
            print(f"[{domain}]")
            current_domain = domain
        print(f"  {bench:<22} {desc}")


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(
        description="Run MiroThinker-2.0 preview evaluation with official per-benchmark presets."
    )
    ap.add_argument("-b", "--benchmark", help="Benchmark name (run with --list to see all 16 benchmarks)")
    ap.add_argument("--list", action="store_true", help="List all supported benchmarks and exit")
    ap.add_argument(
        "-d",
        "--data",
        default=None,
        help="Dataset file or directory (optional on General benchmarks, which download from Hugging Face)",
    )
    ap.add_argument("-m", "--model", default="miromind-ai/MiroThinker-2.0-preview", help="Served model ID")
    ap.add_argument(
        "--api-base",
        default=os.environ.get("OPENAI_BASE_URL", "http://127.0.0.1:8000/v1"),
        help="OpenAI-compatible model endpoint URL",
    )
    ap.add_argument("-o", "--output-dir", default=None, help="Output directory (default: runs/<benchmark>)")
    ap.add_argument(
        "--raven-root",
        default=os.environ.get("RAVEN_ROOT"),
        help="Path to Raven checkout for agentic domains (or set RAVEN_ROOT)",
    )
    ap.add_argument("-c", "--concurrency", type=int, default=None, help="Concurrent evaluation workers")
    ap.add_argument("--limit", type=int, default=None, help="Evaluate only the first N tasks")
    ap.add_argument("--only-generate", action="store_true", help="Run generation only without grading")
    ap.add_argument("--only-grade", action="store_true", help="Grade an existing output directory")
    args = ap.parse_args(argv)

    if args.list:
        print_benchmarks()
        return 0
    if not args.benchmark:
        ap.error("--benchmark is required (or pass --list to view supported benchmarks)")

    benchmark, domain = resolve_benchmark(args.benchmark)
    output_dir = args.output_dir or f"runs/{benchmark}"

    if domain != "general" and not args.data:
        ap.error(f"--data is required for {benchmark} ({domain} domain)")

    forwarded = [
        "--benchmark",
        benchmark,
        "--model",
        args.model,
        "--api-base",
        args.api_base,
        "--output-dir",
        output_dir,
    ]
    if args.data:
        forwarded += ["--data", args.data]
    if domain in ("coding", "deep_research", "work") and args.raven_root:
        forwarded += ["--raven-root", args.raven_root]
    if args.concurrency is not None:
        forwarded += ["--concurrency", str(args.concurrency)]
    if args.limit is not None:
        forwarded += ["--limit", str(args.limit)]
    if args.only_generate:
        forwarded.append("--only-generate")
    if args.only_grade:
        forwarded.append("--only-grade")

    if domain == "general":
        from general.run_general import main as domain_main
    elif domain == "deep_research":
        from deep_research.run_research import main as domain_main
    elif domain == "work":
        from work.run_work import main as domain_main
    else:
        from coding.run_coding import main as domain_main

    return domain_main(forwarded)


if __name__ == "__main__":
    raise SystemExit(main())
