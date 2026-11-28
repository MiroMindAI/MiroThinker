#!/usr/bin/env python3
"""SWE-bench Verified instance grader wrapping the official `swebench` evaluation harness."""

from __future__ import annotations

import argparse
import json
import os
import shutil
import signal
import sys
import threading
import time
import traceback
from pathlib import Path
from typing import Any

EVALUATOR = "swebench==5.0.2 run_evaluation.run_instance + grading.get_eval_report"

CONDA = "/opt/miniconda3"
PACKAGES: dict[str, list[str]] = {
    "astropy/astropy": ["astropy"],
    "django/django": ["django"],
    "matplotlib/matplotlib": ["matplotlib"],
    "mwaskom/seaborn": ["seaborn"],
    "pallets/flask": ["flask"],
    "psf/requests": ["requests"],
    "pydata/xarray": ["xarray"],
    "pylint-dev/pylint": ["pylint"],
    "pytest-dev/pytest": ["_pytest", "pytest"],
    "scikit-learn/scikit-learn": ["sklearn"],
    "sphinx-doc/sphinx": ["sphinx"],
    "sympy/sympy": ["sympy"],
}


def scrub_script(packages: list[str], root: str = "/") -> str:
    """Remove duplicate source copies of the project under test from conda cache / non-testbed site-packages."""
    r = root.rstrip("/")
    conda, own = f"{r}{CONDA}", f"{r}{CONDA}/envs/testbed/lib/python*/site-packages"
    names = " -o ".join(f"-name {name}" for name in packages)
    return f"""tb={conda}/envs/testbed/bin/python
works() {{
  (cd {r}/testbed && "$tb" -c "import {', '.join(packages)}" >/dev/null 2>&1) && printf import,
  "$tb" -m pytest --version >/dev/null 2>&1 && printf pytest
}}
before=$(works)
n=$(ls -A {conda}/pkgs 2>/dev/null | wc -l); rm -rf {conda}/pkgs/* {conda}/pkgs/.[!.]*
left=$(ls -A {conda}/pkgs 2>/dev/null | wc -l); echo "SCRUB_REMOVED=$n SCRUB_LEFT=$left"
[ "$left" = 0 ] || exit 1
copies() {{
  find {r or "/"} -xdev \\( -path {r}/proc -o -path {r}/sys -o -path {r}/testbed \\) -prune \\
      -o -type d \\( {names} \\) -path '*-packages/*' -print 2>/dev/null | while read -r d; do
    [ -f "$d/__init__.py" ] || [ -f "$d/__init__.pyc" ] || continue
    case "${{d%/*}}" in
      */site-packages|*/dist-packages|*.egg) case "$d" in {own}/*) continue ;; esac ;;
      */_vendor|*/vendored|*/vendor) ;;
      *) continue ;;
    esac
    [ -w "$d" ] && echo "$d"
  done
}}
hidden=0
for d in $(copies); do
  py=$(echo "$d" | sed -nE 's#^(.*)/lib/(python[0-9]+\\.[0-9]+)/(site|dist)-packages/.*#\\1/bin/\\2#p')
  case "$d" in {r}/usr/lib/python3/dist-packages/*) py={r}/usr/bin/python3 ;; esac
  if [ -n "$py" ] && [ -x "$py" ]; then
    if "$py" -c "import sys; sys.exit(sys.version_info[0] < 3)"; then b=-b; else b=; fi
    "$py" -m compileall -q $b "$d" >/dev/null || exit 3
    find "$d" -name "*.py" -delete; find "$d" -name __pycache__ -prune -exec rm -rf {{}} +
  else
    rm -rf "$d"
  fi
  hidden=$((hidden+1))
done
src=$(for d in $(copies); do find "$d" -name "*.py"; done | wc -l)
echo "SCRUB_HIDDEN=$hidden SCRUB_SOURCES_LEFT=$src"
[ "$src" = 0 ] || exit 4
after=$(works)
echo "SCRUB_TESTBED_BEFORE=$before AFTER=$after"
[ "$after" = "$before" ] || exit 2
"""


class Shims:
    def __init__(self, proxy: str, deadline: float, pip_proxy: str = "", cpuset: str = "", allow_pull: bool = False):
        import docker.models.containers as dc
        import docker.models.images as di

        self.applied = ([] if allow_pull else ["no_pull"]) + ["no_sys_admin", "cpu_shares", "reap"]
        self.containers: list = []
        env = {}
        if proxy:
            env = {k: proxy for k in ("HTTP_PROXY", "HTTPS_PROXY", "http_proxy", "https_proxy")}
            env |= {k: "localhost,127.0.0.1,::1" for k in ("NO_PROXY", "no_proxy")}
            self.applied.append("proxy")
        if pip_proxy:
            env["PIP_PROXY"] = pip_proxy
            self.applied.append("pip_proxy")
        if cpuset:
            self.applied.append("cpuset")

        def pull(_self, repository, *a, **kw):
            raise RuntimeError(f"pull of {repository} refused: the pinned image is loaded locally")

        orig_create = dc.ContainerCollection.create
        shims = self

        def create(_self, image=None, *a, **kw):
            if kw.get("cap_add"):
                kw["cap_add"] = [c for c in kw["cap_add"] if c != "SYS_ADMIN"] or None
            kw.setdefault("cpu_shares", 2048)
            if cpuset:
                kw["cpuset_cpus"] = cpuset
            if env:
                e = kw.get("environment") or {}
                if isinstance(e, list):
                    e = dict(x.split("=", 1) for x in e)
                kw["environment"] = {**env, **e}
            c = orig_create(_self, image, *a, **kw)
            shims.containers.append(c)
            return c

        if not allow_pull:
            di.ImageCollection.pull = pull
        dc.ContainerCollection.create = create
        self.applied.append("deadline")
        threading.Thread(target=self._deadline, args=(deadline,), daemon=True).start()

    def _deadline(self, sec: float) -> None:
        time.sleep(sec)
        for c in list(self.containers):
            try:
                c.kill()
            except Exception:  # noqa: BLE001
                pass

    def reap(self, wait: float = 120.0) -> int:
        from docker.errors import APIError, NotFound

        def gone(c) -> bool:
            try:
                c.reload()
            except NotFound:
                return True
            except APIError:
                pass
            return False

        left = [c for c in self.containers if not gone(c)]
        for c in left:
            end = time.time() + wait
            while not gone(c) and time.time() < end:
                time.sleep(1)
            if not gone(c):
                try:
                    c.remove(force=True)
                except Exception:  # noqa: BLE001
                    pass
        return len(left)


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--instance", type=Path, required=True, help="Dataset row JSON file")
    ap.add_argument("--patch", type=Path, required=True, help="Model git diff file")
    ap.add_argument("--work", type=Path, required=True, help="Scratch directory for swebench logs")
    ap.add_argument("--out", type=Path, required=True, help="Output directory where harness artifacts are copied")
    ap.add_argument("--timeout", type=float, default=1800.0)
    ap.add_argument("--proxy", default="")
    ap.add_argument("--pip-proxy", default="")
    ap.add_argument("--cpuset", default="")
    ap.add_argument("--run-id", default="verified")
    ap.add_argument("--image", default="")
    ap.add_argument("--allow-pull", action="store_true", help="Allow pulling the official image if not cached locally")
    ap.add_argument("--no-patch", action="store_true")
    a = ap.parse_args(argv)
    for k in ("instance", "patch", "work", "out"):
        setattr(a, k, getattr(a, k).resolve())
    signal.signal(signal.SIGTERM, lambda *_: sys.exit(143))
    row: dict[str, Any] = {"evaluator": EVALUATOR, "reward": None, "status": "error"}
    shims = None
    try:
        import swebench
        from swebench.harness.constants import APPLY_PATCH_FAIL, LOG_INSTANCE, LOG_TEST_OUTPUT, TESTS_TIMEOUT
        from swebench.harness.infra_failure import TIER_ENVIRONMENT, classify_logs
        from swebench.harness.run_evaluation import _docker_client, run_instance
        from swebench.harness.utils import make_test_spec

        row["swebench"] = swebench.__version__
        instance = json.loads(a.instance.read_text(encoding="utf-8"))
        iid = instance["instance_id"]
        if a.image:
            row["image"] = {"upstream": instance.get("image"), "local": a.image}
            instance = {**instance, "image": a.image}
        patch = a.patch.read_bytes().decode(errors="surrogateescape") if a.patch.is_file() else ""
        row["patch_bytes"] = len(patch.encode(errors="surrogateescape"))
        if patch == "" and not a.no_patch:
            row.update(status="ok", reward=0, official_verdict=False, empty_patch=True)
            return 0
        row["skip_patch"] = a.no_patch
        shims = Shims(a.proxy, a.timeout + 600, a.pip_proxy, a.cpuset, allow_pull=a.allow_pull)
        if any("\udc80" <= ch <= "\udcff" for ch in patch):
            orig_write_text = Path.write_text

            def write_text(self, data, encoding=None, errors=None, newline=None):
                return orig_write_text(self, data, encoding, errors or "surrogateescape", newline)

            Path.write_text = write_text  # type: ignore[method-assign]
            shims.applied.append("patch_bytes")
        row["shims"] = shims.applied
        a.work.mkdir(parents=True, exist_ok=True)
        prev_cwd = Path.cwd()
        os.chdir(a.work)
        try:
            pred = {"instance_id": iid, "model_name_or_path": "mirothinker2", "model_patch": patch}
            t0 = time.time()
            out = run_instance(
                make_test_spec(instance),
                pred,
                _docker_client(),
                a.run_id,
                timeout=int(a.timeout),
                skip_patch=a.no_patch,
            )
            row["harness_sec"] = round(time.time() - t0, 1)
        finally:
            os.chdir(prev_cwd)
        log_dir = a.work / "logs/run_evaluation" / a.run_id / "mirothinker2" / iid
        if log_dir.is_dir():
            shutil.copytree(log_dir, a.out, dirs_exist_ok=True)
        inst_log = (log_dir / LOG_INSTANCE).read_text(errors="replace") if (log_dir / LOG_INSTANCE).is_file() else ""
        if out is not None:
            rep = out[1][iid]
            verdict = bool(rep.get("resolved"))
            ts = rep.get("tests_status") or {}
            for k in ("FAIL_TO_PASS", "PASS_TO_PASS"):
                s = ts.get(k) or {}
                row[f"{k.lower()}_passed"] = len(s.get("success") or [])
                row[f"{k.lower()}_total"] = len(s.get("success") or []) + len(s.get("failure") or [])
                row[f"{k.lower()}_failed"] = (s.get("failure") or [])[:20]
            row.update(
                status="ok",
                reward=int(verdict),
                official_verdict=verdict,
                patch_applied=rep.get("patch_successfully_applied"),
            )
        elif APPLY_PATCH_FAIL in inst_log:
            row.update(status="ok", reward=0, official_verdict=False, patch_applied=False)
        elif "Test timed out" in inst_log or TESTS_TIMEOUT in inst_log:
            row.update(status="ok", reward=0, official_verdict=False, tests_timed_out=True)
        else:
            row["error"] = "harness returned no report; see run_instance.log"
        inst_for_cls = log_dir / LOG_INSTANCE
        if f"Result for {iid}:" in inst_log:
            inst_for_cls = a.work / "instance_until_verdict.log"
            head = inst_log[: inst_log.index(f"Result for {iid}:")]
            inst_for_cls.write_text(head + inst_log[len(head) :].split("\n", 1)[0] + "\n", encoding="utf-8")
            row["classified_until_verdict"] = True
        cls = classify_logs(log_dir / LOG_TEST_OUTPUT, inst_for_cls)
        if cls:
            row["infra_classification"] = {"reason": cls[0], "tier": cls[1]}
            if cls[1] == TIER_ENVIRONMENT and row["reward"] == 0:
                row.update(status="verifier_infra", reward=None)
    except Exception as exc:  # noqa: BLE001
        row["error"] = f"{type(exc).__name__}: {exc}"
        row["traceback"] = traceback.format_exc()[-2000:]
    finally:
        if shims is not None:
            row["containers_left"] = shims.reap()
        shutil.rmtree(a.work, ignore_errors=True)
        sys.stdout.flush()
        print(json.dumps(row, ensure_ascii=False), flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
