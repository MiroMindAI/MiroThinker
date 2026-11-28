# MiroThinker-2.0 preview Evaluation Settings

This document gives the evaluation settings of MiroThinker-2.0 preview, as described in the technical report.

<!-- TODO(2.0): link the technical report and the Raven harness once they are public. -->

## Protocol

For our agentic evaluations we use Raven, the harness that also produces our training trajectories, and each domain uses the Raven agent of that domain. Coding uses Raven-Code 0.2.4, whose tools are a shell and file tools. Work uses the office build of the same agent, with a shell, file tools, web search and page fetch. Deep research uses the research agent of Raven in its `max` mode, with web search and page fetch only. The general benchmarks are not agentic: each sample is a single chat completion without tools.

On all benchmarks we sample with a temperature of 1.0, top-p of 0.95 and top-k of 20, and keep thinking enabled. A response is limited to 65,536 output tokens on the coding benchmarks and to 32,768 output tokens on the others, with the exceptions noted below (JobBench: 65,536; AIME and HMMT: 81,920).

Every result is a score between 0 and 100: the pass rate on the coding benchmarks, the rubric score on the work benchmarks, and the accuracy on the deep-research and general benchmarks. avg@k denotes the mean over k independent runs. The one exception is GDPval, which is reported as an Elo rating computed from pairwise comparisons of the deliverables.

## Benchmarks

*Tasks* is the number of tasks we run; *Runs* is the number of independent runs k in our evaluation (avg@k).

| Domain | Benchmark | Version / subset | Tasks | Runs | Scoring |
|:--|:--|:--|--:|--:|:--|
| Coding | Terminal-Bench | 2.1 | 89 | 5 | tests of the task |
| | SWE-bench Pro | v2.0.0 | 642 | 3 | hidden tests |
| | SWE-bench Verified | full | 500 | 3 | hidden tests |
| Work | GDPval | gold subset | 220 | 1 | Elo, pairwise LLM judge |
| | JobBench | main split | 65 | 1 | rubric, LLM judge |
| | Workspace-Bench | Lite | 100 | 1 | rubric, LLM judge |
| Deep research | BrowseComp | full | 1,266 | 1 | string match, then LLM judge |
| | BrowseComp-ZH | full | 289 | 1 | string match, then LLM judge |
| | xBench-DeepSearch | 2510 | 100 | 1 | LLM judge |
| | HLE | text-only | 2,158 | 1 | LLM judge |
| General | AIME | 2026 | 30 | 8 | rule-based answer check |
| | HMMT | February 2026 | 33 | 8 | rule-based answer check |
| | GPQA | Diamond | 198 | 4 | exact match |
| | IFBench | full | 294 | 4 | instruction checkers |
| | AA-LCR | v1.1 | 100 | 4 | LLM judge |
| | MMLU-Pro | full | 12,032 | 1 | exact match |

## Coding

Raven-Code 0.2.4 retains prior thoughts in a 200k-token context and permits 65,536 output tokens per request. Terminal-Bench 2.1 allows four hours and one CPU core per task. A proxy blocks the benchmark repository and its mirrors; a passing run that retrieved tests or the reference solution counts as a failure. Both SWE-bench variants use their benchmark graders, with 9,000 seconds, one CPU core, 4 GB of memory, and no network access.

## Work

The office build of Raven-Code 0.2.4 runs each task in a fresh container with two CPU cores, 8 GB of memory, an office suite, and document libraries. It has file tools, a shell, and a to-do list. GDPval and JobBench also allow web search and page fetch; Workspace-Bench Lite is offline. Context is 262,144 tokens. Output is capped at 32,768 tokens per request with a presence penalty of 1.5, except on JobBench (65,536 tokens, no penalty). JobBench and Workspace-Bench Lite allow 500 turns, with limits of six and four hours, respectively.

Rubrics and reference deliverables are hidden from the agent. For the six 30–40B models in the main results table, GDPval Elo ratings come from a round robin over 220 tasks with a two-hour cutoff and a seventh model, Qwen3.8-27B (Medium). The primary judge is GPT-6.1-Sol (medium reasoning), with Gemini-3.8-Flash for audio and video. We anchor the ratings to the Artificial Analysis GDPval-AA v2.1 scores of Qwen3.6-35B-A3B (898.86) and Qwen3.8-27B (Medium; 1390.87), giving a slope of 231 Elo points per logit. The provisional fit uses 4,595 of 4,620 planned comparisons, includes some judgments from an earlier configuration, and uses a different harness for the lower anchor than the official evaluation. The 95% interval for MiroThinker-2.0 preview is 1210–1325, accounting for variation across tasks and uncertainty in the anchor ratings.

JobBench uses its official judge script with Grok 4.3: a block earns its weight only if every criterion passes. Workspace-Bench Lite reports the fraction of rubric items passed under its Seed 2.0 Lite agent judge.

## Deep research

Raven's `max` research agent uses web search and page fetch; DeepSeek-V4.1-Flash-1017 condenses fetched pages according to the agent's request. Limits are 262,144 context tokens, 32,768 output tokens per request, 8,192 thinking tokens, and a presence penalty of 1.5. Each question allows 300 tool calls, 24,000 seconds, and up to five restarts after answer review. Missing answers count as incorrect. Claude Sonnet 4.6 grades against the reference at temperature 0; BrowseComp and BrowseComp-ZH first accept normalised string matches. A guard blocks results from the dataset host and pages reproducing 60 consecutive question characters.

## General

The general benchmarks are not agentic. Each sample is one chat completion with a single user message, no system prompt and no tools; the prompts and the graders follow [OpenCompass](https://github.com/open-compass/opencompass). We use a presence penalty of 1.5 and at most 32,768 output tokens (81,920 on AIME and HMMT), and only the answer after the thinking is graded. AIME and HMMT, for which we use the problem set of MathArena, are scored by a rule-based check of mathematical equivalence, GPQA Diamond and MMLU-Pro by exact match of the chosen option, and IFBench by its instruction checkers. AA-LCR is scored by an LLM judge (GPT-5.6-Luna) with the judge prompt of the benchmark.
