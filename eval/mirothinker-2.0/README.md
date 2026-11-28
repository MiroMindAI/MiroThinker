# MiroThinker-2.0-preview Evaluation Protocol

This document records how the scores of MiroThinker-2.0-preview in the technical report were produced, so that they can be reproduced and compared.

<!-- TODO(2.0): link the technical report and the Raven harness once they are public. -->

All agentic results were produced with the **Raven** harness, which is also the harness that produced the training trajectories. Each domain uses the Raven agent of that domain. The deep-research benchmarks can also be run with the MiroFlow agent in this repository (see [Deep research](#deep-research)), but scores obtained there may differ from the reported ones.

## Sampling

All benchmarks use the same sampling settings, with thinking enabled:

| Parameter | Value |
|:--|:--|
| `temperature` | 1.0 |
| `top_p` | 0.95 |
| `top_k` | 20 |
| `max_tokens` (per request) | 65,536 on coding; 32,768 on the others (81,920 on AIME and HMMT) |
| `presence_penalty` | 1.5 on work, deep research, and general (none on JobBench) |

Every score is between 0 and 100: the pass rate on coding, the rubric score on work, and the accuracy on deep research and general benchmarks. GDPval is the exception and is reported as an Elo rating. avg@k is the mean over k independent runs.

## Benchmarks

| Domain | Benchmark | Version / subset | Tasks | Runs (k) | Scoring |
|:--|:--|:--|--:|--:|:--|
| Coding | Terminal-Bench | 2.1 | 89 | 5 | tests of the task |
| Coding | SWE-bench Pro | v2.0.0 | 642 | 3 | hidden tests |
| Coding | SWE-bench Verified | full | 500 | 3 | hidden tests |
| Work | GDPval | gold subset | 220 | 1 | Elo, pairwise LLM judge |
| Work | JobBench | main split | 65 | 1 | rubric, LLM judge |
| Work | Workspace-Bench | Lite | 100 | 1 | rubric, LLM judge |
| Deep research | BrowseComp | full | 1,266 | 1 | string match, then LLM judge |
| Deep research | BrowseComp-ZH | full | 289 | 1 | string match, then LLM judge |
| Deep research | xBench-DeepSearch | 2510 | 100 | 1 | LLM judge |
| Deep research | HLE | text-only | 2,158 | 1 | LLM judge |
| General | AIME | 2026 | 30 | 8 | rule-based answer check |
| General | HMMT | February 2026 | 33 | 8 | rule-based answer check |
| General | GPQA | Diamond | 198 | 4 | exact match |
| General | IFBench | full | 294 | 4 | instruction checkers |
| General | AA-LCR | v1.1 | 100 | 4 | LLM judge |
| General | MMLU-Pro | full | 12,032 | 1 | exact match |

## Coding

- **Agent**: Raven-Code 0.2.4, with a shell and file tools.
- **Context**: prior thoughts are retained in a 200K-token context; 65,536 output tokens per request.
- **Terminal-Bench 2.1**: four hours and one CPU core per task. A proxy blocks the benchmark repository and its mirrors; a passing run that retrieved the tests or the reference solution counts as a failure.
- **SWE-bench Pro / Verified**: the benchmark graders, with 9,000 seconds, one CPU core, 4 GB of memory, and no network access.

## Work

- **Agent**: the office build of Raven-Code 0.2.4. Each task runs in a fresh container with two CPU cores, 8 GB of memory, an office suite, and document libraries. Tools: file tools, a shell, and a to-do list. GDPval and JobBench also allow web search and page fetch; Workspace-Bench Lite is offline.
- **Context**: 262,144 tokens. Output is capped at 32,768 tokens per request with a presence penalty of 1.5, except on JobBench (65,536 tokens, no penalty).
- **Budgets**: JobBench and Workspace-Bench Lite allow 500 turns, with limits of six and four hours respectively.
- Rubrics and reference deliverables are hidden from the agent.
- **GDPval**: Elo ratings from a round robin over 220 tasks with a two-hour cutoff. The primary judge is GPT-6.1-Sol (medium reasoning), with Gemini-3.8-Flash for audio and video. Ratings are anchored to the Artificial Analysis GDPval-AA v2.1 scores of Qwen3.6-35B-A3B (898.86) and Qwen3.8-27B (Medium; 1390.87). The 95% interval for MiroThinker-2.0-preview is 1210–1325.
- **JobBench**: the official judge script with Grok 4.3; a block earns its weight only if every criterion passes.
- **Workspace-Bench Lite**: the fraction of rubric items passed under its Seed 2.0 Lite agent judge.

## Deep research

- **Agent**: the Raven research agent in `max` mode, with web search and page fetch only. Fetched pages are condensed by DeepSeek-V4.1-Flash according to the agent's request.
- **Limits**: 262,144 context tokens, 32,768 output tokens per request, 8,192 thinking tokens, and a presence penalty of 1.5.
- **Budgets**: 300 tool calls and 24,000 seconds per question, with up to five restarts after answer review. Missing answers count as incorrect.
- **Grading**: Claude Sonnet 4.6 grades against the reference at temperature 0. BrowseComp and BrowseComp-ZH first accept normalised string matches.
- **Leakage guard**: results from the dataset host are blocked, as are pages that reproduce 60 consecutive characters of the question.

### Running the deep-research benchmarks with MiroFlow

The closest MiroFlow setting is [`mirothinker_2.0_max300`](../../apps/miroflow-agent/conf/agent/mirothinker_2.0_max300.yaml) with the [`mirothinker-2.0`](../../apps/miroflow-agent/conf/llm/mirothinker-2.0.yaml) LLM config:

```bash
cd apps/miroflow-agent
LLM_CONFIG="mirothinker-2.0" \
LLM_MODEL="MiroThinker-2.0-preview" \
BASE_URL="http://localhost:61002/v1" \
AGENT_SET="mirothinker_2.0_max300" \
NUM_RUNS=1 \
bash scripts/run_evaluate_multiple_runs_browsecomp.sh
```

Known differences from the reported protocol:

- MiroFlow grades with GPT-4.1 (o3-mini on HLE), not Claude Sonnet 4.6, and has no string-match pre-check.
- MiroFlow's leakage guard is a URL block list; it does not filter pages that reproduce the question.
- The thinking budget of 8,192 tokens is not enforced.
- Check that the xBench-DeepSearch data you download is the 2510 release.

<!-- TODO(2.0): confirm that MiroThinker-2.0-preview works with MiroFlow's tool-call format before publishing this section. -->

## General

The general benchmarks are not agentic. Each sample is one chat completion with a single user message, no system prompt, and no tools; the prompts and graders follow [OpenCompass](https://github.com/open-compass/opencompass). Only the answer after the thinking is graded.

- **AIME 2026 / HMMT February 2026**: the problem sets of MathArena, scored by a rule-based check of mathematical equivalence.
- **GPQA Diamond / MMLU-Pro**: exact match of the chosen option.
- **IFBench**: its instruction checkers.
- **AA-LCR**: an LLM judge (GPT-5.6-Luna) with the judge prompt of the benchmark.
