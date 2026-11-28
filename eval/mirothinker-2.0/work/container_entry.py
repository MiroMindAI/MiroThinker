#!/usr/bin/env python3
"""Container-side task runner for Knowledge-Work evaluations (Raven-Work)."""

from __future__ import annotations

import gzip
import hashlib
import http.client
import importlib.util
import json
import os
import shutil
import socket
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit


def default_turn_notice(remaining: int) -> str:
    if remaining == 1:
        return "This is the last turn. Please finish the task by calling a deliver_files tool."
    return (
        f"You have {remaining} turns remaining to complete the task. Please continue. "
        "Remember you will need a separate turn to call a deliver_files tool."
    )


class UnixHTTPConnection(http.client.HTTPConnection):
    def __init__(self, socket_path: str):
        super().__init__("localhost", timeout=None)
        self.socket_path = socket_path

    def connect(self) -> None:
        sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        sock.connect(self.socket_path)
        self.sock = sock


def message_key(message: dict[str, Any]) -> str:
    if message.get("role") == "tool" and message.get("tool_call_id"):
        return "tool:" + str(message["tool_call_id"])
    calls = message.get("tool_calls") or []
    if message.get("role") == "assistant" and calls:
        return "assistant:" + ",".join(str(c.get("id")) for c in calls)
    return message.get("role", "") + ":" + hashlib.sha256(
        json.dumps(message.get("content"), sort_keys=True, ensure_ascii=False).encode("utf-8")
    ).hexdigest()


def message_text(message: dict[str, Any]) -> str:
    content = message.get("content")
    if isinstance(content, list):
        return "\n".join(str(part.get("text", "")) for part in content if isinstance(part, dict))
    return str(content or "")


def extract_usage(raw: bytes, content_type: str) -> dict[str, Any]:
    candidates = []
    if "event-stream" in content_type:
        for line in raw.splitlines():
            if line.startswith(b"data: ") and line[6:] != b"[DONE]":
                try:
                    candidates.append(json.loads(line[6:]))
                except ValueError:
                    continue
    else:
        try:
            candidates.append(json.loads(raw))
        except ValueError:
            pass
    usage: dict[str, Any] = {}
    for item in candidates:
        if isinstance(item, dict) and isinstance(item.get("usage"), dict):
            usage = item["usage"]
    return usage


class RecordingProxy:
    def __init__(
        self,
        upstream: str,
        api_key: str,
        directory: Path,
        max_iterations: int | None = None,
        notice_from: int = 20,
        notice: str | None = None,
        notice_last: str | None = None,
        socket_path: str | None = None,
        persist_notices: bool = False,
    ):
        self.upstream = upstream.rstrip("/")
        self.api_key = api_key
        self.socket_path = socket_path or None
        self.max_iterations = max_iterations
        self.notice_from = notice_from
        self.notice = notice
        self.notice_last = notice_last
        self.persist_notices = persist_notices
        self.sent_notices: list[tuple[str, str]] = []
        self.turn = 0
        self.last_digest: str | None = None
        self.directory = directory
        directory.mkdir(parents=True, exist_ok=True)
        self.lock = threading.Lock()
        self.count = 0
        self.usage = {"prompt_tokens": 0, "completion_tokens": 0, "total_tokens": 0}
        self.tool_names: set[str] = set()
        self.model_service_errors = 0
        owner = self

        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, *args: Any) -> None:
                pass

            def do_GET(self) -> None:
                self.forward()

            def do_POST(self) -> None:
                self.forward()

            def forward(self) -> None:
                started = time.monotonic()
                body = self.rfile.read(int(self.headers.get("Content-Length", 0)))
                body = owner.with_turn_notice(body)
                with owner.lock:
                    owner.count += 1
                    request_id = f"{owner.count:05d}"
                request_path = owner.directory / f"{request_id}.request.json.gz"
                response_path = owner.directory / f"{request_id}.response.gz"
                if body:
                    with gzip.open(request_path, "wb") as f:
                        f.write(body)
                    try:
                        payload = json.loads(body)
                        with owner.lock:
                            owner.tool_names.update(
                                t.get("function", {}).get("name", "") for t in payload.get("tools", [])
                            )
                    except (ValueError, AttributeError):
                        pass
                path = self.path.removeprefix("/v1")
                headers = {
                    k: v
                    for k, v in self.headers.items()
                    if k.lower() not in ("host", "content-length", "authorization", "connection", "accept-encoding")
                }
                if owner.api_key:
                    headers["Authorization"] = "Bearer " + owner.api_key
                status, error, content_type, chunks = 502, None, "", []
                try:
                    if owner.socket_path:
                        parts = urlsplit(owner.upstream)
                        conn = UnixHTTPConnection(owner.socket_path)
                        conn.request(
                            self.command,
                            parts.path.rstrip("/") + path,
                            body=body or None,
                            headers={**headers, "Host": parts.netloc},
                        )
                        response = conn.getresponse()
                    else:
                        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
                        req = urllib.request.Request(
                            owner.upstream + path, data=body or None, headers=headers, method=self.command
                        )
                        try:
                            response = opener.open(req, timeout=None)
                        except urllib.error.HTTPError as exc:
                            response = exc
                    status = response.status
                    content_type = response.headers.get("Content-Type", "application/json")
                    self.send_response(status)
                    self.send_header("Content-Type", content_type)
                    self.send_header("Connection", "close")
                    self.end_headers()
                    with response, gzip.open(response_path, "wb") as saved:
                        while True:
                            chunk = response.read(65536)
                            if not chunk:
                                break
                            saved.write(chunk)
                            chunks.append(chunk)
                            self.wfile.write(chunk)
                            self.wfile.flush()
                except Exception as exc:  # noqa: BLE001
                    error = f"{type(exc).__name__}: {exc}"
                    if not chunks and status == 502:
                        try:
                            self.send_error(502, "Upstream request failed")
                        except OSError:
                            pass
                finally:
                    self.close_connection = True
                    usage = extract_usage(b"".join(chunks), content_type)
                    is_err = status == 429 or status >= 500 or error is not None
                    entry = {
                        "id": request_id,
                        "method": self.command,
                        "path": self.path,
                        "status": status,
                        "elapsed_s": round(time.monotonic() - started, 3),
                        "usage": usage,
                        "error": error,
                    }
                    with owner.lock:
                        if is_err:
                            owner.model_service_errors += 1
                        for key in owner.usage:
                            owner.usage[key] += usage.get(key, 0) or 0
                        with (owner.directory / "calls.jsonl").open("a", encoding="utf-8") as f:
                            f.write(json.dumps(entry) + "\n")

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)

    @property
    def api_base(self) -> str:
        return f"http://127.0.0.1:{self.server.server_port}/v1"

    def start(self) -> None:
        self.thread.start()

    def close(self) -> None:
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=5)

    def notice_text(self, remaining: int) -> str:
        if remaining == 1 and self.notice_last:
            return self.notice_last.strip()
        if remaining != 1 and self.notice:
            return self.notice.strip().replace("{remaining}", str(remaining))
        return default_turn_notice(remaining)

    def with_sent_notices(self, messages: list[dict[str, Any]]) -> list[dict[str, Any]]:
        after: dict[str, list[str]] = {}
        for key, text in self.sent_notices:
            after.setdefault(key, []).append(text)
        out = []
        for msg in messages:
            out.append(msg)
            for text in after.pop(message_key(msg), []):
                out.append({"role": "user", "content": text})
        live = {message_key(m) for m in messages}
        self.sent_notices = [(k, t) for k, t in self.sent_notices if k in live]
        return out

    def with_turn_notice(self, body: bytes) -> bytes:
        if not body:
            return body
        try:
            payload = json.loads(body)
        except ValueError:
            return body
        if not isinstance(payload, dict) or not payload.get("messages") or not payload.get("tools"):
            return body
        digest = hashlib.sha256(body).hexdigest()
        names = {t.get("function", {}).get("name") for t in payload["tools"]}
        if "tool_call" in names and "tool_search" not in names:
            payload["tools"] = [t for t in payload["tools"] if t.get("function", {}).get("name") != "tool_call"]
        with self.lock:
            new_turn = digest != self.last_digest
            if new_turn:
                self.turn += 1
                self.last_digest = digest
            remaining = self.max_iterations - (self.turn - 1) if self.max_iterations else 0
            messages = payload["messages"]
            anchor = message_key(messages[-1]) if messages else ""
            due = self.turn > 1 and 1 <= remaining <= self.notice_from
            text = self.notice_text(remaining) if due else ""
            if due and messages and messages[-1].get("role") == "user" and text in message_text(messages[-1]):
                due = False
            if due and self.persist_notices and new_turn:
                self.sent_notices.append((anchor, text))
            if self.persist_notices:
                payload["messages"] = self.with_sent_notices(messages)
            elif due:
                messages.append({"role": "user", "content": text})
        return json.dumps(payload).encode("utf-8")


def _delivered_entries(arguments: Any) -> list[dict[str, Any]]:
    files = arguments.get("files") if isinstance(arguments, dict) else None
    if not isinstance(files, list):
        return []
    return [entry for entry in files if isinstance(entry, dict)]


def submitted(transcript: Path, workspace: Path) -> bool:
    if not transcript.exists():
        return False
    for line in transcript.read_text(errors="replace").splitlines():
        try:
            message = json.loads(line)
        except ValueError:
            continue
        if message.get("role") != "assistant":
            continue
        for call in message.get("tool_calls") or []:
            fn = call.get("function") or {}
            if fn.get("name") != "deliver_files":
                continue
            try:
                args = json.loads(fn.get("arguments") or "{}")
            except ValueError:
                continue
            for entry in _delivered_entries(args):
                p = Path(str(entry.get("path", "")))
                if (p if p.is_absolute() else workspace / p).is_file():
                    return True
    return False


def collect_delivered(transcript: Path, workspace: Path) -> list[dict[str, Any]]:
    outputs = workspace / "deliverable_files"
    outputs.mkdir(exist_ok=True)
    collected = []
    if not transcript.exists():
        return collected
    for line in transcript.read_text(errors="replace").splitlines():
        try:
            message = json.loads(line)
        except ValueError:
            continue
        if message.get("role") != "assistant":
            continue
        for call in message.get("tool_calls") or []:
            fn = call.get("function") or {}
            if fn.get("name") != "deliver_files":
                continue
            try:
                args = json.loads(fn.get("arguments") or "{}")
            except ValueError:
                continue
            for entry in _delivered_entries(args):
                src = Path(str(entry.get("path", "")))
                src = (workspace / src if not src.is_absolute() else src).resolve()
                if not src.is_file():
                    collected.append({"path": str(entry.get("path")), "copied": False})
                    continue
                inside = src.is_relative_to(workspace.resolve())
                shown = str(src.relative_to(workspace.resolve())) if inside else str(src)
                if src.is_relative_to(outputs.resolve()):
                    collected.append({"path": shown, "copied": False})
                    continue
                target = outputs / src.name
                if target.exists() and target.read_bytes() != src.read_bytes():
                    target = outputs / f"{src.stem}-delivered{src.suffix}"
                shutil.copyfile(src, target)
                collected.append({"path": shown, "copied": True, "to": str(target.relative_to(workspace))})
    return collected


def build_raven_work_config(base_cfg_path: Path, spec: dict[str, Any], proxy_api_base: str) -> dict[str, Any]:
    cfg = json.loads(base_cfg_path.read_text(encoding="utf-8"))
    model = spec["model"]
    sampling = dict(spec["sampling"])
    cfg["providers"] = {"custom": {"apiBase": proxy_api_base, "models": [model], "protocol": "chat"}}
    defaults = cfg["agents"]["defaults"]
    defaults["model"] = model
    defaults["provider"] = "custom"
    defaults["contextWindowTokens"] = int(spec.get("context_window", 262144))
    defaults["maxToolIterations"] = int(spec.get("max_steps", 250))
    if "temperature" in sampling:
        defaults["temperature"] = sampling.pop("temperature")
    max_tokens = sampling.pop("max_tokens", 65536)
    defaults.pop("maxTokens", None)
    defaults["compaction"] = {"enabled": True, "triggerRatio": 0.7, "reservedTokens": max_tokens}
    override: dict[str, Any] = {"max_tokens": max_tokens}
    for top_key in ("top_p", "presence_penalty", "frequency_penalty"):
        if top_key in sampling and sampling[top_key] is not None:
            override[top_key] = sampling.pop(top_key)
        else:
            sampling.pop(top_key, None)
    extra = {k: v for k, v in sampling.items() if v is not None}
    if extra:
        override["extra_body"] = extra
    defaults["modelOverrides"] = {model: override}
    disabled = list(cfg.get("tools", {}).get("disabledTools") or [])
    for name in spec.get("tools_disable") or []:
        if name not in disabled:
            disabled.append(name)
    for name in spec.get("tools_enable") or []:
        if name in disabled:
            disabled.remove(name)
    cfg.setdefault("tools", {})["disabledTools"] = disabled
    if spec.get("web_proxy"):
        cfg["tools"].setdefault("web", {})["proxy"] = spec["web_proxy"]
    return cfg


def main() -> int:
    control = Path(os.environ.get("WORK_CONTROL_DIR", "/control")).resolve()
    workspace = Path(os.environ.get("WORK_WORKSPACE_DIR", "/workspace")).resolve()
    raven_root = Path(os.environ.get("RAVEN_ROOT", "/opt/raven")).resolve()
    raven_py = os.environ.get("RAVEN_PYTHON") or (
        "/opt/raven-venv/bin/python" if Path("/opt/raven-venv/bin/python").is_file() else sys.executable
    )

    spec = json.loads((control / "spec.json").read_text(encoding="utf-8"))
    task_id = spec["task_id"]
    max_steps = int(spec.get("max_steps") or 0)
    wall = float(spec.get("wall_timeout_s") or 0)
    (control / "task.txt").write_text(spec["prompt"], encoding="utf-8")

    proxy = RecordingProxy(
        upstream=spec["api_base"],
        api_key=os.environ.get("MODEL_API_KEY") or "EMPTY",
        directory=control / "wire",
        max_iterations=max_steps if spec.get("turn_notices") and max_steps > 0 else None,
        notice_from=int(spec.get("turn_notice_from", 20)),
        notice=spec.get("turn_notice"),
        notice_last=spec.get("turn_notice_last"),
        socket_path=os.environ.get("MODEL_UNIX_SOCKET"),
        persist_notices=bool(spec.get("persist_notices", False)),
    )
    proxy.start()
    started = time.monotonic()
    meta: dict[str, Any] = {"task_id": task_id, "error": None, "failure": None}
    try:
        base_cfg = raven_root / "harnesses" / "mirothinker2" / "raven-work" / "config.eval.json"
        launcher_py = raven_root / "agents" / "raven-work" / "run.py"
        cfg = build_raven_work_config(base_cfg, spec, proxy.api_base)
        cfg_path = control / "raven-work.config.json"
        cfg_path.write_text(json.dumps(cfg, indent=2), encoding="utf-8")

        state_root = control / "state"
        py_parts = [
            str(raven_root),
            *(str(p) for p in sorted((raven_root / "plugins-dist").glob("*")) if p.is_dir()),
            *(x for x in os.environ.get("PYTHONPATH", "").split(":") if x),
        ]
        sys.path[:0] = [p for p in py_parts if p not in sys.path]
        env = {
            **os.environ,
            "PYTHONPATH": ":".join(dict.fromkeys(py_parts)),
            "RAVEN_WORK_MODE": "1",
            "RAVEN_IMAGE_IN_TOOL_RESULT": "1",
            "RAVEN_UNLIMITED_COMPACTION": "1",
            "RAVEN_WITHHOLD_TOOL_CALL": "1",
            "RAVEN_HOME": str(control / "home"),
            "WORK_STATE_ROOT": str(state_root),
            "CODE_STATE_ROOT": str(state_root),
            "WORK_API_KEY": "EMPTY",
            "CODE_API_KEY": "EMPTY",
            "RAVEN_TRACING": "0",
            "PYTHONUNBUFFERED": "1",
            "NO_PROXY": ",".join(filter(None, [os.environ.get("NO_PROXY", ""), "127.0.0.1", "localhost"])),
            "no_proxy": ",".join(filter(None, [os.environ.get("no_proxy", ""), "127.0.0.1", "localhost"])),
        }
        for secret_var in ("MODEL_API_KEY", "OPENAI_API_KEY", "ANTHROPIC_API_KEY", "OPENROUTER_API_KEY"):
            env.pop(secret_var, None)

        mod_spec = importlib.util.spec_from_file_location("raven_work_launcher", launcher_py)
        assert mod_spec and mod_spec.loader
        launcher = importlib.util.module_from_spec(mod_spec)
        mod_spec.loader.exec_module(launcher)
        part_id = launcher.safe_name(task_id) if hasattr(launcher, "safe_name") else task_id
        partition = state_root / f"instance-{part_id}"
        transcript = launcher.session_file(partition, workspace, task_id)

        prompt_file = control / "task.txt"
        continue_msg = spec.get("continue_message")
        rounds = []
        with (control / "runner.log").open("w", encoding="utf-8") as log:
            while True:
                left = wall - (time.monotonic() - started) if wall > 0 else 0.0
                if wall > 0 and left <= 0:
                    break
                cmd = [
                    raven_py,
                    str(launcher_py),
                    "--config",
                    str(cfg_path),
                    "--prompt-file",
                    str(prompt_file),
                    "--workspace",
                    str(workspace),
                    "--session",
                    task_id,
                    "--timeout",
                    str(max(int(left), 1) if wall > 0 else 0),
                ]
                try:
                    res = subprocess.run(
                        cmd,
                        cwd=workspace,
                        env=env,
                        stdout=log,
                        stderr=subprocess.STDOUT,
                        timeout=(left + 60.0) if wall > 0 else None,
                    )
                    rc = res.returncode
                except subprocess.TimeoutExpired:
                    rc = 124
                rounds.append({"prompt": prompt_file.name, "rc": rc, "turns_after": proxy.turn})
                if rc != 0 or not continue_msg or submitted(transcript, workspace):
                    break
                remaining = max_steps - proxy.turn if max_steps > 0 else 0
                if remaining <= 0 or (wall > 0 and time.monotonic() - started >= wall):
                    break
                cfg["agents"]["defaults"]["maxToolIterations"] = remaining
                cfg_path.write_text(json.dumps(cfg, indent=2), encoding="utf-8")
                prompt_file = control / f"continue-{len(rounds):03d}.txt"
                noticed = proxy.max_iterations and 1 <= remaining <= proxy.notice_from
                prompt_file.write_text(proxy.notice_text(remaining) if noticed else continue_msg, encoding="utf-8")

        delivered_via_tool = submitted(transcript, workspace)
        if spec.get("use_deliver_files"):
            meta["collected_deliverables"] = collect_delivered(transcript, workspace)
        meta.update(
            {
                "process_rc": rounds[-1]["rc"] if rounds else None,
                "rounds": rounds,
                "steps": proxy.turn,
                "usage": dict(proxy.usage),
                "offered_tools": sorted(t for t in proxy.tool_names if t),
                "delivered_via_tool": delivered_via_tool,
                "deliverable_text": launcher.extract_answer(transcript, 0) if transcript.exists() else "",
                "elapsed_s": round(time.monotonic() - started, 2),
                "model_service_errors": proxy.model_service_errors,
            }
        )
        if rounds and rounds[-1]["rc"] != 0:
            if proxy.model_service_errors > 0 and proxy.turn <= 1:
                meta.update(
                    error=f"model endpoint error (rc={rounds[-1]['rc']})",
                    failure={"category": "model_service", "detail": "upstream model error"},
                )
            else:
                meta.update(
                    error=f"raven-work exited {rounds[-1]['rc']}",
                    failure={"category": "agent", "detail": f"exit_{rounds[-1]['rc']}"},
                )
    finally:
        proxy.close()
        (control / "_entry_meta.json").write_text(json.dumps(meta, ensure_ascii=False, indent=2), encoding="utf-8")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
