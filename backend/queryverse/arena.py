"""Optimisation Arena: run the original query and up to 8 alternatives on ONE disposable copy of the database
(plus a second copy with one optional candidate index), compare results, diff plans, benchmark, rank.

Wording rule: a result is only ever "same on this data" (equal result multiset on this snapshot), never "equivalent".
Truncated, errored, timed-out or nondeterministic candidates are "not comparable" and are never ranked.
Timing reuses bench.py (alternating warm runs, noisy and min-effect gates); no speedup is claimed without its verdict.
"""
import gc, json, math
import re, os, platform, shutil, sys, tempfile, time
from collections import Counter
import sqlglot
from sqlglot import exp
from sqlglot.errors import SqlglotError
from . import bench, experiment, rewrites
from .execsql import Rejected, check_limits, run, _json_safe
from .experiment import MAX_DB_BYTES, MAX_DDL, MAX_SQL, _multiset
from .plan import explain
from .engine import get_engine
from .workspace import open_ro

MAX_CANDIDATES, MAX_LABEL, TOTAL_BUDGET_S = 8, 80, 120.0
MAX_ARENA_BYTES = 128 * 1024 * 1024  # all results held at once in one run


def res_bytes(r):
    return sum(len(v) if isinstance(v, (str, bytes)) else 8 for row in r["rows"] for v in row)

FLOAT_TOL, MAX_FLOAT_TOL, SAMPLE_ROWS, SAMPLE_CHARS = 1e-9, 1e-3, 5, 100
SAME, SAME_TOL, DIFFERENT, ORDER_DIFFERS, NOT_COMPARABLE = "same_on_this_data", "same_within_float_tolerance", "different", "order_differs", "not_comparable"
WORDING = {
    SAME: "Same result on this data (equal result multiset on this snapshot). Not a proof of equivalence on other data.",
    SAME_TOL: "Same result on this data within a float tolerance (non-float values exactly equal). Not a proof of equivalence.",
    DIFFERENT: "Different result on this data; this candidate is not a valid replacement here.",
    ORDER_DIFFERS: "Same rows but a different order, and the original has ORDER BY; ties in the sort key may explain it. Not ranked.",
    NOT_COMPARABLE: "Not comparable; never ranked.",
}


def _check_candidates(cands) -> list[dict]:
    if not isinstance(cands, list) or not 1 <= len(cands) <= MAX_CANDIDATES:
        raise Rejected(f"give 1..{MAX_CANDIDATES} candidates")
    out = []
    for i, c in enumerate(cands):
        c = {"sql": c} if isinstance(c, str) else c
        if not isinstance(c, dict) or not isinstance(c.get("sql"), str) or not c["sql"].strip() or len(c["sql"]) > MAX_SQL:
            raise Rejected(f"candidate {i + 1}: sql must be 1..{MAX_SQL} characters")
        wi, lab = c.get("with_index", False), c.get("label", f"candidate {i + 1}")
        if not isinstance(wi, bool) or not isinstance(lab, str):
            raise Rejected(f"candidate {i + 1}: with_index must be a boolean and label a string")
        if c.get("risks") is not None:
            try:
                json.dumps(c["risks"], allow_nan=False)
            except (ValueError, TypeError) as e:
                raise Rejected(f"candidate {i + 1}: risks must be plain JSON (no NaN or Infinity)") from e
        out.append({"sql": c["sql"], "label": lab[:MAX_LABEL] or f"candidate {i + 1}", "with_index": wi,
                    "source": c.get("source") if c.get("source") in ("generated", "user") else "user", "kind": str(c.get("kind", "user"))[:40],
                    "risks": c["risks"] if isinstance(c.get("risks"), list) and len(c["risks"]) <= 10 and len(str(c["risks"])) <= 4000 else None})
    return out


def _view_nondet(con, sql: str) -> list[str]:
    """Nondeterministic functions inside views the query mentions (by name, so a few false hits are possible: that only makes it stricter)."""
    out = set()
    q = "select name, sql from sqlite_master where type = 'view'" if rewrites._DIALECT.get() == "sqlite" else "select view_name, sql from duckdb_views() where not internal"
    for name, vsql in con.execute(q).fetchall():
        if vsql and re.search(r'\b' + re.escape(name) + r'\b', sql, re.I):
            out |= set(rewrites.nondeterministic(vsql))
    return sorted(out)


def _has_order(sql: str) -> tuple[bool, bool]:
    """(root ORDER BY present, LIMIT without ORDER BY). Unparsable: assume ordered (the stricter comparison)."""
    try:
        t = sqlglot.parse_one(sql, read=rewrites._DIALECT.get())
    except SqlglotError:
        return True, False
    order = bool(t.args.get("order"))  # also UNION/EXCEPT/INTERSECT roots, which are not exp.Select
    return order, bool(t.args.get("limit")) and not order


def _complexity(sql: str) -> dict:
    try:
        t = sqlglot.parse_one(sql, read=rewrites._DIALECT.get())
        return {"chars": len(sql), "nodes": sum(1 for _ in t.walk()), "subqueries": len(list(t.find_all(exp.Subquery))),
                "joins": len(list(t.find_all(exp.Join)))}
    except SqlglotError:
        return {"chars": len(sql)}


def _flat(nodes) -> list[str]:
    return [d for n in nodes for d in [n["detail"], *_flat(n["children"])]]


def _plan_diff(before, after) -> dict:
    fb, fa = _flat(before), _flat(after)
    sc = lambda ns: sum(1 for n in _walk(ns) if n["full_scan"])
    return {"changed": Counter(fb) != Counter(fa), "removed": list((Counter(fb) - Counter(fa)).elements()),
            "added": list((Counter(fa) - Counter(fb)).elements()), "full_scans_before": sc(before), "full_scans_after": sc(after)}


def _walk(ns):
    for n in ns:
        yield n
        yield from _walk(n["children"])


def _sig(tol: float) -> int | None:
    """Significant digits that float_tol maps to (one more than -log10 tol, so a difference above tol is never hidden); None = exact only."""
    return None if tol <= 0 else min(17, max(1, math.ceil(-math.log10(tol)) + 1))


def _rounded(rows, sig=9):
    """Float values rounded to `sig` significant digits (bucketed, so values straddling a rounding edge can read as different: conservative)."""
    return Counter(tuple((type(v).__name__, float(f"{v:.{sig}g}") if isinstance(v, float) and math.isfinite(v) else (repr(v) if isinstance(v, float) else v)) for v in r)
                   for r in rows)


def _sample(rows) -> list:
    return [[_json_safe(v) if not isinstance(v, str) else v[:SAMPLE_CHARS] for v in r] for r in rows[:SAMPLE_ROWS]]


def compare(orig: dict, cand: dict, ordered: bool, nondet: list[str], tol=FLOAT_TOL, cand_ordered=True) -> dict:
    """Explicit rules, in order:
    1 truncated or nondeterministic on either side -> not comparable
    2 different column count -> different
    3 exact type-strict multiset equal: same on this data (if the original has ORDER BY, the row sequence must match too, else order_differs)
    4 else, if floats are present and tol > 0, multiset after rounding floats to the digits float_tol maps to equal -> same within float tolerance
    5 else different (with a bounded sample of the rows that differ)."""
    if orig["truncated"] or cand["truncated"]:
        return {"verdict": NOT_COMPARABLE, "reason": "result truncated at max_rows; equality was not checked"}
    if nondet:
        return {"verdict": NOT_COMPARABLE, "reason": f"nondeterministic function ({', '.join(nondet)}); results can differ between runs"}
    if len(orig["columns"]) != len(cand["columns"]):
        return {"verdict": DIFFERENT, "reason": f"column count differs ({len(orig['columns'])} vs {len(cand['columns'])})"}
    mo, mc = _multiset(orig["rows"]), _multiset(cand["rows"])
    sig = _sig(tol)
    if mo == mc:
        if ordered and not cand_ordered:
            return {"verdict": ORDER_DIFFERS, "reason": "the original has ORDER BY but the candidate has none: its row order is not guaranteed even if it matched here"}
        if ordered and [tuple(map(repr, r)) for r in orig["rows"]] != [tuple(map(repr, r)) for r in cand["rows"]]:
            return {"verdict": ORDER_DIFFERS, "reason": "same multiset, different row order (original has ORDER BY)"}
        return {"verdict": SAME, "reason": "result multisets are exactly equal" + (" and in the same order" if ordered else "; order not compared (no ORDER BY)")}
    if sig and any(isinstance(v, float) for r in (*orig["rows"], *cand["rows"]) for v in r) and _rounded(orig["rows"], sig) == _rounded(cand["rows"], sig):
        if ordered and not cand_ordered:
            return {"verdict": ORDER_DIFFERS, "reason": "the original has ORDER BY but the candidate has none"}
        if ordered and [_rounded([r], sig) for r in orig["rows"]] != [_rounded([r], sig) for r in cand["rows"]]:
            return {"verdict": ORDER_DIFFERS, "reason": "same multiset within float tolerance, different row order (original has ORDER BY)"}
        return {"verdict": SAME_TOL, "reason": f"equal after rounding floats to {sig} significant digits (float_tol={tol})", "float_tolerance_used": True, "tolerance": tol}
    return {"verdict": DIFFERENT, "reason": f"{len(orig['rows'])} rows vs {len(cand['rows'])} rows; multisets differ",
            "only_in_original": _sample(list((mo - mc).elements())), "only_in_candidate": _sample(list((mc - mo).elements()))}


def _time_text(b) -> str:
    v = (b or {}).get("verdict")
    if b is None:
        return "not benchmarked (no runs requested)"
    if "skipped" in b:
        return f"not benchmarked: {b['skipped']}"
    if v == "after_faster":
        return f"{b['median_ratio_faster_over_slower']}x faster than the original (ratio of warm-run medians; ranges do not overlap)"
    if v == "before_faster":
        return f"{b['median_ratio_faster_over_slower']}x SLOWER than the original (ratio of warm-run medians; ranges do not overlap)"
    return f"no timing claim: {b.get('reason', v)}"


def _tradeoffs(c: dict, orig_sql: str, idx_size) -> dict:
    pd = c.get("plan_diff")
    plan = "plan not available" if pd is None else (
        f"plan unchanged; full scans {pd['full_scans_before']} -> {pd['full_scans_after']}" if not pd["changed"] else
        f"full scans {pd['full_scans_before']} -> {pd['full_scans_after']}; {len(pd['added'])} plan step(s) added, {len(pd['removed'])} removed")
    so, sc = _complexity(orig_sql), _complexity(c["sql"])
    cx = f"{sc['chars']} chars vs {so['chars']}" + (f"; {sc['subqueries']} subqueries, {sc['joins']} joins vs {so['subqueries']}, {so['joins']}" if "nodes" in sc and "nodes" in so else "")
    return {"time": _time_text(c.get("bench")), "plan_change": plan,
            "storage": f"+{idx_size['index_bytes']} bytes for the candidate index on the copy ({idx_size['size_method']})" if c["with_index"] and idx_size else "no extra storage",
            "complexity": cx}


def _rank(cands: list[dict], timed: bool) -> list[dict]:
    """Only rankable candidates with a bench verdict of after_faster get a rank; ties within bench.MIN_EFFECT share a rank."""
    wins = sorted((c for c in cands if c["comparison"]["rankable"] and (c.get("bench") or {}).get("verdict") == "after_faster"),
                  key=lambda c: -c["bench"]["median_ratio_faster_over_slower"])
    rank, top = 0, None
    for c in wins:
        r = c["bench"]["median_ratio_faster_over_slower"]
        if top is None or top / r >= bench.MIN_EFFECT:
            rank, top = rank + 1, r
        c["rank"] = rank
        c["rank_reason"] = (f"{_time_text(c['bench'])}; ranked by that ratio against the original (separate benchmarks per candidate; "
                            f"candidates within {int((bench.MIN_EFFECT - 1) * 100)}% of each other share a rank)")
    for c in cands:
        if "rank" in c:
            continue
        cmp_ = c["comparison"]
        c["rank"] = None
        c["rank_reason"] = (f"not comparable or different: {cmp_['reason']}" if not cmp_["rankable"] else
                            "not benchmarked: no ranking by time without runs" if not timed else
                            f"no ranking: {_time_text(c.get('bench'))}")
    return [{"label": c["label"], "id": c["id"], "rank": c["rank"], "reason": c["rank_reason"]} for c in sorted(cands, key=lambda c: (c["rank"] is None, c["rank"] or 0))]


def environment(base, engine=None) -> dict:
    eng = get_engine(engine)
    env = {"python": sys.version.split()[0], "engine": eng.name, "engine_version": eng.version, "platform": platform.platform(), "cpu_count": os.cpu_count()}
    if eng.name == "sqlite":
        return {**env, "sqlite_version": eng.version, "page_size": base.execute("pragma page_size").fetchone()[0]}
    from .engine_duckdb import MEMORY_LIMIT, THREADS
    return {**env, "threads": THREADS, "memory_limit": MEMORY_LIMIT}


def arena(base, sql: str, candidates: list, index_ddl: str | None = None, timeout=5.0, max_rows=10000,
          runs=None, float_tol=FLOAT_TOL, engine=None) -> dict:
    """`base` is the read-only source handle. `runs` None = no benchmark, else 1..50 warm runs per candidate.
    Engines without index experiments (DuckDB) get a rewrite-only arena: index candidates are refused, never faked."""
    tok = rewrites._DIALECT.set(get_engine(engine).name)
    try:
        return _arena(base, sql, candidates, index_ddl, timeout, max_rows, runs, float_tol, engine)
    finally:
        rewrites._DIALECT.reset(tok)


def _arena(base, sql, candidates, index_ddl, timeout, max_rows, runs, float_tol, engine) -> dict:
    timeout, max_rows = check_limits(timeout, max_rows)
    if runs is not None:
        bench.check_runs(runs)
    if isinstance(float_tol, bool) or not isinstance(float_tol, (int, float)) or not math.isfinite(float_tol) or not 0 <= float_tol <= MAX_FLOAT_TOL:
        raise Rejected(f"float_tol must be a finite number in 0..{MAX_FLOAT_TOL}")
    if not isinstance(sql, str) or not sql.strip() or len(sql) > MAX_SQL:
        raise Rejected(f"sql must be 1..{MAX_SQL} characters")
    if index_ddl is not None and (not isinstance(index_ddl, str) or not index_ddl.strip() or len(index_ddl) > MAX_DDL):
        raise Rejected(f"index_ddl must be 1..{MAX_DDL} characters")
    cands = _check_candidates(candidates)
    eng = get_engine(engine)
    if not eng.capabilities["index_experiments"]:
        if index_ddl is not None or any(c["with_index"] for c in cands):
            raise Rejected(f"index experiments are not supported on {eng.name}; only rewrite candidates can be run here")
        eng.require("rewrites")
    elif any(c["with_index"] for c in cands) and index_ddl is None:
        raise Rejected("a candidate asks for the index but no index_ddl was given")
    if eng.db_bytes(base) > MAX_DB_BYTES:
        raise Rejected("database too large for an arena copy")
    t_start = time.monotonic()
    left = lambda: TOTAL_BUDGET_S - (time.monotonic() - t_start)

    def step(what):
        """Seconds a single step may use; one wall-clock budget covers copies, index build, explain and bench."""
        if left() < 0.5:
            raise Rejected(f"arena time budget ({TOTAL_BUDGET_S:.0f}s) exhausted before {what}")
        return min(timeout, left())
    d = tempfile.mkdtemp(prefix="qv-exp-")
    cons: list = []
    try:
        pp, ip = os.path.join(d, "plain.db"), os.path.join(d, "indexed.db")
        step("the copy")
        experiment._copy(base, pp, engine)
        pc = open_ro(pp, engine)
        cons.append(pc)
        try:
            res_o = run(pc, sql, step("the original"), max_rows, raw=True, engine=engine)  # the original must itself pass the allowlist and run
            plan_o = explain(pc, sql, timeout=step("the original plan"), engine=engine) if eng.name == "sqlite" else None  # EQP tree is SQLite-only; see plan_duckdb for DuckDB plans
        except Rejected as e:
            raise Rejected(f"the original query failed: {e}") from e
        idx, ic, idx_size = None, None, None
        if index_ddl is not None:
            ddl, renamed = index_ddl, None
            want = experiment._ddl_name(ddl)
            if want and want.lower() in experiment._names(pc, engine):
                renamed, i = want, 1
                while f"{want}_qvexp{i}".lower() in experiment._names(pc, engine):
                    i += 1
                ddl = experiment._rename(ddl, f"{want}_qvexp{i}")
            name, table = experiment.validate_ddl(pc, ddl, engine)
            if any(c["with_index"] for c in cands):  # M5: always validated, built only if some candidate uses it
                step("the index build")
                shutil.copyfile(pp, ip)
                experiment.apply_ddl(ip, ddl, step("the index build"), engine)
                ic = open_ro(ip, engine)
                cons.append(ic)
                if name.lower() not in experiment._names(ic, engine):
                    raise Rejected("index was not created")
                step("the size scan")
                idx_size = {**experiment._index_bytes(ip, name, experiment._bytes(pp), engine), "db_bytes_before": experiment._bytes(pp), "db_bytes_after": experiment._bytes(ip)}
                idx = {"name": name, "table": table, "ddl": ddl, "renamed_from": renamed}
        ordered, limit_no_order = _has_order(sql)
        nd_orig = sorted(set(rewrites.nondeterministic(sql)) | set(_view_nondet(pc, sql)))
        out_c = []
        total_bytes = res_bytes(res_o)
        for n, c in enumerate(cands):
            c = {**c, "id": f"c{n + 1}", "plan": None, "plan_diff": None, "error": None, "rows": None, "truncated": None, "bench": None}
            con = ic if c["with_index"] else pc
            try:
                res = run(con, c["sql"], step("this candidate"), max_rows, raw=True, engine=engine)
                total_bytes += res_bytes(res)
                if total_bytes > MAX_ARENA_BYTES:
                    raise Rejected("arena result memory cap reached; use fewer rows or columns")
                c["plan"] = explain(con, c["sql"], timeout=step("this candidate's plan"), engine=engine) if plan_o is not None else None
                c["rows"], c["truncated"], c["columns"], c["ms_first_run"] = len(res["rows"]), res["truncated"], res["columns"], res["ms"]
                c["plan_diff"] = _plan_diff(plan_o, c["plan"]) if plan_o is not None else None
                nd = sorted(set(nd_orig) | set(rewrites.nondeterministic(c["sql"])) | set(_view_nondet(con, c["sql"])))
                c["comparison"] = compare(res_o, res, ordered, nd, float_tol, _has_order(c["sql"])[0])
            except Rejected as e:
                c["error"] = str(e)
                c["comparison"] = {"verdict": NOT_COMPARABLE, "reason": f"candidate failed: {e}"}
            v = c["comparison"]["verdict"]
            c["comparison"]["rankable"] = v in (SAME, SAME_TOL)
            c["comparison"]["statement"] = WORDING[v]
            if v in (SAME, SAME_TOL) and [x.lower() for x in c["columns"]] != [x.lower() for x in res_o["columns"]]:
                c["comparison"]["note"] = f"column names differ: original {res_o['columns']}, candidate {c['columns']}; values compared by position"
            if limit_no_order and v in (SAME, SAME_TOL, DIFFERENT):  # which rows LIMIT picks depends on the plan, so equality means nothing
                c["comparison"] = {"verdict": NOT_COMPARABLE, "rankable": False, "statement": WORDING[NOT_COMPARABLE],
                                   "reason": "the original has LIMIT without ORDER BY: which rows it returns is unspecified and can change with the plan"}
                v = NOT_COMPARABLE
            if runs is not None:
                if not c["comparison"]["rankable"]:
                    c["bench"] = {"skipped": "not rankable (different, truncated, errored or nondeterministic)"}
                elif left() < 1:
                    c["bench"] = {"skipped": "arena time budget exhausted"}
                else:
                    try:
                        c["bench"] = bench.bench(pc, con, sql, runs, timeout, max_rows, sql_after=c["sql"], budget=min(bench.MAX_TOTAL_S, left()), engine=engine)
                    except Rejected as e:
                        c["bench"] = {"skipped": f"benchmark failed: {e}"}
            c["tradeoffs"] = _tradeoffs(c, sql, idx_size)
            out_c.append(c)
        ranking = _rank(out_c, runs is not None)
        tops = [r for r in ranking if r["rank"] == 1]
        winner = tops[0] if len(tops) == 1 else None
        return {"engine": eng.name, "engine_version": eng.version, "original": {"sql": sql, "columns": res_o["columns"], "rows": len(res_o["rows"]), "truncated": res_o["truncated"],
                             "ordered": ordered, "nondeterministic": nd_orig, "plan": plan_o, "ms_first_run": res_o["ms"]},
                "candidates": out_c, "index": idx, "size": idx_size, "ranking": ranking,
                "winner": {"label": winner["label"], "id": winner["id"], "reason": winner["reason"]} if winner else None,
                "co_winners": [r["label"] for r in tops] if len(tops) > 1 else None,
                "winner_note": None if winner else (f"tie for rank 1 within {int((bench.MIN_EFFECT - 1) * 100)}%: {', '.join(r['label'] for r in tops)}; each was benchmarked only against the original, not head to head" if tops else
                                                  "no candidate is both comparable (same result on this data) and faster by the benchmark's own gates; no winner is declared"),
                "limits": {"timeout_s": timeout, "max_rows": max_rows, "runs": runs, "float_tolerance": float_tol, "total_budget_s": TOTAL_BUDGET_S,
                           "max_candidates": MAX_CANDIDATES},
                "seeds": {"random": None, "note": "no pseudo-random choices are made; benchmark run order alternates deterministically (see bench.order)"},
                "equivalence_wording": "A candidate is called 'same on this data' only when its result multiset equals the original's on this snapshot; this is empirical, not a proof of equivalence.",
                "bench_label": bench.LABEL if runs is not None else None, "environment": environment(base, engine), **({"sqlite_version": eng.version} if eng.name == "sqlite" else {}),
                "elapsed_s": round(time.monotonic() - t_start, 2)}
    finally:
        for c in cons:
            try:
                c.close()
            except eng.Error:
                pass
        shutil.rmtree(d, ignore_errors=True)
        if os.path.exists(d):
            gc.collect()
            shutil.rmtree(d, ignore_errors=True)
            if os.path.exists(d):
                print(f"queryverse: could not remove arena temp dir {d}; it is swept at next start", file=sys.stderr)
