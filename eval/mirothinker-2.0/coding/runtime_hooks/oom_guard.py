"""Container OOM score helper keeping the agent process protected relative to spawned child commands."""

from __future__ import annotations

import json
import os
import time

KEEP = (
    "/opt/raven",
    "/opt/raven-code",
    "/control/",
    "/tmp/.wrapper-",
    "/tmp/.harness-",
    "/tmp/.mt2-",
)
STATE = "/tmp/.rc-oom-guard.json"
SELF = os.getpid()


def cmdline(pid: int) -> str:
    with open(f"/proc/{pid}/cmdline", "rb") as fh:
        return fh.read().replace(b"\0", b" ").decode(errors="replace").strip()


def oom_kills() -> int | None:
    for path in ("/sys/fs/cgroup/memory.events", "/sys/fs/cgroup/memory/memory.oom_control"):
        try:
            with open(path, encoding="utf-8") as fh:
                for line in fh:
                    key, _, value = line.partition(" ")
                    if key == "oom_kill":
                        return int(value)
        except (OSError, ValueError):
            continue
    return None


def main() -> None:
    raised, started, last = set(), time.time(), 0.0
    seen_max: dict[int, int] = {}
    while True:
        protected: dict[int, int] = {}
        for name in os.listdir("/proc"):
            if not name.isdigit():
                continue
            pid = int(name)
            if pid in (1, SELF):
                continue
            try:
                cmd = cmdline(pid)
                if not cmd:
                    continue
                path = f"/proc/{pid}/oom_score_adj"
                if any(k in cmd for k in KEEP):
                    with open(path, encoding="utf-8") as fh:
                        protected[pid] = int(fh.read())
                    seen_max[pid] = max(seen_max.get(pid, protected[pid]), protected[pid])
                    continue
                with open(path, encoding="utf-8") as fh:
                    cur = int(fh.read())
                if cur < 1000:
                    with open(path, "w", encoding="utf-8") as fh:
                        fh.write("1000")
                    raised.add(pid)
            except (OSError, ValueError):
                continue
        now = time.time()
        if now - last >= 10:
            last = now
            row = {
                "started": started,
                "updated": now,
                "raised_total": len(raised),
                "oom_kill": oom_kills(),
                "raven_code_adj": {str(p): a for p, a in protected.items()},
                "raven_code_adj_max": {str(p): a for p, a in seen_max.items()},
            }
            tmp = STATE + ".tmp"
            with open(tmp, "w", encoding="utf-8") as fh:
                json.dump(row, fh)
            os.replace(tmp, STATE)
        time.sleep(0.5)


if __name__ == "__main__":
    main()
