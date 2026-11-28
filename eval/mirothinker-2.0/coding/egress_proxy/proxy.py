"""Host-level HTTP/CONNECT egress proxy for isolated benchmark task networks."""

from __future__ import annotations

import argparse
import asyncio
import base64
import fnmatch
import hashlib
import hmac
import ipaddress
import json
import re
import secrets
import signal
import socket
import sys
import threading
import time
from urllib.parse import urlsplit

BLOCK_BODY = b"blocked by evaluation network policy\n"
HEAD_LIMIT = 64 * 1024
HEAD_TIMEOUT = 30
CONNECT_TIMEOUT = 30
CHUNK = 64 * 1024


class Policy:
    def __init__(self, mode: str = "record", deny: list[dict] | None = None, version: str = "",
                 intercept: list[str] | None = None, deny_style: str = "403", passthrough: list[str] | None = None,
                 intercept_ports: list[int] | None = None, intercept_ip_literals: bool = False):
        if mode not in ("record", "enforce"):
            raise ValueError(f"mode {mode!r}")
        if deny_style not in ("403", "notfound"):
            raise ValueError(f"deny_style {deny_style!r}")
        self.mode, self.version = mode, version
        self.rules = [(r["id"], [h.lower() for h in r["hosts"]]) for r in deny or []]
        self.intercept = [h.lower() for h in intercept or []]
        self.passthrough = [h.lower() for h in passthrough or []]
        self.intercept_ports = set(intercept_ports or [443])
        self.deny_style = deny_style
        self.intercept_ip_literals = bool(intercept_ip_literals)

    @classmethod
    def load(cls, path: str | None) -> "Policy":
        if not path:
            return cls()
        with open(path) as fh:
            j = json.load(fh)
        return cls(j.get("mode", "record"), j.get("deny", []), j.get("version", ""), j.get("intercept"),
                   j.get("deny_style", "403"), j.get("passthrough"), j.get("intercept_ports"),
                   j.get("intercept_ip_literals", False))

    @staticmethod
    def public_ip(host: str) -> bool:
        try:
            ip = ipaddress.ip_address(host.strip("[]"))
        except ValueError:
            return False
        return ip.is_global

    @staticmethod
    def _match(pattern: str, host: str) -> bool:
        if any(c in pattern for c in "*?["):
            return fnmatch.fnmatchcase(host, pattern)
        return host == pattern or host.endswith("." + pattern)

    def decide(self, host: str) -> tuple[str, str | None]:
        """("allow" | "would_deny" | "deny", rule id)."""
        host = host.lower().rstrip(".")
        for rid, patterns in self.rules:
            if any(self._match(p, host) for p in patterns):
                return ("deny" if self.mode == "enforce" else "would_deny"), rid
        return "allow", None

    def intercepts(self, host: str, port: int | None = None, connect: bool = True) -> bool:
        """port None: the host alone (tests, reports). A CONNECT tunnel to a port outside intercept_ports is never
        intercepted; passthrough wins over intercept."""
        host = host.lower().rstrip(".")
        if connect and port is not None and port not in self.intercept_ports:
            return False
        if any(self._match(p, host) for p in self.passthrough):
            return False
        if self.intercept_ip_literals and self.public_ip(host):
            return True
        return any(self._match(p, host) for p in self.intercept)


class Log:
    def __init__(self, path: str | None):
        self.fh = open(path, "a", buffering=1) if path else None
        self.lock = threading.Lock()

    def write(self, rec: dict) -> None:
        line = json.dumps(rec, ensure_ascii=False, separators=(",", ":"))
        with self.lock:
            if self.fh:
                self.fh.write(line + "\n")
            else:
                print(line, flush=True)


def parse_head(raw: bytes) -> tuple[str, str, str, list[tuple[str, str]]]:
    lines = raw.decode("latin-1").split("\r\n")
    method, target, version = lines[0].split(" ", 2)
    headers = []
    for ln in lines[1:]:
        if ln:
            k, _, v = ln.partition(":")
            headers.append((k.strip(), v.strip()))
    return method.upper(), target, version, headers


def credentials(headers: list[tuple[str, str]]) -> tuple[str | None, str | None]:
    for k, v in headers:
        if k.lower() == "proxy-authorization" and v[:6].lower() == "basic ":
            try:
                user, _, pw = base64.b64decode(v[6:]).decode("utf-8", "replace").partition(":")
                return user or None, pw or None
            except ValueError:
                return None, None
    return None, None


def attempt_of(headers: list[tuple[str, str]]) -> str | None:
    return credentials(headers)[0]


def sign(key: bytes, attempt: str) -> str:
    return hmac.new(key, attempt.encode(), hashlib.sha256).hexdigest()[:24]


def token_user(attempt: str) -> str:
    return f"eh1.{attempt}"


def split_hostport(s: str, default: int) -> tuple[str, int]:
    if s.startswith("["):                                   # [v6]:port
        host, _, rest = s[1:].partition("]")
        return host, int(rest[1:]) if rest.startswith(":") else default
    host, sep, port = s.rpartition(":")
    if sep and port.isdigit() and ":" not in host:
        return host, int(port)
    return s, default


def noncanonical_address(host: str) -> bool:
    """A host that an address parser takes for an IPv4 address although it is not written as one (2370007043,
    0x8c.0x52.0x70.0x3, 010.0.0.1, 1.2.3)."""
    h = host.strip("[]").rstrip(".")
    try:
        ipaddress.ip_address(h)
        return False
    except ValueError:
        pass
    try:
        socket.inet_aton(h)
    except OSError:
        return False
    return True


class Proxy:
    def __init__(self, policy: Policy, log: Log, upstream: tuple[str, int] | None = None, key: bytes | None = None,
                 routes: dict[str, str] | None = None, direct: list[str] | None = None,
                 mitm: tuple[str, int] | None = None):
        self.policy, self.log, self.upstream, self.key, self.mitm = policy, log, upstream, key, mitm
        self.last_attempt: dict[str, str] = {}   # client address -> the last attempt token it sent
        self.routes = {}                       # host -> (address, task names or None, phase or None)
        for h, to in (routes or {}).items():
            to, _, phase = to.partition("#")
            ip, _, tasks = to.partition("@")
            self.routes[h.lower()] = (ip, [t for t in tasks.split("|") if t] or None, phase or None)
        self.direct = []                       # (network, phase or None)
        for x in direct or []:
            net, _, phase = x.partition("#")
            self.direct.append((ipaddress.ip_network(net, strict=False), phase or None))

    def route_of(self, host: str, attempt: str | None = None) -> str | None:
        """The address to connect to directly (bypassing the upstream), or None for the upstream. attempt: a token
        that holds (trusted()), else None."""
        h = host.lower().rstrip(".")
        if h in self.routes:
            ip, tasks, phase = self.routes[h]
            if ((tasks is None or any(f"-{t}__r" in (attempt or "") for t in tasks))
                    and (phase is None or (attempt or "").endswith(f".{phase}"))):
                return ip
        try:
            ip = ipaddress.ip_address(h)
        except ValueError:
            return None
        return h if any(ip in n and (phase is None or (attempt or "").endswith(f".{phase}"))
                        for n, phase in self.direct) else None

    def trusted(self, attempt: str | None, signed: bool) -> str | None:
        """The attempt when its token holds (signed with the key; any token when the proxy has no key), else None."""
        return attempt if attempt and (self.key is None or signed) else None

    @staticmethod
    def phase(attempt: str | None) -> str:
        """agent | verifier of a trusted attempt (None: agent)."""
        return "verifier" if (attempt or "").endswith(".verifier") else "agent"

    async def handle(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        t0 = time.time()
        peer = writer.get_extra_info("peername")
        rec = {"t": round(t0, 3), "attempt": None, "client": peer[0] if peer else None}
        try:
            try:
                raw = await asyncio.wait_for(reader.readuntil(b"\r\n\r\n"), HEAD_TIMEOUT)
            except (asyncio.IncompleteReadError, asyncio.LimitOverrunError, asyncio.TimeoutError):
                return
            method, target, version, headers = parse_head(raw[:-4])
            user, pw = credentials(headers)
            attempt = user[4:] if user and user.startswith("eh1.") else user
            rec.update(attempt=attempt, method=method)
            signed = bool(self.key is not None and attempt and pw and user.startswith("eh1.")
                          and hmac.compare_digest(pw, sign(self.key, attempt)))
            if self.key is not None:
                rec["token_ok"] = signed
            rec["_trusted"] = self.trusted(attempt, signed)
            if rec["_trusted"] and rec["client"]:
                self.last_attempt[rec["client"]] = rec["_trusted"]
            elif not attempt and self.last_attempt.get(rec["client"] or ""):
                # a request without the token (a script that names the proxy itself, git): logged under the client's
                # last token, so it can usually be traced to its task; it decides nothing
                rec["attempt_by_client"] = self.last_attempt[rec["client"]]
            if method == "CONNECT":
                host, port = split_hostport(target, 443)
                path = None
            else:
                u = urlsplit(target)
                if u.scheme not in ("http",) or not u.hostname:
                    rec.update(host=None, status=400, decision="bad_request", target=target[:200])
                    await self._reply(writer, 400, b"proxy requests only\n")
                    return
                host, port = u.hostname, u.port or 80
                path = (u.path or "/") + (f"?{u.query}" if u.query else "")
            decision, rule = self.policy.decide(host)
            if decision == "allow" and method != "CONNECT":       # the name in Host counts as much as the target
                hh = next((v for k, v in headers if k.lower() == "host"), "")
                hname = split_hostport(hh, port)[0].lower().rstrip(".") if hh else ""
                if hname and hname != host.lower():
                    d2, r2 = self.policy.decide(hname)
                    if d2 != "allow":
                        decision, rule = d2, f"{r2}:host-header"
                        rec["host_header"] = hname[:200]
            route = self.route_of(host, rec["_trusted"])
            if self.upstream and (host.lower(), port) == (self.upstream[0], self.upstream[1]):
                decision, rule = "deny", "structural:upstream-proxy"
            elif method == "CONNECT" and route is not None and host.lower() not in self.routes:
                decision, rule = "deny", "structural:tunnel-to-direct-address"
            elif noncanonical_address(host):
                # an address spelled as a number or in hex / octal parts: no name rule sees what it names
                decision, rule = "deny", "structural:noncanonical-address"
            elif (method == "CONNECT" and port == 80 and self.mitm is not None and self.policy.intercepts(host)
                  and self.phase(rec["_trusted"]) == "agent"):
                # plain HTTP inside a tunnel to a host whose requests are checked: it would pass unchecked
                decision, rule = "deny", "structural:plain-http-tunnel"
            rec.update(host=host.lower(), port=port, path=path[:500] if path else None, decision=decision, rule=rule,
                       policy=self.policy.version)
            if decision == "deny":
                raw = await self._notfound(method, host, port, path) if self.policy.deny_style == "notfound" else None
                if raw is None:
                    rec["status"] = 403
                    await self._reply(writer, 403, BLOCK_BODY)
                else:
                    rec["status"] = int(raw.split(b" ", 2)[1])
                    rec["reply"] = "notfound"
                    writer.write(raw)
                    await writer.drain()
                return
            await self._forward(method, target, version, headers, host, port, path, reader, writer, rec)
        except Exception as e:  # noqa: BLE001 - one bad connection must not stop the proxy; it is logged
            rec.setdefault("status", 502)
            rec["error"] = repr(e)[:200]
            try:
                await self._reply(writer, 502, b"bad gateway\n")
            except Exception:  # noqa: BLE001
                pass
        finally:
            rec["ms"] = int((time.time() - t0) * 1000)
            if "_trusted" in rec:
                rec["phase"] = self.phase(rec.pop("_trusted"))
            if rec.get("method"):
                self.log.write(rec)
            writer.close()

    async def _notfound(self, method: str, host: str, port: int, path: str | None) -> bytes | None:
        """The upstream's answer to this request for a host that does not exist, the made-up name put back."""
        if not self.upstream:
            return None
        tld = host.rsplit(".", 1)[-1] if "." in host and not host.replace(".", "").isdigit() else "invalid"
        nx = f"ehub-nx-{secrets.token_hex(4)}.{tld}"
        if method == "CONNECT":
            req = f"CONNECT {nx}:{port} HTTP/1.1\r\nHost: {nx}:{port}\r\n\r\n"
        else:
            hp = nx if port == 80 else f"{nx}:{port}"
            req = f"{method} http://{hp}{path or '/'} HTTP/1.1\r\nHost: {hp}\r\nConnection: close\r\n\r\n"
        try:
            ur, uw = await asyncio.wait_for(asyncio.open_connection(*self.upstream), CONNECT_TIMEOUT)
            try:
                uw.write(req.encode())
                await uw.drain()
                head = await asyncio.wait_for(ur.readuntil(b"\r\n\r\n"), CONNECT_TIMEOUT)
                m = re.search(rb"(?im)^content-length:\s*(\d+)", head)
                if m:
                    body = await asyncio.wait_for(ur.readexactly(min(int(m.group(1)), 1 << 20)), CONNECT_TIMEOUT)
                else:
                    body = await asyncio.wait_for(ur.read(1 << 20), CONNECT_TIMEOUT)
            finally:
                uw.close()
        except (OSError, asyncio.TimeoutError, asyncio.IncompleteReadError, asyncio.LimitOverrunError):
            return None
        body = body.replace(nx.encode(), host.encode())
        head = head.replace(nx.encode(), host.encode())
        if m:
            head = re.sub(rb"(?im)^(content-length:\s*)\d+", rb"\g<1>" + str(len(body)).encode(), head)
        return head + body

    async def _reply(self, writer, status: int, body: bytes) -> None:
        reason = {400: "Bad Request", 403: "Forbidden", 502: "Bad Gateway"}.get(status, "Error")
        writer.write(f"HTTP/1.1 {status} {reason}\r\nContent-Type: text/plain\r\nContent-Length: {len(body)}\r\n"
                     f"Connection: close\r\n\r\n".encode() + body)
        await writer.drain()

    async def _open(self, host: str, port: int, via_upstream: bool, route: str | None):
        if via_upstream:
            return await asyncio.wait_for(asyncio.open_connection(*self.upstream), CONNECT_TIMEOUT)
        return await asyncio.wait_for(asyncio.open_connection(route or host, port), CONNECT_TIMEOUT)

    async def _forward(self, method, target, version, headers, host, port, path, reader, writer, rec) -> None:
        route = self.route_of(host, rec.get("_trusted"))
        mitm = (self.mitm is not None and route is None and self.policy.intercepts(host, port, method == "CONNECT")
                and self.phase(rec.get("_trusted")) == "agent")
        via_upstream = bool(self.upstream) and route is None
        if route is not None:
            rec["route"] = route
        tag = ""
        if mitm:
            rec["route"] = "mitm"
            att = rec.get("attempt")
            if not att and self.last_attempt.get(rec.get("client") or ""):
                att = self.last_attempt[rec["client"]]
                rec["attempt_by_client"] = att   # no token (git sends none): the client's last one
            tag = f"X-Ehub-Attempt: {att or ''}\r\nX-Ehub-Client: {rec.get('client') or ''}\r\n"
            ur, uw = await asyncio.wait_for(asyncio.open_connection(*self.mitm), CONNECT_TIMEOUT)
            via_upstream = True                  # the interceptor takes proxy requests, like the upstream does
        else:
            try:
                ur, uw = await self._open(host, port, via_upstream, route)
            except (OSError, asyncio.TimeoutError) as e:
                # a phase-limited route is a stand-in: unreachable, the request goes on as without the route
                r = self.routes.get(host.lower().rstrip("."))
                if route is None or r is None or r[2] is None or r[0] != route:
                    raise
                rec.update(route="fallback", route_error=repr(e)[:200])
                route, via_upstream = None, bool(self.upstream)
                ur, uw = await self._open(host, port, via_upstream, None)
        try:
            if method == "CONNECT":
                if via_upstream:
                    hp = f"[{host}]:{port}" if ":" in host else f"{host}:{port}"
                    uw.write(f"CONNECT {hp} HTTP/1.1\r\nHost: {hp}\r\n{tag}\r\n".encode())
                    await uw.drain()
                    head = await asyncio.wait_for(ur.readuntil(b"\r\n\r\n"), CONNECT_TIMEOUT)
                    status = int(head.split(b" ", 2)[1])
                    rec["status"] = status
                    if status != 200:
                        writer.write(head)          # pass the upstream refusal through, then whatever body follows
                        await writer.drain()
                        await self._relay(ur, uw, reader, writer, rec)
                        return
                else:
                    rec["status"] = 200
                writer.write(b"HTTP/1.1 200 Connection established\r\n\r\n")
                await writer.drain()
            else:
                keep = [(k, v) for k, v in headers if k.lower() not in
                        ("proxy-authorization", "proxy-connection", "connection", "keep-alive")]
                line = f"{method} {target if via_upstream else path} {version}\r\n"
                uw.write((line + "".join(f"{k}: {v}\r\n" for k, v in keep) + tag
                          + "Connection: close\r\n\r\n").encode("latin-1"))
                await uw.drain()
            await self._relay(ur, uw, reader, writer, rec, sniff_status=method != "CONNECT")
        finally:
            uw.close()

    async def _relay(self, ur, uw, reader, writer, rec, sniff_status: bool = False) -> None:
        rec.setdefault("up", 0)
        rec.setdefault("down", 0)

        async def pipe(src, dst, key, sniff):
            first = sniff
            try:
                while True:
                    data = await src.read(CHUNK)
                    if not data:
                        break
                    if first:
                        first = False
                        try:
                            rec["status"] = int(data.split(b" ", 2)[1])
                        except (IndexError, ValueError):
                            pass
                    rec[key] += len(data)
                    dst.write(data)
                    await dst.drain()
            except (ConnectionError, asyncio.IncompleteReadError):
                pass
            finally:
                try:
                    if dst.can_write_eof():
                        dst.write_eof()
                except (OSError, RuntimeError):
                    pass

        await asyncio.gather(pipe(reader, uw, "up", False), pipe(ur, writer, "down", sniff_status))


async def serve(listen: tuple[str, int], proxy: Proxy, ready: threading.Event | None = None):
    server = await asyncio.start_server(proxy.handle, *listen, limit=HEAD_LIMIT)
    if ready is not None:
        ready.port = server.sockets[0].getsockname()[1]
        ready.set()
    async with server:
        await server.serve_forever()


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--listen", default="0.0.0.0:3128")
    ap.add_argument("--upstream", help="host:port of the next proxy; direct connections when omitted")
    ap.add_argument("--policy", help="policy JSON; record-only with no rules when omitted")
    ap.add_argument("--log", help="egress JSONL; stdout when omitted")
    ap.add_argument("--key-file", help="HMAC key of the attempt tokens; tokens are not checked when omitted")
    ap.add_argument("--route", action="append", default=[],
                    help="host=address[@task1|task2][#verifier]: connect there directly (for those tasks / that phase)")
    ap.add_argument("--direct", default="", help="comma-separated addresses / CIDRs reached directly, not upstream")
    ap.add_argument("--mitm", help="host:port of the TLS interceptor for the policy's intercept hosts")
    a = ap.parse_args(argv)
    key = open(a.key_file, "rb").read().strip() if a.key_file else None
    routes = dict(r.split("=", 1) for r in a.route)
    proxy = Proxy(Policy.load(a.policy), Log(a.log), split_hostport(a.upstream, 3128) if a.upstream else None, key,
                  routes, [x for x in a.direct.split(",") if x], split_hostport(a.mitm, 8081) if a.mitm else None)
    loop = asyncio.new_event_loop()
    for sig in (signal.SIGTERM, signal.SIGINT):
        loop.add_signal_handler(sig, loop.stop)
    loop.create_task(serve(split_hostport(a.listen, 3128), proxy))
    print(f"egress proxy on {a.listen} upstream={a.upstream or 'direct'} mode={proxy.policy.mode} "
          f"policy={proxy.policy.version or '-'}", file=sys.stderr, flush=True)
    loop.run_forever()
    return 0


if __name__ == "__main__":
    sys.exit(main())
