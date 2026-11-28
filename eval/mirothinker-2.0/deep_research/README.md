# Deep Research Evaluation (`deep_research/`)

Batch runner and two-stage short-answer grader for the four Deep Research benchmarks, using Raven's `max` research agent (`harnesses/mirothinker2/raven-research/`):

- **BrowseComp** (`browsecomp`, 1,266 questions, `avg@1`)
- **BrowseComp-ZH** (`browsecomp_zh`, 289 questions, `avg@1`)
- **xBench-DeepSearch** (`xbench_deepsearch`, 2510 split, 100 questions, `avg@1`)
- **HLE** (`hle`, text-only subset, 2,158 questions, `avg@1`)

## Directory Layout

- `run_research.py` — Launches Raven's research agent per question with web search, page fetch, and dataset-host / question-overlap leakage guards.
- `grade_short_answer.py` — Strips reasoning traces, extracts `<answer>...</answer>`, applies normalized string matching on BrowseComp / BrowseComp-ZH, and scores remaining items with an LLM equivalence judge (`claude-sonnet-4-6` at temperature 0 by default).

## Input Format & Running

`--data` expects a JSONL file where each line provides `id`, `question`, and `answer`:

```json
{"id": "q_0001", "question": "Which 19th-century botanist ...", "answer": "Asa Gray"}
```

Set the search, reader, page-condensation, and judge credentials in the environment, then run via `run.py`:

```bash
export RAVEN_ROOT=/path/to/Raven
export SERPER_API_KEY=...
export JINA_API_KEY=...
export DEEPSEEK_API_KEY=...
export JUDGE_API_BASE=https://api.anthropic.com/v1
export JUDGE_API_KEY=...

cd eval/mirothinker-2.0
python run.py \
  --benchmark browsecomp \
  --data /path/to/browsecomp.jsonl \
  --model miromind-ai/MiroThinker-2.0-preview \
  --api-base http://localhost:8000/v1 \
  --output-dir runs/browsecomp
```
