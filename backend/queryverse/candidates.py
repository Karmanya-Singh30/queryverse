"""Candidate CREATE INDEX statements from query structure (sqlglot) + plan findings + schema. Generates strings only; runs nothing."""
import sqlite3
from sqlglot import exp
from .diagnose import alias_map, diagnose, indexes, parse_select
from .execsql import Rejected

_RANGE = (exp.GT, exp.GTE, exp.LT, exp.LTE, exp.Between)


def q(name: str) -> str:
    return '"' + name.replace('"', '""') + '"'


def _clauses(tree, aliases, cols_of):
    """-> {table: {"eq": {col: clause}, "range": {...}, "order": {...}}}, only plain columns that resolve to one table."""
    def resolve(c):
        if c.table:
            t = aliases.get(c.table)
        else:
            owners = {t for t in set(aliases.values()) if c.name in cols_of[t]}
            t = owners.pop() if len(owners) == 1 else None
        return (t, c.name) if t and c.name in cols_of[t] else None

    out: dict[str, dict[str, dict[str, str]]] = {}

    def add(c, kind, clause):
        r = resolve(c)
        if r:
            out.setdefault(r[0], {"eq": {}, "range": {}, "order": {}})[kind].setdefault(r[1], clause)

    for n in tree.find_all(exp.Column):
        p = n.parent
        if isinstance(p, exp.Ordered):
            add(n, "order", "ORDER BY" if p.find_ancestor(exp.Order) else "GROUP BY")
        elif isinstance(p, exp.Group):
            add(n, "order", "GROUP BY")
        elif isinstance(p, exp.EQ):
            both = isinstance(p.this, exp.Column) and isinstance(p.expression, exp.Column)
            add(n, "eq", "column = column (join key)" if both else "WHERE =")
        elif isinstance(p, exp.In) and p.this is n:
            add(n, "eq", "WHERE IN")
        elif isinstance(p, _RANGE) and p.find_ancestor(exp.Where, exp.Join):
            add(n, "range", "WHERE range")
    return out


def _covered(cols, existing):
    """True if a non-partial existing index on the table already starts with these columns (prefix match)."""
    return any(not e["partial"] and e["columns"][: len(cols)] == cols for e in existing)


def candidates(con: sqlite3.Connection, sql: str, timeout=5.0) -> dict:
    tree = parse_select(sql)  # Rejected on unparseable / non-SELECT
    d = diagnose(con, sql, timeout=timeout)
    schema = {t: [(r[1], (r[2] or "").upper(), r[5]) for r in con.execute(f"pragma table_info({q(t)})")]
              for (t,) in con.execute("select name from sqlite_master where type='table' and name not like 'sqlite_%'")}
    cols_of = {t: {c[0] for c in cs} for t, cs in schema.items()}
    aliases = alias_map(tree, set(schema))
    by_table = _clauses(tree, aliases, cols_of)
    scans = {f["table"]: f for f in d["findings"] if f["kind"] == "full_scan" and f["table"]}
    sorts = [f for f in d["findings"] if f["kind"] == "temp_btree"]
    existing = d["indexes"]
    out = []
    for t, c in by_table.items():
        f = scans.get(t) or (sorts[0] if sorts and c["order"] and not c["eq"] and not c["range"] else None)
        if not f:
            continue  # no plan finding justifies an index on this table
        cols = list(c["eq"]) + list(c["range"])[:1]  # equality columns first, then at most one range column
        why = [{"column": k, "clause": v} for k, v in {**c["eq"], **dict(list(c["range"].items())[:1])}.items()]
        if not c["range"]:
            for k, v in c["order"].items():
                if k not in cols:
                    cols.append(k); why.append({"column": k, "clause": v})
        if not cols:
            continue
        pk = [x for x in schema[t] if x[2]]
        if (len(pk) == 1 and pk[0][1] == "INTEGER" and cols == [pk[0][0]]) or _covered(cols, [e for e in existing if e["table"] == t]):
            continue
        name = "qv_" + t + "_" + "_".join(cols)
        out.append({"table": t, "columns": cols, "name": name,
                    "ddl": f"CREATE INDEX {q(name)} ON {q(t)} ({', '.join(q(x) for x in cols)})",
                    "plan_evidence": f["evidence"], "query_evidence": why})
    return {"candidates": out}
