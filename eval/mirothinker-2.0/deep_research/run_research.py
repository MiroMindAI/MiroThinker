#!/usr/bin/env python3
"""Run and grade Deep Research benchmarks (BrowseComp, BrowseComp-ZH, xBench-DeepSearch, HLE)."""

from __future__ import annotations

import argparse
import copy
import gzip
import json
import os
import re
import shutil
import signal
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from common.chat_client import ModelEndpoint  # noqa: E402
from common.runner import EvalTask, run_batch  # noqa: E402
from common.stats import sha256_text  # noqa: E402
from deep_research.grade_short_answer import BENCHMARK_SPECS, ShortAnswerBenchmark  # noqa: E402

TURN_LIMIT_PLACEHOLDER = "I reached the time limit for this turn before completing the task."
_SECRET_ENV = re.compile(r"KEY|TOKEN|SECRET|PASSWORD|CREDENTIAL|^RESEARCH_", re.IGNORECASE)
WEB_KEYS = ("SERPER_API_KEY", "JINA_API_KEY")

_RENDER_PROFILE = r"""
import json, sys
from pathlib import Path
payload = json.load(sys.stdin)
raven_root = Path(payload["raven_root"])
for extra in [raven_root, *sorted((raven_root / "plugins-dist").glob("*")), Path(payload["product"]) / "plugins" / "research-flow"]:
    if extra.is_dir():
        sys.path.insert(0, str(extra))
from research_flow.config import FlowConfig
from research_flow.prompts import render_identity_and_contract
cfg = FlowConfig.from_slice(dict(payload["flow_slice"], identityOverride=payload["soul"]))
identity, contract = render_identity_and_contract(cfg)
json.dump({"soul.md": identity, "agent.md": contract}, sys.stdout)
"""


def raven_pythonpath(raven_root: Path, existing: str = "") -> str:
    parts = [
        str(raven_root),
        *(str(p) for p in sorted((raven_root / "plugins-dist").glob("*")) if p.is_dir()),
        *(x for x in existing.split(":") if x),
    ]
    return ":".join(dict.fromkeys(parts))


def text_of(content: Any) -> str:
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return "".join(p.get("text", "") for p in content if isinstance(p, dict))
    return ""


def read_jsonl(path: Path) -> list[dict[str, Any]]:
    rows = []
    for line in Path(path).read_text(encoding="utf-8", errors="replace").splitlines():
        if line.strip():
            try:
                rows.append(json.loads(line))
            except ValueError:
                continue
    return rows


def read_session(home: Path) -> tuple[list[dict[str, Any]], Path | None]:
    folder = Path(home) / "sessions"
    files = sorted(folder.glob("*/*.jsonl"), key=lambda p: p.name) if folder.is_dir() else []
    done = [p for p in files if not p.name.endswith(".partial.jsonl")]
    pick = (done or files or [None])[-1]
    return (read_jsonl(pick), pick) if pick else ([], None)


def final_message(rows: list[dict[str, Any]]) -> str:
    for row in reversed(rows):
        if row.get("role") == "assistant" and not row.get("tool_calls") and text_of(row.get("content")).strip():
            return text_of(row.get("content"))
    return ""


def trajectory_stats(rows: list[dict[str, Any]]) -> dict[str, Any]:
    turns, calls, searches = 0, {}, []
    for row in rows:
        if row.get("role") != "assistant":
            continue
        turns += 1
        for call in row.get("tool_calls") or ():
            fn = (call or {}).get("function") or {}
            name = fn.get("name") or (call or {}).get("name") or "?"
            calls[name] = calls.get(name, 0) + 1
            if name == "web_search":
                args = fn.get("arguments")
                if isinstance(args, str):
                    try:
                        args = json.loads(args)
                    except ValueError:
                        args = {}
                searches.append((args or {}).get("query", "") if isinstance(args, dict) else "")
    return {
        "assistant_turns": turns,
        "tool_calls": calls,
        "n_tool_calls": sum(calls.values()),
        "search_queries": searches[:50],
    }


def kill_group(pid: int) -> None:
    try:
        os.killpg(pid, signal.SIGKILL)
    except (ProcessLookupError, PermissionError):
        pass


def usage_of(data: bytes, ctype: str | None) -> dict[str, Any]:
    text = data.decode("utf-8", errors="replace")
    if "text/event-stream" in (ctype or "") or text.lstrip().startswith("data:"):
        usage: dict[str, Any] = {}
        for line in text.splitlines():
            if line.startswith("data:") and line[5:].strip() not in ("", "[DONE]"):
                try:
                    chunk = json.loads(line[5:])
                except ValueError:
                    continue
                if isinstance(chunk, dict) and isinstance(chunk.get("usage"), dict):
                    usage = chunk["usage"]
        return usage
    try:
        usage = json.loads(text).get("usage") or {}
    except (ValueError, AttributeError):
        usage = {}
    return usage if isinstance(usage, dict) else {}


class RecordingProxy:
    """Per-task 127.0.0.1 HTTP forwarder recording model wire requests, usage, and endpoint errors."""

    def __init__(self, endpoint: ModelEndpoint, wire: Path, timeout_s: float = 900.0):
        self.upstream = endpoint.api_base.rstrip("/")
        self.api_key = endpoint.api_key
        self.wire = wire
        self.timeout_s = timeout_s
        self.opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        self.lock = threading.Lock()
        self.requests: list[dict[str, Any]] = []
        self.usage = {"prompt_tokens": 0, "completion_tokens": 0, "total_tokens": 0}
        self.model_service_errors = 0
        self.chat_ok = 0
        self.last_activity = time.monotonic()
        wire.mkdir(parents=True, exist_ok=True)
        owner = self

        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, *args: Any) -> None:
                pass

            def do_GET(self) -> None:
                owner.forward(self, "GET")

            def do_POST(self) -> None:
                owner.forward(self, "POST")

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)

    @property
    def api_base(self) -> str:
        return f"http://127.0.0.1:{self.server.server_port}/v1"

    def start(self) -> "RecordingProxy":
        self.thread.start()
        return self

    def stop(self) -> None:
        self.server.shutdown()
        self.server.server_close()

    def forward(self, handler: BaseHTTPRequestHandler, method: str) -> None:
        self.last_activity = time.monotonic()
        length = int(handler.headers.get("Content-Length") or 0)
        body = handler.rfile.read(length) if length else b""
        path = handler.path[3:] if handler.path.startswith("/v1") else handler.path
        headers = {
            k: v
            for k, v in handler.headers.items()
            if k.lower() not in ("host", "content-length", "authorization", "connection", "accept-encoding")
        }
        headers["Accept-Encoding"] = "identity"
        if self.api_key:
            headers["Authorization"] = "Bearer " + self.api_key
        req = urllib.request.Request(self.upstream + path, data=body or None, headers=headers, method=method)
        started, error, ctype = time.monotonic(), None, "application/json"
        try:
            with self.opener.open(req, timeout=self.timeout_s) as resp:
                status, data, ctype = resp.status, resp.read(), resp.headers.get("Content-Type")
        except urllib.error.HTTPError as exc:
            status, data, ctype = exc.code, exc.read(), exc.headers.get("Content-Type")
        except Exception as exc:  # noqa: BLE001
            error = f"{type(exc).__name__}: {exc}"
            status, data = 502, json.dumps({"error": {"message": error, "type": "eval_proxy"}}).encode("utf-8")
        self.record(method, handler.path, body, status, data, error, time.monotonic() - started, ctype)
        handler.send_response(status)
        handler.send_header("Content-Type", ctype or "application/json")
        handler.send_header("Content-Length", str(len(data)))
        handler.end_headers()
        handler.wfile.write(data)

    def record(
        self,
        method: str,
        path: str,
        body: bytes,
        status: int,
        data: bytes,
        error: str | None,
        elapsed: float,
        ctype: str | None = None,
    ) -> None:
        entry: dict[str, Any] = {
            "ts": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
            "method": method,
            "path": path,
            "status": status,
            "elapsed_s": round(elapsed, 3),
            "error": error,
        }
        payload = None
        if body:
            try:
                payload = json.loads(body)
            except ValueError:
                payload = None
        if isinstance(payload, dict) and ("messages" in payload or "input" in payload):
            wire = "chat" if "messages" in payload else "responses"
            if wire == "chat":
                system = next((text_of(m.get("content")) for m in payload["messages"] if m.get("role") == "system"), None)
                count = len(payload["messages"])
            else:
                system = payload.get("instructions") if isinstance(payload.get("instructions"), str) else None
                count = len(payload["input"]) if isinstance(payload.get("input"), list) else 1
            entry.update(
                {
                    "chat": True,
                    "wire": wire,
                    "n_messages": count,
                    "tools": sorted(
                        ((t.get("function") or {}).get("name") or t.get("name") or "?")
                        for t in payload.get("tools") or []
                    ),
                    "sampling": {
                        k: v for k, v in payload.items() if k not in ("messages", "tools", "input", "instructions")
                    },
                    "system_prompt_sha256": sha256_text(system) if system else None,
                    "system_prompt_chars": len(system) if system else None,
                }
            )
        if status == 429 or status >= 500 or error:
            entry["model_service_error"] = True
        elif entry.get("chat"):
            usage = usage_of(data, ctype)
            entry["stream"] = bool(payload.get("stream")) if isinstance(payload, dict) else False
            if "input_tokens" in usage:
                usage = {
                    "prompt_tokens": usage.get("input_tokens"),
                    "completion_tokens": usage.get("output_tokens"),
                    "total_tokens": usage.get("total_tokens"),
                    **usage,
                }
            entry["usage"] = usage
        with self.lock:
            if entry.get("model_service_error"):
                self.model_service_errors += 1
            elif entry.get("chat"):
                self.chat_ok += 1
                for key in self.usage:
                    self.usage[key] += int(entry.get("usage", {}).get(key) or 0)
            first_chat = entry.get("chat") and self.first_chat() is None
            self.requests.append(entry)
            self.last_activity = time.monotonic()
            with (self.wire / "requests.jsonl").open("a", encoding="utf-8") as f:
                f.write(json.dumps(entry, ensure_ascii=False) + "\n")
            if first_chat:
                with gzip.open(self.wire / "first_request.json.gz", "wt", encoding="utf-8") as f:
                    json.dump(payload, f, ensure_ascii=False)

    def first_chat(self) -> dict[str, Any] | None:
        return next((r for r in self.requests if r.get("chat")), None)

    def last_chat(self) -> dict[str, Any] | None:
        return next((r for r in reversed(self.requests) if r.get("chat")), None)

    def last_chat_failed(self) -> bool:
        last = self.last_chat()
        return bool(last and last.get("model_service_error"))


class RavenResearchRunner:
    """Drives ``raven agent`` using ``<raven-root>/harnesses/mirothinker2/raven-research``."""

    def __init__(
        self,
        *,
        raven_root: Path,
        raven_bin: Path,
        benchmark: str,
        omit_thinking_budget: bool = False,
        max_turns: int = 300,
        wall_clock_s: float = 24000.0,
        hang_timeout_s: int = 1800,
        request_timeout_s: float = 900.0,
        digest_api_base: str | None = None,
        digest_model: str | None = None,
        digest_api_key_env: str | None = None,
        no_proxy_hosts: str = "",
    ):
        self.raven_root = raven_root.expanduser().resolve()
        self.raven_bin = raven_bin.expanduser().resolve()
        self.product = self.raven_root / "agents" / "raven-research"
        self.harness_dir = self.raven_root / "harnesses" / "mirothinker2" / "raven-research"
        cfg_name = "config.eval.xbench.json" if benchmark == "xbench_deepsearch" else "config.eval.json"
        self.config_template_path = self.harness_dir / cfg_name
        self.soul_path = self.harness_dir / "prompts" / "soul.md"
        self.omit_thinking_budget = omit_thinking_budget
        self.max_turns = max_turns
        self.wall_clock_s = wall_clock_s
        self.hang_timeout_s = hang_timeout_s
        self.request_timeout_s = request_timeout_s
        self.digest_api_base = digest_api_base
        self.digest_model = digest_model
        self.digest_api_key_env = digest_api_key_env
        self.no_proxy_hosts = no_proxy_hosts
        self._profile: dict[str, str] | None = None
        self._profile_lock = threading.Lock()

    def interpreter(self) -> Path:
        real = Path(os.path.realpath(self.raven_bin))
        beside = real.parent / "python"
        if beside.exists():
            return beside
        try:
            first = real.open("rb").readline().decode(errors="replace").strip()
        except OSError:
            first = ""
        if first.startswith("#!"):
            return Path(first[2:].split()[0])
        return Path(sys.executable)

    def base_config(self) -> dict[str, Any]:
        cfg = json.loads(self.config_template_path.read_text(encoding="utf-8"))
        flow = cfg["plugins"]["config"]["research-flow"]
        if self.digest_api_base or self.digest_model or self.digest_api_key_env:
            ep = (flow.get("modelEndpoints") or [{}])[0]
            if self.digest_model:
                ep["model"] = self.digest_model
                flow["digest"]["model"] = self.digest_model
            if self.digest_api_base:
                ep["apiBase"] = self.digest_api_base
            if self.digest_api_key_env:
                ep["apiKeyEnv"] = self.digest_api_key_env
            flow["modelEndpoints"] = [ep]
        return cfg

    def endpoint_key_vars(self) -> list[str]:
        flow = self.base_config()["plugins"]["config"]["research-flow"]
        return [str(e["apiKeyEnv"]) for e in (flow.get("modelEndpoints") or []) if isinstance(e, dict) and e.get("apiKeyEnv")]

    def validate(self, check_env_keys: bool = True) -> None:
        for required in (self.raven_bin, self.config_template_path, self.soul_path, self.product / "plugins" / "research-flow"):
            if not required.exists():
                raise FileNotFoundError(
                    f"missing Raven Deep Research harness path: {required} "
                    "(ensure Raven is checked out on branch feat/mirothinker2_harness)"
                )
        if check_env_keys:
            needed = [*WEB_KEYS, *self.endpoint_key_vars()]
            missing = [k for k in needed if not os.environ.get(k)]
            if missing:
                raise RuntimeError(f"missing required environment variables for Deep Research tools/digest: {missing}")
        self.profile()

    def profile(self) -> dict[str, str]:
        with self._profile_lock:
            if self._profile is None:
                flow_slice = copy.deepcopy(self.base_config()["plugins"]["config"]["research-flow"])
                flow_slice["maxIterations"] = self.max_turns
                payload = {
                    "raven_root": str(self.raven_root),
                    "product": str(self.product),
                    "flow_slice": flow_slice,
                    "soul": self.soul_path.read_text(encoding="utf-8").rstrip("\n"),
                }
                res = subprocess.run(
                    [str(self.interpreter()), "-I", "-c", _RENDER_PROFILE],
                    input=json.dumps(payload),
                    capture_output=True,
                    text=True,
                    timeout=180,
                )
                if res.returncode != 0:
                    raise RuntimeError(f"research-flow profile render failed: {res.stderr.strip()[-1500:]}")
                self._profile = json.loads(res.stdout)
            return dict(self._profile)

    def render_task_config(self, model_name: str, proxy_api_base: str) -> tuple[dict[str, Any], dict[str, Any]]:
        cfg = self.base_config()
        cfg["plugins"]["dirs"] = [str(self.product / "plugins")]
        defaults = cfg["agents"]["defaults"]
        flow = cfg["plugins"]["config"]["research-flow"]
        defaults["model"] = model_name
        defaults["provider"] = "custom"
        defaults["maxToolIterations"] = flow["maxIterations"] = int(self.max_turns)
        cfg["providers"]["custom"] = {"apiBase": proxy_api_base, "apiKey": "EMPTY", "protocol": "chat"}
        template_overrides = next(iter((defaults.get("modelOverrides") or {}).values()), {})
        override = copy.deepcopy(template_overrides)
        if self.omit_thinking_budget:
            override.pop("thinking_token_budget", None)
        defaults["modelOverrides"] = {model_name: override}
        expected_sampling = {"temperature": defaults.get("temperature", 1.0), **override}
        return cfg, expected_sampling

    def agent_env(self, home: Path) -> dict[str, str]:
        env = {k: v for k, v in os.environ.items() if not _SECRET_ENV.search(k)}
        for key in (*WEB_KEYS, *self.endpoint_key_vars()):
            if os.environ.get(key):
                env[key] = os.environ[key]
        env.pop("RAVEN_HOME", None)
        direct = ["127.0.0.1", "localhost", *(h.strip() for h in self.no_proxy_hosts.split(",") if h.strip())]
        for var in ("NO_PROXY", "no_proxy"):
            env[var] = ",".join([*(h for h in env.get(var, "").split(",") if h), *direct])
        env["PYTHONPATH"] = raven_pythonpath(self.raven_root, env.get("PYTHONPATH", ""))
        return {**env, "HOME": str(home), "PYTHONDONTWRITEBYTECODE": "1"}

    def wait_for_agent(self, process: subprocess.Popen, proxy: RecordingProxy, started: float) -> tuple[str, int | None]:
        poll = max(0.05, min(5.0, self.wall_clock_s / 4, self.hang_timeout_s / 4 if self.hang_timeout_s else 5.0))
        status, exit_code = "ok", None
        while True:
            try:
                exit_code = process.wait(timeout=poll)
                break
            except subprocess.TimeoutExpired:
                pass
            now = time.monotonic()
            if now - started > self.wall_clock_s:
                status = "timeout"
                break
            if self.hang_timeout_s and now - proxy.last_activity > self.hang_timeout_s:
                status = "hung"
                break
        kill_group(process.pid)
        if status != "ok":
            try:
                process.wait(timeout=30)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait()
        return status, exit_code

    def run_task(self, task: EvalTask, task_dir: Path, endpoint: ModelEndpoint) -> dict[str, Any]:
        control = task_dir / "control"
        if control.exists():
            shutil.rmtree(control, ignore_errors=True)
        home, ws, wire = control / "home", control / "ws", control / "wire"
        for folder in (home, ws / "agent_memory" / "profile", wire):
            folder.mkdir(parents=True, exist_ok=True)
        for name, text in self.profile().items():
            (ws / "agent_memory" / "profile" / name).write_text(text, encoding="utf-8")
        question_path = control / "question.txt"
        question_path.write_text(task.prompt, encoding="utf-8")
        status, exit_code, stderr_tail, started = "ok", None, "", time.monotonic()
        proxy = RecordingProxy(endpoint, wire, timeout_s=self.request_timeout_s)
        expected_sampling: dict[str, Any] = {}
        try:
            proxy.start()
            cfg, expected_sampling = self.render_task_config(endpoint.name, proxy.api_base)
            config_path = control / "config.json"
            config_path.write_text(json.dumps(cfg, indent=2), encoding="utf-8")
            cmd = [
                str(self.raven_bin),
                "agent",
                "--message-file",
                str(question_path),
                "--home",
                str(ws),
                "--no-markdown",
                "--no-logs",
                "--config",
                str(config_path),
            ]
            stderr_path = control / "raven.stderr"
            try:
                with stderr_path.open("wb") as stderr:
                    proc = subprocess.Popen(
                        cmd,
                        env=self.agent_env(home),
                        cwd=ws,
                        stdout=subprocess.DEVNULL,
                        stderr=stderr,
                        start_new_session=True,
                    )
                status, exit_code = self.wait_for_agent(proc, proxy, started)
            except OSError as exc:
                status, stderr_tail = "launch_error", f"{type(exc).__name__}: {exc}"
            else:
                stderr_tail = stderr_path.read_text(encoding="utf-8", errors="replace")[-1500:]
        finally:
            proxy.stop()
            shutil.rmtree(home / ".raven" / "traces", ignore_errors=True)

        elapsed = round(time.monotonic() - started, 1)
        rows, session = read_session(ws)
        final = final_message(rows)
        if status == "ok" and final.strip() == TURN_LIMIT_PLACEHOLDER:
            status, final = "turn_limit", ""
        if status == "ok" and not final:
            status = "no_answer" if exit_code == 0 else f"exit_{exit_code}"
        (control / "trajectory.jsonl").write_text(
            "".join(json.dumps(r, ensure_ascii=False) + "\n" for r in rows), encoding="utf-8"
        )
        first = proxy.first_chat()
        on_wire = (first or {}).get("sampling") or {}
        problems = (
            ["no chat request recorded"]
            if first is None
            else [f"{k}={on_wire.get(k)!r} on wire, expected {v!r}" for k, v in expected_sampling.items() if on_wire.get(k) != v]
        )
        if first and first.get("wire") and first["wire"] != "chat":
            problems.insert(0, f"{first['wire']} API on wire, expected chat")
        meta: dict[str, Any] = {
            "deliverable_text": final if status == "ok" else "",
            "status": status,
            "exit_code": exit_code,
            "elapsed_s": elapsed,
            "usage": dict(proxy.usage),
            "llm_http_requests": len(proxy.requests),
            "llm_chat_ok": proxy.chat_ok,
            "model_service_errors": proxy.model_service_errors,
            "offered_tools": first.get("tools") if first else None,
            "harness_check": {
                "ok": not problems if first else None,
                "problems": problems,
                "wire": first.get("wire") if first else None,
                "sampling_on_wire": {k: on_wire.get(k) for k in expected_sampling if k in on_wire},
                "system_prompt_sha256": first.get("system_prompt_sha256") if first else None,
            },
            "trajectory": trajectory_stats(rows),
            "session": str(session) if session else None,
            "final_message_raw": final_message(rows),
            "stderr_tail": stderr_tail,
            "error": None,
            "failure": None,
        }
        meta["steps"] = meta["trajectory"]["assistant_turns"]
        last = proxy.last_chat() or {}
        if status == "launch_error":
            meta.update(error=stderr_tail, failure={"category": "environment", "detail": "raven did not start"})
        elif status == "hung":
            meta.update(
                error=f"hung: no model traffic for {self.hang_timeout_s} s, raven killed",
                failure={"category": "hung", "detail": f"no model traffic for {self.hang_timeout_s} s"},
            )
        elif status == "timeout":
            meta.update(
                error=f"wall clock {self.wall_clock_s:.0f} s exceeded",
                failure={"category": "agent", "detail": "wall_timeout"},
            )
        elif status == "turn_limit":
            meta.update(
                error="raven ended its turn on its own time limit without an answer",
                failure={"category": "agent", "detail": "turn_limit"},
            )
        elif status != "ok":
            if proxy.last_chat_failed():
                detail = f"last model call failed: status {last.get('status')} {last.get('error') or ''}".strip()
                meta.update(
                    error=f"{status}: {detail}",
                    failure={"category": "model_service", "detail": detail},
                )
            else:
                meta.update(error=f"{status}: no final answer", failure={"category": "agent", "detail": status})
        return meta


def resolve_raven_bin(raven_root: Path, explicit_bin: str | None) -> Path:
    if explicit_bin:
        return Path(explicit_bin)
    for rel in (".venv/bin/raven", "venv/bin/raven"):
        cand = raven_root / rel
        if cand.is_file():
            return cand
    which = shutil.which("raven")
    if which:
        return Path(which)
    return raven_root / ".venv/bin/raven"


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--benchmark", required=True, choices=sorted(BENCHMARK_SPECS))
    ap.add_argument("--data", "--tasks-file", dest="data", required=True, help="JSONL file of questions and answers")
    ap.add_argument(
        "--raven-root",
        default=os.environ.get("RAVEN_ROOT", ""),
        required=not bool(os.environ.get("RAVEN_ROOT")),
        help="Path to Raven checkout (or set RAVEN_ROOT)",
    )
    ap.add_argument("--output-dir", required=True, help="Run output directory (resumable)")
    ap.add_argument("--api-base", default=os.environ.get("OPENAI_BASE_URL", "http://127.0.0.1:8000/v1"))
    ap.add_argument("--model", default="miromind-ai/MiroThinker-2.0-preview")
    ap.add_argument("--concurrency", type=int, default=16)
    ap.add_argument("--limit", type=int, default=None)
    ap.add_argument("--only-generate", action="store_true")
    ap.add_argument("--only-grade", action="store_true")
    args = ap.parse_args(argv)

    raven_root = Path(args.raven_root).expanduser().resolve()
    raven_bin = resolve_raven_bin(raven_root, os.environ.get("RAVEN_BIN"))
    omit_thinking_budget = os.environ.get("OMIT_THINKING_BUDGET") == "1"
    judge_model = os.environ.get("JUDGE_MODEL", "claude-sonnet-4-6")
    judge_api_base = os.environ.get("JUDGE_API_BASE") or os.environ.get("OPENAI_BASE_URL")
    judge_key = os.environ.get("JUDGE_API_KEY") or os.environ.get("OPENAI_API_KEY") or ""

    bench = ShortAnswerBenchmark(
        benchmark=args.benchmark,
        tasks_file=Path(args.data),
        judge={"api_base": judge_api_base, "api_key": judge_key, "model": judge_model},
        dry_run=args.only_generate,
    )
    bench.validate()
    tasks = bench.load_tasks(limit=args.limit)

    runner = None
    if not args.only_grade:
        runner = RavenResearchRunner(
            raven_root=raven_root,
            raven_bin=raven_bin,
            benchmark=args.benchmark,
            omit_thinking_budget=omit_thinking_budget,
            max_turns=300,
            wall_clock_s=24000.0,
            hang_timeout_s=1800,
            digest_api_base=os.environ.get("DIGEST_API_BASE"),
            digest_model=os.environ.get("DIGEST_MODEL"),
            digest_api_key_env=os.environ.get("DIGEST_API_KEY_ENV"),
        )
        runner.validate(check_env_keys=True)

    endpoint = ModelEndpoint(
        name=args.model,
        api_base=args.api_base,
        api_key=os.environ.get("OPENAI_API_KEY") or "EMPTY",
    )

    summary = run_batch(
        run_dir=Path(args.output_dir),
        tasks=tasks,
        generate_fn=(None if args.only_grade or runner is None else lambda task, tdir: runner.run_task(task, tdir, endpoint)),
        grade_fn=bench.grade,
        aggregate_fn=bench.aggregate,
        manifest_info={
            "domain": "deep_research",
            "benchmark": args.benchmark,
            "raven_root": str(raven_root),
            "model": {"name": endpoint.name, "api_base": endpoint.api_base},
            "judge_model": judge_model,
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
