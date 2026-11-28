# Knowledge-Work Evaluation (`work/`)

Containerized office runner, pairwise Elo fitter, and rubric graders for the three Knowledge-Work benchmarks:

- **GDPval** (`gdpval`, 220 gold tasks, `avg@1`) — Pairwise deliverable comparisons fitted to Artificial Analysis GDPval-AA v2.1 Elo anchors.
- **JobBench** (`jobbench`, 65 main-split tasks, `avg@1`) — Block-strict weighted rubric scored with the official JobBench judge script.
- **Workspace-Bench Lite** (`workspace_bench_lite`, 100 tasks, `avg@1`) — Offline rubric pass rate (note: the main-table report score used Workspace-Bench's official Claude Code runner; this runner provides the offline Raven-Work profile).

## Directory Layout

- `Dockerfile.raven-work` — Isolated Linux office image (LibreOffice, Pandoc, Poppler, FFmpeg, CJK fonts, Python document/spreadsheet/PDF packages, and Raven-Work).
- `run_work.py` / `container_entry.py` — Host dispatcher and in-container task runner.
- `gdpval_elo/` — Pairwise judge helper (`pairwise.py`) and Bradley–Terry anchor calibration (`fit.py`).
- `graders/` — Rubric graders for JobBench, Workspace-Bench Lite, and single-model GDPval checks.

## Running

Build the office image once, then run through `run.py`:

```bash
cd eval/mirothinker-2.0
docker build -f work/Dockerfile.raven-work -t mirothinker2-raven-work:latest .

# GDPval (set SERPER_API_KEY and JINA_API_KEY for web search and fetch)
export SERPER_API_KEY=... JINA_API_KEY=...
python run.py \
  --benchmark gdpval \
  --data /path/to/gdpval \
  --model miromind-ai/MiroThinker-2.0-preview \
  --api-base http://localhost:8000/v1 \
  --output-dir runs/gdpval

# JobBench (automatically runs eval/judge.py when JUDGE_API_KEY is set)
export SERPER_API_KEY=... JINA_API_KEY=... JUDGE_API_KEY=...
python run.py \
  --benchmark jobbench \
  --data /path/to/job-bench-eval \
  --model miromind-ai/MiroThinker-2.0-preview \
  --api-base http://localhost:8000/v1 \
  --output-dir runs/jobbench
```

To fit GDPval Elo ratings from a JSONL file of pairwise judge verdicts:

```bash
python work/gdpval_elo/pairwise.py fit \
  --verdicts /path/to/pairwise_verdicts.jsonl \
  --out runs/gdpval/elo_summary.json
```
