"""Safe SELECT execution: authorizer allowlist, wall-clock timeout, row cap, single statement."""
import sqlite3, time

_OK = {sqlite3.SQLITE_SELECT, sqlite3.SQLITE_READ, sqlite3.SQLITE_FUNCTION, sqlite3.SQLITE_RECURSIVE}
_BAD_FUNCS = {"load_extension", "readfile", "writefile", "edit"}


class Rejected(Exception):
    pass


def _auth(action, a1, a2, db, src):
    if action == sqlite3.SQLITE_FUNCTION and (a2 or "").lower() in _BAD_FUNCS:
        return sqlite3.SQLITE_DENY
    return sqlite3.SQLITE_OK if action in _OK else sqlite3.SQLITE_DENY  # denies ATTACH, PRAGMA, DDL, DML


def run(con: sqlite3.Connection, sql: str, timeout=5.0, max_rows=1000, params=()) -> dict:
    """`con` should already be read-only; the authorizer is a second wall, not the only one."""
    if not sql.strip():
        raise Rejected("empty statement")
    if not sqlite3.complete_statement(sql if sql.rstrip().endswith(";") else sql + ";"):
        raise Rejected("incomplete statement")
    con.set_authorizer(_auth)
    deadline = time.monotonic() + timeout
    con.set_progress_handler(lambda: time.monotonic() > deadline, 1000)  # truthy aborts
    t0 = time.perf_counter()
    try:
        cur = con.execute(sql, params)  # sqlite3 refuses multiple statements in one execute
        cols = [d[0] for d in cur.description or []]
        rows = cur.fetchmany(max_rows + 1)
    except sqlite3.OperationalError as e:
        if "interrupted" in str(e):
            raise Rejected(f"timed out after {timeout}s") from e
        raise Rejected(str(e)) from e
    except (sqlite3.Warning, sqlite3.DatabaseError) as e:
        raise Rejected(str(e)) from e
    finally:
        con.set_progress_handler(None, 0)
        con.set_authorizer(None)
    return {"columns": cols, "rows": rows[:max_rows], "truncated": len(rows) > max_rows,
            "ms": round((time.perf_counter() - t0) * 1000, 2)}
