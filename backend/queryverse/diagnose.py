"""Findings from the plan tree + index inspection. Plan text and schema only; no cost claims (SQLite gives none)."""
import re
import sqlite3
from .plan import explain

_TARGET = re.compile(r'^(?:SCAN|SEARCH)\s+(?:TABLE\s+)?("[^"]+"|\S+)')


def indexes(con: sqlite3.Connection) -> list[dict]:
    out = []
    for (t,) in con.execute("select name from sqlite_master where type='table' and name not like 'sqlite_%' order by name"):
        q = t.replace('"', '""')
        for _, name, unique, origin, partial in con.execute(f'pragma index_list("{q}")'):
            cols = [r[2] for r in con.execute(f'pragma index_info("{name.replace(chr(34), chr(34) * 2)}")')]
            out.append({"table": t, "name": name, "columns": cols, "unique": bool(unique), "origin": origin, "partial": bool(partial)})
    return out


def _walk(nodes):
    for n in nodes:
        yield n
        yield from _walk(n["children"])


def findings(tree: list[dict], tables: set[str]) -> list[dict]:
    """Each finding: kind, evidence (the exact plan line), plan node id, table (None when the plan names an alias)."""
    out = []
    for n in _walk(tree):
        d = n["detail"]
        m = _TARGET.match(d)
        tgt = m.group(1).strip('"') if m else None
        base = {"evidence": d, "node": n["id"], "table": tgt if tgt in tables else None}
        if n["full_scan"]:
            out.append({"kind": "full_scan", **base})
        elif n["op"] in ("scan", "search") and "USING INDEX" in d:  # COVERING INDEX lines say "USING COVERING INDEX"
            out.append({"kind": "index_not_covering", **base})
        if d.startswith("USE TEMP B-TREE"):
            out.append({"kind": "temp_btree", **base})
    return out


def diagnose(con: sqlite3.Connection, sql: str, timeout=5.0) -> dict:
    tree = explain(con, sql, timeout=timeout)
    idx = indexes(con)
    return {"findings": findings(tree, {i["table"] for i in idx} | _tables(con)), "indexes": idx}


def _tables(con):
    return {r[0] for r in con.execute("select name from sqlite_master where type='table'")}
