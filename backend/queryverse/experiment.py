"""Index experiment: copy the DB, add ONE candidate index to the copy only, compare plans / results / size, delete the copies.

Equivalence here = same result multiset on THIS data (empirical, not a proof). Mismatched or non-comparable results are never rankable.
Timing lives in bench.py (opt-in via `runs`); it is skipped whenever the candidate is not rankable.
"""
import os, shutil, sqlite3, tempfile, time
import sqlglot
from sqlglot import exp
from collections import Counter
from . import bench
from .execsql import _BAD_FUNCS, Rejected, check_limits, run
from .plan import explain
from .workspace import open_ro

MAX_DDL, MAX_SQL = 2000, 20000
MAX_GROWTH = 256 << 20  # the index build may add at most this much to the copy
MAX_DB_BYTES = 500 << 20  # refuse to copy huge DBs twice into the temp dir
_DDL_OK = {sqlite3.SQLITE_CREATE_INDEX, sqlite3.SQLITE_READ, sqlite3.SQLITE_REINDEX}


def _ddl_auth(seen):
    def auth(action, a1, a2, db, src):
        if action == sqlite3.SQLITE_CREATE_INDEX:
            seen.append((a1, a2))
            return sqlite3.SQLITE_OK
        if action == sqlite3.SQLITE_FUNCTION:
            return sqlite3.SQLITE_DENY if (a2 or "").lower() in _BAD_FUNCS else sqlite3.SQLITE_OK
        if action in (sqlite3.SQLITE_INSERT, sqlite3.SQLITE_UPDATE) and a1 == "sqlite_master":
            return sqlite3.SQLITE_OK  # how CREATE INDEX registers itself
        return sqlite3.SQLITE_OK if action in _DDL_OK else sqlite3.SQLITE_DENY  # denies ATTACH, PRAGMA, DROP, temp index, DML
    return auth


def validate_ddl(con: sqlite3.Connection, ddl: str) -> tuple[str, str]:
    """Exactly one CREATE INDEX, checked by compiling it (EXPLAIN never executes) under an authorizer. -> (index, table)."""
    if not isinstance(ddl, str) or not ddl.strip() or len(ddl) > MAX_DDL:
        raise Rejected(f"ddl must be 1..{MAX_DDL} characters")
    if not sqlite3.complete_statement(ddl.rstrip() + "\n;"):
        raise Rejected("incomplete statement")
    seen: list = []
    con.set_authorizer(_ddl_auth(seen))
    try:
        con.execute("EXPLAIN " + ddl).fetchall()  # sqlite3 refuses a second statement here
    except sqlite3.Error as e:
        raise Rejected(f"not an acceptable CREATE INDEX: {e}") from e
    finally:
        con.set_authorizer(None)
    if len(seen) != 1:
        raise Rejected("ddl must be exactly one CREATE INDEX statement")
    return seen[0]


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


def _copy(src: sqlite3.Connection, dst_path: str):
    dst = sqlite3.connect(dst_path)
    try:
        src.backup(dst)  # backup API: consistent snapshot, source stays read-only
    finally:
        dst.close()


def apply_ddl(path: str, ddl: str, timeout: float) -> None:
    """Build the (already validated) CREATE INDEX on a disposable writable copy, with growth, length and time bounds."""
    w = sqlite3.connect(path)
    try:
        w.setlimit(sqlite3.SQLITE_LIMIT_LENGTH, 1_000_000)  # zeroblob()/printf() index expressions error out instead of filling the disk
        w.setconfig(sqlite3.SQLITE_DBCONFIG_DEFENSIVE, True)
        w.execute("pragma trusted_schema=off")
        psz = w.execute("pragma page_size").fetchone()[0]
        w.execute(f"pragma max_page_count={w.execute('pragma page_count').fetchone()[0] + MAX_GROWTH // psz}")  # SQLITE_FULL beyond that
        deadline = time.monotonic() + timeout
        w.set_progress_handler(lambda: time.monotonic() > deadline, 1000)
        w.set_authorizer(_ddl_auth([]))
        try:
            w.execute(ddl)
            w.commit()
        except sqlite3.Error as e:
            raise Rejected("index build timed out" if "interrupted" in str(e) else f"index build failed: {e}") from e
        finally:
            w.set_progress_handler(None, 0)
            w.set_authorizer(None)
    finally:
        w.close()


def _multiset(rows) -> Counter:
    '''Type-strict on raw values: blobs compare by content, 1 != 1.0 != '1', 0.0 != -0.0, NaN == NaN.'''
    return Counter(tuple((type(v).__name__, repr(v) if isinstance(v, float) else v) for v in r) for r in rows)


def _bytes(path: str) -> int:
    return os.path.getsize(path)


def _index_bytes(path: str, name: str, before_total: int) -> dict:
    """dbstat gives the index's own page bytes; otherwise the whole-file delta (includes any freelist reuse effects)."""
    con = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
    try:
        try:
            n = con.execute("select sum(pgsize) from dbstat where name=?", (name,)).fetchone()[0]
            if n is not None:
                return {"index_bytes": int(n), "size_method": "dbstat"}
        except sqlite3.Error:
            pass
    finally:
        con.close()
    return {"index_bytes": max(0, _bytes(path) - before_total), "size_method": "file_size_delta"}


def _names(con) -> set:
    return {r[0].lower() for r in con.execute("select name from sqlite_master")}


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


def experiment(base: sqlite3.Connection, sql: str, ddl: str, timeout=5.0, max_rows=1000, runs=None) -> dict:
    """`base` is the read-only source handle. `runs` (None = off, else 1..50) adds a warm-run benchmark on the two copies."""
    timeout, max_rows = check_limits(timeout, max_rows)
    if runs is not None:
        bench.check_runs(runs)
    if not isinstance(ddl, str) or not ddl.strip() or len(ddl) > MAX_DDL or not isinstance(sql, str) or len(sql) > MAX_SQL:
        raise Rejected(f"ddl must be 1..{MAX_DDL} characters and sql at most {MAX_SQL}")  # before any copy or parse
    pages = base.execute("pragma page_count").fetchone()[0] * base.execute("pragma page_size").fetchone()[0]
    if pages > MAX_DB_BYTES:
        raise Rejected("database too large for an experiment copy")
    d = tempfile.mkdtemp(prefix="qv-exp-")
    cons: list[sqlite3.Connection] = []
    try:
        bp, ap = os.path.join(d, "before.db"), os.path.join(d, "after.db")
        _copy(base, bp)
        shutil.copyfile(bp, ap)
        bc = open_ro(bp)
        cons.append(bc)
        run(bc, sql, timeout, 1)  # reject non-SELECT / broken queries before touching DDL
        renamed_from = None
        want = _ddl_name(ddl)  # compile fails on a name clash, so detect it up front
        if want and want.lower() in _names(bc):
            renamed_from, i = want, 1
            while f"{want}_qvexp{i}".lower() in _names(bc):
                i += 1
            ddl = _rename(ddl, f"{want}_qvexp{i}")
        name, table = validate_ddl(bc, ddl)
        plan_before = explain(bc, sql, timeout=timeout)
        res_before = run(bc, sql, timeout, max_rows, raw=True)

        apply_ddl(ap, ddl, timeout)
        ac = open_ro(ap)
        cons.append(ac)
        if name.lower() not in _names(ac):
            raise Rejected("index was not created")
        plan_after = explain(ac, sql, timeout=timeout)
        res_after = run(ac, sql, timeout, max_rows, raw=True)

        comparable = not (res_before["truncated"] or res_after["truncated"])
        equal = _multiset(res_before["rows"]) == _multiset(res_after["rows"]) if comparable else None
        out = {"index": {"name": name, "table": table, "ddl": ddl, "renamed_from": renamed_from},
               "plan_before": plan_before, "plan_after": plan_after,
               "rows_before": len(res_before["rows"]), "rows_after": len(res_after["rows"]),
               "truncated": not comparable, "multiset_equal": equal,
               "rankable": equal is True,  # mismatch or truncated: never rank
               "sqlite_version": sqlite3.sqlite_version,
               "size": {**_index_bytes(ap, name, _bytes(bp)), "db_bytes_before": _bytes(bp), "db_bytes_after": _bytes(ap)}}
        if equal is False:
            out["warning"] = "result multisets differ on this data; candidate must not be ranked"
        elif equal is None:
            out["warning"] = "results truncated at max_rows; equivalence not checked, candidate must not be ranked"
        if runs is not None:
            out["bench"] = bench.bench(bc, ac, sql, runs, timeout, max_rows) if out["rankable"] else {"skipped": "not rankable (mismatch or truncated)"}
        return out
    finally:
        for c in cons:
            try:
                c.close()
            except sqlite3.Error:
                pass
        shutil.rmtree(d, ignore_errors=True)
