"""What-If change model: a structured spec, its validation against a read-only connection, and the DDL a runner (W2) executes on a copy.

Nothing here writes to a database. SQLite only (validate refuses other engines through the whatif_schema capability).
Spec: dict with `kind`, `table` and kind-specific fields:
  create_index / drop_index: index, columns (create only)   reorder_index: index, columns (new order)
  drop_column: column      change_type: column, new_type     add_constraint: column, constraint (not_null|unique|check), check (expression text)
"""
import re
from .engine import Rejected

KINDS = {"create_index", "drop_index", "reorder_index", "drop_column", "change_type", "add_constraint"}
TYPES = {"INTEGER", "TEXT", "REAL", "NUMERIC", "BLOB"}
CONSTRAINTS = {"not_null", "unique", "check"}
# scalar builtins plus expression keywords that may precede "("
FUNCS = {"abs", "coalesce", "ifnull", "nullif", "length", "lower", "upper", "substr", "trim", "ltrim", "rtrim", "round",
         "typeof", "instr", "replace", "like", "glob", "iif", "cast", "in", "and", "or", "not", "between", "is", "case",
         "when", "then", "else", "end", "as"}


def q(name) -> str:
    """Quote an identifier: double quotes, embedded quotes doubled."""
    if not isinstance(name, str) or not name or "\x00" in name:
        raise Rejected("invalid identifier")
    return '"' + name.replace('"', '""') + '"'


def _skeleton(expr: str) -> str:
    """The expression with string literals and quoted identifiers blanked; rejects unterminated quotes and unbalanced parens."""
    out, i, depth = [], 0, 0
    while i < len(expr):
        c = expr[i]
        if c in "'\"`[":
            end = "]" if c == "[" else c
            j = i + 1
            while True:
                j = expr.find(end, j)
                if j < 0:
                    raise Rejected("unterminated quote in CHECK expression")
                if end != "]" and expr[j + 1:j + 2] == end:
                    j += 2
                    continue
                break
            out.append(" ")
            i = j + 1
            continue
        depth += (c == "(") - (c == ")")
        if depth < 0:
            raise Rejected("unbalanced parentheses in CHECK expression")
        out.append(c)
        i += 1
    if depth:
        raise Rejected("unbalanced parentheses in CHECK expression")
    return "".join(out)


def _check_expr(con, table, expr):
    if not isinstance(expr, str) or not expr.strip():
        raise Rejected("CHECK expression is empty")
    if len(expr) > 500:
        raise Rejected("CHECK expression is too long")
    sk = _skeleton(expr)
    if ";" in sk or "--" in sk or "/*" in sk:
        raise Rejected("CHECK must be a single expression (no ';' or comments)")
    if re.search(r"\b(select|values|with|raise)\b", sk, re.I):
        raise Rejected("CHECK may not contain subqueries")
    for f in re.findall(r"([A-Za-z_]\w*)\s*\(", sk):
        if f.lower() not in FUNCS:
            raise Rejected(f"function {f} is not allowed in CHECK")
    try:  # compile only: resolves column names, never runs
        con.execute(f"EXPLAIN SELECT ({expr}) FROM {q(table)}")
    except Exception as e:
        raise Rejected(f"CHECK expression does not compile: {e}")


def introspect(con, table) -> dict:
    """Read-only description of one table: columns, indexes, FKs, and the schema SQL of dependent objects."""
    row = con.execute("select sql from sqlite_master where type='table' and name=?", (table,)).fetchone()
    if not row:
        raise Rejected(f"table {table} does not exist")
    cols = [dict(name=r[1], type=r[2], notnull=bool(r[3]), dflt=r[4], pk=r[5], hidden=r[6])
            for r in con.execute("select * from pragma_table_xinfo(?)", (table,))]
    idx = []
    for r in con.execute("select name, \"unique\", origin, partial from pragma_index_list(?)", (table,)).fetchall():
        c = [x[0] for x in con.execute("select name from pragma_index_info(?) order by seqno", (r[0],))]
        sql = con.execute("select sql from sqlite_master where type='index' and name=?", (r[0],)).fetchone()
        idx.append(dict(name=r[0], unique=bool(r[1]), origin=r[2], partial=bool(r[3]), cols=c, sql=sql[0] if sql else None))
    fks = {}
    for r in con.execute("select id, \"table\", \"from\", \"to\", on_update, on_delete from pragma_foreign_key_list(?) order by id, seq", (table,)):
        fks.setdefault(r[0], dict(ref=r[1], frm=[], to=[], upd=r[4], dele=r[5]))
        fks[r[0]]["frm"].append(r[2]); fks[r[0]]["to"].append(r[3])
    trig = [r[0] for r in con.execute("select sql from sqlite_master where type='trigger' and tbl_name=? collate nocase and sql is not null", (table,))]
    views = [(r[0], r[1]) for r in con.execute("select name, sql from sqlite_master where type='view' and sql is not null")]
    vnames = {n.lower() for n, _ in views}
    other = []
    for r in con.execute("select name, sql, tbl_name from sqlite_master where type='trigger' and sql is not null and lower(tbl_name)<>lower(?)", (table,)):
        if r[2].lower() in vnames or re.search(r"(?<!\w)" + re.escape(table) + r"(?!\w)", r[1], re.I):
            other.append((r[0], r[1]))  # INSTEAD OF triggers die with their view; others block the RENAME
    names = {r[0].lower() for r in con.execute("select name from sqlite_master")}
    return dict(table=table, sql=row[0] or "", columns=cols, indexes=idx, fks=list(fks.values()), triggers=trig, views=views, other_triggers=other, names=names)


def _cols(spec, schema_cols, key="columns"):
    cols = spec.get(key)
    if not isinstance(cols, list) or not cols or not all(isinstance(c, str) for c in cols):
        raise Rejected("columns must be a non-empty list of names")
    if len(set(cols)) != len(cols):
        raise Rejected("duplicate column in list")
    for c in cols:
        if c not in schema_cols:
            raise Rejected(f"column {c} does not exist")
    return cols


def validate(con, spec, engine) -> dict:
    """Raise Rejected with a plain message if the spec is unusable; return the table's introspected schema for statements()."""
    engine.require("whatif_schema")
    if not isinstance(spec, dict):
        raise Rejected("spec must be an object")
    kind, table = spec.get("kind"), spec.get("table")
    if kind not in KINDS:
        raise Rejected(f"unknown kind {kind!r}")
    if not isinstance(table, str) or not table:
        raise Rejected("table is required")
    s = introspect(con, table)
    if s["sql"] == "" or not s["columns"]:
        raise Rejected(f"{table} is not an ordinary table")
    names = [c["name"] for c in s["columns"]]
    idx = {i["name"]: i for i in s["indexes"]}
    if kind in ("create_index", "drop_index", "reorder_index"):
        name = spec.get("index")
        if not isinstance(name, str) or not name:
            raise Rejected("index name is required")
        if kind == "create_index":
            if name.lower().startswith("sqlite_"):
                raise Rejected("index name may not start with sqlite_")
            if con.execute("select 1 from sqlite_master where lower(name)=lower(?)", (name,)).fetchone():
                raise Rejected(f"{name} already exists")
            _cols(spec, names)
        else:
            i = idx.get(name)
            if not i or i["sql"] is None:
                raise Rejected(f"index {name} does not exist on {table}")
            if kind == "reorder_index":
                new = _cols(spec, names)
                if len(i["cols"]) < 2 or sorted(new) != sorted(i["cols"]) or new == i["cols"]:
                    raise Rejected("reorder needs a composite index and a different order of the same columns")
                if i["partial"] or re.search(r"\b(desc|collate)\b", i["sql"], re.I):
                    raise Rejected("partial, DESC or COLLATE indexes cannot be reordered")
        return s
    col = spec.get("column")
    if col not in names:
        raise Rejected(f"column {col!r} does not exist on {table}")
    if kind == "drop_column":
        if len(names) == 1:
            raise Rejected("cannot drop the only column")
        return s
    if kind == "change_type":
        t = str(spec.get("new_type", "")).upper()
        if t not in TYPES:
            raise Rejected(f"type must be one of {', '.join(sorted(TYPES))}")
        if next(c for c in s["columns"] if c["name"] == col)["pk"]:
            raise Rejected("cannot change the type of a primary key column")
    else:
        c = spec.get("constraint")
        if c not in CONSTRAINTS:
            raise Rejected("constraint must be not_null, unique or check")
        if c == "check":
            _check_expr(con, table, spec.get("check"))
        elif c == "not_null" and next(x for x in s["columns"] if x["name"] == col)["notnull"]:
            raise Rejected(f"{col} is already NOT NULL")
    return s


def _create_table(s, new_name, spec):
    """CREATE TABLE text rebuilt from introspection. Refuses what it cannot reproduce rather than dropping it silently."""
    if re.search(r"\b(check|autoincrement|without\s+rowid|generated|constraint)\b", s["sql"], re.I):
        raise Rejected("rebuild would lose CHECK/AUTOINCREMENT/WITHOUT ROWID/generated/named constraints on this table")
    if any(c["hidden"] for c in s["columns"]):
        raise Rejected("rebuild cannot reproduce hidden or generated columns")
    pks = sorted((c for c in s["columns"] if c["pk"]), key=lambda c: c["pk"])
    col, kind = spec["column"], spec["kind"]
    parts = []
    for c in s["columns"]:
        t = spec["new_type"].upper() if kind == "change_type" and c["name"] == col else c["type"]
        d = q(c["name"]) + (" " + t if t else "")
        if len(pks) == 1 and c["pk"]:
            d += " PRIMARY KEY"
        if c["notnull"] or (kind == "add_constraint" and spec["constraint"] == "not_null" and c["name"] == col):
            d += " NOT NULL"
        if c["dflt"] is not None:
            d += " DEFAULT " + c["dflt"]  # from the database's own schema, not from the spec
        parts.append(d)
    if len(pks) > 1:
        parts.append("PRIMARY KEY (" + ", ".join(q(c["name"]) for c in pks) + ")")
    for i in s["indexes"]:
        if i["origin"] == "u":
            parts.append("UNIQUE (" + ", ".join(q(c) for c in i["cols"]) + ")")
    for f in s["fks"]:
        to = f" ({', '.join(q(c) for c in f['to'])})" if all(f["to"]) else ""
        parts.append(f"FOREIGN KEY ({', '.join(q(c) for c in f['frm'])}) REFERENCES {q(f['ref'])}{to}"
                     f" ON UPDATE {f['upd']} ON DELETE {f['dele']}")
    if kind == "add_constraint" and spec["constraint"] == "unique":
        parts.append(f"UNIQUE ({q(col)})")
    if kind == "add_constraint" and spec["constraint"] == "check":
        parts.append(f"CHECK ({spec['check']})")
    return f"CREATE TABLE {q(new_name)} (" + ", ".join(parts) + ")"


def statements(spec, schema) -> dict:
    """{"statements": [DDL...], "count_sql": {name: read-only SELECT counting rows the change would lose or violate}}."""
    kind, t = spec["kind"], spec["table"]
    if kind == "create_index":
        return dict(statements=[f"CREATE INDEX {q(spec['index'])} ON {q(t)} ({', '.join(q(c) for c in spec['columns'])})"], count_sql={})
    if kind == "drop_index":
        return dict(statements=[f"DROP INDEX {q(spec['index'])}"], count_sql={})
    if kind == "reorder_index":
        i = next(x for x in schema["indexes"] if x["name"] == spec["index"])
        return dict(statements=[f"DROP INDEX {q(i['name'])}",
                                f"CREATE {'UNIQUE ' if i['unique'] else ''}INDEX {q(i['name'])} ON {q(t)} ({', '.join(q(c) for c in spec['columns'])})"],
                    count_sql={})
    if kind == "drop_column":  # SQLite refuses for indexed/PK/UNIQUE/view/trigger/CHECK/FK columns; W2 reports the engine's error
        return dict(statements=[f"ALTER TABLE {q(t)} DROP COLUMN {q(spec['column'])}"], count_sql={})
    col = spec["column"]
    new = t + "_whatif_new"
    while new.lower() in schema["names"]:
        new += "_"
    cols = [c["name"] for c in schema["columns"]]
    sel = ", ".join(f"CAST({q(c)} AS {spec['new_type'].upper()})" if kind == "change_type" and c == col else q(c) for c in cols)
    stmts = ["PRAGMA foreign_keys=OFF", "BEGIN"]  # foreign_keys must be set outside a transaction; W2 runs the first before BEGIN
    stmts += [f"DROP TRIGGER {q(n)}" for n, _ in schema["other_triggers"]]
    stmts += [f"DROP VIEW {q(n)}" for n, _ in schema["views"]]
    stmts += [_create_table(schema, new, spec),
              f"INSERT INTO {q(new)} ({', '.join(q(c) for c in cols)}) SELECT {sel} FROM {q(t)}",
              f"DROP TABLE {q(t)}", f"ALTER TABLE {q(new)} RENAME TO {q(t)}"]
    stmts += [i["sql"] for i in schema["indexes"] if i["sql"]] + schema["triggers"] + [v for _, v in schema["views"]] + [v for _, v in schema["other_triggers"]]
    stmts += ["PRAGMA foreign_key_check", "COMMIT", "PRAGMA foreign_keys=ON"]
    cnt = {}
    c = q(col)
    if kind == "change_type":
        nt = spec["new_type"].upper()
        if nt == "INTEGER":
            cnt["lossy"] = f"SELECT count(*) FROM {q(t)} WHERE {c} IS NOT NULL AND CAST(CAST({c} AS INTEGER) AS TEXT) <> CAST({c} AS TEXT)"
        elif nt in ("REAL", "NUMERIC"):
            cnt["lossy"] = (f"SELECT count(*) FROM {q(t)} WHERE typeof({c}) IN ('text','blob') "
                            f"AND CAST(CAST({c} AS REAL) AS TEXT) NOT IN (CAST({c} AS TEXT), CAST({c} AS TEXT)||'.0')")
    elif spec["constraint"] == "not_null":
        cnt["would_violate"] = f"SELECT count(*) FROM {q(t)} WHERE {c} IS NULL"
    elif spec["constraint"] == "unique":
        cnt["would_violate"] = f"SELECT count(*) FROM (SELECT {c} FROM {q(t)} WHERE {c} IS NOT NULL GROUP BY {c} HAVING count(*) > 1)"
    else:  # a NULL result passes a CHECK
        cnt["would_violate"] = f"SELECT count(*) FROM {q(t)} WHERE ({spec['check']}) IS NOT NULL AND NOT ({spec['check']})"
    return dict(statements=stmts, count_sql=cnt)
