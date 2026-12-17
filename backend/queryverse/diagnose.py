"""Findings from the plan tree + index inspection. Plan text and schema only; no cost claims (SQLite gives none)."""
import re
import sqlite3
import sqlglot
from sqlglot import exp
from .execsql import Rejected
from .plan import explain

_HEAD = re.compile(r"^(?:SCAN|SEARCH)\s+(?:TABLE\s+)?")


def _target(detail: str, names) -> str | None:
    """EQP prints names unquoted, so match against known table/alias names (longest first) instead of tokenising."""
    m = _HEAD.match(detail)
    rest = detail[m.end():] if m else ""
    for n in sorted(names, key=len, reverse=True):
        if rest == n or rest.startswith(n + " "):
            return n
    return None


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


def parse_select(sql: str) -> exp.Select:
    try:
        t = sqlglot.parse_one(sql, read="sqlite")
    except sqlglot.errors.SqlglotError as e:
        raise Rejected(f"could not parse SQL: {str(e).splitlines()[0][:200]}")
    if not isinstance(t, exp.Select):
        raise Rejected("only a single SELECT can be analysed")
    return t


def alias_map(tree: exp.Select, tables: set[str]) -> dict[str, str]:
    """alias-or-name -> real table; an alias used for two different tables (subqueries) is dropped as ambiguous."""
    m: dict[str, str] = {}
    bad = set()
    for t in tree.find_all(exp.Table):
        if t.name not in tables:
            continue  # CTE names etc.
        k = t.alias_or_name
        if m.setdefault(k, t.name) != t.name:
            bad.add(k)
    return {k: v for k, v in m.items() if k not in bad}


def findings(tree: list[dict], tables: set[str], aliases: dict[str, str] | None = None) -> list[dict]:
    """Each finding: kind, evidence (the exact plan line), plan node id, table (None when the plan names an alias)."""
    out = []
    for n in _walk(tree):
        d = n["detail"]
        tgt = _target(d, set(tables) | set(aliases or {}))
        base = {"evidence": d, "node": n["id"], "table": (aliases or {}).get(tgt) or (tgt if tgt in tables else None)}
        if n["full_scan"]:
            out.append({"kind": "full_scan", **base})
        elif n["op"] in ("scan", "search") and "USING INDEX" in d:  # COVERING INDEX lines say "USING COVERING INDEX"
            out.append({"kind": "index_not_covering", **base})
        if d.startswith("USE TEMP B-TREE"):
            out.append({"kind": "temp_btree", **base})
    return out


def diagnose(con: sqlite3.Connection, sql: str, timeout=5.0) -> dict:
    tree = explain(con, sql, timeout=timeout)
    tables = _tables(con)
    try:
        aliases = alias_map(parse_select(sql), tables)
    except Rejected:
        aliases = {}  # plan-based findings still work without the parse
    return {"findings": findings(tree, tables, aliases), "indexes": indexes(con)}


def _tables(con):
    return {r[0] for r in con.execute("select name from sqlite_master where type='table'")}
