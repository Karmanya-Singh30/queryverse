"""Safe SELECT execution: authorizer allowlist, wall-clock timeout, row cap, single statement."""
import math, time
from .engine import Rejected, get_engine

MAX_TIMEOUT, MAX_ROWS = 30.0, 10000


def check_limits(timeout, max_rows):
    """Clamp to sane bounds; NaN/inf/non-positive would disable the deadline or the row cap."""
    if isinstance(timeout, bool) or not isinstance(timeout, (int, float)) or abs(timeout) > 1e9 or not math.isfinite(timeout) or timeout <= 0:
        raise Rejected("timeout must be a positive finite number")  # abs() first: a 10**400 int would overflow in isfinite
    if isinstance(max_rows, bool) or not isinstance(max_rows, int) or max_rows < 1:
        raise Rejected("max_rows must be at least 1")
    return min(timeout, MAX_TIMEOUT), min(max_rows, MAX_ROWS)


def guarded(con, timeout, engine=None):
    return get_engine(engine).guarded(con, timeout)


def _json_safe(v):
    if isinstance(v, (bytes, bytearray)):
        return f"<blob {len(v)} bytes>"
    if isinstance(v, float) and not math.isfinite(v):
        return str(v)
    return v


MAX_RESULT_BYTES = 32 * 1024 * 1024  # per query result held in memory


def _size(v, limit):
    """Approx bytes of a value; walks LIST/STRUCT/MAP (DuckDB) and stops as soon as `limit` is passed. Scalars stay 8 (SQLite unchanged)."""
    n, stack = 0, [v]
    while stack and n <= limit:
        x = stack.pop()
        if isinstance(x, (str, bytes)):
            n += len(x)
        elif isinstance(x, (list, tuple)):
            n += 8
            stack.extend(x)
        elif isinstance(x, dict):
            n += 8
            stack.extend(x.keys()); stack.extend(x.values())
        else:
            n += 8
    return n


def run(con, sql: str, timeout=5.0, max_rows=1000, params=(), raw=False, engine=None) -> dict:
    """`con` should already be read-only; the authorizer is a second wall, not the only one."""
    timeout, max_rows = check_limits(timeout, max_rows)
    if not sql.strip():
        raise Rejected("empty statement")
    eng = get_engine(engine)
    eng.check_sql(sql, con)
    t0 = time.perf_counter()
    with eng.guarded(con, timeout):
        cur = con.execute(eng.prepare(con, sql, MAX_RESULT_BYTES // 4), params)  # sqlite3 refuses multiple statements in one execute
        cols = [d[0] for d in cur.description or []]
        rows, size, capped = [], 0, False
        while len(rows) <= max_rows:
            r = cur.fetchone()  # one row at a time: a row can be huge, so the cap is checked before the next is read
            if r is None:
                break
            size += sum(_size(v, MAX_RESULT_BYTES) for v in r)
            rows.append(r)
            if size > MAX_RESULT_BYTES:  # memory bound: stop reading, report as truncated
                capped = True
                break
    return {"columns": cols, "rows": [tuple(v if raw else _json_safe(v) for v in r) for r in rows[:max_rows]],
            "truncated": len(rows) > max_rows or capped, "bytes_capped": capped, "ms": round((time.perf_counter() - t0) * 1000, 2)}
