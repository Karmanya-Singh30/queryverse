"""DuckDB EXPLAIN [ANALYZE] (FORMAT json) -> the same node model PlanTree consumes for SQLite, plus diagnostics from real operator fields.

Nodes: id, detail, children, op, full_scan (as SQLite) + name, est_rows, actual_rows (ANALYZE), rows_scanned (ANALYZE), time (s, ANALYZE).
No index advice: DuckDB has capability indexes=False.
"""
import json, os, re
from .engine import get_engine
from .execsql import Rejected, check_limits

_WRAP = {"RESULT_COLLECTOR", "EXPLAIN_ANALYZE"}  # added by EXPLAIN ANALYZE around the real root
_SCANS = {"SEQ_SCAN", "TABLE_SCAN"}
_CROSS = {"CROSS_PRODUCT", "NESTED_LOOP_JOIN", "BLOCKWISE_NL_JOIN"}
BIG = 10_000      # rows below this are not worth a finding
GAP = 10          # est vs actual ratio that counts as a misestimate


def _int(v):
    try:
        return int(v)
    except (TypeError, ValueError):
        return None


def _detail(name, ex):
    parts = [name]
    if ex.get("Table"):
        # drop the catalog prefix (it is the disposable copy's name under Analyze)
        parts.append(re.sub(r'^("[^"]+"|\w+)\.main\.', "", ex["Table"]))
    for k in ("Join Type", "Conditions", "Filters", "Order By", "Top"):
        if ex.get(k):
            parts.append(f"{k}: {ex[k]}")
    return " ".join(parts)


def build_tree(value) -> list[dict]:
    """value = the JSON text/object of the explain row (list for EXPLAIN, dict with 'operator' for ANALYZE)."""
    if isinstance(value, str):
        value = json.loads(value)
    raw = value["operator"] if isinstance(value, dict) else value
    counter = [0]

    def conv(n):
        ex = n.get("extra_info") or {}
        kids = [c for k in n.get("children", []) for c in conv(k)]
        if n.get("type") in _WRAP and "intermediate_rows" in n:
            return kids
        counter[0] += 1
        name = n["name"]
        node = {"id": counter[0], "detail": _detail(name, ex), "children": kids, "name": name, "info": ex,
                "op": "scan" if name in _SCANS else "other", "full_scan": name == "SEQ_SCAN",
                "est_rows": _int(ex.get("Estimated Cardinality")), "actual_rows": n.get("intermediate_rows"),
                "rows_scanned": n.get("rows_scanned"), "time": n.get("timing")}
        return [node]

    roots = [c for n in raw for c in conv(n)]
    # ids in preorder (conv numbers children first)
    i = 0
    def renumber(ns):
        nonlocal i
        for n in ns:
            i += 1
            n["id"] = i
            renumber(n["children"])
    renumber(roots)
    return roots


def _value(rows):
    if not rows or not isinstance(rows[0][-1], str):
        raise Rejected("unexpected EXPLAIN output")
    return rows[0][-1]


def explain(con, sql, timeout=5.0, analyze=False) -> list[dict]:
    timeout, _ = check_limits(timeout, 1)
    return build_tree(_value(get_engine("duckdb").explain(con, sql, (), timeout, analyze=analyze)))


def explain_analyze_copy(ws, id_, sql, timeout=5.0) -> list[dict]:
    """ANALYZE executes the query: run it on a disposable copy of the db, never the original."""
    from .workspace import open_ro
    from .experiment import MAX_DB_BYTES
    if os.path.getsize(ws.base_path(id_)) > MAX_DB_BYTES:
        raise Rejected("database too large for an analyze copy")
    eid, path = ws.experiment_copy(id_)
    con = None
    try:
        con = open_ro(path, "duckdb")
        return explain(con, sql, timeout, analyze=True)
    finally:
        if con is not None:
            con.close()
        for p in (path, str(path) + ".wal"):
            if os.path.exists(p):
                os.remove(p)


def _walk(nodes):
    for n in nodes:
        yield n
        yield from _walk(n["children"])


def _lab(n):
    return n['info'].get('Table') or n['name']


def _rows(n):
    return n["actual_rows"] if n["actual_rows"] is not None else n["est_rows"]


def findings(tree: list[dict]) -> list[dict]:
    """Each finding: kind, evidence (cites operator + numbers), node id, table (when the operator names one)."""
    out = []
    ana = any(n["actual_rows"] is not None for n in _walk(tree))

    def add(kind, n, ev):
        out.append({"kind": kind, "evidence": ev, "node": n["id"], "table": (n["info"].get("Table") or "").rsplit(".", 1)[-1] or None})

    for n in _walk(tree):
        nm, ex = n["name"], n["info"]
        if nm == "SEQ_SCAN" and ex.get("Filters"):
            if n["rows_scanned"] is not None:
                if n["rows_scanned"] >= BIG:
                    add("filtered_seq_scan", n, f"SEQ_SCAN {ex.get('Table')} scanned {n['rows_scanned']} rows, produced {n['actual_rows']} (Filters: {ex['Filters']})")
            elif (n["est_rows"] or 0) >= BIG:
                add("filtered_seq_scan", n, f"SEQ_SCAN {ex.get('Table')} Filters: {ex['Filters']}, estimated {n['est_rows']} rows after the filter")
        if ana and nm != "PROJECTION" and "Dynamic Filters" not in ex and n["est_rows"] and n["actual_rows"] is not None and max(n["est_rows"], n["actual_rows"]) >= BIG:
            lo, hi = sorted((max(n["est_rows"], 1), max(n["actual_rows"], 1)))
            if hi / lo >= GAP:
                add("cardinality_gap", n, f"{nm} estimated {n['est_rows']} rows, actual {n['actual_rows']}")
        if nm == "HASH_JOIN" and len(n["children"]) == 2:
            probe, build = n["children"]  # DuckDB builds the hash table on the right child
            p, b = _rows(probe), _rows(build)
            if p is not None and b is not None and b > p and b >= BIG:
                add("hash_build_larger", n, f"HASH_JOIN ({ex.get('Conditions')}) builds on {_lab(build)} with {b} rows, probe side {_lab(probe)} has {p} rows")
        if nm == "ORDER_BY" and (_rows(n) or 0) >= BIG:
            add("sort_without_limit", n, f"ORDER_BY ({ex.get('Order By')}) sorts {_rows(n)} rows; no LIMIT/TOP_N")
        if nm in _CROSS:
            add("cross_product", n, f"{nm} of {' x '.join(str(_rows(c)) for c in n['children'])} rows" + (f" (estimated {n['est_rows']} out)" if n["est_rows"] is not None else ""))
    return out


def diagnose(con, sql, timeout=5.0, tree=None) -> dict:
    tree = tree if tree is not None else explain(con, sql, timeout)
    return {"findings": findings(tree), "indexes": []}
