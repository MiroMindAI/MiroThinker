# MiroThinker-2.0 preview Evaluation

This directory contains the evaluation runners, graders, and protocol settings of **[MiroThinker-2.0 preview](https://huggingface.co/miromind-ai/MiroThinker-2.0-preview)**, as described in the technical report.

<!-- TODO(2.0): link the technical report once it is public. -->

## Quick Start

### 1. Serve the Model

Start an OpenAI-compatible server with Qwen3 reasoning and native tool-call parsing enabled:

```bash
vllm serve miromind-ai/MiroThinker-2.0-preview \
  --served-model-name miromind-ai/MiroThinker-2.0-preview \
  --tensor-parallel-size 2 \
  --max-model-len 262144 \
  --reasoning-parser qwen3 \
  --enable-auto-tool-choice \
  --tool-call-parser qwen3_coder \
  --port 8000
```

### 2. Install

```bash
cd eval/mirothinker-2.0
uv venv .venv --python 3.12 && source .venv/bin/activate
uv pip install -e ".[general,work,coding,dev]"

# Required for agentic evaluations (Coding, Work, and Deep research):
git clone -b feat/mirothinker2_harness https://github.com/EverMind-AI/Raven.git /path/to/Raven
export RAVEN_ROOT=/path/to/Raven
```

### 3. Run Evaluations

All sixteen benchmarks share a single entry point (`run.py`) with built-in per-benchmark presets. Re-running on an existing `--output-dir` resumes unfinished tasks automatically:

```bash
# View all 16 supported benchmark IDs
python run.py --list

# General benchmark (downloads the dataset from Hugging Face when --data is omitted)
python run.py \
  --benchmark aime2026 \
  --model miromind-ai/MiroThinker-2.0-preview \
  --api-base http://localhost:8000/v1 \
  --output-dir runs/aime2026

# Agentic benchmark (Coding / Work / Deep research)
python run.py \
  --benchmark browsecomp \
  --data /path/to/browsecomp.jsonl \
  --model miromind-ai/MiroThinker-2.0-preview \
  --api-base http://localhost:8000/v1 \
  --output-dir runs/browsecomp
```

## Protocol

For our agentic evaluations we use [Raven](https://github.com/EverMind-AI/Raven/tree/feat/mirothinker2_harness), the harness that also produces our training trajectories, and each domain uses the Raven agent of that domain. Coding uses Raven-Code, whose tools are a shell and file tools. Work uses the office build of the same agent, with a shell, file tools, web search, and page fetch. Deep research uses the research agent of Raven in its `max` mode, with web search and page fetch only. The general benchmarks are not agentic: each sample is a single chat completion without tools.

On all benchmarks we sample with a temperature of 1.0, top-p of 0.95, and top-k of 20, and keep thinking enabled. Every result is a score between 0 and 100: the pass rate on the coding benchmarks, the rubric score on the work benchmarks, and the accuracy on the deep-research and general benchmarks. `avg@k` denotes the mean over *k* independent runs. The one exception is GDPval, which is reported as an Elo rating computed from pairwise comparisons of the deliverables.

## Benchmarks

*Tasks* is the number of tasks we run; *Runs* is the number of independent runs *k* in our evaluation (`avg@k`).

| Domain | Benchmark | `--benchmark` | Version / subset | Tasks | Runs | Scoring |
|:--|:--|:--|:--|--:|--:|:--|
| [Coding](coding/README.md) | Terminal-Bench | `terminal_bench_2_1` | 2.1 | 89 | 5 | tests of the task |
| | SWE-bench Pro | `swe_pro_v2` | v2.0.0 | 642 | 3 | hidden tests |
| | SWE-bench Verified | `swe_verified` | full | 500 | 3 | hidden tests |
| [Work](work/README.md) | GDPval | `gdpval` | gold subset | 220 | 1 | Elo, pairwise LLM judge |
| | JobBench | `jobbench` | main split | 65 | 1 | rubric, LLM judge |
| | Workspace-Bench | `workspace_bench_lite` | Lite | 100 | 1 | rubric, LLM judge |
| [Deep research](deep_research/README.md) | BrowseComp | `browsecomp` | full | 1,266 | 1 | string match, then LLM judge |
| | BrowseComp-ZH | `browsecomp_zh` | full | 289 | 1 | string match, then LLM judge |
| | xBench-DeepSearch | `xbench_deepsearch` | 2510 | 100 | 1 | LLM judge |
| | HLE | `hle` | text-only | 2,158 | 1 | LLM judge |
| [General](general/README.md) | AIME | `aime2026` | 2026 | 30 | 8 | rule-based answer check |
| | HMMT | `hmmt_feb2026` | February 2026 | 33 | 8 | rule-based answer check |
| | GPQA | `gpqa_diamond` | Diamond | 198 | 4 | exact match |
| | IFBench | `ifbench` | full | 294 | 4 | instruction checkers |
| | AA-LCR | `aa_lcr` | v1.1 | 100 | 4 | LLM judge |
| | MMLU-Pro | `mmlu_pro` | full | 12,032 | 1 | exact match |

## Domains

- **[Coding (`coding/`)](coding/README.md)** — Raven-Code retains prior thoughts in context inside per-task containers. Terminal-Bench 2.1 runs with an egress proxy that blocks the benchmark repository and its mirrors; a passing run that retrieved tests or the reference solution counts as a failure. Both SWE-bench variants run offline (`--network none`) and use their respective test-suite graders.
- **[Work (`work/`)](work/README.md)** — Each task runs in a fresh container (`work/Dockerfile.raven-work`) with an office suite and document libraries. Rubrics and reference deliverables are hidden from the agent. GDPval Elo ratings come from pairwise deliverable comparisons anchored to Artificial Analysis GDPval-AA v2.1 (`work/gdpval_elo/`); JobBench and Workspace-Bench Lite report rubric scores.
- **[Deep research (`deep_research/`)](deep_research/README.md)** — Raven's `max` research agent uses web search and condensed page fetch, with guards blocking dataset hosts and pages that reproduce question text. Claude Sonnet 4.6 grades answers against the reference at temperature 0, after normalized string matching on BrowseComp and BrowseComp-ZH.
- **[General (`general/`)](general/README.md)** — Single-turn chat completions with one user message, no system prompt, and no tools, following [OpenCompass](https://github.com/open-compass/opencompass) prompts and graders; only the answer after thinking is graded.
