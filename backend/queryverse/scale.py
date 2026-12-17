"""Scaling runner: replicate ONE table's rows k-fold on a disposable COPY and time one query at each factor.

Synthetic by construction: rows are copied with fresh integer keys, so value distribution is not preserved and the numbers are
a guide, not a forecast. Only measured factors are reported: no extrapolation, no curve fitting, no projected milliseconds.
SQLite only (whatif_scale capability). The base database is opened read-only (backup into the copy); the copy is always removed.
The caller (the HTTP layer) holds the heavy slot; this module enforces the 120 s wall-clock budget shared with the arena.
"""
import os, re, shutil, sqlite3, tempfile, time
from . import bench, experiment as X, whatif, whatif_apply
from .arena import TOTAL_BUDGET_S, _plan_diff, _walk
from .engine import get_engine
from .execsql import Rejected, check_limits
from .workspace import open_ro

S = sqlite3
MAX_ROWS = 2_000_000
MAX_BYTES = 500 << 20
MAX_FACTORS, MAX_FACTOR = 6, 10
DEFAULT_RUNS = 5
NOTE = "synthetic: rows replicated, distribution not preserved"
CAVEAT = "a guide, not a forecast"
_ROWID_NAMES = {"rowid", "oid", "_rowid_"}


def _factors(factors) -> list:
    if not isinstance(factors, (list, tuple)) or not 1 <= len(factors) <= MAX_FACTORS \
            or any(isinstance(f, bool) or not isinstance(f, int) or not 1 <= f <= MAX_FACTOR for f in factors) or len(set(factors)) != len(factors):
        raise Rejected(f"factors must be 1..{MAX_FACTORS} distinct integers between 1 and {MAX_FACTOR}")
    f = sorted(factors)
    if f[0] != 1:
        raise Rejected("factors must include 1 (the measured baseline every other factor is compared with)")
    return f


def _check_table(con, table) -> tuple:
    """Refuse tables we cannot replicate safely; returns (insert column list, rowid alias column or None)."""
    s = whatif.introspect(con, table)  # raises Rejected when the table is missing
    sql = s["sql"]
    if re.match(r"\s*create\s+virtual", sql, re.I):
        raise Rejected("virtual tables cannot be scaled")
    if re.search(r"without\s+rowid", sql, re.I):
        raise Rejected("WITHOUT ROWID tables cannot be scaled (no integer rowid to re-key)")
    cols = [c for c in s["columns"] if not c["hidden"]]  # generated columns are computed, never inserted
    if any(c["name"].lower() in _ROWID_NAMES and not (c["pk"] and (c["type"] or "").upper() == "INTEGER") for c in s["columns"]):
        raise Rejected("a column named rowid/oid/_rowid_ hides the integer key; cannot re-key")
    if any(i["unique"] for i in s["indexes"]):
        raise Rejected("the table has a UNIQUE or non-integer PRIMARY KEY constraint; replicated rows would collide")
    pks = [c for c in s["columns"] if c["pk"]]
    if pks and not (len(pks) == 1 and (pks[0]["type"] or "").upper() == "INTEGER"):
        raise Rejected("the table has no single integer rowid or INTEGER PRIMARY KEY to re-key")
    if s["triggers"]:
        raise Rejected("the table has triggers; replicated inserts would fire them")
    for (other,) in con.execute("select name from sqlite_master where type='table'").fetchall():
        for r in con.execute("select \"table\" from pragma_foreign_key_list(?)", (other,)).fetchall():
            if r[0].lower() == table.lower():
                raise Rejected(f"table {other} has a foreign key to {table}; replicated rows could violate it")
    alias = pks[0]["name"] if pks else None
    return [c["name"] for c in cols if c["name"] != alias], s["indexes"]


def _table_bytes(con, table, indexes, fallback) -> int:
    try:
        names = [table] + [i["name"] for i in indexes]
        return con.execute(f"select coalesce(sum(pgsize),0) from dbstat where name in ({','.join('?' * len(names))})", names).fetchone()[0] or fallback
    except S.Error:  # shortcut: dbstat missing in this build, so assume the whole file scales with the table (over-estimates)
        return fallback


def _auth(table):
    t = table.lower()

    def auth(action, a1, a2, db, src):
        if action == S.SQLITE_FUNCTION:
            return S.SQLITE_DENY if (a2 or "").lower() in ("load_extension", "fts3_tokenizer") else S.SQLITE_OK
        if action in (S.SQLITE_READ, S.SQLITE_SELECT, S.SQLITE_RECURSIVE, S.SQLITE_TRANSACTION, S.SQLITE_SAVEPOINT):
            return S.SQLITE_OK
        return S.SQLITE_OK if action == S.SQLITE_INSERT and (a1 or "").lower() == t else S.SQLITE_DENY
    return auth


def _grow(path, table, cols, lo, stride, cur, k, deadline, psz_cap):
    """Add copies cur..k-1 of the ORIGINAL rows with rowid + copy*stride (one INSERT SELECT per copy)."""
    w = S.connect(path, isolation_level=None)
    try:
        w.setconfig(S.SQLITE_DBCONFIG_DEFENSIVE, True)
        w.execute("pragma trusted_schema=off")
        w.execute(f"pragma max_page_count={psz_cap}")
        w.set_progress_handler(lambda: time.monotonic() > deadline, 1000)
        t, cl = whatif.q(table), ", ".join(["rowid"] + [whatif.q(c) for c in cols])
        sl = ", ".join(["rowid + ?"] + [whatif.q(c) for c in cols])
        w.set_authorizer(_auth(table))
        try:
            w.execute("begin")
            for c in range(cur, k):
                w.execute(f"insert into {t}({cl}) select {sl} from {t} where rowid between ? and ?", (c * stride, lo, lo + stride - 1))
            w.execute("commit")
        except OverflowError as e:
            raise Rejected("re-keyed rowids would overflow 64 bits") from e
        except S.Error as e:
            if "interrupted" in str(e):
                raise Rejected(f"scale time budget ({TOTAL_BUDGET_S:.0f}s) exhausted while replicating rows") from e
            if "full" in str(e):
                raise Rejected(f"replication would exceed the {MAX_BYTES >> 20} MB copy cap") from e
            raise Rejected(f"replication failed: {e}") from e
        finally:
            w.set_authorizer(None)
    finally:
        w.set_progress_handler(None, 0)
        w.close()


def _analyze(path, deadline):
    w = S.connect(path, isolation_level=None)
    try:
        w.setconfig(S.SQLITE_DBCONFIG_DEFENSIVE, True)
        w.execute("pragma trusted_schema=off")
        w.execute(f"pragma max_page_count={MAX_BYTES // w.execute('pragma page_size').fetchone()[0]}")
        w.set_progress_handler(lambda: time.monotonic() > deadline, 1000)
        try:
            w.execute("ANALYZE")  # fixed statement, no user text, run without an authorizer
        except S.Error as e:
            raise Rejected(f"scale time budget ({TOTAL_BUDGET_S:.0f}s) exhausted during ANALYZE" if "interrupted" in str(e) else f"ANALYZE failed: {e}") from e
    finally:
        w.set_progress_handler(None, 0)
        w.close()


def run_scale(base, sql, table, factors=(1, 2, 5, 10), change=None, analyze=False, timeout=5.0, max_rows=1000, runs=None, engine=None) -> dict:
    """`base` is the read-only source handle. `change` (optional W1 spec) is applied to the copy first. `runs` (None = 5, else 1..50)."""
    timeout, max_rows = check_limits(timeout, max_rows)
    runs = DEFAULT_RUNS if runs is None else bench.check_runs(runs)
    factors = _factors(factors)
    if not isinstance(sql, str) or not sql.strip() or len(sql) > X.MAX_SQL:
        raise Rejected(f"sql must be a string of 1..{X.MAX_SQL} characters")
    if not isinstance(table, str) or not table:
        raise Rejected("table must be a table name")
    if change is not None and not isinstance(change, dict):
        raise Rejected("change must be a change spec object")
    if not isinstance(analyze, bool):
        raise Rejected("analyze must be true or false")
    eng = get_engine(engine)
    eng.require("whatif_scale")
    if eng.db_bytes(base) > min(X.MAX_DB_BYTES, MAX_BYTES):
        raise Rejected("database too large for a scaling copy")
    t_start = time.monotonic()
    left = lambda: TOTAL_BUDGET_S - (time.monotonic() - t_start)

    def step(what):
        if left() < 0.5:
            raise Rejected(f"scale time budget ({TOTAL_BUDGET_S:.0f}s) exhausted before {what}")
        return min(timeout, left())
    d, applied = None, None
    try:
        if change is None:
            d = tempfile.mkdtemp(prefix="qv-exp-")
            path = os.path.join(d, "scale.db")
            X._copy(base, path, engine)
        else:
            src = base.execute("pragma database_list").fetchone()[2]  # whatif_schema is SQLite-only
            applied = whatif_apply.apply(src, change, step("the change"), engine)
            if applied["blocked"]:
                raise Rejected(applied["blocked"])
            path = applied["copy_path"]
        chk = open_ro(path, engine)
        try:
            cols, indexes = _check_table(chk, table)
            n = chk.execute(f"select count(*) from {whatif.q(table)}").fetchone()[0]
            lo, hi = chk.execute(f"select min(rowid), max(rowid) from {whatif.q(table)}").fetchone()
            cur_bytes = eng.db_bytes(chk)
            tb = _table_bytes(chk, table, indexes, cur_bytes)
            psz = chk.execute("pragma page_size").fetchone()[0]
        finally:
            chk.close()
        if n == 0:
            raise Rejected(f"table {table} has no rows to replicate")
        stride = hi - lo + 1
        if hi + (factors[-1] - 1) * stride >= 2**63 or (factors[-1] - 1) * stride >= 2**63:
            raise Rejected("re-keyed rowids would overflow 64 bits")
        big = factors[-1]
        if n * big > MAX_ROWS or cur_bytes + (big - 1) * tb > MAX_BYTES:
            raise Rejected(f"factor {big} would exceed the caps ({MAX_ROWS:,} rows, {MAX_BYTES >> 20} MB): {n * big:,} rows, "
                           f"about {(cur_bytes + (big - 1) * tb) >> 20} MB projected")
        out, first_plan, cur = [], None, 1
        for k in factors:
            if cur < k:  # caps were checked up front for the largest factor; _grow's page cap is the hard stop
                step(f"building factor {k}")
                _grow(path, table, cols, lo, stride, cur, k, t_start + TOTAL_BUDGET_S, MAX_BYTES // psz)
                cur = k
            if analyze:
                step(f"ANALYZE at factor {k}")
                _analyze(path, t_start + TOTAL_BUDGET_S)
            con = open_ro(path, engine)  # fresh handle: sees the committed rows and statistics, no cached plans
            try:
                if first_plan is None:
                    X.run(con, sql, step("validation"), 1, engine=engine)  # reject non-SELECT / broken queries
                plan = X.explain(con, sql, timeout=step("the plan"), engine=engine)
                if first_plan is None:
                    first_plan = plan
                row = {"factor": k, "rows": con.execute(f"select count(*) from {whatif.q(table)}").fetchone()[0], "db_bytes": eng.db_bytes(con),
                       "analyzed": analyze, "plan": [x["detail"] for x in _walk(plan)]}
                diff = _plan_diff(first_plan, plan)
                row.update(plan_flip=diff["changed"], plan_removed=diff["removed"] if diff["changed"] else [],
                           plan_added=diff["added"] if diff["changed"] else [], full_scans=diff["full_scans_after"])
                try:
                    b = bench.bench_one(con, sql, runs, step("timing"), max_rows, budget=min(bench.MAX_TOTAL_S, max(0.1, left())), engine=engine)
                    row.update(median_ms=b.get("median_ms"), min_ms=b.get("min_ms"), max_ms=b.get("max_ms"), runs_completed=b["runs_completed"],
                               noise=b.get("noise"), timing_note=b.get("reason") or b.get("stopped"))
                except Rejected as e:
                    if str(e).startswith("timed out") or "budget" in str(e):
                        raise
                    row.update(median_ms=None, timing_note=str(e))  # e.g. the result outgrew max_rows at this factor
                out.append(row)
            finally:
                con.close()
        return {"synthetic": True, "note": NOTE, "caveat": CAVEAT, "table": table, "sql": sql, "change": change, "analyze": analyze,
                "base_rows": n, "runs": runs, "timing": "warm median of the query per measured factor (page cache warm, same process)",
                "factors": out, "plan_flips": [r["factor"] for r in out if r["plan_flip"]],
                "caps": {"max_rows": MAX_ROWS, "max_db_mb": MAX_BYTES >> 20}, "engine": eng.name, "sqlite_version": eng.version}
    finally:
        if d:
            shutil.rmtree(d, ignore_errors=True)
        if applied:
            whatif_apply.discard(applied["copy_path"])
