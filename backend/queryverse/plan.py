"""EXPLAIN QUERY PLAN -> tree JSON. Plan text only: stock Python sqlite3 has no scanstatus."""
import sqlite3
from .execsql import Rejected, _auth


def explain(con: sqlite3.Connection, sql: str, params=()) -> list[dict]:
    con.set_authorizer(_auth)
    try:
        rows = con.execute("EXPLAIN QUERY PLAN " + sql, params).fetchall()
    except sqlite3.Error as e:
        raise Rejected(str(e)) from e
    finally:
        con.set_authorizer(None)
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
