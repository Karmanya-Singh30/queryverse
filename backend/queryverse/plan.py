"""EXPLAIN QUERY PLAN -> tree JSON. Plan text only: stock Python sqlite3 has no scanstatus."""
import sqlite3
from .execsql import Rejected, check_limits, guarded


def explain(con: sqlite3.Connection, sql: str, params=(), timeout=5.0) -> list[dict]:
    timeout, _ = check_limits(timeout, 1)
    with guarded(con, timeout):
        rows = con.execute("EXPLAIN QUERY PLAN " + sql, params).fetchall()
    return build_tree(rows)


def build_tree(rows) -> list[dict]:
    """rows = (id, parent, notused, detail); parent 0 = root."""
    nodes = {r[0]: {"id": r[0], "detail": r[3], "children": []} for r in rows}
    roots = []
    for r in rows:
        (nodes[r[1]]["children"] if r[1] in nodes else roots).append(nodes[r[0]])
    for n in nodes.values():
        d = n["detail"]
        n["op"] = "scan" if d.startswith("SCAN") else "search" if d.startswith("SEARCH") else "other"
        n["full_scan"] = n["op"] == "scan" and "USING" not in d  # USING INDEX / COVERING INDEX scans are index scans
    return roots
