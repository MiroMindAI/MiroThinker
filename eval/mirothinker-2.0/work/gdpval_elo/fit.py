"""Bradley-Terry maximum-likelihood Elo fit for pairwise GDPval verdicts with anchor calibration."""

from __future__ import annotations

import math
import random
from collections import defaultdict

ELO_PER_LOGIT = 400 / math.log(10)     # 173.72: P(i beats j) = 1 / (1 + 10 ** (-(E_i - E_j) / 400))
PRIOR_SIGMA_ON_SEPARATION = 10.0
Z95 = 1.959963984540054


class CalibrationError(ValueError):
    pass


def sigmoid(x: float) -> float:
    if x >= 0:
        return 1.0 / (1.0 + math.exp(-x))
    z = math.exp(x)
    return z / (1.0 + z)


def task_pair_counts(records) -> dict[str, dict[tuple[str, str], list[float]]]:
    """records: dicts with task, a, b, score_a (1 win, 0.5 tie, 0 loss for a). Returns per task
    {(i, j): [score of i, comparisons]} with i < j, so a bootstrap can resample whole tasks."""
    out: dict[str, dict[tuple[str, str], list[float]]] = defaultdict(lambda: defaultdict(lambda: [0.0, 0]))
    for r in records:
        a, b, s = r["a"], r["b"], float(r["score_a"])
        if a == b:
            raise ValueError(f"self comparison in {r}")
        if s not in (0.0, 0.5, 1.0):
            raise ValueError(f"score_a must be 0, 0.5 or 1, got {s}")
        if a < b:
            cell = out[r["task"]][(a, b)]
            cell[0] += s
        else:
            cell = out[r["task"]][(b, a)]
            cell[0] += 1.0 - s
        cell[1] += 1
    return out


def merge_counts(per_task, tasks) -> dict[tuple[str, str], list[float]]:
    total: dict[tuple[str, str], list[float]] = defaultdict(lambda: [0.0, 0])
    for t in tasks:
        for pair, (w, n) in per_task.get(t, {}).items():
            total[pair][0] += w
            total[pair][1] += n
    return total


def connected(entities, counts) -> bool:
    adj = defaultdict(set)
    for (i, j), (_, n) in counts.items():
        if n:
            adj[i].add(j)
            adj[j].add(i)
    seen, stack = {entities[0]}, [entities[0]]
    while stack:
        for nxt in adj[stack.pop()]:
            if nxt not in seen:
                seen.add(nxt)
                stack.append(nxt)
    return seen == set(entities)


# ------------------------------------------------------------------------------------------- linear algebra
def solve(matrix: list[list[float]], rhs: list[float]) -> list[float]:
    """Gaussian elimination with partial pivoting (small, positive definite systems)."""
    n = len(rhs)
    m = [row[:] + [rhs[k]] for k, row in enumerate(matrix)]
    for col in range(n):
        piv = max(range(col, n), key=lambda r: abs(m[r][col]))
        if abs(m[piv][col]) < 1e-300:
            raise ValueError("singular matrix in Bradley-Terry fit")
        m[col], m[piv] = m[piv], m[col]
        for r in range(col + 1, n):
            f = m[r][col] / m[col][col]
            if f:
                for c in range(col, n + 1):
                    m[r][c] -= f * m[col][c]
    x = [0.0] * n
    for r in range(n - 1, -1, -1):
        x[r] = (m[r][n] - sum(m[r][c] * x[c] for c in range(r + 1, n))) / m[r][r]
    return x


def inverse(matrix: list[list[float]]) -> list[list[float]]:
    n = len(matrix)
    cols = [solve(matrix, [1.0 if r == c else 0.0 for r in range(n)]) for c in range(n)]
    return [[cols[c][r] for c in range(n)] for r in range(n)]


def matmul(a, b):
    return [[sum(a[i][k] * b[k][j] for k in range(len(b))) for j in range(len(b[0]))] for i in range(len(a))]


# ------------------------------------------------------------------------------------------- fit
class Separated(ValueError):
    """The MLE does not exist (an entry, or a group of entries, won or lost every comparison)."""


def _information(counts, beta, index, prior_inv_var: float = 0.0) -> list[list[float]]:
    n = len(index)
    hess = [[(prior_inv_var if r == c else 0.0) for c in range(n)] for r in range(n)]
    for (i, j), (_, cnt) in counts.items():
        if not cnt:
            continue
        p = sigmoid(beta[i] - beta[j])
        h = cnt * p * (1 - p)
        if i in index:
            hess[index[i]][index[i]] += h
        if j in index:
            hess[index[j]][index[j]] += h
        if i in index and j in index:
            hess[index[i]][index[j]] -= h
            hess[index[j]][index[i]] -= h
    return hess


def fit_bt(counts, entities: list[str], ref: str, prior_sigma: float | None = None,
           max_iter: int = 300, tol: float = 1e-10) -> dict[str, float]:
    """Maximum likelihood utilities with beta[ref] = 0 (Newton with backtracking). prior_sigma puts a N(0, s^2) prior
    on every utility, the reference's included (symmetric: no entry is favoured by being the reference), and shifts
    the result so that beta[ref] = 0; without it, a separated data set raises Separated."""
    if ref not in entities:
        raise ValueError(f"reference entry {ref!r} is not in the pool")
    if not connected(entities, counts):
        raise ValueError("comparison graph is not connected; some entries were never compared to the rest")
    free = list(entities) if prior_sigma else [e for e in entities if e != ref]
    index = {e: k for k, e in enumerate(free)}
    beta = {e: 0.0 for e in entities}
    inv_var = 1.0 / prior_sigma ** 2 if prior_sigma else 0.0

    def loglik(b):
        total = -0.5 * inv_var * sum(b[e] ** 2 for e in free)
        for (i, j), (w, n) in counts.items():
            d = b[i] - b[j]
            total += w * math.log(max(sigmoid(d), 1e-300)) + (n - w) * math.log(max(sigmoid(-d), 1e-300))
        return total

    current = loglik(beta)
    converged = False
    for _ in range(max_iter):
        grad = [-inv_var * beta[e] for e in free]
        for (i, j), (w, n) in counts.items():
            if not n:
                continue
            g = w - n * sigmoid(beta[i] - beta[j])
            if i in index:
                grad[index[i]] += g
            if j in index:
                grad[index[j]] -= g
        try:
            step = solve(_information(counts, beta, index, inv_var), grad)
        except ValueError as exc:
            raise Separated(str(exc)) from exc
        scale, accepted = 1.0, None
        while scale >= 1e-8:
            trial = dict(beta)
            for e in free:
                trial[e] = beta[e] + scale * step[index[e]]
            value = loglik(trial)
            if value >= current - 1e-12:
                accepted = (trial, value)
                break
            scale /= 2
        if accepted is None:
            converged = True
            break
        moved = max((abs(scale * s) for s in step), default=0.0)
        beta, current = accepted
        if max(abs(v) for v in beta.values()) > 40:
            raise Separated("utilities diverge: the data are separated")
        if moved < tol:
            converged = True
            break
    if not converged and not prior_sigma:
        raise Separated("Bradley-Terry fit did not converge")
    shift = beta[ref]
    return {e: b - shift for e, b in beta.items()}


def fit_mle(counts, entities, ref) -> tuple[dict[str, float], bool]:
    """(beta, regularized): the plain MLE, or the N(0, 10^2)-prior fit when the MLE does not exist."""
    try:
        return fit_bt(counts, entities, ref), False
    except Separated:
        return fit_bt(counts, entities, ref, prior_sigma=PRIOR_SIGMA_ON_SEPARATION), True


def sandwich_cov(records, beta: dict[str, float], entities: list[str], ref: str,
                 cluster: str = "comparison") -> dict[tuple[str, str], float]:
    """Robust covariance H^-1 J H^-1 of the utilities (ref fixed at 0). J sums the outer products of the score of
    each cluster: one comparison (as AA), or one task. A small-sample factor G/(G-1) is applied."""
    free = [e for e in entities if e != ref]
    index = {e: k for k, e in enumerate(free)}
    counts = merge_counts(task_pair_counts(records), {r["task"] for r in records})
    hess = _information(counts, beta, index)
    groups: dict = defaultdict(lambda: [0.0] * len(free))
    for k, r in enumerate(records):
        g = float(r["score_a"]) - sigmoid(beta[r["a"]] - beta[r["b"]])
        key = k if cluster == "comparison" else r["task"]
        if r["a"] in index:
            groups[key][index[r["a"]]] += g
        if r["b"] in index:
            groups[key][index[r["b"]]] -= g
    n = len(free)
    meat = [[0.0] * n for _ in range(n)]
    for g in groups.values():
        for i in range(n):
            if g[i]:
                for j in range(n):
                    meat[i][j] += g[i] * g[j]
    k = len(groups)
    factor = k / (k - 1) if k > 1 else 1.0
    bread = inverse(hess)
    cov_free = matmul(matmul(bread, meat), bread)
    cov = defaultdict(float)
    for a in free:
        for b in free:
            cov[(a, b)] = factor * cov_free[index[a]][index[b]]
    return cov


# ------------------------------------------------------------------------------------------- calibration
class Mapping:
    """beta -> Elo through anchors. mode: "two_point", "piecewise" (>= 3 anchors) or "pin:<label>"."""

    def __init__(self, beta: dict[str, float], official: dict[str, float], mode: str):
        self.beta, self.official, self.mode = beta, official, mode
        if mode.startswith("pin:"):
            a = mode[4:]
            if a not in official:
                raise CalibrationError(f"{a} is not an anchor")
            self.nodes = [(beta[a], official[a], a)]
            return
        nodes = sorted((official[k], beta[k], k) for k in official)
        self.nodes = [(b, e, k) for e, b, k in nodes]
        if len(self.nodes) < 2:
            raise CalibrationError("anchor calibration needs two anchors (use a pin mapping for one)")
        for (b1, e1, k1), (b2, e2, k2) in zip(self.nodes, self.nodes[1:]):
            if not b2 > b1:
                raise CalibrationError(f"anchors out of official order under our judge: {k2} (official {e2}) has "
                                       f"utility {b2:.3f} <= {k1} (official {e1}) {b1:.3f}")

    def segment(self, x: float):
        nodes = self.nodes
        if x <= nodes[0][0]:
            return nodes[0], nodes[1]
        if x >= nodes[-1][0]:
            return nodes[-2], nodes[-1]
        k = next(i for i in range(1, len(nodes)) if x <= nodes[i][0])
        return nodes[k - 1], nodes[k]

    def elo(self, label: str, official: dict[str, float] | None = None) -> float:
        off = official or self.official
        x = self.beta[label]
        if self.mode.startswith("pin:"):
            b, _, a = self.nodes[0]
            return off[a] + ELO_PER_LOGIT * (x - b)
        (b1, _, k1), (b2, _, k2) = self.segment(x)
        return off[k1] + (x - b1) * (off[k2] - off[k1]) / (b2 - b1)

    def gradient(self, label: str) -> tuple[dict[str, float], dict[str, float]]:
        """(d Elo / d beta, d Elo / d official) for the delta method."""
        x = self.beta[label]
        gb, ge = defaultdict(float), defaultdict(float)
        if self.mode.startswith("pin:"):
            b, _, a = self.nodes[0]
            gb[label] += ELO_PER_LOGIT
            gb[a] -= ELO_PER_LOGIT
            ge[a] += 1.0
            return gb, ge
        (b1, e1, k1), (b2, e2, k2) = self.segment(x)
        s, t = (e2 - e1) / (b2 - b1), (x - b1) / (b2 - b1)
        gb[label] += s
        gb[k1] += -s * (1 - t)
        gb[k2] += -s * t
        ge[k1] += 1 - t
        ge[k2] += t
        return gb, ge

    def extrapolated(self, label: str) -> bool:
        if self.mode.startswith("pin:"):
            return False
        x = self.beta[label]
        return x < self.nodes[0][0] - 1e-12 or x > self.nodes[-1][0] + 1e-12

    def slopes(self) -> list[float]:
        if self.mode.startswith("pin:"):
            return [ELO_PER_LOGIT]
        return [(e2 - e1) / (b2 - b1) for (b1, e1, _), (b2, e2, _) in zip(self.nodes, self.nodes[1:])]


def headline_mode(official: dict[str, float]) -> str:
    if len(official) == 1:
        return "pin:" + next(iter(official))
    return "two_point" if len(official) == 2 else "piecewise"


def delta_ci(mapping: Mapping, label: str, cov: dict, official_sd: dict[str, float]) -> tuple[float, list[float]]:
    gb, ge = mapping.gradient(label)
    var = sum(gb[i] * gb[j] * cov.get((i, j), 0.0) for i in gb for j in gb)
    var += sum((ge[a] * official_sd.get(a, 0.0)) ** 2 for a in ge)
    se = math.sqrt(max(var, 0.0))
    e = mapping.elo(label)
    return se, [e - Z95 * se, e + Z95 * se]


def percentile(values: list[float], q: float) -> float:
    s = sorted(values)
    if not s:
        return float("nan")
    k = (len(s) - 1) * q
    lo, hi = math.floor(k), math.ceil(k)
    return s[lo] + (s[hi] - s[lo]) * (k - lo)


def wilson(k: int, n: int) -> list[float] | None:
    if not n:
        return None
    p = k / n
    d = 1 + Z95 ** 2 / n
    centre = (p + Z95 ** 2 / (2 * n)) / d
    half = Z95 * math.sqrt(p * (1 - p) / n + Z95 ** 2 / (4 * n * n)) / d
    return [centre - half, centre + half]


def fit_pool(records, entities: list[str], official: dict[str, float], official_sd: dict[str, float] | None = None,
             bootstrap: int = 1000, seed: int = 20261120) -> dict:
    """Fit, calibrate (headline + one pin per anchor), sandwich and bootstrap intervals. ``official`` maps anchor
    label -> official AA Elo; ``official_sd`` the standard deviation of that rating (published ci95 / 1.96)."""
    if not official:
        raise CalibrationError("no anchor with an official rating in the fit")
    sds = dict(official_sd or {})
    ref = sorted(official, key=lambda k: official[k])[0]
    per_task = task_pair_counts(records)
    tasks = sorted(per_task)
    counts = merge_counts(per_task, tasks)
    beta, regularized = fit_mle(counts, entities, ref)
    mode = headline_mode(official)
    pins = [f"pin:{a}" for a in sorted(official, key=lambda k: official[k])]
    calibration_error = None
    try:
        head = Mapping(beta, official, mode)
    except CalibrationError as exc:
        head, calibration_error = None, str(exc)
    pin_maps = {p: Mapping(beta, official, p) for p in pins}
    cov = {"comparison": sandwich_cov(records, beta, entities, ref, "comparison"),
           "task": sandwich_cov(records, beta, entities, ref, "task")}

    wins = defaultdict(lambda: {"win": 0, "tie": 0, "loss": 0, "n": 0})
    for r in records:
        s = float(r["score_a"])
        for me, mine in ((r["a"], s), (r["b"], 1.0 - s)):
            cell = wins[me]
            cell["n"] += 1
            cell["tie" if mine == 0.5 else "win" if mine > 0.5 else "loss"] += 1

    rng = random.Random(seed)
    modes = list(dict.fromkeys([mode] + pins))       # one anchor: the headline is that anchor's pin
    draws = {m: defaultdict(list) for m in modes}
    skipped = dropped = reg_draws = 0
    for _ in range(bootstrap):
        sample = [tasks[rng.randrange(len(tasks))] for _ in tasks]
        off_b = {k: v + (rng.gauss(0.0, sds[k]) if sds.get(k) else 0.0) for k, v in official.items()}
        c = merge_counts(per_task, sample)
        try:
            b, reg = fit_mle(c, entities, ref)
        except ValueError:
            dropped += 1          # a resample that disconnects the graph
            continue
        reg_draws += reg
        for m in modes:
            try:
                mp = Mapping(b, off_b, m)
            except CalibrationError:
                skipped += m == mode
                continue
            for e in entities:
                draws[m][e].append(mp.elo(e, off_b))

    rows = {}
    for e in entities:
        row = {"beta": beta[e], **wins[e], "anchor": e in official}
        if head:
            row["elo"] = head.elo(e)
            row["extrapolated"] = head.extrapolated(e) and e not in official
            row["ci95"] = ([percentile(draws[mode][e], 0.025), percentile(draws[mode][e], 0.975)]
                           if draws[mode][e] else None)
            row["se_sandwich"], row["ci95_sandwich"] = delta_ci(head, e, cov["comparison"], sds)
            row["se_sandwich_task"], row["ci95_sandwich_task"] = delta_ci(head, e, cov["task"], sds)
        row["pins"] = {}
        for p, mp in pin_maps.items():
            se, ci = delta_ci(mp, e, cov["comparison"], sds)
            row["pins"][p[4:]] = {"elo": mp.elo(e), "ci95": [percentile(draws[p][e], 0.025),
                                                              percentile(draws[p][e], 0.975)] if draws[p][e] else None,
                                  "ci95_sandwich": ci}
        if e in official:
            row["official"] = official[e]
            if e in sds:
                row["official_sd"] = sds[e]
        rows[e] = row
    validation = {}
    for a in official:
        for p, mp in pin_maps.items():
            if p[4:] != a:
                validation.setdefault(a, {})[p[4:]] = {"predicted": mp.elo(a), "official": official[a],
                                                       "residual": mp.elo(a) - official[a]}
    pairs = {f"{i} vs {j}": {"score_first": w, "n": n, "rate_first": w / n if n else None}
             for (i, j), (w, n) in sorted(counts.items())}
    return {"entities": rows, "reference_entry": ref, "regularized": regularized,
            "calibration": {"mode": mode, "error": calibration_error,
                            "anchors": {k: official[k] for k in sorted(official, key=lambda k: official[k])},
                            "slopes_elo_per_logit": head.slopes() if head else None,
                            "slope_vs_standard": [s / ELO_PER_LOGIT for s in head.slopes()] if head else None},
            "pin_validation": validation,
            "bootstrap": {"requested": bootstrap, "used": bootstrap - dropped, "dropped_disconnected": dropped,
                          "skipped_anchor_order": skipped, "regularized_draws": reg_draws},
            "tasks": len(tasks), "comparisons": len(records), "pairs": pairs, "official_sd": sds}
