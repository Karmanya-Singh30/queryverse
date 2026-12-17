"""Warm-run benchmark of one query on two connections (before/after an index). Not a cold-cache measurement.

Runs are interleaved B,A,B,A... so slow drift (CPU clocks, other load) hits both sides alike. A speedup ratio is
reported only when the two sides' min..max ranges do not overlap and neither side is noisy; otherwise the verdict says why not.
"""
import math, os, statistics, time
from .engine import get_engine
from .execsql import Rejected, check_limits, guarded

MAX_RUNS, WARMUP, MIN_RUNS_FOR_VERDICT = 50, 2, 5
MAX_TOTAL_S = 20.0  # whole benchmark, warmup included; a run in flight can overshoot by at most its own (budget-clamped) timeout
MIN_EFFECT = 1.10  # median ratio below this is not claimed, even with disjoint ranges
NOISY = 0.5  # (max-min)/median above this on either side: no speedup claim
LABEL = "warm runs, same process, page cache warm: not a cold-cache or production measurement"


def check_runs(runs):
    if isinstance(runs, bool) or not isinstance(runs, int) or not 1 <= runs <= MAX_RUNS:
        raise Rejected(f"runs must be an integer 1..{MAX_RUNS}")
    return runs


def stats(ms: list[float]) -> dict:
    s = sorted(ms)
    med = statistics.median(s)
    q = statistics.quantiles(s, n=4, method="inclusive") if len(s) > 1 else [s[0]] * 3
    return {"runs_ms": ms, "n": len(s), "median_ms": med, "min_ms": s[0], "max_ms": s[-1],
            "spread_ms": s[-1] - s[0], "iqr_ms": q[2] - q[0],
            "mad_ms": statistics.median(abs(x - med) for x in s),
            "stdev_ms": statistics.stdev(s) if len(s) > 1 else 0.0, "spread_over_median": (s[-1] - s[0]) / med if med > 0 else None}


def verdict(b: dict, a: dict) -> dict:
    if min(b["n"], a["n"]) < MIN_RUNS_FOR_VERDICT:
        return {"verdict": "inconclusive", "reason": f"fewer than {MIN_RUNS_FOR_VERDICT} runs per side"}
    noisy = [k for k, s in (("before", b), ("after", a)) if s["median_ms"] <= 0 or s["spread_ms"] / s["median_ms"] > NOISY]
    if noisy:
        return {"verdict": "noisy", "reason": f"spread/median above {NOISY} on: {', '.join(noisy)}; no speedup claimed"}
    if a["max_ms"] < b["min_ms"] or b["max_ms"] < a["min_ms"]:
        faster = "after" if a["max_ms"] < b["min_ms"] else "before"
        r = b["median_ms"] / a["median_ms"] if faster == "after" else a["median_ms"] / b["median_ms"]
        if r < MIN_EFFECT:
            return {"verdict": "inconclusive", "reason": f"ranges disjoint but median ratio {r:.3f} is below {MIN_EFFECT}", "ranges_overlap": False}
        return {"verdict": f"{faster}_faster", "ranges_overlap": False, "median_ratio_faster_over_slower": round(r, 3),
                "basis": "ratio of medians of warm runs; not a confidence interval"}
    return {"verdict": "inconclusive", "reason": "min..max ranges overlap", "ranges_overlap": True}


def _meta(engine) -> dict:
    """Which engine produced the numbers; DuckDB also reports its thread count and says variance is expected."""
    e = get_engine(engine)
    if e.name == "sqlite":
        return {"engine": "sqlite", "engine_version": e.version, "sqlite_version": e.version}
    from .engine_duckdb import THREADS
    return {"engine": e.name, "engine_version": e.version, "threads": THREADS, "cpu_count": os.cpu_count(),
            "variance_note": f"{e.name} runs each query on up to {THREADS} threads, so run-to-run variance is expected; judge by the spread, not one number"}


def _warmup(engine) -> int:
    return WARMUP if get_engine(engine).name == "sqlite" else 1  # one discarded warm-up run on DuckDB


def _once(con, sql, timeout, max_rows, engine=None) -> float:
    with guarded(con, timeout, engine):  # guard setup stays outside the timed section
        t0 = time.perf_counter_ns()
        n = len(con.execute(sql).fetchmany(max_rows + 1))  # drain fully; rankable results fit under the cap
        dt = time.perf_counter_ns() - t0
    if n > max_rows:
        raise Rejected("result exceeds max_rows; not benchmarked")
    return dt / 1e6


def bench(before, after, sql: str, runs: int, timeout=5.0, max_rows=10000,
          sql_after: str | None = None, budget: float = MAX_TOTAL_S, engine=None) -> dict:
    """`sql_after` (default: same SQL) lets the Arena time a rewrite on the `after` side; `budget` can only shorten MAX_TOTAL_S."""
    runs = check_runs(runs)
    timeout, max_rows = check_limits(timeout, max_rows)
    t_end = time.monotonic() + min(MAX_TOTAL_S, max(0.1, budget))
    sides, order, ms = {"before": before, "after": after}, [], {"before": [], "after": []}
    stopped = None
    warm = _warmup(engine)
    for i in range(warm + runs):
        left = t_end - time.monotonic()
        if left < 0.05:
            stopped = "time budget exhausted"
            break
        for name in (("before", "after") if i % 2 == 0 else ("after", "before")):  # alternate pair order: cancels first-vs-second bias
            clamped = t_end - time.monotonic() < timeout
            try:
                t = _once(sides[name], sql if name == "before" or sql_after is None else sql_after, max(0.05, min(timeout, t_end - time.monotonic())), max_rows, engine)
            except Rejected:
                if not clamped:
                    raise  # the caller's own timeout, row cap or statement error
                stopped = "time budget exhausted"
                break
            if i >= warm:
                ms[name].append(t); order.append(name[0].upper())
        if stopped:
            break
    n = min(len(ms["before"]), len(ms["after"]))
    if n == 0:
        return {"label": LABEL, "verdict": "inconclusive", "reason": stopped or "no timed runs", **_meta(engine)}
    b, a = stats(ms["before"][:n]), stats(ms["after"][:n])
    out = {"label": LABEL, **_meta(engine), "runs_requested": runs, "runs_completed": n,
           "warmup_runs": warm, "order": "".join(order), "before": b, "after": a, **verdict(b, a)}
    if stopped or n < runs:
        out["note"] = stopped or "stopped early"
    return out


def bench_one(con, sql: str, runs: int, timeout=5.0, max_rows=10000, budget: float = MAX_TOTAL_S, engine=None) -> dict:
    """Warm-run timing of ONE query on `con` (callers pass a disposable copy): discarded warm-up(s), then `runs` timed runs.
    Reports median/min/max and spread; never a speedup claim (comparing two queries is the Arena's job)."""
    runs = check_runs(runs)
    timeout, max_rows = check_limits(timeout, max_rows)
    t_end, warm, ms, stopped = time.monotonic() + min(MAX_TOTAL_S, max(0.1, budget)), _warmup(engine), [], None
    for i in range(warm + runs):
        if t_end - time.monotonic() < 0.05:
            stopped = "time budget exhausted"
            break
        clamped = t_end - time.monotonic() < timeout
        try:
            t = _once(con, sql, max(0.05, min(timeout, t_end - time.monotonic())), max_rows, engine)
        except Rejected:
            if not clamped:
                raise
            stopped = "time budget exhausted"
            break
        if i >= warm:
            ms.append(t)
    out = {"label": LABEL, **_meta(engine), "runs_requested": runs, "runs_completed": len(ms), "warmup_runs": warm}
    if not ms:
        return {**out, "verdict": "inconclusive", "reason": stopped or "no timed runs"}
    st = stats(ms)
    noisy = st["median_ms"] <= 0 or st["spread_ms"] / st["median_ms"] > NOISY
    out.update(st, noise="noisy" if noisy else "stable",
               note=f"spread/median {'above' if noisy else 'within'} {NOISY}; this is one query's timing, with no speedup claim")
    if stopped:
        out["stopped"] = stopped
    return out
