"""Safe SELECT execution: authorizer allowlist, wall-clock timeout, row cap, single statement."""
import contextlib, math, sqlite3, time

_OK = {sqlite3.SQLITE_SELECT, sqlite3.SQLITE_READ, sqlite3.SQLITE_FUNCTION, sqlite3.SQLITE_RECURSIVE}
_BAD_FUNCS = {"load_extension", "fts3_tokenizer"}
MAX_TIMEOUT, MAX_ROWS = 30.0, 10000


class Rejected(Exception):
    pass


def _auth(action, a1, a2, db, src):
    if action == sqlite3.SQLITE_FUNCTION and (a2 or "").lower() in _BAD_FUNCS:
        return sqlite3.SQLITE_DENY
    return sqlite3.SQLITE_OK if action in _OK else sqlite3.SQLITE_DENY  # denies ATTACH, PRAGMA, DDL, DML


def check_limits(timeout, max_rows):
    """Clamp to sane bounds; NaN/inf/non-positive would disable the deadline or the row cap."""
    if isinstance(timeout, bool) or not isinstance(timeout, (int, float)) or abs(timeout) > 1e9 or not math.isfinite(timeout) or timeout <= 0:
        raise Rejected("timeout must be a positive finite number")  # abs() first: a 10**400 int would overflow in isfinite
    if isinstance(max_rows, bool) or not isinstance(max_rows, int) or max_rows < 1:
        raise Rejected("max_rows must be at least 1")
    return min(timeout, MAX_TIMEOUT), min(max_rows, MAX_ROWS)


@contextlib.contextmanager
def guarded(con, timeout):
    """Authorizer + wall-clock deadline around one statement; errors become Rejected."""
    con.set_authorizer(_auth)
    deadline = time.monotonic() + timeout
    con.set_progress_handler(lambda: time.monotonic() > deadline, 1000)  # truthy aborts
    try:
        yield
    except sqlite3.OperationalError as e:
        raise Rejected(f"timed out after {timeout}s" if "interrupted" in str(e) else str(e)) from e
    except (sqlite3.Warning, sqlite3.DatabaseError) as e:
        raise Rejected(str(e)) from e
    finally:
        con.set_progress_handler(None, 0)
        con.set_authorizer(None)


def _json_safe(v):
    if isinstance(v, (bytes, bytearray)):
        return f"<blob {len(v)} bytes>"
    if isinstance(v, float) and not math.isfinite(v):
        return str(v)
    return v


MAX_RESULT_BYTES = 32 * 1024 * 1024  # per query result held in memory


def run(con: sqlite3.Connection, sql: str, timeout=5.0, max_rows=1000, params=(), raw=False) -> dict:
    """`con` should already be read-only; the authorizer is a second wall, not the only one."""
    timeout, max_rows = check_limits(timeout, max_rows)
    if not sql.strip():
        raise Rejected("empty statement")
    if not sqlite3.complete_statement(sql.rstrip() + "\n;"):  # newline so a trailing -- comment can't swallow the ;
        raise Rejected("incomplete statement")
    t0 = time.perf_counter()
    with guarded(con, timeout):
        cur = con.execute(sql, params)  # sqlite3 refuses multiple statements in one execute
        cols = [d[0] for d in cur.description or []]
        rows, size, capped = [], 0, False
        while len(rows) <= max_rows:
            r = cur.fetchone()  # one row at a time: a row can be huge, so the cap is checked before the next is read
            if r is None:
                break
            size += sum(len(v) if isinstance(v, (str, bytes)) else 8 for v in r)
            rows.append(r)
            if size > MAX_RESULT_BYTES:  # memory bound: stop reading, report as truncated
                capped = True
                break
    return {"columns": cols, "rows": [tuple(v if raw else _json_safe(v) for v in r) for r in rows[:max_rows]],
            "truncated": len(rows) > max_rows or capped, "bytes_capped": capped, "ms": round((time.perf_counter() - t0) * 1000, 2)}
