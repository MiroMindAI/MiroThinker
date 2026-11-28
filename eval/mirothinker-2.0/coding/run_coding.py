#!/usr/bin/env python3
"""Run and grade Coding benchmarks (Terminal-Bench 2.1, SWE-bench Pro v2.0.0, SWE-bench Verified)."""

from __future__ import annotations

import argparse
import copy
import gzip
import http.server
import json
import os
import shlex
import shutil
import socketserver
import subprocess
import sys
import threading
import time
import tomllib
import urllib.error
import urllib.request
import uuid
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from coding.egress_proxy import controller as egress_ctl  # noqa: E402
from coding.graders.swe_pro_v2 import DockerBox, SYSCTLS, aggregate_swe_pro_v2, grade_swe_pro_v2_task  # noqa: E402
from coding.graders.swe_verified_grade import PACKAGES, scrub_script  # noqa: E402
from coding.graders.terminal_bench import aggregate_terminal_bench, grade_terminal_bench_task  # noqa: E402
from common.runner import EvalTask, run_batch, write_json  # noqa: E402
from common.stats import bootstrap_ci  # noqa: E402

HERE = Path(__file__).resolve().parent
PROMPTS = HERE / "prompts"
HOOKS = HERE / "runtime_hooks"

RAVEN_CODE_SWITCHES = {
    "RAVEN_SUBAGENT": "1",
    "RAVEN_KEEP_BACKGROUND": "1",
    "RAVEN_TRIM_ABSENT_TOOL_REFS": "1",
    "RAVEN_IMAGE_IN_TOOL_RESULT": "1",
    "RAVEN_READ_FILE_IMAGE_DOC": "1",
    "RAVEN_UNLIMITED_COMPACTION": "1",
    "RAVEN_EMPTY_RETRY_AS_IS": "1",
    "RAVEN_WITHHOLD_TOOL_CALL": "1",
    "RAVEN_TRACING": "0",
    "CODE_API_KEY": "EMPTY",
    "PYTHONDONTWRITEBYTECODE": "1",
}

SNAPSHOT_SH = r"""cd {repo}
git config --global --add safe.directory {repo} 2>/dev/null
idx=$(mktemp -u); cp "$(git rev-parse --git-dir)/index" "$idx" 2>/dev/null
GIT_INDEX_FILE="$idx" git add -A >/dev/null 2>&1 && echo "TREE=$(GIT_INDEX_FILE="$idx" git write-tree)"
echo "HEAD=$(git rev-parse HEAD 2>/dev/null)"
rm -f "$idx"
"""

COLLECT_PATCH_SH = r"""cd {repo}
git config --global --add safe.directory {repo} 2>/dev/null
against={against}; git cat-file -e {against} 2>/dev/null || against={head}
idx=$(mktemp -u); cp "$(git rev-parse --git-dir)/index" "$idx" 2>/dev/null
GIT_INDEX_FILE="$idx" git add -A >/dev/null 2>&1
GIT_INDEX_FILE="$idx" git diff --binary --cached $against > {out}; echo "PATCH_RC=$?"
rm -f "$idx"
"""

ACTIVATE_TESTBED = (
    "if [ -f /opt/miniconda3/etc/profile.d/conda.sh ] && [ -d /opt/miniconda3/envs/testbed ]; then "
    ". /opt/miniconda3/etc/profile.d/conda.sh && conda activate testbed && echo ENV_TESTBED=1; fi\n"
)


def raven_pythonpath(raven_root: Path, existing: str = "") -> str:
    parts = [
        str(raven_root),
        *(str(p) for p in sorted((raven_root / "plugins-dist").glob("*")) if p.is_dir()),
        *(x for x in existing.split(":") if x),
    ]
    return ":".join(dict.fromkeys(parts))


def render_swe_verified_prompt(problem_statement: str) -> str:
    tmpl = (PROMPTS / "swe_verified_task_template.md").read_text(encoding="utf-8")
    return tmpl.replace("{task}", problem_statement.replace("\r\n", "\n"))


def build_raven_code_config(
    raven_root: Path,
    *,
    model: str,
    api_base: str,
    temperature: float = 1.0,
    top_p: float = 0.95,
    top_k: int = 20,
    max_tokens: int = 65536,
    context_window: int = 196608,
) -> dict[str, Any]:
    base_path = raven_root / "harnesses" / "mirothinker2" / "raven-code" / "config.eval.json"
    cfg = json.loads(base_path.read_text(encoding="utf-8"))
    cfg["providers"]["custom"].update(apiBase=api_base, models=[model], protocol="chat")
    defaults = cfg["agents"]["defaults"]
    defaults["model"] = model
    defaults["temperature"] = temperature
    defaults["maxTokens"] = max_tokens
    defaults["contextWindowTokens"] = context_window
    defaults["modelOverrides"] = {
        model: {
            "max_tokens": max_tokens,
            "top_p": top_p,
            "presence_penalty": 0,
            "extra_body": {
                "top_k": top_k,
                "min_p": 0,
                "repetition_penalty": 1.0,
                "chat_template_kwargs": {"preserve_thinking": True},
            },
        }
    }
    return cfg


class HostUnixModelForwarder:
    """Host Unix-domain HTTP server bridging isolated containers (`--network none` or internal egress) to `--api-base`."""

    def __init__(self, socket_path: Path, upstream_api_base: str, api_key: str):
        self.socket_path = socket_path
        self.upstream = upstream_api_base.rstrip("/")
        self.api_key = api_key
        socket_path.parent.mkdir(parents=True, exist_ok=True)
        socket_path.unlink(missing_ok=True)
        owner = self

        class ThreadingUnixServer(socketserver.ThreadingMixIn, socketserver.UnixStreamServer):
            daemon_threads = True

        class Handler(http.server.BaseHTTPRequestHandler):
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

        self.server = ThreadingUnixServer(str(socket_path), Handler)
        os.chmod(socket_path, 0o666)
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)

    def start(self) -> None:
        self.thread.start()

    def close(self) -> None:
        self.server.shutdown()
        self.server.server_close()
        self.socket_path.unlink(missing_ok=True)


def parse_kv(text: str) -> dict[str, str]:
    return dict(x.split("=", 1) for x in (text or "").splitlines() if "=" in x and x.split("=", 1)[0].isupper())


def _parse_memory_mb(env: dict[str, Any], default_mb: int = 2048) -> int:
    if "memory_mb" in env and env["memory_mb"] is not None:
        return int(env["memory_mb"])
    raw = str(env.get("memory") or "").strip().upper()
    if raw.endswith("G") or raw.endswith("GB"):
        num = raw.rstrip("B").rstrip("G").strip()
        return int(float(num) * 1024)
    if raw.endswith("M") or raw.endswith("MB"):
        num = raw.rstrip("B").rstrip("M").strip()
        return int(float(num))
    if raw.isdigit():
        return int(raw)
    return default_mb


def load_terminal_bench_tasks(tasks_dir: Path, limit: int | None = None, task_ids: set[str] | None = None) -> list[EvalTask]:
    dirs = sorted(p for p in tasks_dir.iterdir() if p.is_dir() and (p / "task.toml").is_file())
    if task_ids:
        dirs = [p for p in dirs if p.name in task_ids]
    if limit:
        dirs = dirs[:limit]
    tasks: list[EvalTask] = []
    for tdir in dirs:
        cfg = tomllib.loads((tdir / "task.toml").read_text(encoding="utf-8"))
        env = cfg.get("environment") or {}
        verifier = cfg.get("verifier") or {}
        tasks.append(
            EvalTask(
                task_id=tdir.name,
                prompt=(tdir / "instruction.md").read_text(encoding="utf-8"),
                meta={
                    "task_dir": str(tdir.resolve()),
                    "docker_image": env.get("docker_image", ""),
                    "cpus": float(env.get("cpus", 1)),
                    "memory_mb": _parse_memory_mb(env, 2048),
                    "allow_internet": bool(env.get("allow_internet", True)),
                    "verifier_timeout_s": float(verifier.get("timeout_sec", 900)),
                },
            )
        )
    return tasks


def load_swe_pro_v2_tasks(release_dir: Path, limit: int | None = None, task_ids: set[str] | None = None) -> list[EvalTask]:
    troot = release_dir / "tasks" if (release_dir / "tasks").is_dir() else release_dir
    dirs = sorted(p for p in troot.iterdir() if p.is_dir() and (p / "task.toml").is_file())
    if task_ids:
        dirs = [p for p in dirs if p.name in task_ids]
    if limit:
        dirs = dirs[:limit]
    tasks: list[EvalTask] = []
    for tdir in dirs:
        cfg = tomllib.loads((tdir / "task.toml").read_text(encoding="utf-8"))
        env = cfg.get("environment") or {}
        tasks.append(
            EvalTask(
                task_id=tdir.name,
                prompt=(tdir / "instruction.md").read_text(encoding="utf-8"),
                meta={
                    "task_dir": str(tdir.resolve()),
                    "docker_image": str(env["docker_image"]),
                    "workdir": str(env.get("workdir") or "/app"),
                    "cpus": float(env.get("cpus", 1)),
                    "memory_mb": _parse_memory_mb(env, 4096),
                },
            )
        )
    return tasks


def load_swe_verified_tasks(
    dataset_path: Path, limit: int | None = None, task_ids: set[str] | None = None
) -> tuple[list[EvalTask], dict[str, dict[str, Any]]]:
    if dataset_path.suffix == ".parquet":
        import pyarrow.parquet as pq

        rows = pq.read_table(dataset_path).to_pylist()
    elif dataset_path.suffix == ".jsonl":
        rows = [json.loads(line) for line in dataset_path.read_text(encoding="utf-8").splitlines() if line.strip()]
    else:
        rows = json.loads(dataset_path.read_text(encoding="utf-8"))
    rows = sorted(rows, key=lambda r: r["instance_id"])
    if task_ids:
        rows = [r for r in rows if r["instance_id"] in task_ids]
    if limit:
        rows = rows[:limit]
    tasks: list[EvalTask] = []
    by_id: dict[str, dict[str, Any]] = {}
    for row in rows:
        iid = row["instance_id"]
        by_id[iid] = row
        arch = "x86_64"
        default_img = row.get("image") or f"swebench/sweb.eval.{arch}.{iid.lower().replace('__', '_1776_')}:latest"
        tasks.append(
            EvalTask(
                task_id=iid,
                prompt=render_swe_verified_prompt(row["problem_statement"]),
                meta={
                    "repo": row["repo"],
                    "docker_image": default_img,
                    "workdir": "/testbed",
                    "cpus": 1.0,
                    "memory_mb": 4096,
                },
            )
        )
    return tasks, by_id


def ensure_tb21_image(task: EvalTask, image_archives: str = "") -> str:
    img = str(task.meta.get("docker_image") or "")
    tdir = Path(task.meta["task_dir"])
    if img:
        chk = subprocess.run(["docker", "image", "inspect", img], capture_output=True)
        if chk.returncode == 0:
            return img
    for raw_dir in (image_archives or "").split(":"):
        if not raw_dir.strip():
            continue
        tar_path = Path(raw_dir.strip()) / f"{task.task_id}.tar"
        if tar_path.is_file():
            res = subprocess.run(["docker", "load", "-i", str(tar_path)], capture_output=True, text=True, check=True, timeout=600)
            for line in res.stdout.splitlines():
                if "Loaded image:" in line:
                    return line.split("Loaded image:", 1)[1].strip()
                if "Loaded image ID:" in line:
                    loaded_id = line.split("Loaded image ID:", 1)[1].strip()
                    tag = img or f"mt2-tb21/{task.task_id}:local"
                    subprocess.run(["docker", "tag", loaded_id, tag], check=True)
                    return tag
            if img:
                return img
    dockerfile_dir = tdir / "environment"
    if (dockerfile_dir / "Dockerfile").is_file():
        tag = img or f"mt2-tb21/{task.task_id}:local"
        subprocess.run(["docker", "build", "-t", tag, str(dockerfile_dir)], check=True, timeout=1800)
        return tag
    if img:
        return img
    raise RuntimeError(f"Task {task.task_id} has neither a local docker_image nor environment/Dockerfile")


def read_wire_summary(wire_dir: Path) -> dict[str, Any]:
    calls_file = wire_dir / "calls.jsonl"
    calls = []
    if calls_file.is_file():
        for line in calls_file.read_text(encoding="utf-8", errors="replace").splitlines():
            if line.strip():
                try:
                    calls.append(json.loads(line))
                except ValueError:
                    continue
    first_tools = None
    gz = wire_dir / "first-tools.request.json.gz"
    if gz.is_file():
        try:
            first_tools = json.loads(gzip.open(gz, "rt", encoding="utf-8").read())
        except (OSError, EOFError, ValueError):
            first_tools = None
    offered = next((c.get("tools") for c in calls if c.get("tools")), None)
    return {"n_calls": len(calls), "offered_tools": offered, "calls": calls, "first_tools": first_tools}


def run_coding_task_local(
    *,
    benchmark: str,
    task: EvalTask,
    task_dir: Path,
    raven_root: Path,
    raven_python: Path,
    args: argparse.Namespace,
    api_key: str,
) -> dict[str, Any]:
    """Host-mode Raven-Code execution inside an isolated scratch workspace (`--execution-mode local`)."""
    control = task_dir / "control"
    ws = task_dir / "workspace_repo"
    deliverables = task_dir / "workspace" / "deliverable_files"
    for d in (control, deliverables):
        shutil.rmtree(d, ignore_errors=True)
        d.mkdir(parents=True, exist_ok=True)
    if not ws.exists():
        src_repo = task.meta.get("local_repo")
        if src_repo and Path(src_repo).is_dir():
            shutil.copytree(src_repo, ws, symlinks=True)
        else:
            ws.mkdir(parents=True, exist_ok=True)
            subprocess.run(["git", "init", "-q"], cwd=ws, check=False)
            (ws / "README.md").write_text("# Workspace\n", encoding="utf-8")
            subprocess.run(["git", "add", "-A"], cwd=ws, check=False)
            subprocess.run(
                ["git", "-c", "user.name=eval", "-c", "user.email=eval@local", "commit", "-q", "-m", "init"],
                cwd=ws,
                check=False,
            )

    sock_dir = Path("/var/tmp") / f"mt2-code-local-{os.getpid()}-{uuid.uuid4().hex[:8]}"
    sock_path = sock_dir / "model.sock"
    forwarder = HostUnixModelForwarder(sock_path, args.api_base, api_key)
    forwarder.start()
    bridge_proc = None
    t0 = time.monotonic()
    try:
        wire_dir = control / "wire"
        wire_dir.mkdir(parents=True, exist_ok=True)
        # Pick free loopback port for wire_bridge
        import socket

        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
            s.bind(("127.0.0.1", 0))
            port = s.getsockname()[1]
        bridge_proc = subprocess.Popen(
            [
                str(raven_python),
                str(HOOKS / "wire_bridge.py"),
                "--port",
                str(port),
                "--socket",
                str(sock_path),
                "--wire",
                str(wire_dir),
            ],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        time.sleep(0.3)
        ctx_win = 204800 if benchmark == "swe_verified" else 196608
        cfg = build_raven_code_config(
            raven_root,
            model=args.model,
            api_base=f"http://127.0.0.1:{port}/v1",
            context_window=ctx_win,
        )
        cfg_path = control / "code-config.json"
        cfg_path.write_text(json.dumps(cfg, indent=2), encoding="utf-8")
        snap = parse_kv(
            subprocess.run(["bash", "-c", SNAPSHOT_SH.format(repo=shlex.quote(str(ws)))], capture_output=True, text=True).stdout
        )
        env = {
            **os.environ,
            **RAVEN_CODE_SWITCHES,
            "RAVEN_HOME": str(control / "raven_home"),
            "CODE_STATE_ROOT": str(control / "state"),
            "PYTHONPATH": raven_pythonpath(raven_root, os.environ.get("PYTHONPATH", "")),
            "NO_PROXY": "127.0.0.1,localhost",
            "no_proxy": "127.0.0.1,localhost",
        }
        wall_s = 14400 if benchmark == "terminal_bench_2_1" else 9000
        res = subprocess.run(
            [
                str(raven_python),
                str(raven_root / "agents" / "raven-code" / "run.py"),
                "--config",
                str(cfg_path),
                "--workspace",
                str(ws),
                "--session",
                "main",
                "--task",
                task.prompt,
            ],
            cwd=ws,
            env=env,
            capture_output=True,
            text=True,
            timeout=wall_s,
        )
        (control / "agent.log").write_text(res.stdout + "\n" + res.stderr, encoding="utf-8")
        if snap.get("HEAD"):
            against = snap["TREE"] if benchmark == "swe_verified" else snap["HEAD"]
            subprocess.run(
                [
                    "bash",
                    "-c",
                    COLLECT_PATCH_SH.format(
                        repo=shlex.quote(str(ws)),
                        against=against,
                        head=snap["HEAD"],
                        out=shlex.quote(str(deliverables / "patch.diff")),
                    ),
                ],
                check=False,
            )
        wsum = read_wire_summary(wire_dir)
        return {
            "task_id": task.task_id,
            "exit_code": res.returncode,
            "elapsed_s": round(time.monotonic() - t0, 2),
            "steps": wsum["n_calls"],
            "offered_tools": wsum["offered_tools"],
            "patch_bytes": (deliverables / "patch.diff").stat().st_size if (deliverables / "patch.diff").is_file() else 0,
            "error": None if res.returncode == 0 else f"raven-code exited {res.returncode}",
        }
    finally:
        if bridge_proc is not None:
            bridge_proc.kill()
        forwarder.close()
        shutil.rmtree(sock_dir, ignore_errors=True)


def run_coding_task_docker(
    *,
    benchmark: str,
    task: EvalTask,
    task_dir: Path,
    raven_root: Path,
    raven_venv: Path,
    raven_python_dir: Path | None,
    args: argparse.Namespace,
    api_key: str,
    run_dir: Path,
) -> dict[str, Any]:
    """Full isolated Docker execution matching the MiroThinker-2.0 Coding evaluation protocol."""
    control = task_dir / "control"
    deliverables = task_dir / "workspace" / "deliverable_files"
    verifier_out = task_dir / "verifier"
    for d in (control, deliverables, verifier_out):
        shutil.rmtree(d, ignore_errors=True)
        d.mkdir(parents=True, exist_ok=True)
    wire_dir = control / "wire"
    wire_dir.mkdir(parents=True, exist_ok=True)

    ctx_win = 204800 if benchmark == "swe_verified" else 196608
    cfg = build_raven_code_config(
        raven_root,
        model=args.model,
        api_base="http://127.0.0.1:18080/v1",
        context_window=ctx_win,
    )
    (control / "code-config.json").write_text(json.dumps(cfg, indent=2), encoding="utf-8")
    (control / "message.txt").write_text(task.prompt, encoding="utf-8")
    shutil.copyfile(HOOKS / "wire_bridge.py", control / "wire_bridge.py")
    shutil.copyfile(HOOKS / "oom_guard.py", control / "oom_guard.py")
    for item in [control, *control.rglob("*")]:
        try:
            item.chmod(0o777 if item.is_dir() else 0o666)
        except OSError:
            pass

    image_archives = os.environ.get("IMAGE_ARCHIVES", "")
    image = (
        ensure_tb21_image(task, image_archives)
        if benchmark == "terminal_bench_2_1"
        else str(task.meta["docker_image"])
    )
    cpus = float(task.meta.get("cpus", 1.0))
    memory_mb = int(task.meta.get("memory_mb", 4096 if benchmark != "terminal_bench_2_1" else 2048))
    wall_s = float(14400 if benchmark == "terminal_bench_2_1" else 9000)

    egress = None
    attempt_tok = None
    container_env: dict[str, str] = {}
    network = "none"
    extra_Prep: list[str] = []
    egress_mode = os.environ.get("TB21_EGRESS_MODE", "enforce")
    egress_upstream = os.environ.get("HTTPS_PROXY", "")
    egress_identity = os.environ.get("TB21_IDENTITY_JSON", "")
    egress_tls = bool(egress_identity) or os.environ.get("TB21_EGRESS_TLS") == "1"
    if benchmark == "terminal_bench_2_1" and task.meta.get("allow_internet", True):
        if egress_mode != "off":
            egress = egress_ctl.acquire(
                run_dir,
                {
                    "mode": egress_mode,
                    "tls": egress_tls,
                    "upstream": egress_upstream,
                    "policy": str(HERE / "egress_proxy" / "policy.json"),
                    "identity": str(Path(egress_identity)) if egress_tls and egress_identity else None,
                    "routes": {},
                    "direct": [],
                },
            )
            attempt_tok = egress_ctl.attempt_id(egress.name, task.task_id)
            network = egress.network
            base_env = (
                {"SSL_CERT_FILE": egress_ctl.CA_BUNDLE, "REQUESTS_CA_BUNDLE": egress_ctl.CA_BUNDLE}
                if egress.ca_cert
                else {}
            )
            container_env = egress.env(base_env, f"{attempt_tok}.agent")
            extra_Prep.extend(egress.ca_prep())
        else:
            network = "bridge"
            if egress_upstream:
                for pvar in ("http_proxy", "https_proxy", "HTTP_PROXY", "HTTPS_PROXY"):
                    container_env[pvar] = egress_upstream
                container_env["no_proxy"] = container_env["NO_PROXY"] = "127.0.0.1,localhost"

    if benchmark == "swe_verified" and task.meta.get("repo") in PACKAGES:
        extra_Prep.append(scrub_script(PACKAGES[task.meta["repo"]]))

    sock_root = Path(os.environ.get("MT2_DOCKER_SHARED_TMP", "/var/tmp"))
    sock_dir = sock_root / f"mt2c-{os.getpid()}-{uuid.uuid4().hex[:6]}"
    sock_path = sock_dir / "m.sock"
    forwarder = HostUnixModelForwarder(sock_path, args.api_base, api_key)
    forwarder.start()

    cname = f"mt2-code-{task.task_id[:36]}-{uuid.uuid4().hex[:6]}".lower().replace("_", "-")
    t0 = time.monotonic()
    try:
        mounts = [
            "-v",
            f"{control}:/control",
            "-v",
            f"{sock_dir}:/model_sock",
            "-v",
            f"{raven_root}:/opt/raven:ro",
            "-v",
            f"{raven_venv}:{raven_venv}:ro",
        ]
        # Also mount the base Python tree if the venv symlink points into an external uv/conda Python dir
        venv_py = raven_venv / "bin" / "python"
        py_dirs_to_mount: list[Path] = []
        if venv_py.is_symlink():
            link_target = Path(os.path.abspath(os.path.join(str(venv_py.parent), os.readlink(venv_py))))
            py_dirs_to_mount.append(link_target.parents[1])
        real_py = Path(os.path.realpath(venv_py)).parents[1]
        py_dirs_to_mount.append(real_py)
        mounted_py_roots: set[str] = set()
        for pdir in py_dirs_to_mount:
            cand = pdir.parent if pdir.parent.name == "python" else pdir
            if cand.is_dir() and not str(cand).startswith(("/usr", "/bin", "/lib")) and str(cand) not in mounted_py_roots:
                mounts += ["-v", f"{cand}:{cand}:ro"]
                mounted_py_roots.add(str(cand))
        if raven_python_dir and raven_python_dir.is_dir():
            mounts += ["-v", f"{raven_python_dir}:{raven_python_dir}:ro"]

        run_args = [
            "run",
            "-d",
            "--name",
            cname,
            "--cpus",
            str(cpus),
            "--memory",
            f"{memory_mb}m",
            "--network",
            network,
            *(["--dns", "127.0.0.1"] if egress is not None else []),
            *mounts,
        ]
        if benchmark == "swe_pro_v2":
            for k, v in SYSCTLS.items():
                run_args += ["--sysctl", f"{k}={v}"]
        for k, v in container_env.items():
            run_args += ["-e", f"{k}={v}"]
        run_args += [image, "sleep", str(int(wall_s + 3600))]
        subprocess.run(["docker", "rm", "-f", cname], capture_output=True)
        proc = subprocess.run(["docker", *run_args], capture_output=True, text=True, timeout=600)
        if proc.returncode != 0:
            return {
                "task_id": task.task_id,
                "error": f"docker run failed: {proc.stderr.strip()[-500:]}",
                "failure": {"category": "environment", "detail": "docker_run_failed"},
            }

        box = DockerBox(cname)
        py_bin = f"{raven_venv}/bin/python"
        py_path_in_container = ":".join(
            [
                "/opt/raven",
                *(
                    f"/opt/raven/plugins-dist/{p.name}"
                    for p in sorted((raven_root / "plugins-dist").glob("*"))
                    if p.is_dir()
                ),
            ]
        )
        # 1. Start wire_bridge inside container and verify Raven runtime imports cleanly
        _, bridge_out = box.run(
            f"PYTHONPATH={shlex.quote(py_path_in_container)} {py_bin} -c 'import ssl, sqlite3, raven; print(\"RAVEN_RUNTIME_OK\")'\n"
            f"CODE_MODEL_API_KEY={shlex.quote(api_key)} nohup {py_bin} /control/wire_bridge.py "
            "--port 18080 --socket /model_sock/m.sock --wire /control/wire >/control/bridge.log 2>&1 &\n"
            f"{py_bin} -c 'import socket,time\n"
            "for _ in range(40):\n"
            "  try: socket.create_connection((\"127.0.0.1\",18080),2).close(); print(\"BRIDGE_UP\"); break\n"
            "  except OSError: time.sleep(0.25)'",
            timeout_s=60,
            user="0",
        )
        if "RAVEN_RUNTIME_OK" not in bridge_out or "BRIDGE_UP" not in bridge_out:
            return {
                "task_id": task.task_id,
                "error": f"container runtime/bridge probe failed: {bridge_out[-400:]}",
                "failure": {"category": "environment", "detail": "runtime_or_bridge_probe_failed"},
            }
        # 2. Prep CA / scrub if configured
        if extra_Prep:
            prep_rc, prep_out = box.run("\n".join(["set +e", *extra_Prep, "exit 0"]), timeout_s=600, user="0")
            (control / "prep.log").write_text(prep_out, encoding="utf-8")

        # 3. Determine workdir & git snapshot for patch benchmarks
        _, who_out = box.run('echo "PWD=$(pwd)"; echo "UID=$(id -u)"; echo "GID=$(id -g)"', timeout_s=30)
        who = parse_kv(who_out)
        workdir = str(task.meta.get("workdir") or who.get("PWD") or "/")
        snap: dict[str, str] = {}
        if benchmark in ("swe_pro_v2", "swe_verified"):
            _, snap_out = box.run(SNAPSHOT_SH.format(repo=shlex.quote(workdir)), timeout_s=300, user="0")
            snap = parse_kv(snap_out)

        # 4. Stage RAVEN_HOME outside workdir & launch Raven-Code
        exports = " ".join(f"{k}={shlex.quote(v)}" for k, v in RAVEN_CODE_SWITCHES.items())
        oom_line = f"{py_bin} /control/oom_guard.py >/dev/null 2>&1 &\n" if benchmark == "swe_pro_v2" else ""
        cond_line = ACTIVATE_TESTBED if benchmark == "swe_verified" else ""
        uid_gid = f"{who.get('UID', '0')}:{who.get('GID', '0')}"
        box.run(
            f"mkdir -p /var/lib/raven-home/.raven && cp /control/code-config.json /var/lib/raven-home/code-config.json "
            f"&& cp /control/message.txt /var/lib/raven-home/.raven/message-1.txt "
            f"&& chown -R {uid_gid} /var/lib/raven-home && chmod a+x /root 2>/dev/null || true",
            timeout_s=60,
            user="0",
        )
        agent_sh = (
            f"export {exports} RAVEN_HOME=/var/lib/raven-home/.raven CODE_STATE_ROOT=/var/lib/raven-home/state "
            f"PYTHONPATH={shlex.quote(py_path_in_container)}\n"
            f"{oom_line}"
            f"cd {shlex.quote(workdir)}\n"
            f"{cond_line}"
            'MSG="$(cat /var/lib/raven-home/.raven/message-1.txt)"; rm -f /var/lib/raven-home/.raven/message-1.txt\n'
            f'{py_bin} /opt/raven/agents/raven-code/run.py --config /var/lib/raven-home/code-config.json '
            f'--workspace {shlex.quote(workdir)} --session main --task "$MSG"\n'
            'echo "RAVEN_EXIT=$?"\n'
        )
        rc, agent_log = box.run(agent_sh, timeout_s=wall_s)
        (control / "agent.log").write_text(agent_log, encoding="utf-8")

        # 5. Reap Raven agent processes (preserving background services started via run_in_background!)
        box.run(
            f"cp /tmp/.rc-oom-guard.json /control/oom_guard.json 2>/dev/null; "
            f"pkill -9 -f '/opt/raven/agents/raven-code/run.py'; "
            f"pkill -9 -f '{py_bin} -m raven agent'; "
            f"cp -r /var/lib/raven-home/.raven /control/raven_home 2>/dev/null; "
            f"chmod -R a+rwX /control 2>/dev/null; true",
            timeout_s=120,
            user="0",
        )

        # 6. Collect submission: container-state verifier (TB2.1) or git diff patch (SWE-Pro v2 / Verified)
        if benchmark == "terminal_bench_2_1":
            tdir = Path(task.meta["task_dir"])
            box.put(tdir / "tests", "/tests")
            venv_map: dict[str, str] = {"UV_PYTHON_INSTALL_DIR": "/opt/uv-python-rw"}
            if egress is not None and attempt_tok is not None:
                venv_map = egress.env(venv_map, f"{attempt_tok}.verifier")
            elif egress_upstream:
                for pvar in ("http_proxy", "https_proxy", "HTTP_PROXY", "HTTPS_PROXY"):
                    venv_map[pvar] = egress_upstream
                venv_map["no_proxy"] = venv_map["NO_PROXY"] = "127.0.0.1,localhost"
            v_env = "export " + " ".join(f"{k}={shlex.quote(v)}" for k, v in venv_map.items()) + "\n"
            v_timeout = float(task.meta.get("verifier_timeout_s", 900))
            box.run("mkdir -p /logs/verifier /logs/agent /opt/uv-python-rw", timeout_s=30, user="0")
            v_rc, v_log = box.run(f"{v_env}bash /tests/test.sh\n", timeout_s=v_timeout, user="0", workdir=workdir)
            (control / "verifier.log").write_text(v_log, encoding="utf-8")
            shutil.rmtree(verifier_out, ignore_errors=True)
            box.get("/logs/verifier", verifier_out)
        elif snap.get("HEAD"):
            against = snap["TREE"] if benchmark == "swe_verified" and snap.get("TREE") else snap["HEAD"]
            box.run(
                COLLECT_PATCH_SH.format(
                    repo=shlex.quote(workdir), against=against, head=snap["HEAD"], out="/tmp/.mt2.patch"
                ),
                timeout_s=300,
                user="0",
            )
            box.get("/tmp/.mt2.patch", deliverables / "patch.diff")

        wsum = read_wire_summary(wire_dir)
        calls = wsum["calls"]
        chat = [c for c in calls if "messages" in c]
        if chat and not any(int(c.get("status") or 0) == 200 for c in chat):
            return {
                "task_id": task.task_id,
                "error": "no model request succeeded",
                "failure": {"category": "model_service", "detail": "all_chat_failed"},
            }
        return {
            "task_id": task.task_id,
            "exec_rc": rc,
            "elapsed_s": round(time.monotonic() - t0, 2),
            "steps": wsum["n_calls"],
            "offered_tools": wsum["offered_tools"],
            "patch_bytes": (deliverables / "patch.diff").stat().st_size if (deliverables / "patch.diff").is_file() else 0,
            "egress_attempt": attempt_tok,
            "error": None,
            "failure": None,
        }
    finally:
        subprocess.run(["docker", "rm", "-f", cname], capture_output=True)
        forwarder.close()
        shutil.rmtree(sock_dir, ignore_errors=True)


def grade_swe_verified_task(
    *,
    task_id: str,
    instance_row: dict[str, Any],
    patch_path: Path,
    grade_dir: Path,
    grader_python: Path,
    timeout_s: float = 1800.0,
    pip_proxy: str = "",
    allow_pull: bool = True,
) -> dict[str, Any]:
    grade_dir.mkdir(parents=True, exist_ok=True)
    inst_file = grade_dir / "instance.json"
    inst_file.write_text(json.dumps(instance_row, ensure_ascii=False), encoding="utf-8")
    work = grade_dir / f"work-{uuid.uuid4().hex[:8]}"
    cmd = [
        str(grader_python),
        str(HERE / "graders" / "swe_verified_grade.py"),
        "--instance",
        str(inst_file),
        "--patch",
        str(patch_path.resolve()),
        "--work",
        str(work),
        "--out",
        str(grade_dir / "harness"),
        "--timeout",
        str(int(timeout_s)),
        "--run-id",
        f"mt2-{uuid.uuid4().hex[:8]}",
        *(["--pip-proxy", pip_proxy] if pip_proxy else []),
        *(["--allow-pull"] if allow_pull else []),
    ]
    t0 = time.time()
    proc = subprocess.run(cmd, capture_output=True, text=True, errors="replace", timeout=timeout_s + 900)
    (grade_dir / "grader.log").write_text(proc.stdout + "\n--- stderr ---\n" + proc.stderr, encoding="utf-8")
    lines = [x for x in proc.stdout.splitlines() if x.startswith("{")]
    row = json.loads(lines[-1]) if lines else {"status": "error", "reward": None, "error": f"rc={proc.returncode}"}
    ok = row.get("status") == "ok" and row.get("reward") is not None
    return {
        "task_id": task_id,
        "graded_ok": ok,
        "score": float(row["reward"]) if ok else None,
        "resolved": bool(row.get("reward")) if ok else None,
        "grader": row,
        "grade_sec": round(time.time() - t0, 1),
    }


def aggregate_swe_verified(grades: list[dict[str, Any]], planned: int) -> dict[str, Any]:
    valid = [g for g in grades if g.get("graded_ok") and g.get("score") is not None]
    scores = [float(g["score"]) for g in valid]
    return {
        "planned_tasks": planned,
        "graded_tasks": len(valid),
        "resolved": int(sum(scores)),
        "mean_score": (sum(scores) / len(scores) * 100.0) if scores else None,
        "bootstrap_95ci": bootstrap_ci(scores) if scores and len(scores) == planned else None,
    }


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--benchmark", required=True, choices=["terminal_bench_2_1", "swe_pro_v2", "swe_verified"])
    ap.add_argument(
        "--data",
        "--dataset-path",
        dest="data",
        required=True,
        help="Dataset directory or file (TB2.1 tasks dir, SWE-Pro v2 dir, or SWE-Verified parquet/jsonl)",
    )
    ap.add_argument(
        "--raven-root",
        default=os.environ.get("RAVEN_ROOT", ""),
        required=not bool(os.environ.get("RAVEN_ROOT")),
        help="Path to Raven checkout (or set RAVEN_ROOT)",
    )
    ap.add_argument("--output-dir", required=True, help="Run output directory (resumable)")
    ap.add_argument("--execution-mode", choices=["docker", "local"], default="docker")
    ap.add_argument("--api-base", default=os.environ.get("OPENAI_BASE_URL", "http://127.0.0.1:8000/v1"))
    ap.add_argument("--model", default="miromind-ai/MiroThinker-2.0-preview")
    ap.add_argument("--concurrency", type=int, default=4)
    ap.add_argument("--limit", type=int, default=None)
    ap.add_argument("--task-ids", default="", help="Optional comma-separated task IDs")
    ap.add_argument("--only-generate", action="store_true")
    ap.add_argument("--only-grade", action="store_true")
    args = ap.parse_args(argv)

    raven_root = Path(args.raven_root).expanduser().resolve()
    raven_venv_env = os.environ.get("RAVEN_VENV")
    raven_venv = Path(raven_venv_env).expanduser().resolve() if raven_venv_env else (raven_root / ".venv").resolve()
    raven_python = raven_venv / "bin" / "python" if (raven_venv / "bin" / "python").is_file() else Path(sys.executable)
    api_key = os.environ.get("OPENAI_API_KEY") or "EMPTY"
    dataset_path = Path(args.data).expanduser().resolve()
    if args.benchmark == "terminal_bench_2_1" and (dataset_path / "tasks").is_dir():
        dataset_path = dataset_path / "tasks"
    selected_ids = {x.strip() for x in args.task_ids.split(",") if x.strip()} or None
    grader_proxy = os.environ.get("GRADER_PROXY") or os.environ.get("HTTPS_PROXY", "")
    grader_python = Path(os.environ.get("SWEBENCH_PYTHON", sys.executable))

    verified_rows: dict[str, dict[str, Any]] = {}
    if args.benchmark == "terminal_bench_2_1":
        tasks = load_terminal_bench_tasks(dataset_path, limit=args.limit, task_ids=selected_ids)
        grade_fn = (
            None
            if args.only_generate
            else lambda task, tdir, _gdir: grade_terminal_bench_task(task.task_id, tdir / "verifier")
        )
        agg_fn = aggregate_terminal_bench
    elif args.benchmark == "swe_pro_v2":
        tasks = load_swe_pro_v2_tasks(dataset_path, limit=args.limit, task_ids=selected_ids)
        grade_fn = (
            None
            if args.only_generate
            else lambda task, tdir, gdir: grade_swe_pro_v2_task(
                task_id=task.task_id,
                task_dir_in_release=Path(task.meta["task_dir"]),
                patch_path=tdir / "workspace" / "deliverable_files" / "patch.diff",
                grade_dir=gdir,
                image=task.meta["docker_image"],
                grader_proxy=grader_proxy,
            )
        )
        agg_fn = aggregate_swe_pro_v2
    else:
        tasks, verified_rows = load_swe_verified_tasks(dataset_path, limit=args.limit, task_ids=selected_ids)
        grade_fn = (
            None
            if args.only_generate
            else lambda task, tdir, gdir: grade_swe_verified_task(
                task_id=task.task_id,
                instance_row=verified_rows[task.task_id],
                patch_path=tdir / "workspace" / "deliverable_files" / "patch.diff",
                grade_dir=gdir,
                grader_python=grader_python,
                pip_proxy=grader_proxy,
            )
        )
        agg_fn = aggregate_swe_verified

    out_dir = Path(args.output_dir).resolve()
    gen_fn = None
    if not args.only_grade:
        if args.execution_mode == "local":
            gen_fn = lambda task, tdir: run_coding_task_local(
                benchmark=args.benchmark,
                task=task,
                task_dir=tdir,
                raven_root=raven_root,
                raven_python=raven_python,
                args=args,
                api_key=api_key,
            )
        else:
            gen_fn = lambda task, tdir: run_coding_task_docker(
                benchmark=args.benchmark,
                task=task,
                task_dir=tdir,
                raven_root=raven_root,
                raven_venv=raven_venv,
                raven_python_dir=None,
                args=args,
                api_key=api_key,
                run_dir=out_dir,
            )

    summary = run_batch(
        run_dir=out_dir,
        tasks=tasks,
        generate_fn=gen_fn,
        grade_fn=grade_fn,
        aggregate_fn=agg_fn,
        manifest_info={
            "domain": "coding",
            "benchmark": args.benchmark,
            "execution_mode": args.execution_mode,
            "raven_root": str(raven_root),
            "model": {"name": args.model, "api_base": args.api_base},
        },
        concurrency=args.concurrency,
        grade_concurrency=args.concurrency,
        only_generate=args.only_generate,
        only_grade=args.only_grade,
    )
    write_json(out_dir / "summary.json", summary)
    print(json.dumps(summary, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
