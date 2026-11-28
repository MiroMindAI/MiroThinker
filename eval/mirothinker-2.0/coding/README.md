# Coding Evaluation (`coding/`)

Containerized evaluation runner, anti-leakage egress proxy, and graders for the three Coding benchmarks:

- **Terminal-Bench 2.1** (`terminal_bench_2_1`, 89 tasks, `avg@5`)
- **SWE-bench Pro v2.0.0** (`swe_pro_v2`, 642 tasks, `avg@3`)
- **SWE-bench Verified** (`swe_verified`, 500 tasks, `avg@3`)

## Directory Layout

- `run_coding.py` — Per-task Docker runner mounting Raven-Code (`harnesses/mirothinker2/raven-code/`).
- `egress_proxy/` — Outbound network proxy for Terminal-Bench 2.1 blocking benchmark hosts, mirrors, and canary leaks while keeping package registries accessible.
- `graders/` — Task verifiers for Terminal-Bench (`terminal_bench.py`), SWE-bench Pro fresh-container patch replay (`swe_pro_v2.py`), and SWE-bench Verified (`swe_verified_grade.py`).

## Running

Prerequisites: Docker and a local checkout of [Raven](https://github.com/EverMind-AI/Raven/tree/feat/mirothinker2_harness) (`RAVEN_ROOT`). For SWE-bench Verified grading, ensure `swebench` is installed (`uv pip install -e ".[coding]"`).

```bash
export RAVEN_ROOT=/path/to/Raven
cd eval/mirothinker-2.0

# Terminal-Bench 2.1 (pass the checkout root or its tasks/ directory)
python run.py \
  --benchmark terminal_bench_2_1 \
  --data /path/to/terminal-bench-2.1 \
  --model miromind-ai/MiroThinker-2.0-preview \
  --api-base http://localhost:8000/v1 \
  --output-dir runs/terminal_bench_2_1

# SWE-bench Pro v2.0.0
python run.py \
  --benchmark swe_pro_v2 \
  --data /path/to/SWE-bench_Pro-os/v2 \
  --model miromind-ai/MiroThinker-2.0-preview \
  --api-base http://localhost:8000/v1 \
  --output-dir runs/swe_pro_v2

# SWE-bench Verified
python run.py \
  --benchmark swe_verified \
  --data /path/to/swe_bench_verified.parquet \
  --model miromind-ai/MiroThinker-2.0-preview \
  --api-base http://localhost:8000/v1 \
  --output-dir runs/swe_verified
```
