"""Index experiment: copy the DB, add ONE candidate index to the copy only, compare plans / results / size, delete the copies.

Equivalence here = same result multiset on THIS data (empirical, not a proof). Mismatched or non-comparable results are never rankable.
Timing lives in bench.py (opt-in via `runs`); it is skipped whenever the candidate is not rankable.
"""
import os, shutil, tempfile, time
import sqlglot
from sqlglot import exp
from collections import Counter
from . import bench
from .engine import get_engine
from .execsql import Rejected, check_limits, run
from .plan import explain
from .workspace import open_ro

MAX_DDL, MAX_SQL = 2000, 20000
MAX_DB_BYTES = 500 << 20  # refuse to copy huge DBs twice into the temp dir


def validate_ddl(con, ddl: str, engine=None) -> tuple[str, str]:
    if not isinstance(ddl, str) or not ddl.strip() or len(ddl) > MAX_DDL:
        raise Rejected(f"ddl must be 1..{MAX_DDL} characters")
    return get_engine(engine).validate_ddl(con, ddl)


def _ddl_name(ddl: str) -> str | None:
    try:
        t = sqlglot.parse_one(ddl, read="sqlite")
        return t.this.this.name if isinstance(t, exp.Create) and isinstance(t.this, exp.Index) and isinstance(t.this.this, exp.Identifier) else None
    except Exception:
        return None


def _rename(ddl: str, new: str) -> str:
    try:
        t = sqlglot.parse_one(ddl, read="sqlite")
        if not (isinstance(t, exp.Create) and isinstance(t.this, exp.Index)):
            raise ValueError("not a CREATE INDEX")
        t.this.set("this", exp.to_identifier(new, quoted=True))
        return t.sql(dialect="sqlite")
    except Exception as e:
        raise Rejected(f"index name collision and the ddl could not be renamed: {e}") from e


def _copy(src, dst_path: str, engine=None):
    get_engine(engine).copy(src, dst_path)


def apply_ddl(path: str, ddl: str, timeout: float, engine=None) -> None:
    get_engine(engine).apply_ddl(path, ddl, timeout)


def _multiset(rows) -> Counter:
    '''Type-strict on raw values: blobs compare by content, 1 != 1.0 != '1', 0.0 != -0.0, NaN == NaN.'''
    return Counter(tuple((type(v).__name__, repr(v) if isinstance(v, (float, list, dict, tuple)) else v) for v in r) for r in rows)  # nested DuckDB values (LIST/STRUCT/MAP) are unhashable: compare by repr


def _bytes(path: str) -> int:
    return os.path.getsize(path)


def _index_bytes(path: str, name: str, before_total: int, engine=None) -> dict:
    """dbstat gives the index's own page bytes; otherwise the whole-file delta (includes any freelist reuse effects)."""
    n = get_engine(engine).index_bytes(path, name)
    if n is not None:
        return {"index_bytes": n, "size_method": "dbstat"}
    return {"index_bytes": max(0, _bytes(path) - before_total), "size_method": "file_size_delta"}


def _names(con, engine=None) -> set:
    return get_engine(engine).names(con)


def sweep_stale(max_age_s=3600) -> int:
    """Remove qv-exp-* temp dirs older than max_age_s (left by a crashed process). Returns how many."""
    n, root = 0, tempfile.gettempdir()
    for name in os.listdir(root):
        p = os.path.join(root, name)
        try:
            if name.startswith("qv-exp-") and os.path.isdir(p) and time.time() - os.path.getmtime(p) > max_age_s:
                shutil.rmtree(p, ignore_errors=True); n += 1
        except OSError:
            pass
    return n


def benchmark(base, sql: str, timeout=5.0, max_rows=10000, runs=5, engine=None) -> dict:
    """Warm-run timing of one query on a disposable copy of the database (never the base); same sandbox and timeout as /query."""
    timeout, max_rows = check_limits(timeout, max_rows)
    bench.check_runs(runs)
    if not isinstance(sql, str) or not sql.strip() or len(sql) > MAX_SQL:
        raise Rejected(f"sql must be 1..{MAX_SQL} characters")
    eng = get_engine(engine)
    if eng.db_bytes(base) > MAX_DB_BYTES:
        raise Rejected("database too large for a benchmark copy")
    eng.check_sql(sql, base)
    d = tempfile.mkdtemp(prefix="qv-exp-")
    con = None
    try:
        p = os.path.join(d, "bench.db")
        _copy(base, p, engine)
        con = open_ro(p, engine)
        return {"sql": sql, **bench.bench_one(con, sql, runs, timeout, max_rows, engine=engine)}
    finally:
        if con is not None:
            try:
                con.close()
            except Exception:
                pass
        shutil.rmtree(d, ignore_errors=True)


def experiment(base, sql: str, ddl: str, timeout=5.0, max_rows=1000, runs=None, engine=None) -> dict:
    """`base` is the read-only source handle. `runs` (None = off, else 1..50) adds a warm-run benchmark on the two copies."""
    timeout, max_rows = check_limits(timeout, max_rows)
    if runs is not None:
        bench.check_runs(runs)
    if not isinstance(ddl, str) or not ddl.strip() or len(ddl) > MAX_DDL or not isinstance(sql, str) or len(sql) > MAX_SQL:
        raise Rejected(f"ddl must be 1..{MAX_DDL} characters and sql at most {MAX_SQL}")  # before any copy or parse
    from . import workload  # lazy: workload imports this module
    r = workload.run_workload(base, [sql], ddl, timeout, max_rows, runs, engine)
    q = r["queries"][0]
    if q["state"] == "breaks":
        raise Rejected(q["error"])  # single-query experiment keeps its old contract: a failing query on the changed copy is a 400
    equal = q["multiset_equal"]
    out = {"index": r["change"]["index"],
           "plan_before": q["plan_before"], "plan_after": q["plan_after"],
           "rows_before": q["rows_before"], "rows_after": q["rows_after"],
           "truncated": q["truncated"], "multiset_equal": equal,
           "rankable": equal is True,  # mismatch or truncated: never rank
           "engine": r["engine"], "sqlite_version": r["sqlite_version"], "size": r["change"]["size"]}
    if equal is False:
        out["warning"] = "result multisets differ on this data; candidate must not be ranked"
    elif equal is None:
        out["warning"] = "results truncated at max_rows; same-result check skipped, candidate must not be ranked"
    if runs is not None:
        out["bench"] = q["bench"]
    return out
