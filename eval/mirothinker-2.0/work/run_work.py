#!/usr/bin/env python3
"""Run and grade Knowledge-Work benchmarks (GDPval, JobBench, Workspace-Bench Lite)."""

from __future__ import annotations

import argparse
import ast
import http.client
import json
import os
import shutil
import socketserver
import subprocess
import sys
import threading
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from common.runner import EvalTask, run_batch, write_json  # noqa: E402
from work.graders.jobbench import aggregate_jobbench, grade_jobbench_task  # noqa: E402

HERE = Path(__file__).resolve().parent
PROMPTS = HERE / "prompts"


def as_list(value: Any) -> list[Any]:
    if isinstance(value, list):
        return value
    if value is None or value == "":
        return []
    text = str(value)
    try:
        return list(json.loads(text))
    except ValueError:
        return list(ast.literal_eval(text))


def render_gdpval_prompt(task_text: str, ref_paths_in_container: list[str], max_steps: int = 250) -> str:
    tmpl = (PROMPTS / "gdpval_task_template.md").read_text(encoding="utf-8")
    if ref_paths_in_container:
        refs_block = "\n".join(f"- `{p}`" for p in ref_paths_in_container)
        tmpl = tmpl.replace("{if reference_files}\n", "").replace("\n{end}\n", "\n")
        tmpl = tmpl.replace("{reference_files}", refs_block)
    else:
        start = tmpl.index("{if reference_files}")
        end = tmpl.index("{end}") + len("{end}\n")
        tmpl = tmpl[:start] + tmpl[end:]
    return tmpl.replace("{max_steps}", str(max_steps)).replace("{task}", task_text)


def render_jobbench_prompt(
    workspace: str = "/workspace",
    reference_dir: str = "/workspace/task_folder",
    output_dir: str = "/workspace/deliverable_files",
) -> str:
    tmpl = (PROMPTS / "jobbench_task_template.md").read_text(encoding="utf-8")
    return (
        tmpl.replace("{reference_dir}", reference_dir)
        .replace("{output_dir}", output_dir)
        .replace("{workspace}", workspace)
    )


def render_workspace_bench_prompt(task_text: str) -> str:
    tmpl = (PROMPTS / "workspace_bench_task_template.md").read_text(encoding="utf-8")
    return tmpl.replace("{task}", task_text)


class UnixModelBridge:
    """Host-side Unix-domain HTTP forwarder allowing ``--network none`` containers to reach the model endpoint."""

    def __init__(self, socket_path: Path, upstream_api_base: str, api_key: str):
        self.socket_path = socket_path
        self.upstream = upstream_api_base.rstrip("/")
        self.api_key = api_key
        socket_path.parent.mkdir(parents=True, exist_ok=True)
        socket_path.unlink(missing_ok=True)
        owner = self

        class ThreadingUnixStreamServer(socketserver.ThreadingMixIn, socketserver.UnixStreamServer):
            daemon_threads = True

        class Handler(http.server.BaseHTTPRequestHandler):  # type: ignore[name-defined]
            protocol_version = "HTTP/1.1"

            def log_message(self, *args: Any) -> None:
                pass

            def do_GET(self) -> None:
                self._forward()

            def do_POST(self) -> None:
                self._forward()

            def _forward(self) -> None:
                length = int(self.headers.get("Content-Length", 0))
                body = self.rfile.read(length) if length else None
                rel = self.path[3:] if self.path.startswith("/v1") else self.path
                headers = {
                    k: v
                    for k, v in self.headers.items()
                    if k.lower() not in ("host", "content-length", "authorization", "connection", "accept-encoding")
                }
                if owner.api_key:
                    headers["Authorization"] = "Bearer " + owner.api_key
                opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
                req = urllib.request.Request(owner.upstream + rel, data=body, headers=headers, method=self.command)
                try:
                    resp = opener.open(req, timeout=3600)
                except urllib.error.HTTPError as exc:
                    resp = exc
                self.send_response(resp.status)
                self.send_header("Content-Type", resp.headers.get("Content-Type", "application/json"))
                self.send_header("Connection", "close")
                self.end_headers()
                with resp:
                    while True:
                        chunk = resp.read(65536)
                        if not chunk:
                            break
                        self.wfile.write(chunk)
                        self.wfile.flush()
                self.close_connection = True

        import http.server  # noqa: F811

        self.server = ThreadingUnixStreamServer(str(socket_path), Handler)
        os.chmod(socket_path, 0o666)
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)

    def start(self) -> None:
        self.thread.start()

    def close(self) -> None:
        self.server.shutdown()
        self.server.server_close()
        self.socket_path.unlink(missing_ok=True)


def load_gdpval_tasks(dataset_dir: Path, max_steps: int = 250, limit: int | None = None) -> list[EvalTask]:
    import pyarrow.parquet as pq

    files = sorted((dataset_dir / "data").glob("*.parquet"))
    rows = [r for f in files for r in pq.read_table(f).to_pylist()]
    if limit is not None and limit > 0:
        rows = rows[:limit]
    tasks: list[EvalTask] = []
    for row in rows:
        refs = as_list(row.get("reference_files"))
        inputs = [(dataset_dir / rel).resolve() for rel in refs]
        container_refs = [f"/workspace/reference_files/{Path(rel).name}" for rel in refs]
        prompt = render_gdpval_prompt(row["prompt"], container_refs, max_steps=max_steps)
        tasks.append(
            EvalTask(
                task_id=str(row["task_id"]),
                prompt=prompt,
                inputs=inputs,
                meta={"sector": row.get("sector", ""), "occupation": row.get("occupation", ""), "raw_prompt": row["prompt"]},
            )
        )
    return tasks


def load_jobbench_tasks(dataset_dir: Path, split: str = "main", limit: int | None = None) -> tuple[list[EvalTask], dict[str, Path]]:
    root = dataset_dir / split
    rels = sorted(f"{p.parent.parent.name}/{p.parent.name}" for p in root.glob("*/task*/task_folder") if p.is_dir())
    if limit is not None and limit > 0:
        rels = rels[:limit]
    tasks: list[EvalTask] = []
    roots: dict[str, Path] = {}
    for rel in rels:
        troot = root / rel
        folder = troot / "task_folder"
        files = sorted(p for p in folder.rglob("*") if p.is_file() and not p.is_symlink())
        tid = f"{split}__{rel.replace('/', '__')}"
        roots[tid] = troot
        tasks.append(
            EvalTask(
                task_id=tid,
                prompt=render_jobbench_prompt(),
                inputs=files,
                meta={"split": split, "task": rel, "folder": str(folder)},
            )
        )
    return tasks, roots


def stage_work_task(benchmark: str, task: EvalTask, task_dir: Path) -> Path:
    ws = task_dir / "workspace"
    if ws.exists():
        shutil.rmtree(ws)
    (ws / "deliverable_files").mkdir(parents=True, exist_ok=True)
    if benchmark == "gdpval":
        refs = ws / "reference_files"
        refs.mkdir(parents=True, exist_ok=True)
        for src in task.inputs:
            shutil.copyfile(src, refs / src.name)
    elif benchmark == "jobbench":
        folder_root = Path(task.meta["folder"])
        refs = ws / "task_folder"
        refs.mkdir(parents=True, exist_ok=True)
        for src in task.inputs:
            rel = src.relative_to(folder_root)
            dst = refs / rel
            dst.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(src, dst)
    else:
        (ws / "workdir" / "model_output").mkdir(parents=True, exist_ok=True)
        for src in task.inputs:
            shutil.copyfile(src, ws / "workdir" / src.name)
    return ws


def _container_api_base(api_base: str, execution_mode: str, offline: bool) -> str:
    if execution_mode != "docker" or offline:
        return api_base
    return api_base.replace("://127.0.0.1", "://host.docker.internal").replace("://localhost", "://host.docker.internal")


def run_work_task(
    *,
    benchmark: str,
    task: EvalTask,
    task_dir: Path,
    args: argparse.Namespace,
    api_key: str,
) -> dict[str, Any]:
    ws = stage_work_task(benchmark, task, task_dir)
    control = task_dir / "control"
    if control.exists():
        shutil.rmtree(control)
    control.mkdir(parents=True, exist_ok=True)
    web_proxy = os.environ.get("WORK_WEB_PROXY") or os.environ.get("HTTPS_PROXY")

    if benchmark == "gdpval":
        offline = False
        sampling = {
            "temperature": 1.0,
            "top_p": 0.95,
            "top_k": 20,
            "min_p": 0.0,
            "presence_penalty": 1.5,
            "repetition_penalty": 1.0,
            "max_tokens": 65536,
            "chat_template_kwargs": {"enable_thinking": True, "preserve_thinking": True},
        }
        spec = {
            "task_id": task.task_id,
            "prompt": (
                render_gdpval_prompt(
                    task.meta.get("raw_prompt") or task.prompt,
                    [f"{ws}/reference_files/{p.name}" for p in task.inputs],
                    max_steps=250,
                )
                if args.execution_mode == "local" and task.meta.get("raw_prompt")
                else task.prompt
            ),
            "model": args.model,
            "api_base": _container_api_base(args.api_base, args.execution_mode, offline),
            "sampling": sampling,
            "context_window": 262144,
            "max_steps": 250,
            "wall_timeout_s": 7200,
            "tools_enable": ["deliver_files"],
            "tools_disable": [],
            "use_deliver_files": True,
            "turn_notices": True,
            "turn_notice_from": 20,
            "turn_notice": (PROMPTS / "gdpval_turn_notice.md").read_text(encoding="utf-8"),
            "turn_notice_last": (PROMPTS / "gdpval_turn_notice_last.md").read_text(encoding="utf-8"),
            "persist_notices": True,
            "continue_message": "Please continue the task",
            "web_proxy": web_proxy,
        }
    elif benchmark == "jobbench":
        offline = False
        prompt_text = (
            render_jobbench_prompt(str(ws), str(ws / "task_folder"), str(ws / "deliverable_files"))
            if args.execution_mode == "local"
            else task.prompt
        )
        sampling = {
            "temperature": 1.0,
            "top_p": 0.95,
            "top_k": 20,
            "max_tokens": 65536,
            "chat_template_kwargs": {"preserve_thinking": True},
        }
        spec = {
            "task_id": task.task_id,
            "prompt": prompt_text,
            "model": args.model,
            "api_base": _container_api_base(args.api_base, args.execution_mode, offline),
            "sampling": sampling,
            "context_window": 262144,
            "max_steps": 500,
            "wall_timeout_s": 7200,
            "tools_enable": [],
            "tools_disable": ["deliver_files"],
            "use_deliver_files": False,
            "turn_notices": True,
            "turn_notice_from": 20,
            "turn_notice": "You have {remaining} turns remaining to complete the task. Please continue.",
            "turn_notice_last": "This is the last turn. Please save all final deliverables in the output directory.",
            "persist_notices": False,
            "continue_message": None,
            "web_proxy": web_proxy,
        }
    else:
        offline = True
        sampling = {
            "temperature": 1.0,
            "top_p": 0.95,
            "top_k": 20,
            "min_p": 0.0,
            "presence_penalty": 1.5,
            "repetition_penalty": 1.0,
            "max_tokens": 65536,
            "chat_template_kwargs": {"enable_thinking": True, "preserve_thinking": True},
        }
        spec = {
            "task_id": task.task_id,
            "prompt": task.prompt,
            "model": args.model,
            "api_base": args.api_base,
            "sampling": sampling,
            "context_window": 262144,
            "max_steps": 500,
            "wall_timeout_s": 7200,
            "tools_enable": [],
            "tools_disable": ["web_search", "web_fetch", "deliver_files"],
            "use_deliver_files": False,
            "turn_notices": False,
            "persist_notices": False,
            "continue_message": None,
            "web_proxy": None,
        }

    (control / "spec.json").write_text(json.dumps(spec, ensure_ascii=False, indent=2), encoding="utf-8")
    shutil.copyfile(HERE / "container_entry.py", control / "container_entry.py")

    if args.execution_mode == "local":
        raven_root = Path(args.raven_root).expanduser().resolve()
        raven_py = (
            os.environ.get("RAVEN_PYTHON")
            or (
                str(raven_root / ".venv" / "bin" / "python")
                if (raven_root / ".venv" / "bin" / "python").is_file()
                else sys.executable
            )
        )
        env = {
            **os.environ,
            "WORK_CONTROL_DIR": str(control),
            "WORK_WORKSPACE_DIR": str(ws),
            "RAVEN_ROOT": str(raven_root),
            "RAVEN_PYTHON": raven_py,
            "MODEL_API_KEY": api_key,
        }
        subprocess.run([raven_py, str(control / "container_entry.py")], check=False, env=env)
        return json.loads((control / "_entry_meta.json").read_text(encoding="utf-8"))

    for p in (ws, control):
        for item in [p, *p.rglob("*")]:
            try:
                item.chmod(0o777 if item.is_dir() else 0o666)
            except OSError:
                pass

    bridge = None
    sock_root = Path(os.environ.get("MT2_DOCKER_SHARED_TMP", "/var/tmp"))
    sock_dir = sock_root / f"mt2w-{os.getpid()}-{task.task_id[:16]}"
    try:
        cmd = [
            "docker",
            "run",
            "--rm",
            "--cpus",
            "2",
            *([] if offline else ["--memory", "8g"]),
            "--pids-limit",
            "512",
            "-v",
            f"{ws}:/workspace",
            "-v",
            f"{control}:/control",
            "-e",
            f"MODEL_API_KEY={api_key}",
        ]
        if args.raven_root:
            cmd += ["-v", f"{Path(args.raven_root).resolve()}:/opt/raven:ro"]
        if offline:
            sock_path = sock_dir / "model.sock"
            bridge = UnixModelBridge(sock_path, args.api_base, api_key)
            bridge.start()
            cmd += ["--network", "none", "-v", f"{sock_dir}:/model_sock", "-e", "MODEL_UNIX_SOCKET=/model_sock/model.sock"]
        else:
            cmd += ["--add-host", "host.docker.internal:host-gateway"]
            for key in ("SERPER_API_KEY", "JINA_API_KEY"):
                if os.environ.get(key):
                    cmd += ["-e", f"{key}={os.environ[key]}"]
            if web_proxy:
                for pvar in ("HTTP_PROXY", "HTTPS_PROXY", "http_proxy", "https_proxy"):
                    cmd += ["-e", f"{pvar}={web_proxy}"]
        cmd += [args.docker_image, "/opt/raven-venv/bin/python", "/control/container_entry.py"]
        wall_s = float(spec["wall_timeout_s"] or 7200)
        subprocess.run(cmd, check=False, timeout=wall_s + 180.0)
    finally:
        if bridge:
            bridge.close()
            shutil.rmtree(sock_dir, ignore_errors=True)
    entry_meta = control / "_entry_meta.json"
    if entry_meta.is_file():
        return json.loads(entry_meta.read_text(encoding="utf-8"))
    return {"task_id": task.task_id, "error": "container exited before writing _entry_meta.json",
            "failure": {"category": "environment", "detail": "missing _entry_meta.json"}}


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--benchmark", required=True, choices=["gdpval", "jobbench", "workspace_bench_lite"])
    ap.add_argument("--data", "--dataset-dir", dest="data", required=True, help="Root directory of the benchmark dataset")
    ap.add_argument("--output-dir", required=True, help="Run output directory (resumable)")
    ap.add_argument("--execution-mode", choices=["docker", "local"], default="docker")
    ap.add_argument("--docker-image", default=os.environ.get("WORK_DOCKER_IMAGE", "mirothinker2-raven-work:latest"))
    ap.add_argument("--raven-root", default=os.environ.get("RAVEN_ROOT"))
    ap.add_argument("--api-base", default=os.environ.get("OPENAI_BASE_URL", "http://127.0.0.1:8000/v1"))
    ap.add_argument("--model", default="miromind-ai/MiroThinker-2.0-preview")
    ap.add_argument("--concurrency", type=int, default=8)
    ap.add_argument("--limit", type=int, default=None)
    ap.add_argument("--only-generate", action="store_true")
    ap.add_argument("--only-grade", action="store_true")
    args = ap.parse_args(argv)

    dataset_dir = Path(args.data).expanduser().resolve()
    api_key = os.environ.get("OPENAI_API_KEY") or "EMPTY"
    judge_key = os.environ.get("JUDGE_API_KEY") or os.environ.get("OPENROUTER_API_KEY") or ""
    judge_api_base = os.environ.get("JUDGE_API_BASE", "https://openrouter.ai/api/v1")
    judge_model = os.environ.get("JUDGE_MODEL", "x-ai/grok-4.3")

    jobbench_roots: dict[str, Path] = {}
    if args.benchmark == "gdpval":
        tasks = load_gdpval_tasks(dataset_dir, max_steps=250, limit=args.limit)
        only_gen = True  # GDPval headline Elo is computed across a model pool via work/gdpval_elo/pairwise.py
        grade_fn = None
        agg_fn = lambda grades, planned: {"planned_tasks": planned, "note": "Run work/gdpval_elo/pairwise.py fit for Elo ratings"}
    elif args.benchmark == "jobbench":
        jb_data_dir = dataset_dir / "data" if (dataset_dir / "data" / "main").is_dir() else dataset_dir
        judge_script_env = os.environ.get("JOBBENCH_JUDGE_SCRIPT")
        default_judge_script = jb_data_dir.parent / "eval" / "judge.py"
        judge_script = (
            Path(judge_script_env)
            if judge_script_env
            else (default_judge_script if default_judge_script.is_file() else None)
        )
        tasks, jobbench_roots = load_jobbench_tasks(jb_data_dir, split="main", limit=args.limit)
        only_gen = args.only_generate or judge_script is None
        grade_fn = (
            None
            if only_gen
            else lambda task, tdir, gdir: grade_jobbench_task(
                task_id=task.task_id,
                task_root=jobbench_roots[task.task_id],
                deliverable_dir=tdir / "workspace" / "deliverable_files",
                grade_dir=gdir,
                judge_script=judge_script,
                judge_model=judge_model,
                judge_api_base=judge_api_base,
                judge_api_key=judge_key,
            )
        )
        agg_fn = aggregate_jobbench
    else:
        rows = json.loads((dataset_dir / "tasks.json").read_text(encoding="utf-8"))
        if args.limit:
            rows = rows[: args.limit]
        tasks = [
            EvalTask(task_id=str(r["id"]), prompt=render_workspace_bench_prompt(r["prompt"]))
            for r in rows
        ]
        only_gen = True
        grade_fn = None
        agg_fn = lambda grades, planned: {"planned_tasks": planned}

    summary = run_batch(
        run_dir=Path(args.output_dir),
        tasks=tasks,
        generate_fn=(
            None
            if args.only_grade
            else lambda task, tdir: run_work_task(
                benchmark=args.benchmark, task=task, task_dir=tdir, args=args, api_key=api_key
            )
        ),
        grade_fn=grade_fn,
        aggregate_fn=agg_fn,
        manifest_info={
            "domain": "work",
            "benchmark": args.benchmark,
            "execution_mode": args.execution_mode,
            "model": {"name": args.model, "api_base": args.api_base},
        },
        concurrency=args.concurrency,
        only_generate=only_gen,
        only_grade=args.only_grade,
    )
    write_json(Path(args.output_dir) / "summary.json", summary)
    print(json.dumps(summary, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
