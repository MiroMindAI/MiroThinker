"""SWE-bench Pro v2.0.0 fresh-container patch replay grader (`ScaleAI/SWE-bench_Pro-os` v2)."""

from __future__ import annotations

import ast
import json
import shlex
import subprocess
import tempfile
import time
import tomllib
import uuid
from pathlib import Path
from typing import Any

from common.stats import bootstrap_ci

SYSCTLS = {"net.ipv6.conf.all.disable_ipv6": "0", "net.ipv6.conf.lo.disable_ipv6": "0"}
APPLY = (
    "git apply --verbose /tmp/model.patch "
    "|| git apply --3way /tmp/model.patch "
    "|| patch --fuzz=3 -p1 -i /tmp/model.patch"
)


def tests_list(raw: Any) -> list[str]:
    if isinstance(raw, list):
        return raw
    try:
        return list(json.loads(raw))
    except (TypeError, ValueError):
        try:
            return list(ast.literal_eval(raw))
        except (ValueError, SyntaxError):
            return []


def _docker(args: list[str], timeout: float = 300.0, check: bool = False) -> subprocess.CompletedProcess:
    proc = subprocess.run(["docker", *args], capture_output=True, text=True, errors="replace", timeout=timeout)
    if check and proc.returncode != 0:
        raise RuntimeError(f"docker {' '.join(args[:2])}: rc={proc.returncode} {proc.stderr.strip()[-800:]}")
    return proc


class DockerBox:
    """Detached container wrapper using script injection so long verifier runs survive Docker proxy idle timeouts."""

    def __init__(self, name: str):
        self.name = name

    @classmethod
    def start(
        cls,
        image: str,
        name: str,
        *,
        command: list[str],
        cpus: float = 1.0,
        memory_mb: int = 4096,
        cpuset: str | None = None,
        network: str = "bridge",
        env: dict[str, str] | None = None,
        sysctls: dict[str, str] | None = None,
    ) -> "DockerBox":
        args = ["run", "-d", "--name", name, "--cpus", str(cpus), "--memory", f"{memory_mb}m", "--network", network]
        if cpuset:
            args += ["--cpuset-cpus", cpuset]
        for k, v in (sysctls or {}).items():
            args += ["--sysctl", f"{k}={v}"]
        for k, v in (env or {}).items():
            args += ["-e", f"{k}={v}"]
        args += [image, *command]
        last: Exception | None = None
        for attempt in range(1, 4):
            _docker(["rm", "-f", name], timeout=120)
            try:
                _docker(args, timeout=900, check=True)
                return cls(name)
            except Exception as exc:  # noqa: BLE001
                last = exc
                time.sleep(5 * attempt)
        _docker(["rm", "-f", name], timeout=120)
        raise RuntimeError(f"docker run {name} failed 3 times: {last}")

    def put(self, host_path: Path, dest: str) -> None:
        _docker(["cp", str(host_path), f"{self.name}:{dest}"], timeout=1800, check=True)

    def get(self, src: str, host_path: Path) -> bool:
        host_path.parent.mkdir(parents=True, exist_ok=True)
        return _docker(["cp", f"{self.name}:{src}", str(host_path)], timeout=1800).returncode == 0

    def read_text(self, src: str) -> str | None:
        with tempfile.TemporaryDirectory(prefix="mt2-read-") as tmp:
            local = Path(tmp) / "f"
            return local.read_text(errors="replace") if self.get(src, local) and local.is_file() else None

    def status(self) -> str:
        p = _docker(["inspect", "-f", "{{.State.Status}}", self.name], timeout=60)
        return p.stdout.strip() if p.returncode == 0 else "gone"

    def run(
        self,
        script: str,
        *,
        timeout_s: float,
        user: str | None = None,
        workdir: str | None = None,
        log_path: str | None = None,
    ) -> tuple[int | None, str]:
        token = uuid.uuid4().hex[:12]
        script_in = f"/tmp/.mt2-{token}.sh"
        wrapper_in = f"/tmp/.mt2-wrapper-{token}.sh"
        log_file = log_path or f"/tmp/.mt2-{token}.log"
        rc_file = f"/tmp/.mt2-{token}.rc"
        cd = f"cd {shlex.quote(workdir)}\n" if workdir else ""
        with tempfile.TemporaryDirectory(prefix="mt2-exec-") as tmp:
            (Path(tmp) / "s").write_text(script, encoding="utf-8")
            (Path(tmp) / "w").write_text(
                f"{cd}timeout -k 20 {int(timeout_s)} bash {script_in} > {log_file} 2>&1\necho $? > {rc_file}\n",
                encoding="utf-8",
            )
            self.put(Path(tmp) / "s", script_in)
            self.put(Path(tmp) / "w", wrapper_in)
        _docker(
            ["exec", "-d", *(["-u", user] if user else []), self.name, "bash", "-c", f"nohup bash {wrapper_in} >/dev/null 2>&1 &"],
            timeout=120,
            check=True,
        )
        deadline, started = time.time() + timeout_s + 120.0, time.time()
        next_status, poll, rc = started + 30.0, 2.0, None
        while time.time() < deadline:
            time.sleep(poll)
            raw = self.read_text(rc_file)
            if raw is not None and raw.strip():
                try:
                    rc = int(raw.split()[0])
                except ValueError:
                    rc = None
                break
            if time.time() >= next_status:
                next_status = time.time() + 30.0
                if self.status() not in ("running", "created"):
                    break
            if time.time() - started > 60:
                poll = min(10.0, poll * 1.5)
        return rc, self.read_text(log_file) or ""

    def remove(self) -> None:
        for _ in range(3):
            try:
                if _docker(["rm", "-f", self.name], timeout=300).returncode == 0:
                    return
            except subprocess.TimeoutExpired:
                pass


def grade_swe_pro_v2_task(
    *,
    task_id: str,
    task_dir_in_release: Path,
    patch_path: Path,
    grade_dir: Path,
    image: str | None = None,
    grader_proxy: str = "",
    grader_network: str = "bridge",
    cpuset: str | None = None,
    no_patch: bool = False,
) -> dict[str, Any]:
    meta = tomllib.loads((task_dir_in_release / "task.toml").read_text(encoding="utf-8"))
    env_meta = meta.get("environment") or {}
    img = image or str(env_meta["docker_image"])
    timeout = float((meta.get("verifier") or {}).get("timeout_sec", 3000))
    cpus = float(env_meta.get("cpus", 1))
    memory_mb = int(env_meta.get("memory_mb", 4096))
    grade_dir.mkdir(parents=True, exist_ok=True)
    env = (
        {k: grader_proxy for k in ("HTTP_PROXY", "HTTPS_PROXY", "http_proxy", "https_proxy")}
        | {k: "localhost,127.0.0.1,::1" for k in ("NO_PROXY", "no_proxy")}
        if grader_proxy
        else {}
    )
    row: dict[str, Any] = {"status": "error", "reward": None, "image": img}
    has_patch = not no_patch and patch_path.is_file() and patch_path.stat().st_size > 0
    t0 = time.time()
    box: DockerBox | None = None
    try:
        cname = f"mt2-v2g-{task_id[9:45]}-{uuid.uuid4().hex[:6]}".lower().replace("_", "-")
        box = DockerBox.start(
            img,
            cname,
            command=["sleep", str(int(timeout + 900))],
            cpus=cpus,
            memory_mb=memory_mb,
            cpuset=cpuset,
            network=grader_network,
            env=env,
            sysctls=SYSCTLS,
        )
        box.put(task_dir_in_release / "tests", "/tests")
        box.run("rm -rf /logs/verifier; mkdir -p /logs/verifier /logs/agent", timeout_s=120, user="0")
        if has_patch:
            box.put(patch_path.resolve(), "/tmp/model.patch")
            rc, out = box.run(f"cd /app 2>/dev/null || cd /testbed; {APPLY}", timeout_s=300, user="0")
            row["apply_rc"] = rc
            (grade_dir / "apply.log").write_text(out, encoding="utf-8")
        rc, log = box.run("bash /tests/test.sh\n", timeout_s=timeout, user="0", log_path="/tmp/verifier.log")
        row["rc"] = rc
        (grade_dir / "verifier.log").write_text(log, encoding="utf-8")
        box.get("/logs/verifier", grade_dir / "verifier")
        txt = (box.read_text("/logs/verifier/reward.txt") or "").strip()
        if txt in ("0", "1"):
            row.update(status="ok", reward=int(txt))
        else:
            row.update(status="verifier_timeout" if rc is None else "no_reward", reward_txt=txt or None)
        try:
            want_cfg = json.loads((task_dir_in_release / "tests" / "config.json").read_text(encoding="utf-8"))
            res = json.loads((grade_dir / "verifier" / "output.json").read_text(encoding="utf-8"))
            passed = {t["name"] for t in res.get("tests", []) if t.get("status") == "PASSED"}
            for k in ("fail_to_pass", "pass_to_pass"):
                want = tests_list(want_cfg.get(k, []))
                row[f"{k}_total"], row[f"{k}_passed"] = len(want), sum(1 for t in want if t in passed)
        except (OSError, ValueError, KeyError, TypeError):
            pass
    except Exception as exc:  # noqa: BLE001
        row["error"] = f"{type(exc).__name__}: {str(exc)[:500]}"
    finally:
        if box is not None:
            box.remove()
    ok = row.get("status") == "ok" and row.get("reward") is not None
    return {
        "task_id": task_id,
        "graded_ok": ok,
        "score": float(row["reward"]) if ok else None,
        "resolved": bool(row.get("reward")) if ok else None,
        "grader": row,
        "grade_sec": round(time.time() - t0, 1),
    }


def aggregate_swe_pro_v2(grades: list[dict[str, Any]], planned: int) -> dict[str, Any]:
    valid = [g for g in grades if g.get("graded_ok") and g.get("score") is not None]
    scores = [float(g["score"]) for g in valid]
    resolved = int(sum(scores))
    return {
        "planned_tasks": planned,
        "graded_tasks": len(valid),
        "resolved": resolved,
        "mean_score": (sum(scores) / len(scores) * 100.0) if scores else None,
        "bootstrap_95ci": bootstrap_ci(scores) if scores and len(scores) == planned else None,
    }
