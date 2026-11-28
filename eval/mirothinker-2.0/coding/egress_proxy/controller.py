"""Standalone Docker controller for the Terminal-Bench 2.1 anti-leakage egress proxy.

Brings up an isolated internal Docker bridge network (no IPv4 gateway) whose sole route out is a
container running `proxy.py` (Layer 1 host policy + signed attempt tokens) and optionally `mitmdump`
with `mitm_addon.py` + `leakrules.py` (Layer 2 path/query twin substitution + Layer 3 canary/search
body & streaming git-packfile inspection).
"""

from __future__ import annotations

import atexit
import fcntl
import hashlib
import ipaddress
import json
import logging
import os
import re
import secrets
import shlex
import shutil
import subprocess
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path
from urllib.parse import quote, urlsplit

from .proxy import sign, token_user

log = logging.getLogger(__name__)

HERE = Path(__file__).resolve().parent
PROXY_PORT = 3128
MITM_PORT = 8081
KEEP_DIRECT = ["localhost", "127.0.0.1", "::1", "0.0.0.0"]
PROXY_KEYS = ("http_proxy", "https_proxy", "HTTP_PROXY", "HTTPS_PROXY")
CA_BUNDLE = "/etc/ssl/local-ca-bundle.pem"
BLOCK_ENV, IMAGE_ENV, VENV_ENV = "CODE_EGRESS_SUBNET_BLOCK", "CODE_EGRESS_IMAGE", "CODE_EGRESS_MITM_VENV"
DEFAULT_BLOCK, DEFAULT_IMAGE = "172.24.0.0/16", "python:3.12-slim"
SETTINGS = ("mode", "policy", "identity", "tls", "upstream", "routes", "direct")
LABEL = "mt2.egress"
NO_GATEWAY = "com.docker.network.bridge.inhibit_ipv4"


def docker(*args: str, check: bool = True, timeout: float = 300) -> str:
    p = subprocess.run(["docker", *args], capture_output=True, text=True, timeout=timeout)
    if check and p.returncode != 0:
        raise RuntimeError(f"docker {' '.join(args[:3])}: rc {p.returncode}: {p.stderr.strip()[-500:]}")
    return p.stdout.strip()


def docker_subnets() -> list[ipaddress.IPv4Network | ipaddress.IPv6Network]:
    ids = docker("network", "ls", "-q", check=False).split()
    if not ids:
        return []
    raw = docker(
        "network",
        "inspect",
        "-f",
        "{{range .IPAM.Config}}{{.Subnet}}\n{{end}}",
        *ids,
        check=False,
    )
    out = []
    for line in raw.splitlines():
        line = line.strip()
        if line:
            try:
                out.append(ipaddress.ip_network(line, strict=False))
            except ValueError:
                continue
    return out


def run_name(run_dir: Path) -> str:
    path = str(Path(run_dir).resolve())
    base = re.sub(r"[^a-z0-9]+", "-", Path(path).name.lower()).strip("-")[:24].strip("-") or "run"
    return f"{base}-{hashlib.sha256(path.encode()).hexdigest()[:6]}"


def attempt_id(run: str, task: str) -> str:
    return f"{run.rsplit('-', 1)[-1]}-{task}__r-{secrets.token_hex(4)}"


def normalized(settings: dict) -> dict:
    unknown = sorted(set(settings) - set(SETTINGS))
    if unknown:
        raise ValueError(f"egress settings: unknown {unknown}")
    s = {k: settings.get(k) for k in SETTINGS}
    if s["mode"] not in ("enforce", "record"):
        raise ValueError(f"egress mode {s['mode']!r}: enforce or record")
    if not s["policy"] or not Path(s["policy"]).is_file():
        raise ValueError(f"egress policy {s['policy']!r}: no such file")
    s["tls"] = bool(s["tls"])
    upstream = s["upstream"] or ""
    s["upstream"] = urlsplit(upstream).netloc if "://" in upstream else upstream
    if s["tls"] and not s["upstream"]:
        raise ValueError("egress tls needs an upstream proxy for twin fetches")
    if s["tls"] and (not s["identity"] or not Path(s["identity"]).is_file()):
        raise ValueError(f"egress identity {s['identity']!r}: no such file (needed with tls)")
    s["routes"] = {str(h).lower(): str(to) for h, to in (s["routes"] or {}).items()}
    s["direct"] = [str(x) for x in s["direct"] or []]
    for x in s["direct"]:
        net, _, phase = x.partition("#")
        ipaddress.ip_network(net, strict=False)
        if phase not in ("", "agent", "verifier"):
            raise ValueError(f"egress direct {x!r}: phase must be agent or verifier")
    return s


def host_settings(tls: bool) -> dict:
    out: dict = {
        "image": os.environ.get(IMAGE_ENV) or DEFAULT_IMAGE,
        "block": os.environ.get(BLOCK_ENV) or DEFAULT_BLOCK,
        "mitm_venv": None,
    }
    if tls:
        venv = os.environ.get(VENV_ENV) or ""
        if not venv or not (Path(venv) / "bin" / "mitmdump").exists():
            raise RuntimeError(
                f"egress tls: {VENV_ENV} must name a venv containing mitmdump compatible with {out['image']}"
            )
        out["mitm_venv"] = str(Path(venv).resolve())
    return out


def ensure_network(name: str, block: str) -> str:
    have = docker(
        "network",
        "inspect",
        "-f",
        '{{.Internal}} {{index .Options "%s"}} {{range .IPAM.Config}}{{.Subnet}} {{end}}' % NO_GATEWAY,
        name,
        check=False,
    )
    if have:
        internal, inhibit, *subnets = have.split()
        if internal != "true" or inhibit != "true" or not subnets:
            raise RuntimeError(
                f"egress: network {name} exists without internal+no-gateway options; remove with `docker network rm {name}`"
            )
        return subnets[0]
    taken = docker_subnets()
    for sub in ipaddress.ip_network(block).subnets(new_prefix=24):
        if any(sub.overlaps(t) for t in taken):
            continue
        p = subprocess.run(
            [
                "docker",
                "network",
                "create",
                "--internal",
                "-o",
                f"{NO_GATEWAY}=true",
                "--subnet",
                str(sub),
                "--label",
                f"{LABEL}=1",
                name,
            ],
            capture_output=True,
            text=True,
            timeout=120,
        )
        if p.returncode == 0:
            return str(sub)
        if "already exists" in p.stderr:
            return ensure_network(name, block)
    raise RuntimeError(f"no free /24 in {block} for {name} ({BLOCK_ENV})")


def run_once(name: str, args: list[str], timeout: float = 300) -> tuple[int, str]:
    docker("rm", "-f", name, check=False)
    docker("run", "-d", "--name", name, *args)
    try:
        rc = int(docker("wait", name, timeout=timeout) or -1)
        return rc, docker("logs", name, check=False)
    finally:
        docker("rm", "-f", name, check=False)


def wait_for(probe, what: str, seconds: float = 90) -> None:
    deadline = time.monotonic() + seconds
    while True:
        try:
            if probe():
                return
        except OSError:
            pass
        if time.monotonic() > deadline:
            raise RuntimeError(f"egress: {what} not ready after {int(seconds)} s")
        time.sleep(1)


def mitm_script(venv: str, upstream: str, mode: str, policy: dict, proxy_cmd: list[str]) -> str:
    return f"""#!/bin/sh
set -u
[ -f /egress/mitm/mitmproxy-ca.pem ] || {venv}/bin/python /egress/mkca.py /egress/mitm || exit 1
( while true; do
    {venv}/bin/mitmdump --mode upstream:http://{upstream} --listen-host 127.0.0.1 --listen-port {MITM_PORT} \\
      --set confdir=/egress/mitm -s /egress/mitm_addon.py --set ehub_identity=/egress/identity.json \\
      --set ehub_log=/egress/mitm.jsonl --set ehub_mode={mode} --set ehub_policy={policy.get('version', '')} \\
      --set ehub_upstream={upstream} --set ehub_deny_style={policy.get('mitm_deny_style') or 'twin'} \\
      -q >> /egress/mitmdump.log 2>&1
    echo "mitmdump exited $? at $(date -u +%FT%TZ)" >> /egress/mitmdump.log
    sleep 1
  done ) &
exec {shlex.join(proxy_cmd)} --mitm 127.0.0.1:{MITM_PORT}
"""


@dataclass
class Egress:
    run_dir: Path
    settings: dict
    name: str = ""
    network: str = ""
    subnet: str = ""
    proxy: str = ""
    container: str = ""
    key: bytes = field(default=b"", repr=False)
    ca_cert: Path | None = None
    spec: dict = field(default_factory=dict)
    _lock_fd: int | None = field(default=None, repr=False)

    @property
    def dir(self) -> Path:
        return self.run_dir / "egress"

    def proxy_url(self, attempt: str) -> str:
        return f"http://{quote(token_user(attempt), safe='')}:{sign(self.key, attempt)}@{self.proxy}"

    def env(self, base: dict, attempt: str) -> dict:
        url = self.proxy_url(attempt)
        out = {k: v for k, v in base.items() if k not in ("all_proxy", "ALL_PROXY")}
        out.update({k: url for k in PROXY_KEYS})
        out.update({k: ",".join(KEEP_DIRECT) for k in ("no_proxy", "NO_PROXY")})
        out["GIT_HTTP_PROXY_AUTHMETHOD"] = "basic"
        return out

    def ca_prep(self) -> list[str]:
        if self.ca_cert is None:
            return []
        pem = self.ca_cert.read_text(encoding="utf-8").strip()
        script = (HERE / "ca_inject.sh").read_text(encoding="utf-8").rstrip()
        return [
            f"cat > /tmp/.lgw-ca.crt <<'EOF_CA'\n{pem}\nEOF_CA",
            f"cat > /tmp/.lgw-ca-inject.sh <<'EOF_INJECT'\n{script}\nEOF_INJECT",
            "sh /tmp/.lgw-ca-inject.sh /tmp/.lgw-ca.crt; rm -f /tmp/.lgw-ca-inject.sh /tmp/.lgw-ca.crt",
        ]

    def lock(self) -> None:
        self.dir.mkdir(parents=True, exist_ok=True)
        fd = os.open(self.dir / ".lock", os.O_RDWR | os.O_CREAT, 0o644)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            os.close(fd)
            raise RuntimeError(f"egress: another process owns {self.run_dir}") from None
        self._lock_fd = fd

    def running(self) -> bool:
        states = docker("inspect", "-f", "{{.State.Running}}", self.container, check=False).split()
        return states == ["true"]

    def up(self) -> "Egress":
        s, d = self.settings, self.dir
        host = host_settings(s["tls"])
        self.name = run_name(self.run_dir)
        self.network = f"mt2-egress-{self.name}"
        self.container = f"{self.network}-proxy"
        d.mkdir(parents=True, exist_ok=True)
        os.chmod(d, 0o777)
        self.subnet = ensure_network(self.network, host["block"])
        self.proxy = f"{ipaddress.ip_network(self.subnet)[2]}:{PROXY_PORT}"
        key = d / "key"
        if not key.exists():
            key.write_text(secrets.token_hex(32) + "\n", encoding="utf-8")
        os.chmod(key, 0o644)
        self.key = key.read_bytes().strip()
        policy = json.loads(Path(s["policy"]).read_text(encoding="utf-8"))
        policy["mode"] = s["mode"]
        (d / "policy.json").write_text(json.dumps(policy, indent=1) + "\n", encoding="utf-8")
        files = ["proxy.py"] + (["mitm_addon.py", "leakrules.py", "mkca.py"] if s["tls"] else [])
        for f in files:
            shutil.copyfile(HERE / f, d / f)
        for f in ("egress.jsonl",) + (("mitm.jsonl", "mitmdump.log") if s["tls"] else ()):
            (d / f).touch()
            os.chmod(d / f, 0o666)
        mounts = ["-v", f"{d}:/egress"]
        routes, direct = dict(s["routes"]), list(s["direct"])
        if s["tls"]:
            if not policy.get("intercept"):
                raise RuntimeError(f"egress tls with empty intercept list: {s['policy']}")
            shutil.copyfile(s["identity"], d / "identity.json")
            (d / "mitm").mkdir(exist_ok=True)
            os.chmod(d / "mitm", 0o777)
            mounts += ["-v", f"{host['mitm_venv']}:{host['mitm_venv']}:ro"]
            if not (d / "mitm" / "mitmproxy-ca.pem").exists():
                rc, out = run_once(
                    f"{self.network}-mkca",
                    ["--network", "none", *mounts, host["image"], f"{host['mitm_venv']}/bin/python", "/egress/mkca.py", "/egress/mitm"],
                )
                if rc != 0:
                    raise RuntimeError(f"egress: mkca.py exited {rc}: {out[-300:]}")
            self.ca_cert = d / "mitm" / "mitmproxy-ca-cert.pem"
        cmd = [
            "python3",
            "/egress/proxy.py",
            "--listen",
            f"0.0.0.0:{PROXY_PORT}",
            "--policy",
            "/egress/policy.json",
            "--log",
            "/egress/egress.jsonl",
            "--key-file",
            "/egress/key",
        ]
        cmd += ["--upstream", s["upstream"]] if s["upstream"] else []
        cmd += [x for h, to in routes.items() for x in ("--route", f"{h}={to}")]
        cmd += ["--direct", ",".join(direct)] if direct else []
        if s["tls"]:
            (d / "run.sh").write_text(mitm_script(host["mitm_venv"], s["upstream"], s["mode"], policy, cmd), encoding="utf-8")
            cmd = ["sh", "/egress/run.sh"]
        docker("rm", "-f", self.container, check=False)
        docker(
            "run",
            "-d",
            "--name",
            self.container,
            "--label",
            f"{LABEL}={self.name}",
            "--network",
            "bridge",
            "--restart",
            "unless-stopped",
            *mounts,
            host["image"],
            *cmd,
        )
        docker("network", "connect", "--ip", self.proxy.rsplit(":", 1)[0], self.network, self.container)
        probes = [(PROXY_PORT, f"proxy {self.container}")] + (
            [(MITM_PORT, f"interceptor in {self.container}")] if s["tls"] else []
        )
        for port, what in probes:
            probe = f"import socket; socket.create_connection(('127.0.0.1', {port}), timeout=3)"
            wait_for(
                lambda probe=probe: subprocess.run(
                    ["docker", "exec", self.container, "python3", "-c", probe], capture_output=True, timeout=30
                ).returncode
                == 0,
                what,
            )
        self.spec = {
            "network": self.network,
            "subnet": self.subnet,
            "proxy": self.proxy,
            "container": self.container,
            "image": host["image"],
            "key_file": str(key),
            "policy_version": policy.get("version", ""),
            "mode": s["mode"],
            "upstream": s["upstream"],
            "log": str(d / "egress.jsonl"),
            "tls": s["tls"],
        }
        (d / "egress.json").write_text(json.dumps(self.spec, indent=1) + "\n", encoding="utf-8")
        return self

    def close(self) -> None:
        if self.container:
            docker("rm", "-f", self.container, check=False)
        if self.network:
            left = docker("network", "inspect", "-f", "{{range .Containers}}{{.Name}} {{end}}", self.network, check=False)
            if not left:
                docker("network", "rm", self.network, check=False)
        if self._lock_fd is not None:
            os.close(self._lock_fd)
            self._lock_fd = None


_RUNS: dict[str, Egress] = {}
_LOCK = threading.Lock()


def acquire(run_dir: Path, settings: dict) -> Egress:
    s = normalized(settings)
    key = str(Path(run_dir).resolve())
    with _LOCK:
        egress = _RUNS.get(key)
        if egress is None:
            egress = Egress(Path(key), s)
            try:
                egress.lock()
                egress.up()
            except BaseException:
                if egress._lock_fd is not None:
                    egress.close()
                raise
            _RUNS[key] = egress
        elif egress.settings != s:
            raise ValueError(f"egress settings differ within run: {egress.settings} vs {s}")
        elif not egress.running():
            egress.up()
        return egress


@atexit.register
def close_all() -> None:
    with _LOCK:
        for egress in _RUNS.values():
            try:
                egress.close()
            except Exception:  # noqa: BLE001
                pass
        _RUNS.clear()
