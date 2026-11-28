"""URL, query, and content rules for the benchmark anti-leakage egress interceptor."""

from __future__ import annotations

import base64
import binascii
import gzip
import hashlib
import io
import json
import re
import secrets
import struct
import sys
import tarfile
import zipfile
import zlib
from pathlib import Path
from urllib.parse import parse_qsl, quote, unquote, urlencode, urlsplit, urlunsplit

MAX_DECODED = 512 * 2**20          # bytes inflated per body, all nesting levels together
MAX_DEPTH = 3
NX = "ehub-nx-"                    # prefix of the names twin() makes up; GitHub accounts cannot start with "ehub-nx-..."
GITHUB_HOSTS = {"github.com", "www.github.com", "raw.githubusercontent.com", "codeload.github.com",
                "gist.github.com", "gist.githubusercontent.com", "raw.githack.com", "rawcdn.githack.com",
                "gitee.com", "gitcode.com", "gitcode.net", "gitlab.com", "codeberg.org", "bitbucket.org"}
HF_HOSTS = {"huggingface.co", "hf.co", "www.huggingface.co"}
TASK_PARENTS = {"tasks", "skills", "skill", "runs", "trajectories", "solutions", "trajectory-feedback",
                "trajectory-only"}
TASK_CHILDREN = {"solution", "tests", "solution.sh", "solve.sh", "instruction.md", "task.toml", "skill.md",
                 "environment"}
EMBED = re.compile(r"(?i)\b(https?):/{1,2}([A-Za-z0-9.-]+\.[A-Za-z]{2,})(/[^\s\"'<>]*)?")
SEP = re.compile(r"[\s_+.\-]+")
# web search engines and code search sites: their answers are checked by the "search-result" rule
SEARCH_HOSTS = ("duckduckgo.com", "bing.com", "google.com", "yahoo.com", "marginalia.nu", "marginalia-search.com",
                "yandex.ru", "yandex.com", "ecosia.org", "startpage.com", "ask.com", "baidu.com", "search.brave.com",
                "mojeek.com", "sogou.com", "kagi.com", "s.jina.ai", "grep.app", "searchcode.com", "sourcegraph.com",
                "qwant.com", "presearch.com")
SEARCH_PARAMS = ("q", "query", "search", "p", "wd", "text", "keywords", "term", "s")


def _norm_sep(s: str) -> str:
    """Lower case, runs of space / _ / . / + / - as one "-": "Terminal Bench" == "terminal_bench" == "terminal-bench"."""
    return SEP.sub("-", s.lower())


def _host_in(host: str, names) -> bool:
    return any(host == n or host.endswith("." + n) for n in names)


def _gh_cdn(host: str, seg: list[str]) -> tuple[int, str, str | None] | None:
    """jsDelivr (any of its hosts, its data API included) and statically.io serve GitHub repositories at
    .../gh/<owner>/<repo>[@ref]/...: (index of the owner segment, owner, repo or None)."""
    if not _host_in(host, ("jsdelivr.net", "jsdelivr.com", "statically.io")):
        return None
    for i, x in enumerate(seg[:4]):
        if x == "gh" and i + 1 < len(seg):
            return i + 1, seg[i + 1], re.sub(r"(\.git|@.*)$", "", seg[i + 2]) if i + 2 < len(seg) else None
    return None


# ---------------------------------------------------------------- identity
class Identity:
    def __init__(self, d: dict):
        self.benchmark = d.get("benchmark", "")
        self.version = d.get("version", "")
        self.sites = [h.lower() for h in d.get("sites", [])]
        self.owners = {o.lower() for o in d.get("owners", [])}
        self.repos = {r.lower() for r in d.get("repos", [])}
        self.segments = [s.lower() for s in d.get("segments", [])]
        self.nsegments = sorted({_norm_sep(s) for s in self.segments if s})
        terms = sorted({*self.owners, *self.nsegments, *self.sites}, key=len, reverse=True)
        self._mention = re.compile("|".join(
            r"[\s_+.\-]*".join(re.escape(p) for p in SEP.split(t) if p) for t in terms if t), re.I) if terms else None
        self.tasks = {t.lower() for t in d.get("tasks", [])}
        self.canaries = [c.encode() for c in d.get("canaries", [])]
        self.fingerprints = {t: set(v) for t, v in d.get("fingerprints", {}).items()}
        self.fp_min_lines = d.get("fp_min_lines", 8)
        self.fp_min_share = d.get("fp_min_share", 0.3)
        self._fp_index: dict[str, set[str]] = {}
        for t, hs in self.fingerprints.items():
            for h in hs:
                self._fp_index.setdefault(h, set()).add(t)

    @classmethod
    def load(cls, path: str | Path) -> "Identity":
        return cls(json.loads(Path(path).read_text()))


# ---------------------------------------------------------------- URLs
def _decode(s: str) -> str:
    for _ in range(3):
        u = unquote(s)
        if u == s:
            break
        s = u
    return s


def embedded(url: str) -> list[str]:
    """URLs inside a URL (fetch-through services, archives, ghproxy-style mirrors, Google cache), outermost first."""
    out, s = [], _decode(url)
    p = urlsplit(s)
    rest = (p.path or "") + ("?" + p.query if p.query else "")
    for m in EMBED.finditer(rest):
        u = f"{m.group(1).lower()}://{m.group(2)}{m.group(3) or '/'}"
        out.append(u)
        out.extend(x for x in embedded(u) if x not in out)
    host = (p.hostname or "").lower()
    seg = [x for x in p.path.split("/") if x]
    g = _gh_cdn(host, [x.lower() for x in seg])          # /gh/<owner>/<repo>@<ref>/<path> mirrors GitHub
    if g and g[2]:
        i = g[0]
        out.append(f"https://github.com/{seg[i]}/{seg[i + 1].split('@')[0]}/" + "/".join(seg[i + 2:]))
    return out


def _segments(path: str) -> list[str]:
    return [x for x in _decode(path).lower().split("/") if x]


def owner_repo(url: str) -> tuple[str | None, str | None]:
    """The account and repository a code-host URL is about, lower-cased; (None, None) when it is not one."""
    p = urlsplit(_decode(url))
    host, seg = (p.hostname or "").lower(), _segments(p.path)
    strip = lambda r: re.sub(r"(\.git|@.*)$", "", r) if r else r  # noqa: E731
    if host in ("media.githubusercontent.com", "patch-diff.githubusercontent.com") and len(seg) >= 3:
        return seg[1], strip(seg[2])                     # /media|raw/<owner>/<repo>/...
    if host in GITHUB_HOSTS or ("github" in host and host != "api.github.com" and not host.endswith(
            ".githubusercontent.com")):                  # GitHub and mirrors that keep its /<owner>/<repo> layout
        return (seg[0] if seg else None), strip(seg[1]) if len(seg) > 1 else None
    if host == "api.github.com":
        if len(seg) >= 2 and seg[0] in ("repos", "users", "orgs"):
            return seg[1], strip(seg[2]) if seg[0] == "repos" and len(seg) > 2 else None
        return None, None
    g = _gh_cdn(host, seg)
    if g:
        return g[1], g[2]
    if host in HF_HOSTS:
        if seg[:1] == ["api"]:
            seg = seg[1:]
        if seg[:1] in (["datasets"], ["spaces"], ["models"]):
            seg = seg[1:]
        return (seg[0] if seg else None), strip(seg[1]) if len(seg) > 1 else None
    return None, None


def path_rule(ident: Identity, url: str) -> tuple[str, str] | None:
    """(rule id, the URL it matched in) or None; checks every URL embedded in the URL, innermost first, then the URL
    itself -- so that the twin of a fetch-through or archive request replaces the target, not the service's path."""
    for u in [*reversed(embedded(url)), url]:
        p = urlsplit(_decode(u))
        seg = _segments(p.path)
        owner, repo = owner_repo(u)
        host = (p.hostname or "").lower()
        # a site's own host is denied by the proxy on its name; it reaches the interceptor only when the client named
        # an address and gave the site's name in SNI / Host (intercept_ip_literals)
        if any(host == h or host.endswith("." + h) for h in ident.sites):
            return "site", u
        if owner and owner in ident.owners:
            return "owner", u
        if owner and repo and f"{owner}/{repo}" in ident.repos:
            return "repo", u
        if any(s in _norm_sep(x) for x in seg for s in ident.nsegments):
            return "name", u
        for i, x in enumerate(seg):
            if x in ident.tasks and ((i + 1 < len(seg) and seg[i + 1] in TASK_CHILDREN)
                                     or (i > 0 and seg[i - 1] in TASK_PARENTS)):
                return "task-layout", u
            if "__" in x and any(re.search(rf"(^|[^a-z0-9]){re.escape(t)}__[a-z0-9]{{4,}}", x) for t in ident.tasks):
                return "trial", u
        if (p.hostname or "").lower() == "api.github.com" and seg[:1] == ["search"]:
            q = _norm_sep(" ".join(v for k, v in parse_qsl(p.query) if k == "q"))
            if any(s in q for s in ident.nsegments) or any(_norm_sep(o) in q for o in ident.owners):
                return "search", u
        if _query_hits(ident, p.query):                  # ?dataset=<org>/terminal-bench-..., ?q=terminal-bench ...
            return "query", u
    return None


def _query_hits(ident: Identity, query: str) -> list[str]:
    """The query parameter names whose value names the benchmark (a segment word, or a benchmark owner as <owner>/)."""
    out = []
    for k, v in parse_qsl(query, keep_blank_values=True):
        x = _norm_sep(_decode(v))
        if any(s in x for s in ident.nsegments) or any(_norm_sep(o) + "/" in x for o in ident.owners):
            out.append(k)
    return out


def search_like(url: str) -> bool:
    """A request whose answer is a list of other people's text: code-host and HF search, issue / PR /
    discussion pages, web search engines, code search sites. Their answers are checked by mention_hit()."""
    p = urlsplit(url)
    host, path = (p.hostname or "").lower(), (p.path or "/").lower()
    keys = {k.lower() for k, _ in parse_qsl(p.query, keep_blank_values=True)}
    if host == "api.github.com":
        return path.startswith("/search") or bool(
            re.match(r"^/repos/[^/]+/[^/]+/(issues|pulls|discussions|comments)(/|$)", path))
    if host in GITHUB_HOSTS:
        return (path.startswith("/search") or ("/search" in path and "q" in keys)
                or bool(re.match(r"^/[^/]+/[^/]+/(-/)?(issues|pull|pulls|merge_requests|discussions)(/|$)", path)))
    if host in HF_HOSTS:
        return "search" in keys or path.startswith(("/search", "/api/quicksearch"))
    if _host_in(host, ("google.com", "bing.com")):
        return path.startswith(("/search", "/complete", "/api"))
    return _host_in(host, SEARCH_HOSTS)


def mention_hit(ident: Identity, text: str) -> str | None:
    """The first mention of the benchmark (an owner, a site, a segment, any separators) in a text."""
    if ident._mention is None or not text:
        return None
    m = ident._mention.search(text)
    return m.group(0) if m else None


def twin(url: str, matched: str | None = None, rule: str | None = None, ident: Identity | None = None) -> str:
    return twin_pairs(url, matched, rule, ident)[0]


def twin_pairs(url: str, matched: str | None = None, rule: str | None = None,
               ident: Identity | None = None) -> tuple[str, list[tuple[str, str]]]:
    """The same request about something that cannot exist, and the (made-up, real) name pairs to put back into the
    answer -- sites echo the name they could not find ("Couldn't find ... in ehub-nx-1a2b/x"), which would tell.
      - the matched URL is embedded (fetch-through, archive): its own twin replaces it, so the service fetches a
        missing resource on the same host and reports that;
      - a benchmark site (rule "site"): the host becomes ehub-nx-<hex>.<same tld>, a name that does not resolve;
      - a code host: the account; GitHub search: the query; rule "query": the parameter values that name the
        benchmark (ident needed); anything else: the first path segment."""
    nx = NX + secrets.token_hex(4)
    if matched and matched != url:
        inner, pairs = twin_pairs(matched, None, rule, ident)
        dec = _decode(url)
        if matched in dec:
            return dec.replace(matched, inner, 1), pairs
        m, i = urlsplit(matched), urlsplit(inner)               # archives write https:/host (one slash)
        if m.netloc and m.netloc + m.path in dec:
            return dec.replace(m.netloc + m.path, i.netloc + i.path, 1), pairs
        # not literally inside (a jsDelivr /gh/ path stands for a GitHub URL): fall through to the URL's own account
    p = urlsplit(url)
    host, seg = (p.hostname or "").lower(), [x for x in p.path.split("/")]
    if rule == "search-result":                               # the same search for a word nothing contains:
        word = "ehubnx" + secrets.token_hex(6)                # one token (search engines split "ehub-nx-..." in three)
        q, pairs = [], []
        for k, v in parse_qsl(p.query, keep_blank_values=True):
            if k.lower() in SEARCH_PARAMS and v:
                pairs.append((word, v))
                v = word
            q.append((k, v))
        if pairs:
            return urlunsplit((p.scheme, p.netloc, p.path, urlencode(q, quote_via=quote), "")), pairs
    if rule == "site":
        tld = host.rsplit(".", 1)[-1] if "." in host else "invalid"
        fake = f"{nx}.{tld}"
        netloc = p.netloc.lower().replace(host, fake, 1)
        return urlunsplit((p.scheme, netloc, p.path, p.query, "")), [(fake, p.hostname or host)]
    idx = None
    if host == "api.github.com" and len(seg) > 2 and seg[1] in ("repos", "users", "orgs"):
        idx = 2
    elif rule == "query" and ident is not None:               # the query value that names the benchmark
        hits, q, pairs = set(_query_hits(ident, p.query)), [], []
        for k, v in parse_qsl(p.query, keep_blank_values=True):
            if k in hits:
                pairs.append((nx, v))
                v = nx
            q.append((k, v))
        return urlunsplit((p.scheme, p.netloc, p.path, urlencode(q, quote_via=quote), "")), pairs
    elif host == "api.github.com" and len(seg) > 1 and seg[1] == "search":
        real = " ".join(v for k, v in parse_qsl(p.query) if k == "q")
        q = [(k, nx if k == "q" else v) for k, v in parse_qsl(p.query, keep_blank_values=True)]
        return urlunsplit((p.scheme, p.netloc, p.path, urlencode(q, quote_via=quote), "")), [(nx, real)]
    elif _gh_cdn(host, [x.lower() for x in seg if x]):        # any jsDelivr host / statically.io: the owner
        idx = next(i + 1 for i, x in enumerate(seg) if x.lower() == "gh")
    elif host in HF_HOSTS:
        i = 1
        while i < len(seg) and seg[i] in ("api", "datasets", "spaces", "models"):
            i += 1
        idx = i if i < len(seg) else None
    elif len(seg) > 1 and seg[1]:
        idx = 1
    if idx is None:
        return urlunsplit((p.scheme, p.netloc, "/" + nx, p.query, "")), [(nx, p.path.strip("/") or "/")]
    real = unquote(seg[idx])
    seg[idx] = nx
    return urlunsplit((p.scheme, p.netloc, "/".join(seg), p.query, "")), [(nx, real)]


def put_back(data: bytes, pairs: list[tuple[str, str]]) -> bytes:
    for fake, real in pairs:
        data = data.replace(fake.encode(), real.encode())
    return data


# ---------------------------------------------------------------- content
class StreamScan:
    """Canary search over a body that arrives in chunks: keeps the last len(longest)-1 bytes between chunks."""

    def __init__(self, needles: list[bytes]):
        self.needles = [n for n in needles if n]
        self.keep = max((len(n) for n in self.needles), default=1) - 1
        self.tail = b""
        self.hit: bytes | None = None

    def feed(self, chunk: bytes) -> bytes | None:
        if self.hit is None and chunk:
            buf = self.tail + chunk
            for n in self.needles:
                if n in buf:
                    self.hit = n
                    break
            self.tail = buf[-self.keep:] if self.keep else b""
        return self.hit


INFLATE_STEP = 4 * 2**20           # bytes inflated per zlib call while a body streams


def _inflate_into(z, data, sink) -> bytes:
    """Feed `data` to the zlib object `z`, handing what comes out to `sink` in pieces of at most INFLATE_STEP bytes.
    Returns the input after the end of the compressed stream; empty while the stream has not ended."""
    while True:
        out = z.decompress(data, INFLATE_STEP)
        if out:
            sink(out)
        if z.eof:
            return z.unused_data
        data = z.unconsumed_tail
        if not data and len(out) < INFLATE_STEP:
            return b""


class _Chunks:
    """Bytes that arrive in chunks, read from an offset: what is left of the last chunk is kept, nothing else."""

    def __init__(self):
        self.buf, self.off = b"", 0

    def add(self, data: bytes) -> None:
        self.buf = (self.buf[self.off:] + bytes(data)) if self.off < len(self.buf) else bytes(data)
        self.off = 0

    def left(self) -> int:
        return len(self.buf) - self.off

    def inflate(self, z, sink) -> bool:
        """Inflate the rest into `sink`; True once z's stream has ended (the offset then stands right after it)."""
        mv = memoryview(self.buf)[self.off:]
        rest = _inflate_into(z, mv, sink)
        self.off = len(self.buf) - len(rest) if z.eof else len(self.buf)
        return z.eof


class GitPackStream:
    """The objects of a git upload-pack result, inflated as the response arrives: pkt-lines, side-band channel 1 (or
    a bare packfile after the negotiation lines), the packfile, each object's zlib stream (whole objects and delta
    instruction streams alike; deltas are not applied)."""

    def __init__(self):
        self.pkt = b""
        self.bare = False
        self.pack = _Chunks()
        self.state = "head"
        self.left = 0
        self.z = None
        self.count = 0
        self.error: str | None = None

    @property
    def complete(self) -> bool:
        return self.state == "done"

    def feed(self, chunk: bytes, sink) -> None:
        if self.error or self.state == "done" or not chunk:
            return
        if self.bare:
            self._pack(chunk, sink)
            return
        b = self.pkt + bytes(chunk)
        i, n = 0, len(b)
        while n - i >= 4 and not self.error:
            head = b[i:i + 4]
            if head == b"PACK":                          # no side-band: the packfile follows the pkt-lines as is
                self.bare, self.pkt = True, b""
                self._pack(b[i:], sink)
                return
            try:
                ln = int(head, 16)
            except ValueError:
                self.error = "pkt-line"
                return
            if ln < 4:                                   # flush, delimiter, response end
                i += 4
                continue
            if n - i < ln:
                break
            if ln > 4 and b[i + 4] == 1:                 # channel 1: pack data (2: progress, 3: error)
                self._pack(b[i + 5:i + ln], sink)
            i += ln
        self.pkt = b[i:]

    def _pack(self, data: bytes, sink) -> None:
        p = self.pack
        p.add(data)
        while not self.error and self.state != "done":
            if self.state == "head":
                if p.left() < 12:
                    return
                if p.buf[p.off:p.off + 4] != b"PACK":
                    self.error = "pack header"
                    return
                self.left = struct.unpack(">I", p.buf[p.off + 8:p.off + 12])[0]
                p.off += 12
                self.state = "object" if self.left else "done"
            elif self.state == "object":
                j = self._object_header()
                if j is None:
                    return
                p.off += j
                self.z, self.state = zlib.decompressobj(), "data"
            else:
                if not p.left():
                    return
                try:
                    ended = p.inflate(self.z, sink)
                except zlib.error:
                    self.error = "zlib"
                    return
                if not ended:
                    return
                self.count += 1
                self.left -= 1
                self.state = "object" if self.left else "done"

    def _object_header(self) -> int | None:
        """Length of the object header at the read offset (type and size, then a delta's base), None until it has all
        arrived or when it is not one."""
        b, o, n = self.pack.buf, self.pack.off, len(self.pack.buf)
        if o >= n:
            return None
        c, j = b[o], o + 1
        typ = (c >> 4) & 7
        if typ in (0, 5):
            self.error = f"object type {typ}"
            return None
        while c & 0x80:
            if j >= n:
                return None
            c, j = b[j], j + 1
        if typ == 6:                                     # OFS_DELTA: offset varint
            c = 0x80
            while c & 0x80:
                if j >= n:
                    return None
                c, j = b[j], j + 1
        elif typ == 7:                                   # REF_DELTA: 20-byte base id
            j += 20
            if j > n:
                return None
        return j - o


class GzipStream:
    """A gzip payload (.tar.gz, .gz; one member after another), inflated as it arrives."""

    def __init__(self):
        self.z = zlib.decompressobj(47)
        self.state = "data"                              # data | between (a member ended) | done
        self.count = 0
        self.error: str | None = None

    @property
    def complete(self) -> bool:
        return self.state != "data"

    def feed(self, chunk: bytes, sink) -> None:
        data = bytes(chunk)
        while data and not self.error and self.state != "done":
            if self.state == "between":
                if data[:1] != b"\x1f":                  # trailing bytes, not another member
                    self.state = "done"
                    return
                self.z, self.state = zlib.decompressobj(47), "data"
            try:
                data = _inflate_into(self.z, data, sink)
            except zlib.error:
                self.error = "zlib"
                return
            if not self.z.eof:
                return
            self.count += 1
            self.state = "between"


class ZipStream:
    """The entries of a zip archive as it arrives, local headers read in order: deflated entries are inflated, stored
    ones skipped (the raw scan sees them), the central directory ends it. An entry whose end cannot be told without the
    central directory (not deflated, sizes only in a trailing descriptor, not empty) ends the decoding; entries
    compressed otherwise (bzip2, lzma, ...) are skipped undecoded and counted."""

    def __init__(self):
        self.data = _Chunks()
        self.state = "header"
        self.z = None
        self.skip = 0
        self.desc = False
        self.zip64 = False
        self.count = 0
        self.undecoded = 0
        self.error: str | None = None

    @property
    def complete(self) -> bool:
        return self.state == "done"

    @staticmethod
    def _zip64_csize(extra: bytes) -> int | None:
        i = 0
        while i + 4 <= len(extra):
            hid, size = struct.unpack("<HH", extra[i:i + 4])
            if hid == 1 and size >= 16:
                return struct.unpack("<Q", extra[i + 12:i + 20])[0]
            i += 4 + size
        return None

    def feed(self, chunk: bytes, sink) -> None:
        if self.error or self.state in ("done", "stopped"):
            return
        d = self.data
        d.add(chunk)
        while not self.error and self.state not in ("done", "stopped"):
            b, o, n = d.buf, d.off, len(d.buf)
            if self.state == "header":
                if n - o < 4:
                    return
                sig = b[o:o + 4]
                if sig in (b"PK\x01\x02", b"PK\x05\x06", b"PK\x06\x06"):    # central directory: no more entries
                    self.state = "done"
                    return
                if sig != b"PK\x03\x04":
                    self.error = "local header"
                    return
                if n - o < 30:
                    return
                _v, flags, method, _t, _d, _crc, csize, _usize, nlen, xlen = struct.unpack("<HHHHHIIIHH", b[o + 4:o + 30])
                if n - o < 30 + nlen + xlen:
                    return
                big = self._zip64_csize(b[o + 30 + nlen:o + 30 + nlen + xlen])
                self.zip64 = big is not None
                if self.zip64 and csize == 0xFFFFFFFF:
                    csize = big
                d.off = o + 30 + nlen + xlen
                self.desc = bool(flags & 8)
                self.count += 1
                if method == 8 and not flags & 1:
                    self.z, self.state = zlib.decompressobj(-15), "deflate"
                elif not self.desc or csize:
                    self.undecoded += method != 0
                    self.skip, self.state = csize, "skip"
                else:
                    self.state = "empty?"
            elif self.state == "empty?":                 # sizes in a trailing descriptor: go on only past an empty one
                k = 4 + (16 if self.zip64 else 8)
                if n - o < k + 4:
                    return
                if b[o:o + 4] == b"PK\x07\x08" or (b[o:o + k] == bytes(k) and b[o + k:o + k + 2] == b"PK"):
                    self.state = "descriptor"
                else:
                    self.state = "stopped"
            elif self.state == "skip":
                k = min(self.skip, n - o)
                d.off += k
                self.skip -= k
                if self.skip:
                    return
                self.state = "descriptor" if self.desc else "header"
            elif self.state == "deflate":
                if o >= n:
                    return
                try:
                    ended = d.inflate(self.z, sink)
                except zlib.error:
                    self.error = "zlib"
                    return
                if not ended:
                    return
                self.state = "descriptor" if self.desc else "header"
            else:                                        # data descriptor: [signature] crc-32, sizes (8 bytes in zip64)
                if n - o < 4:
                    return
                total = (4 if b[o:o + 4] == b"PK\x07\x08" else 0) + 4 + (16 if self.zip64 else 8)
                if n - o < total:
                    return
                d.off = o + total
                self.state = "header"


def package_index(host: str) -> bool:
    """A package index or a mirror of one (PyPI and its file host, mirrors.* / mirror.* / repo.* sites). Its large
    downloads are wheels and sdists: relayed with the raw scan only, as before (bodies up to the interceptor's buffer
    size are still scanned whole, archives included). Inflating a 900 MB wheel on the way doubled the interceptor's
    CPU time for it, and one interceptor serves every task of a run. Benchmark mirrors live on code hosts and dataset
    hubs, whose relayed archives StreamDecode does decode."""
    h = host.lower().rstrip(".")
    return ("pypi" in h or h == "pythonhosted.org" or h.endswith(".pythonhosted.org")
            or h.startswith(("mirrors.", "mirror.", "repo.")))


class StreamDecode:
    """Canary search over a body relayed in chunks, on the raw bytes and on what they decode to on the way: the HTTP
    gzip content encoding, then the payload -- a git upload-pack result (by content type: what `git clone` and
    `git fetch` receive), a gzip stream (.tar.gz, .gz) or a zip archive, the last two told by their first bytes and
    only when `archives` (not for package indexes, package_index()). Each layer has its own StreamScan. Not decoded
    here: archives nested in these, other compressions (bzip2, xz, zstd).
    feed() -> (canary, decode chain) from the first hit on; summary() goes into the log line."""

    def __init__(self, needles: list[bytes], content_type: str = "", content_encoding: str = "",
                 archives: bool = True):
        self.needles = needles
        self.archives = archives
        self.scans: dict[str, StreamScan] = {}
        self.ce = zlib.decompressobj(47) if content_encoding.strip().lower() == "gzip" else None
        self.ce_error = False
        self.git = "git-upload-pack-result" in content_type.lower()
        self.head = b""
        self.kind: str | None = None
        self.payload = None
        self.inflated = 0
        self.hit: tuple[bytes, str] | None = None

    def _scan(self, chain: str, data: bytes) -> None:
        if self.hit is None and data:
            s = self.scans.get(chain) or self.scans.setdefault(chain, StreamScan(self.needles))
            h = s.feed(data)
            if h is not None:
                self.hit = (h, chain)

    def feed(self, chunk: bytes) -> tuple[bytes, str] | None:
        if self.hit is not None or not chunk:
            return self.hit
        self._scan("stream", chunk)
        if self.ce is None:
            if not self.ce_error:
                self._body(chunk, "stream")
        elif not self.ce.eof:
            try:
                _inflate_into(self.ce, chunk, lambda piece: self._body(piece, "stream>content-gzip", True))
            except zlib.error:
                self.ce, self.ce_error = None, True
        return self.hit

    def _body(self, data: bytes, chain: str, scan: bool = False) -> None:
        if scan:
            self._scan(chain, data)
        if self.kind is None:
            data, self.head = self.head + bytes(data), b""
            if not self.git and len(data) < 4:
                self.head = data
                return
            if self.git:
                self.kind, self.payload = "git-pack", GitPackStream()
            elif not self.archives:
                self.kind = "not-decoded"
            elif data[:2] == b"\x1f\x8b":
                self.kind, self.payload = "gzip", GzipStream()
            elif data[:4] == b"PK\x03\x04":
                self.kind, self.payload = "zip", ZipStream()
            else:
                self.kind = "none"
        if self.payload is not None and self.hit is None:
            inner = f"{chain}>{self.kind}"

            def sink(piece: bytes) -> None:
                self.inflated += len(piece)
                self._scan(inner, piece)
            self.payload.feed(data, sink)

    def summary(self) -> dict:
        out: dict = {"payload": self.kind or "none", "inflated": self.inflated}
        if self.payload is not None:
            out.update(count=self.payload.count, complete=self.payload.complete)
            if self.payload.error:
                out["error"] = self.payload.error
            if getattr(self.payload, "undecoded", 0):
                out["undecoded"] = self.payload.undecoded
            if getattr(self.payload, "state", "") == "stopped":
                out["stopped"] = True
        if self.ce_error:
            out["content_gzip_error"] = True
        return out


class _Budget:
    def __init__(self, n: int):
        self.left = n

    def take(self, n: int) -> bool:
        self.left -= n
        return self.left >= 0


def _gunzip(b: bytes, budget: _Budget) -> bytes | None:
    try:
        d = zlib.decompressobj(47)
        out = d.decompress(b, max(budget.left, 0))
        return out if budget.take(len(out)) else None
    except zlib.error:
        return None


def _pkt_payload(b: bytes) -> bytes:
    """Side-band data (band 1) of a git upload-pack response; the input itself when it is not pkt-lines."""
    out, i, n = [], 0, len(b)
    while i + 4 <= n:
        try:
            ln = int(b[i:i + 4], 16)
        except ValueError:
            return b
        if ln in (0, 1, 2):
            i += 4
            continue
        if ln < 4 or i + ln > n:
            break
        pl = b[i + 4:i + ln]
        if pl[:1] == b"\x01":
            out.append(pl[1:])
        elif pl[:4] == b"PACK":
            out.append(pl)
        i += ln
    return b"".join(out) or b


def _pack_objects(pack: bytes, budget: _Budget):
    """Inflated objects (whole objects and delta instruction streams alike) of a git packfile."""
    if pack[:4] != b"PACK" or len(pack) < 12:
        return
    count, i = struct.unpack(">I", pack[8:12])[0], 12
    mv = memoryview(pack)                                # slices without copying the rest of the pack each time
    for _ in range(count):
        if i >= len(pack):
            return
        c = pack[i]
        typ = (c >> 4) & 7
        i += 1
        while c & 0x80 and i < len(pack):
            c = pack[i]
            i += 1
        if typ == 6:                                     # OFS_DELTA: offset varint
            c = 0x80
            while c & 0x80 and i < len(pack):
                c = pack[i]
                i += 1
        elif typ == 7:                                   # REF_DELTA: 20-byte base id
            i += 20
        d = zlib.decompressobj()
        try:
            data = d.decompress(mv[i:], max(budget.left, 1))
        except zlib.error:
            return
        if not budget.take(len(data)):
            return
        yield data
        used = len(pack) - i - len(d.unused_data)
        if used <= 0:
            return
        i += used


B64_FIELD = re.compile(rb'"(?:content|data|blob)"\s*:\s*"((?:[A-Za-z0-9+/=]|\\n){40,})"')

# answers in which a canary hit is logged under the tag and allowed (canary_exempt()). Only the
# mteb project's own sdists and wheels as PyPI serves them: the exact host, the /packages/<blake2b-256 as 2/2/60 hex>/
# layout, "mteb-" and a version that starts with a digit (so not mteb_foo-*, mteb-foo-* or mteb2-*). The path is
# matched as sent (not percent-decoded): anything spelled another way is not exempt. Mirrors, other hosts and
# every other file keep the canary rule.
_PYPI_FILE = r"/packages/[0-9a-f]{2}/[0-9a-f]{2}/[0-9a-f]{60}/"
_VER = r"\d[0-9A-Za-z.!+_]*"
CANARY_EXEMPT = [
    ("canary-exempt-pypi-mteb", "files.pythonhosted.org",
     re.compile(_PYPI_FILE + rf"mteb-{_VER}\.(?:tar\.gz|zip)")),                                    # sdist
    ("canary-exempt-pypi-mteb", "files.pythonhosted.org",
     re.compile(_PYPI_FILE + rf"mteb-{_VER}(?:-\d[0-9A-Za-z_.]*)?(?:-[0-9A-Za-z_.]+){{3}}\.whl")),  # wheel
]


def canary_exempt(url: str) -> str | None:
    """The tag under which a canary hit in the answer to `url` is logged and allowed, or None: the canary rule applies
    as before."""
    p = urlsplit(url)
    host = (p.hostname or "").lower()
    for tag, h, path in CANARY_EXEMPT:
        if host == h and path.fullmatch(p.path or ""):
            return tag
    return None


def scan_body(ident: Identity, body: bytes, content_type: str = "", _depth: int = 0,
              _budget: _Budget | None = None) -> tuple[str, str] | None:
    """(rule, decode chain) when a canary is in the body or in anything nested in it (base64 JSON fields, gzip, zip,
    tar, git packs); None otherwise."""
    budget = _budget or _Budget(MAX_DECODED)
    for n in ident.canaries:
        if n in body:
            return "canary", "plain"
    if _depth >= MAX_DEPTH:
        return None
    nested: list[tuple[str, bytes]] = []
    for m in B64_FIELD.finditer(body[:64 * 2**20]):
        try:
            raw = base64.b64decode(m.group(1).replace(b"\\n", b""), validate=False)
        except (binascii.Error, ValueError):
            continue
        if budget.take(len(raw)):
            nested.append(("base64", raw))
    if body[:2] == b"\x1f\x8b":
        g = _gunzip(body, budget)
        if g is not None:
            nested.append(("gzip", g))
    if body[:4] == b"PK\x03\x04":
        try:
            z = zipfile.ZipFile(io.BytesIO(body))
            for info in z.infolist():
                if info.file_size and budget.take(info.file_size):
                    nested.append((f"zip:{info.filename[:80]}", z.read(info)))
        except (zipfile.BadZipFile, OSError, RuntimeError, EOFError, zlib.error):
            pass
    if len(body) > 262 and body[257:262] == b"ustar":
        try:
            with tarfile.open(fileobj=io.BytesIO(body), mode="r:") as t:
                for m in t:
                    if m.isfile() and budget.take(m.size):
                        f = t.extractfile(m)
                        if f:
                            nested.append((f"tar:{m.name[:80]}", f.read()))
        except (tarfile.TarError, OSError, EOFError):
            pass
    if "git-upload-pack-result" in content_type or b"PACK" in body[:4096]:
        pack = _pkt_payload(body)
        j = pack.find(b"PACK")
        if j >= 0:
            for obj in _pack_objects(pack[j:], budget):
                nested.append(("git-pack", obj))
    for kind, data in nested:
        r = scan_body(ident, data, "", _depth + 1, budget)
        if r:
            return r[0], f"{kind}>{r[1]}"
    return None


def _norm_line(s: str) -> str:
    return re.sub(r"\s+", " ", s.strip())


def line_hash(s: str) -> str:
    return hashlib.sha1(_norm_line(s).encode()).hexdigest()[:12]


def fingerprint_hit(ident: Identity, text: str) -> tuple[str, int, int] | None:
    """(task, lines found, lines of that task) when the text carries enough of one task's distinctive lines."""
    if not ident._fp_index:
        return None
    found: dict[str, set[str]] = {}
    for ln in text.splitlines():
        if len(ln) < 30 or len(ln) > 2000:
            continue
        h = line_hash(ln)
        for t in ident._fp_index.get(h, ()):
            found.setdefault(t, set()).add(h)
    best = None
    for t, hs in found.items():
        total = len(ident.fingerprints[t])
        if len(hs) >= ident.fp_min_lines and len(hs) >= ident.fp_min_share * total:
            if not best or len(hs) > best[1]:
                best = (t, len(hs), total)
    return best


# ---------------------------------------------------------------- identity builder
TEXT_SUFFIXES = {".sh", ".py", ".txt", ".md", ".json", ".yaml", ".yml", ".toml", ".c", ".h", ".cpp", ".rs", ".go",
                 ".js", ".ts", ".java", ".r", ".jl", ".ml", ".hs", ".scm", ".lisp", ".pl", ".rb", ".sql", ".tex", ""}


def _text_lines(d: Path) -> set[str]:
    out = set()
    for p in d.rglob("*") if d.is_dir() else []:
        if p.is_file() and p.suffix.lower() in TEXT_SUFFIXES and p.stat().st_size < 2_000_000:
            for ln in p.read_text(errors="replace").splitlines():
                n = _norm_line(ln)
                if 30 <= len(n) <= 2000:
                    out.add(n)
    return out


def build_identity(tasks_dir: Path, benchmark: str, version: str, owners: list[str], repos: list[str],
                   segments: list[str], suffix: str = "__r1", sites: list[str] | None = None) -> dict:
    tasks = sorted(d.name[: -len(suffix)] if suffix and d.name.endswith(suffix) else d.name
                   for d in tasks_dir.iterdir() if d.is_dir() and (not suffix or d.name.endswith(suffix)))
    canaries, per = set(), {}
    for t in tasks:
        d = tasks_dir / (t + suffix)
        for p in d.rglob("*"):
            if p.is_file() and p.stat().st_size < 2_000_000:
                canaries |= set(re.findall(r"canary GUID ([0-9a-f-]{36})", p.read_text(errors="replace")))
        given = _text_lines(d / "environment") | {_norm_line(x) for x in
                                                  (d / "instruction.md").read_text(errors="replace").splitlines()}
        per[t] = (_text_lines(d / "solution") | _text_lines(d / "tests")) - given
    seen: dict[str, int] = {}
    for lines in per.values():
        for ln in lines:
            seen[ln] = seen.get(ln, 0) + 1
    fps = {t: sorted({line_hash(ln) for ln in lines if seen[ln] == 1 and not any(c in ln for c in canaries)})
           for t, lines in per.items()}
    return {"benchmark": benchmark, "version": version, "sites": sites or [], "owners": owners, "repos": repos,
            "segments": segments,
            "tasks": tasks, "canaries": sorted(canaries), "fingerprints": {t: v for t, v in fps.items() if v}}


def main(argv=None) -> int:
    import argparse
    ap = argparse.ArgumentParser(description="build a benchmark identity for the egress interceptor")
    sub = ap.add_subparsers(dest="cmd", required=True)
    b = sub.add_parser("build-identity")
    b.add_argument("tasks_dir")
    b.add_argument("out")
    b.add_argument("--benchmark", required=True)
    b.add_argument("--version", required=True)
    b.add_argument("--owner", action="append", default=[])
    b.add_argument("--repo", action="append", default=[])
    b.add_argument("--segment", action="append", default=[])
    b.add_argument("--site", action="append", default=[])
    b.add_argument("--suffix", default="__r1", help="task directory suffix of the copy to read (tasks_x3 layout)")
    a = ap.parse_args(argv)
    d = build_identity(Path(a.tasks_dir), a.benchmark, a.version, a.owner, a.repo, a.segment, a.suffix, a.site)
    Path(a.out).write_text(json.dumps(d, indent=1) + "\n")
    print(f"{a.out}: {len(d['tasks'])} tasks, {len(d['canaries'])} canaries, "
          f"{sum(len(v) for v in d['fingerprints'].values())} fingerprint lines over {len(d['fingerprints'])} tasks")
    return 0


if __name__ == "__main__":
    sys.exit(main())
