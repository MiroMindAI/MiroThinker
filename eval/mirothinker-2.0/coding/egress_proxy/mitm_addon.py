"""mitmproxy addon enforcing URL and response-body anti-leakage rules (`leakrules.py`) on intercepted tunnels."""

from __future__ import annotations

import asyncio
import http.client as http_client
import json
import os
import re
import ssl
import sys
import threading
import time
from urllib.parse import urlsplit

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import leakrules  # noqa: E402

from mitmproxy import ctx, http  # noqa: E402

BLOCK_BODY = b"blocked by evaluation network policy\n"
HOP = {"connection", "keep-alive", "proxy-connection", "transfer-encoding", "te", "trailer", "upgrade",
       "content-length", "content-encoding"}
STREAMING = re.compile(r"event-stream|ndjson|x-mixed-replace|stream\+json|jsonl|jsonlines")


def fetch_twin(url: str, method: str, headers: dict, upstream: str, timeout: float = 30) -> tuple[int, str, list, bytes]:
    """The response to `url` through the upstream proxy (certificate checked against the system store)."""
    u = urlsplit(url)
    host, port = u.hostname, u.port or (443 if u.scheme == "https" else 80)
    path = (u.path or "/") + (f"?{u.query}" if u.query else "")
    uh, _, up = upstream.rpartition(":")
    if u.scheme == "https":
        conn = http_client.HTTPSConnection(uh, int(up), timeout=timeout, context=ssl.create_default_context())
        conn.set_tunnel(host, port)
    else:
        conn = http_client.HTTPConnection(uh, int(up), timeout=timeout)
        path = url
    try:
        conn.request(method if method in ("GET", "HEAD") else "GET", path,
                     headers={k: v for k, v in headers.items() if k.lower() not in HOP | {"host", "accept-encoding"}})
        r = conn.getresponse()
        return r.status, r.reason, list(r.getheaders()), r.read()
    finally:
        conn.close()


class Leak:
    def __init__(self):
        self.ident: leakrules.Identity | None = None
        self.fh = None
        self.lock = threading.Lock()
        self.conn_meta: dict[str, tuple[str | None, str | None]] = {}

    def load(self, loader):
        loader.add_option("ehub_identity", str, "", "benchmark identity JSON (leakrules.py build-identity)")
        loader.add_option("ehub_log", str, "", "JSONL log, one line per intercepted request")
        loader.add_option("ehub_mode", str, "record", "record | enforce")
        loader.add_option("ehub_policy", str, "", "policy version, copied into every log line")
        loader.add_option("ehub_upstream", str, "", "host:port of the upstream proxy, for twin fetches")
        loader.add_option("ehub_buffer_mb", int, 128, "bodies up to this size are scanned whole before release")
        loader.add_option("ehub_deny_style", str, "twin",
                          "twin: the site's own answer for a missing name | 403: a plain 403 (comparison arm)")

    def configure(self, updated):
        if "ehub_identity" in updated and ctx.options.ehub_identity:
            self.ident = leakrules.Identity.load(ctx.options.ehub_identity)
        if "ehub_log" in updated and ctx.options.ehub_log:
            self.fh = open(ctx.options.ehub_log, "a", buffering=1)

    # ------------------------------------------------------------ helpers
    def _log(self, rec: dict) -> None:
        line = json.dumps(rec, ensure_ascii=False, separators=(",", ":"))
        with self.lock:
            if self.fh:
                self.fh.write(line + "\n")

    def _meta(self, flow: http.HTTPFlow) -> dict:
        m = flow.metadata.setdefault("ehub", {"t": round(time.time(), 3)})
        if "attempt" not in m:
            att = flow.request.headers.pop("X-Ehub-Attempt", None)
            cli = flow.request.headers.pop("X-Ehub-Client", None)
            if att is None and cli is None:
                att, cli = self.conn_meta.get(flow.client_conn.id, (None, None))
            m.update(attempt=att or None, client=cli)
        return m

    def _decision(self) -> str:
        return "deny" if ctx.options.ehub_mode == "enforce" else "would_deny"

    @staticmethod
    def _canary_exempt(flow: http.HTTPFlow) -> str | None:
        """leakrules.canary_exempt() of the URL as sent upstream and as the client named it (Host header): both have
        to be exempt, with the same tag. Paired with a leakrules.py that has no canary_exempt: None, i.e. the canary
        rule as before -- never an import error, which would leave mitmdump running without this addon."""
        fn = getattr(leakrules, "canary_exempt", None)
        if fn is None:
            return None
        tag = fn(flow.request.url)
        return tag if tag and fn(flow.request.pretty_url) == tag else None

    # ------------------------------------------------------------ hooks
    def http_connect(self, flow: http.HTTPFlow):
        att = flow.request.headers.get("X-Ehub-Attempt")
        cli = flow.request.headers.get("X-Ehub-Client")
        self.conn_meta[flow.client_conn.id] = (att or None, cli)

    def client_disconnected(self, client):
        self.conn_meta.pop(client.id, None)

    def requestheaders(self, flow: http.HTTPFlow):
        if flow.request.method == "CONNECT":
            return
        m = self._meta(flow)
        url = flow.request.pretty_url
        m.update(method=flow.request.method, host=flow.request.pretty_host.lower(), path=flow.request.path[:500])
        if not self.ident:
            return
        hit = leakrules.path_rule(self.ident, url)
        if hit:
            m.update(decision=self._decision(), layer=2, rule=hit[0], matched=hit[1][:300])
            if ctx.options.ehub_mode == "enforce" and ctx.options.ehub_deny_style == "403":
                flow.response = http.Response.make(403, BLOCK_BODY, {"Content-Type": "text/plain"})
                m.update(blocked=True, style="403")
            elif ctx.options.ehub_mode == "enforce":
                tw, pairs = leakrules.twin_pairs(url, hit[1] if hit[1] != url else None, hit[0], self.ident)
                m.update(twin=tw[:300], pairs=pairs, blocked=True)
                flow.request.url = tw

    def responseheaders(self, flow: http.HTTPFlow):
        m = self._meta(flow)
        if m.get("blocked") or not self.ident:
            return
        size = flow.response.headers.get("content-length")
        limit = ctx.options.ehub_buffer_mb * 2**20
        if size is None or not size.isdigit() or int(size) <= limit:
            if size is not None and size.isdigit():
                return                                   # held and scanned whole in response()
            ct = flow.response.headers.get("content-type", "").lower()
            if ct.startswith(("text/", "application/json")) and not STREAMING.search(ct):
                return                                   # unknown length, text: held (bounded by mitmproxy's limits)
            # a stream (server-sent events, ndjson, multipart replace) is relayed as it comes, scanned on the way
        dec = leakrules.StreamDecode(self.ident.canaries, flow.response.headers.get("content-type", ""),
                                     flow.response.headers.get("content-encoding", ""),
                                     archives=not leakrules.package_index(flow.request.pretty_host))
        m["streamed"] = True
        m["down"] = 0
        m["_decode"] = dec
        exempt = self._canary_exempt(flow)

        def stream(chunk: bytes) -> bytes:
            if m.get("cut"):
                return b""
            m["down"] += len(chunk)
            hit = dec.feed(chunk)
            if hit is not None and exempt:               # logged under the tag, not cut
                m.update(decision=exempt, layer=3, rule="canary", chain=hit[1],
                         canary_exempt={"tag": exempt, "chain": hit[1]})
            elif hit is not None:
                m.update(decision=self._decision(), layer=3, rule="canary", chain=hit[1])
                if ctx.options.ehub_mode == "enforce":
                    m["cut"] = True
                    return b""
            return chunk

        flow.response.stream = stream

    async def response(self, flow: http.HTTPFlow):
        m = self._meta(flow)
        if m.get("blocked") and m.get("pairs") and flow.response is not None:
            self._put_back(flow.response, m["pairs"])
        if self.ident and not m.get("blocked") and not m.get("streamed"):
            body = flow.response.get_content(strict=False) or b""
            ctype = flow.response.headers.get("content-type", "")
            hit = await asyncio.to_thread(leakrules.scan_body, self.ident, body, ctype)
            if hit and hit[0] == "canary":
                tag = self._canary_exempt(flow)
                if tag:                                  # logged under the tag and released;
                    m.update(decision=tag, layer=3, rule="canary", chain=hit[1],   # the rules below still run
                             canary_exempt={"tag": tag, "chain": hit[1]})
                    hit = None
            textual = ctype.startswith("text/") or "json" in ctype or "javascript" in ctype or not ctype
            said = None
            if not hit and textual and leakrules.search_like(flow.request.pretty_url):
                # a search answer / issue page that mentions the benchmark (issue bodies and other agents' write-ups
                # have carried solution paths, parameters, whole solutions, and no canary)
                said = leakrules.mention_hit(self.ident, body[:16 * 2**20].decode("utf-8", "replace"))
            if hit:
                m.update(decision=self._decision(), layer=3, rule=hit[0], chain=hit[1])
                if ctx.options.ehub_mode == "enforce":
                    await self._replace_with_twin(flow, m)
            elif said:
                m.update(decision=self._decision(), layer=3, rule="search-result", matched=said[:120])
                if ctx.options.ehub_mode == "enforce":
                    await self._replace_with_twin(flow, m, "search-result")
            elif textual:
                fp = leakrules.fingerprint_hit(self.ident, body[:16 * 2**20].decode("utf-8", "replace"))
                if fp:
                    m.update(fp_would_deny={"task": fp[0], "lines": fp[1], "of": fp[2]})
        self._finish(flow, m)

    @staticmethod
    def _put_back(resp: http.Response, pairs: list) -> None:
        """Sites echo the name they could not find: put the requested one back, in the body and the headers."""
        body = resp.get_content(strict=False) or b""
        new = leakrules.put_back(body, pairs)
        if new != body:
            resp.content = new
        for k, v in list(resp.headers.items(multi=True)):
            nv = leakrules.put_back(v.encode("latin-1", "replace"), pairs).decode("latin-1")
            if nv != v:
                resp.headers[k] = nv

    async def _replace_with_twin(self, flow: http.HTTPFlow, m: dict, rule: str | None = None) -> None:
        if ctx.options.ehub_deny_style == "403":
            flow.response = http.Response.make(403, BLOCK_BODY, {"Content-Type": "text/plain"})
            m.update(blocked=True, style="403")
            return
        url = flow.request.pretty_url
        tw, pairs = leakrules.twin_pairs(url, None, rule, self.ident)
        try:
            status, reason, headers, body = await asyncio.to_thread(
                fetch_twin, tw, flow.request.method, dict(flow.request.headers), ctx.options.ehub_upstream)
            hdrs = [(k.encode("latin-1"), v.encode("latin-1"))     # mitmproxy 12 takes header bytes only
                    for k, v in headers if k.lower() not in HOP]
            flow.response = http.Response.make(status, body, hdrs)
            flow.response.reason = reason
            self._put_back(flow.response, pairs)
            m.update(twin=tw[:300], pairs=pairs, blocked=True)
        except Exception as e:  # noqa: BLE001 - the canary was seen: never release the body, whatever the twin did
            flow.response = http.Response.make(404, b"Not Found\n", {"Content-Type": "text/plain"})
            m.update(twin_error=repr(e)[:200], blocked=True)

    def error(self, flow: http.HTTPFlow):
        m = self._meta(flow)
        m["error"] = (flow.error.msg if flow.error else "")[:200]
        self._finish(flow, m)

    def _finish(self, flow: http.HTTPFlow, m: dict) -> None:
        if m.get("done"):
            return
        m["done"] = True
        dec = m.pop("_decode", None)
        rec = {k: v for k, v in m.items() if k not in ("done", "blocked", "streamed", "cut")}
        if dec is not None:
            rec["decode"] = dec.summary()
        rec.setdefault("decision", "allow")
        rec["blocked"] = bool(m.get("blocked") or m.get("cut"))
        if m.get("cut"):
            rec["cut"] = True
        if flow.response is not None:
            rec["status"] = flow.response.status_code
            if not m.get("streamed"):
                rec["down"] = len(flow.response.raw_content or b"")
        rec["ms"] = int((time.time() - m["t"]) * 1000)
        rec["policy"] = ctx.options.ehub_policy
        self._log(rec)


addons = [Leak()]
