"""Workload runner: 1..10 SELECTs on the base DB and on a changed disposable copy, reported per query.

The change is a CREATE INDEX ddl string (existing experiment path) or a W1 spec dict (whatif_apply, sandboxed apply).
Result words are only "same result on this data" / "rows differ" / "unavailable": a multiset match on THIS data is not a proof.
The caller (the HTTP layer) holds the one-at-a-time heavy slot; this module enforces the 120 s wall-clock budget shared with the arena.
"""
import os, shutil, tempfile, time
from . import bench, experiment as X, whatif_apply
from .arena import TOTAL_BUDGET_S, _plan_diff, _walk
from .engine import get_engine
from .execsql import Rejected, check_limits
from .workspace import open_ro

MAX_QUERIES = 10
SAME, DIFF, NA = "same result on this data", "rows differ", "unavailable"
AGGREGATION = "sum of per-query warm medians"


def _side(con, sql, timeout, max_rows, engine):
    return X.explain(con, sql, timeout=timeout, engine=engine), X.run(con, sql, timeout, max_rows, raw=True, engine=engine)


def _scan_to_search(pb, pa) -> list:
    """Table aliases that were full-scanned before and are searched after (SQLite plan text: 'SCAN o' / 'SEARCH o USING ...')."""
    alias = lambda n: n["detail"].split()[1] if len(n["detail"].split()) > 1 else ""
    return sorted({alias(n) for n in _walk(pb) if n["full_scan"]} & {alias(n) for n in _walk(pa) if n["op"] == "search"})


def _total(qs) -> dict:
    used = [q["bench"] for q in qs if q["state"] == "ok" and isinstance(q["bench"], dict) and "before" in q["bench"] and "after" in q["bench"]]
    out = {"aggregation": AGGREGATION, "queries_counted": len(used), "before_ms": None, "after_ms": None, "delta_ms": None, "ratio": None,
           "ratio_basis": "after / before (below 1 = faster after the change)"}
    if used:
        b, a = sum(u["before"]["median_ms"] for u in used), sum(u["after"]["median_ms"] for u in used)
        out.update(before_ms=b, after_ms=a, delta_ms=a - b, ratio=a / b if b > 0 else None)
    return out


def run_workload(base, queries, change, timeout=5.0, max_rows=1000, runs=None, engine=None, deadline=None) -> dict:
    """`deadline` (time.monotonic value) replaces the own 120 s budget so several runs can share one. `base` is the read-only source handle. `runs` (None = off, else 1..50) adds a warm benchmark of each comparable query."""
    timeout, max_rows = check_limits(timeout, max_rows)
    if runs is not None:
        bench.check_runs(runs)
    if not isinstance(queries, (list, tuple)) or not 1 <= len(queries) <= MAX_QUERIES:
        raise Rejected(f"a workload needs 1..{MAX_QUERIES} queries")
    if any(not isinstance(q, str) or len(q) > X.MAX_SQL for q in queries):
        raise Rejected(f"each query must be a string of at most {X.MAX_SQL} characters")
    is_ddl = isinstance(change, str)
    if is_ddl:
        if not change.strip() or len(change) > X.MAX_DDL:
            raise Rejected(f"ddl must be 1..{X.MAX_DDL} characters")
    elif not isinstance(change, dict):
        raise Rejected("change must be a CREATE INDEX string or a change spec object")
    eng = get_engine(engine)
    eng.require("index_experiments" if is_ddl else "whatif_schema")
    if eng.db_bytes(base) > X.MAX_DB_BYTES:
        raise Rejected("database too large for an experiment copy")
    t_start = time.monotonic()
    left = lambda: (deadline if deadline is not None else t_start + TOTAL_BUDGET_S) - time.monotonic()

    def step(what):
        if left() < 0.5:
            raise Rejected(f"workload time budget ({TOTAL_BUDGET_S:.0f}s) exhausted before {what}")
        return min(timeout, left())
    d = tempfile.mkdtemp(prefix="qv-exp-")
    cons, applied = [], None
    try:
        bp = os.path.join(d, "before.db")
        X._copy(base, bp, engine)
        bc = open_ro(bp, engine)
        cons.append(bc)
        for sql in queries:
            X.run(bc, sql, step("validation"), 1, engine=engine)  # reject non-SELECT / broken queries before any change is applied
        info, ac, blocked = {}, None, None
        if is_ddl:
            ap, ddl, renamed_from = os.path.join(d, "after.db"), change, None
            shutil.copyfile(bp, ap)
            want = X._ddl_name(ddl)  # compile fails on a name clash, so detect it up front
            if want and want.lower() in X._names(bc, engine):
                renamed_from, i = want, 1
                while f"{want}_qvexp{i}".lower() in X._names(bc, engine):
                    i += 1
                ddl = X._rename(ddl, f"{want}_qvexp{i}")
            name, table = X.validate_ddl(bc, ddl, engine)
            X.apply_ddl(ap, ddl, step("the index build"), engine)
            ac = open_ro(ap, engine)
            cons.append(ac)
            if name.lower() not in X._names(ac, engine):
                raise Rejected("index was not created")
            info = {"kind": "create_index", "index": {"name": name, "table": table, "ddl": ddl, "renamed_from": renamed_from}}
        else:
            src = bc.execute("pragma database_list").fetchone()[2]  # whatif_schema is SQLite-only (required above)
            applied = whatif_apply.apply(src, change, step("the change"), engine)
            blocked = applied["blocked"]
            info = {"kind": change.get("kind"), "spec": change, "blocked": blocked, **{k: applied[k] for k in
                    ("before", "after", "size_before", "size_after", "counts", "approximate", "dependencies", "warnings")}}
            if not blocked:
                ac = open_ro(applied["copy_path"], engine)
                cons.append(ac)
        qs = []
        for sql in queries:
            q = {"sql": sql, "state": "unavailable", "error": blocked, "plan_before": None, "plan_after": None, "plan_diff": None,
                 "rows_before": None, "rows_after": None, "columns_before": None, "columns_after": None, "truncated": None, "multiset_equal": None, "result": NA, "bench": None}
            qs.append(q)
            pb, rb = _side(bc, sql, step("this query"), max_rows, engine)
            q.update(plan_before=pb, rows_before=len(rb["rows"]), columns_before=rb["columns"])
            if ac is None:
                continue
            try:
                pa, ra = _side(ac, sql, step("this query on the changed copy"), max_rows, engine)
            except Rejected as e:
                if str(e).startswith("timed out") or "budget" in str(e):
                    raise
                q.update(state="breaks", error=str(e), bench={"skipped": "query breaks on the changed copy"})
                continue
            comparable = not (rb["truncated"] or ra["truncated"])
            equal = X._multiset(rb["rows"]) == X._multiset(ra["rows"]) if comparable else None
            diff = _plan_diff(pb, pa)
            q.update(state="ok", error=None, plan_after=pa, plan_diff={**diff, "scan_to_search": _scan_to_search(pb, pa)},
                     rows_after=len(ra["rows"]), columns_after=ra["columns"], truncated=not comparable, multiset_equal=equal,
                     result=SAME if equal else DIFF if equal is False else NA)
            if runs is not None:
                q["bench"] = (bench.bench(bc, ac, sql, runs, timeout, max_rows, budget=min(bench.MAX_TOTAL_S, max(0.1, left())), engine=engine)
                              if equal else {"skipped": "not rankable (mismatch or truncated)"})
            del rb, ra
        if is_ddl:
            info["size"] = {**X._index_bytes(ap, name, X._bytes(bp), engine), "db_bytes_before": X._bytes(bp), "db_bytes_after": X._bytes(ap)}
        ok = [q for q in qs if q["state"] == "ok"]
        return {"change": info, "queries": qs, "engine": eng.name, "sqlite_version": eng.version,
                "total": _total(qs),
                "counts": {"ok": len(ok), "breaks": sum(q["state"] == "breaks" for q in qs), "unavailable": sum(q["state"] == "unavailable" for q in qs),
                           "changed_plan": sum(q["plan_diff"]["changed"] for q in ok), "rows_differ": sum(q["multiset_equal"] is False for q in ok)}}
    finally:
        for c in cons:
            try:
                c.close()
            except Exception:  # best-effort close
                pass
        shutil.rmtree(d, ignore_errors=True)
        if applied:
            whatif_apply.discard(applied["copy_path"])
