"""In-container HTTP bridge forwarding `127.0.0.1:<port>` to a mounted host Unix socket or HTTP upstream.

Standard library only, so task containers require no extra packages. Appends one JSON summary line per
POST request to `<wire>/calls.jsonl` (tool names, message count, top-level sampling parameters, HTTP
status, and byte size) and gzip-saves the first tool-bearing request body as `first-tools.request.json.gz`.
"""

from __future__ import annotations

import argparse
import gzip
import json
import os
import socket
import ssl
import threading
import time
from urllib.parse import urlsplit

LOCK = threading.Lock()
STATE: dict = {"n": 0, "kept": set()}


def read_request(conn: socket.socket) -> tuple[bytes, bytes]:
    data = b""
    while b"\r\n\r\n" not in data:
        chunk = conn.recv(65536)
        if not chunk:
            raise ConnectionError("client closed before request head")
        data += chunk
    head, _, rest = data.partition(b"\r\n\r\n")
    length = 0
    for line in head.split(b"\r\n")[1:]:
        name, _, value = line.partition(b":")
        if name.strip().lower() == b"content-length":
            length = int(value.strip() or 0)
    while len(rest) < length:
        chunk = conn.recv(65536)
        if not chunk:
            raise ConnectionError("client closed inside request body")
        rest += chunk
    return head, rest


def summarize(i: int, method: str, path: str, body: bytes) -> dict:
    rec: dict = {"i": i, "method": method, "path": path, "request_bytes": len(body), "t0": round(time.time(), 3)}
    try:
        payload = json.loads(body) if body else None
    except ValueError:
        payload = None
    if isinstance(payload, dict) and "messages" in payload:
        tools = payload.get("tools") or []
        rec["tools"] = [t.get("function", {}).get("name") for t in tools if isinstance(t, dict)]
        rec["messages"] = len(payload.get("messages") or [])
        rec["params"] = {k: v for k, v in payload.items() if k not in ("messages", "tools")}
    return rec


def keep_body(wire: str, i: int, rec: dict, body: bytes, bodies: str) -> None:
    kind = "tools" if rec.get("tools") else "plain" if "messages" in rec else None
    name = None
    with LOCK:
        if bodies == "all":
            name = f"{i:05d}.request.json.gz"
        elif kind and kind not in STATE["kept"]:
            STATE["kept"].add(kind)
            name = f"first-{kind}.request.json.gz"
    if name:
        with gzip.open(f"{wire}/{name}", "wb") as f:
            f.write(body)


def rewrite_head_for_tcp(head: bytes, upstream_url: str) -> bytes:
    parts = urlsplit(upstream_url)
    host = parts.hostname or "localhost"
    tls = parts.scheme == "https"
    port = parts.port or (443 if tls else 80)
    default_port = 443 if tls else 80
    host_hdr = host if port == default_port else f"{host}:{port}"

    lines = head.decode("latin-1").split("\r\n")
    req_parts = lines[0].split(" ")
    if len(req_parts) >= 2:
        req_path = req_parts[1]
        base_path = parts.path.rstrip("/")
        if base_path and not req_path.startswith(base_path + "/") and req_path != base_path:
            if base_path.endswith("/v1") and req_path.startswith("/v1/"):
                req_path = base_path[:-3] + req_path
            else:
                req_path = base_path + ("/" + req_path.lstrip("/"))
        req_parts[1] = req_path
        lines[0] = " ".join(req_parts)

    kept = [
        x
        for x in lines[1:]
        if x and not x.lower().startswith(("host:", "connection:", "proxy-connection:", "keep-alive:"))
    ]
    kept = [f"Host: {host_hdr}", "Connection: close"] + kept
    return "\r\n".join([lines[0], *kept]).encode("latin-1")


def connect_upstream(socket_path: str, upstream_url: str) -> socket.socket:
    if upstream_url:
        parts = urlsplit(upstream_url)
        host = parts.hostname or "localhost"
        tls = parts.scheme == "https"
        port = parts.port or (443 if tls else 80)
        raw = socket.create_connection((host, port), timeout=60)
        raw.settimeout(3600)
        if tls:
            ctx = ssl.create_default_context()
            return ctx.wrap_socket(raw, server_hostname=host)
        return raw
    sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    sock.connect(socket_path)
    return sock


def handle(conn: socket.socket, socket_path: str, wire: str, bodies: str, upstream_url: str = "") -> None:
    upstream = None
    rec = None
    try:
        head, body = read_request(conn)
        method, path = (head.split(b"\r\n", 1)[0].decode("latin-1").split(" ") + ["", ""])[:2]
        if method == "POST":
            with LOCK:
                STATE["n"] += 1
                i = STATE["n"]
            rec = summarize(i, method, path, body)
            keep_body(wire, i, rec, body, bodies)
        key = os.environ.get("CODE_MODEL_API_KEY")
        if key:
            lines = [x for x in head.split(b"\r\n") if not x.lower().startswith(b"authorization:")]
            head = b"\r\n".join(lines + [b"Authorization: Bearer " + key.encode()])
        if upstream_url:
            head = rewrite_head_for_tcp(head, upstream_url)
        upstream = connect_upstream(socket_path, upstream_url)
        upstream.sendall(head + b"\r\n\r\n" + body)
        start, total = b"", 0
        while True:
            data = upstream.recv(65536)
            if not data:
                break
            if b"\r\n\r\n" not in start and len(start) < 65536:
                start += data
            total += len(data)
            conn.sendall(data)
        if rec is not None:
            resp_head = start.split(b"\r\n\r\n", 1)[0].decode("latin-1").split("\r\n")
            parts = resp_head[0].split(" ")
            rec["status"] = int(parts[1]) if len(parts) > 1 and parts[1].isdigit() else None
            rec["response_bytes"] = total
    except (OSError, ValueError) as exc:
        if rec is not None:
            rec["error"] = f"{type(exc).__name__}: {exc}"
    finally:
        for s in (conn, upstream):
            if s is not None:
                try:
                    s.close()
                except OSError:
                    pass
        if rec is not None:
            rec["t1"] = round(time.time(), 3)
            with LOCK, open(f"{wire}/calls.jsonl", "a", encoding="utf-8") as f:
                f.write(json.dumps(rec, ensure_ascii=False) + "\n")


def serve(port: int, socket_path: str, wire: str, bodies: str, upstream_url: str = "") -> None:
    os.makedirs(wire, exist_ok=True)
    server = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    server.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    server.bind(("127.0.0.1", port))
    server.listen(64)
    while True:
        conn, _ = server.accept()
        threading.Thread(target=handle, args=(conn, socket_path, wire, bodies, upstream_url), daemon=True).start()


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--port", type=int, default=18080)
    parser.add_argument("--socket", default="")
    parser.add_argument("--upstream", default="", help="Direct HTTP(S) upstream URL")
    parser.add_argument("--wire", default="/control/wire")
    parser.add_argument("--bodies", choices=["first", "all"], default="first")
    args = parser.parse_args()
    serve(args.port, args.socket, args.wire, args.bodies, args.upstream)
