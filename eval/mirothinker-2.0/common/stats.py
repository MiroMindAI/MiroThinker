"""Hashing, redaction, and bootstrap/paired statistical utilities."""

from __future__ import annotations

import hashlib
import math
import random
from pathlib import Path
from typing import Any

BOOTSTRAP_SEED = 20261021
PAIRED_SEED = 20261029
SECRET_KEYS = ("api_key", "access_key", "token", "secret", "password")


def safe_name(value: str) -> str:
    keep = "".join(c if c.isalnum() or c in "-_." else "-" for c in value.strip())
    return keep.strip("-.") or "unnamed"


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with Path(path).open("rb") as f:
        for chunk in iter(lambda: f.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


def sha256_text(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def redact(data: Any) -> Any:
    """Recursively replace secret-looking values before writing run manifests to disk."""
    if isinstance(data, dict):
        return {
            k: (
                "<set>"
                if any(s in k.lower() for s in SECRET_KEYS) and v and not k.endswith(("_env", "_file"))
                else redact(v)
            )
            for k, v in data.items()
        }
    if isinstance(data, list):
        return [redact(v) for v in data]
    return data


def mean(values: list[float]) -> float | None:
    return sum(values) / len(values) if values else None


def stdev(values: list[float]) -> float | None:
    if len(values) < 2:
        return None
    m = sum(values) / len(values)
    return math.sqrt(sum((v - m) ** 2 for v in values) / (len(values) - 1))


def pass_at_k(n: int, c: int, k: int) -> float:
    """Unbiased pass@k estimator from n attempts with c successes (Chen et al. 2021)."""
    if n - c < k:
        return 1.0
    return 1.0 - math.comb(n - c, k) / math.comb(n, k)


def bootstrap_ci(scores: list[float], rounds: int = 2000, seed: int = BOOTSTRAP_SEED) -> list[float]:
    rng = random.Random(seed)
    means = sorted(sum(rng.choices(scores, k=len(scores))) / len(scores) for _ in range(rounds))
    return [means[int(rounds * 0.025)], means[int(rounds * 0.975) - 1]]


def paired_bootstrap_ci(diffs: list[float], rounds: int = 10000, seed: int = PAIRED_SEED) -> list[float] | None:
    if not diffs:
        return None
    rng = random.Random(seed)
    n = len(diffs)
    means = sorted(sum(diffs[rng.randrange(n)] for _ in range(n)) / n for _ in range(rounds))
    return [means[int(rounds * 0.025)], means[int(rounds * 0.975) - 1]]


def sign_flip_p(diffs: list[float], rounds: int = 20000, seed: int = PAIRED_SEED) -> float | None:
    """Two-sided paired permutation test of mean difference 0 (exact up to 16 non-zero differences)."""
    nonzero = [d for d in diffs if d != 0]
    if not diffs:
        return None
    if not nonzero:
        return 1.0
    observed = abs(sum(nonzero))
    n = len(nonzero)
    if n <= 16:
        hits = sum(
            1
            for mask in range(2**n)
            if abs(sum(d if mask >> i & 1 else -d for i, d in enumerate(nonzero))) >= observed - 1e-12
        )
        return hits / 2**n
    rng = random.Random(seed)
    hits = sum(
        1
        for _ in range(rounds)
        if abs(sum(d if rng.random() < 0.5 else -d for d in nonzero)) >= observed - 1e-12
    )
    return (hits + 1) / (rounds + 1)


def mcnemar_exact(b: int, c: int) -> float:
    """Two-sided exact McNemar test on discordant binary pairs."""
    n = b + c
    if n == 0:
        return 1.0
    tail = sum(math.comb(n, i) for i in range(min(b, c) + 1)) / 2**n
    return min(1.0, 2 * tail)
