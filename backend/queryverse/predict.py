"""Static predictions for a What-If change, read from the current plan and the SQL text only. Nothing is applied or executed.

Words are limited on purpose: no timings, no speedup numbers, no "equivalent". Each prediction says "likely"/"may"/"will" only where the
rule proves the claim from the plan or the parse tree, and carries its basis. predict_outcome() then scores them against a measured workload run.
Rules: scan_to_search (R1), dropped_index_used (R2), dropped_column_referenced (R3), growth_class (R4, plan shape only, SQLite or DuckDB).
"""
import hashlib, json, re
import sqlglot
from sqlglot import exp
from sqlglot.errors import SqlglotError
from . import experiment as X, whatif
from .arena import _walk
from .engine import Rejected, get_engine
from . import plan_duckdb
from .plan import explain

MAX_QUERIES = 10
NOTE = ("Static reading of the current plan and the SQL text; nothing was applied or run. Each prediction is a claim to check against a "
        "measured workload run, not a result.")
_IDX = re.compile(r"USING (?:COVERING )?INDEX (\S+)(?: \((.*)\))?\s*$")
_PRED = (exp.EQ, exp.GT, exp.GTE, exp.LT, exp.LTE)


def _p(rule, claim, basis, **check):
    return {"rule": rule, "claim": claim, "basis": basis, "check": check}


def _plan_alias(n) -> str:
    t = n["detail"].split()
    return t[1].lower() if len(t) > 1 else ""


def _index_uses(nodes, index) -> list:
    """For each plan step using `index`: the columns its constraint names (empty for a plain index scan)."""
    out = []
    for n in _walk(nodes):
        m = _IDX.search(n["detail"])
        if m and m.group(1).strip('"').lower() == index.lower():
            cols = []
            for part in (m.group(2) or "").split(" AND "):
                c = re.match(r"\s*(\w+)", part)
                if c and c.group(1) not in cols:
                    cols.append(c.group(1))
            out.append(cols)
    return out


def _tcols(con, table) -> set:
    return {r[0].lower() for r in con.execute("select name from pragma_table_xinfo(?)", (table,))}


class _Q:
    """Parse facts about one query. Names are resolved scope by scope (each SELECT sees its own FROM/JOIN sources, then enclosing SELECTs);
    CTE names, subqueries and tables the database does not know are opaque sources."""
    def __init__(self, con, sql):
        self.tree = sqlglot.parse_one(sql, read="sqlite")
        self.ctes = {c.alias.lower() for c in self.tree.find_all(exp.CTE)}
        self.cols = {}
        for t in self.tree.find_all(exp.Table):
            n = t.name.lower()
            if n not in self.ctes and n not in self.cols:
                try:
                    self.cols[n] = _tcols(con, n) or None
                except Exception:  # unknown table: opaque
                    self.cols[n] = None

    def sources(self, sel) -> dict:
        """alias -> table name, or None when the source is opaque (subquery, CTE, unknown table, anything else)."""
        out = {}
        for i, f in enumerate([sel.args.get("from_")] + [j for j in sel.args.get("joins") or []]):
            n = f.this if f is not None else None
            if n is None:
                continue
            if isinstance(n, exp.Table) and n.name.lower() not in self.ctes and self.cols.get(n.name.lower()):
                out[(n.alias_or_name or "").lower()] = n.name.lower()
            else:
                out[(getattr(n, "alias_or_name", "") or f"#{i}").lower()] = None
        return out

    def resolve(self, col, table):
        """The alias of `table` that Column `col` refers to; "?" if it may refer to it; None if it does not."""
        qual, name, hedge = col.table.lower(), col.name.lower(), False
        sel = col.find_ancestor(exp.Select)
        while sel is not None:
            src = self.sources(sel)
            if qual:
                if qual in src:
                    return None if src[qual] != table else ("?" if hedge else qual)
            else:
                has = [a for a, t in src.items() if t == table]
                alias_hit = name in {a.alias.lower() for a in sel.expressions if isinstance(a, exp.Alias)}
                others = any(t != table and t and name in self.cols[t] for t in src.values())
                opaque = any(t is None for t in src.values())
                if has and name in self.cols[table]:
                    return "?" if (len(has) > 1 or others or opaque or alias_hit or hedge) else has[0]
                if others and not alias_hit:
                    return None
                hedge = hedge or opaque or alias_hit
            sel = sel.find_ancestor(exp.Select)
        return None


def _lead_preds(q, table, lead):
    """Aliases of `table` where an equality/range/IN predicate or join key sits on column `lead`, outside OR/NOT, and the reference is certain."""
    out = set()
    for p in q.tree.find_all(*_PRED, exp.Between, exp.In):
        if p.find_ancestor(exp.Or, exp.Not):
            continue
        sides = [p.this, p.args.get("expression")] if isinstance(p, exp.EQ) else [p.this]
        for s in sides:
            if isinstance(s, exp.Column) and s.name.lower() == lead.lower():
                a = q.resolve(s, table)
                if a and a != "?":
                    out.add(a)
    return out


def _r1(q, plan, spec, schema):
    lead = spec["columns"][0]
    if spec["kind"] == "reorder_index":
        old = next(i for i in schema["indexes"] if i["name"] == spec["index"])["cols"]
        if old[0].lower() == lead.lower():
            return []
    hits = _lead_preds(q, spec["table"].lower(), lead)
    return [_p("scan_to_search", f"The plan may switch from a full scan of {spec['table']} (as {a}) to an index search.",
               f"Today's plan scans {a} in full, and the query compares its column {lead}, the leading column of the "
               f"{'new' if spec['kind'] == 'create_index' else 'reordered'} index, in an equality, range or join condition.",
               alias=a)
            for n in _walk(plan) if n["full_scan"] and (a := _plan_alias(n)) in hits]


def _r2(plan, spec, schema):
    uses = _index_uses(plan, spec["index"])
    if not uses:
        return []
    if spec["kind"] == "drop_index":
        return [_p("dropped_index_used", f"The plan uses index {spec['index']} today; after the drop it will fall back to a scan or another index.",
                   f"Today's plan names {spec['index']} in a plan step.", index=spec["index"], mode="drop")]
    new, out = spec["columns"], []
    for cols in uses:
        k = 0
        while k < len(new) and new[k].lower() in {c.lower() for c in cols}:
            k += 1
        if cols and k < len(cols):
            out.append(_p("dropped_index_used", f"The plan uses index {spec['index']} on ({', '.join(cols)}) today; after the reorder it may match fewer "
                          f"of those columns, so it may fall back to a scan or another index.",
                          f"Today's plan constrains {', '.join(cols)} through {spec['index']}; the new order lets only its leading columns match.",
                          index=spec["index"], mode="reorder"))
            break
    return out


def _r3(q, spec):
    t, col, out = spec["table"].lower(), spec["column"].lower(), []
    for c in q.tree.find_all(exp.Column):
        if c.name.lower() == col and not isinstance(c.this, exp.Star):
            a = q.resolve(c, t)
            if a:
                sure = a != "?"
                out.append(_p("dropped_column_referenced",
                              f"The query {'will' if sure else 'may'} fail: it {'references' if sure else 'may reference'} {spec['column']}, which the change drops.",
                              "Parse tree: a column reference named " + spec["column"] + (" is qualified to this table." if c.table else
                              " resolves to this table." if sure else " may resolve to this table (ambiguous name, alias or subquery)."),
                              mode="explicit", strength="will" if sure else "may"))
                break
    top = q.tree
    if isinstance(top, exp.Select):  # a star only changes the result shape when it is in the outermost select list
        src = q.sources(top)
        for s in top.expressions:
            st = s if isinstance(s, exp.Star) else s.this if isinstance(s, exp.Column) and isinstance(s.this, exp.Star) else None
            if st is not None and ((s is st and t in src.values()) or (s is not st and src.get(s.table.lower()) == t)):
                out.append(_p("dropped_column_referenced", f"The result shape changes: SELECT * also returns {spec['column']} today and will not after the change.",
                              "Parse tree: the outermost select list takes all columns of this table.", mode="star", strength="will", column=spec["column"]))
                break
    return out


def _side_scans(ns) -> bool:
    """Two or more full scans side by side under one parent (SQLite lists the tables of one join loop as siblings)."""
    return sum(n["full_scan"] for n in ns) >= 2 or any(_side_scans(n["children"]) for n in ns)


def _r4(plan, duck=False):
    nodes = list(_walk(plan))
    scans = [n for n in nodes if n["full_scan"]]
    sort = any("TEMP B-TREE" in n["detail"] or n.get("name") in ("ORDER_BY", "TOP_N") for n in nodes)
    nl = any(n.get("name") in ("NESTED_LOOP_JOIN", "BLOCKWISE_NL_JOIN", "CROSS_PRODUCT", "PIECEWISE_MERGE_JOIN") for n in nodes)
    if len(scans) > 1 and (nl if duck else _side_scans(plan)):
        c, cls = "Work likely grows with the product of the sizes of the scanned tables as rows grow.", "product"
        b = "Plan shows full scans of more than one table in one join, with no index to search, so it may rescan one table for each row of the other."
    elif sort:
        c, cls = "Work likely grows roughly as n log n as rows grow.", "n_log_n"
        b = "Plan sorts without an index (a sort step)."
    elif scans:
        c, cls = "Work likely grows roughly linearly as rows grow.", "linear"
        b = "Plan shows full scans and no sort step, and no join that rescans a table."
    else:
        return []
    return [_p("growth_class", c, b + " Growth class only; no size or time is implied.", cls=cls)]


def _pairing(spec, queries) -> str:
    return hashlib.sha256(json.dumps({"change": spec, "sql": list(queries)}, sort_keys=True, default=str).encode()).hexdigest()


def _check_select(sql):
    try:
        t = sqlglot.parse_one(sql, read="sqlite")
    except SqlglotError:
        return  # the engine's own explain decides
    if not isinstance(t, exp.Query):
        raise Rejected("only SELECT queries can be predicted")


def predict(con, queries, spec, engine=None) -> dict:
    eng = get_engine(engine)
    eng.require("whatif_predict")
    if not isinstance(queries, (list, tuple)) or not 1 <= len(queries) <= MAX_QUERIES:
        raise Rejected(f"a prediction needs 1..{MAX_QUERIES} queries")
    if any(not isinstance(s, str) or len(s) > X.MAX_SQL for s in queries):
        raise Rejected(f"each query must be a string of at most {X.MAX_SQL} characters")
    sqlite = eng.capabilities.get("whatif_schema")
    schema = whatif.validate(con, spec, eng) if sqlite else None
    kind, per, note = (spec or {}).get("kind") if sqlite else None, [], NOTE
    if not sqlite:
        note += " On this engine only the growth-class rule runs."
    elif kind not in ("create_index", "reorder_index", "drop_index", "drop_column"):
        note += " No rule covers this change kind; only the growth-class rule runs."
    duck = eng.name == "duckdb"
    for sql in queries:
        _check_select(sql)
        plan = plan_duckdb.explain(con, sql) if eng.name == "duckdb" else explain(con, sql, engine=eng.name)
        preds = []
        if sqlite and kind in ("create_index", "reorder_index", "drop_index", "drop_column"):
            try:
                q = _Q(con, sql)
            except SqlglotError:
                per.append({"sql": sql, "predictions": _r4(plan, duck), "skipped": "the query could not be parsed, so only the growth-class rule ran"})
                continue
            if kind in ("create_index", "reorder_index"):
                preds += _r1(q, plan, spec, schema)
            if kind in ("drop_index", "reorder_index"):
                preds += _r2(plan, spec, schema)
            if kind == "drop_column":
                preds += _r3(q, spec)
        per.append({"sql": sql, "predictions": preds + _r4(plan, duck)})
    return {"badge": "PREDICTION", "per_query": per, "note": note, "change": spec, "pairing": _pairing(spec, queries)}


def _obs(p, q):
    """(observed, detail) for one prediction against one workload query result."""
    rule, c = p["rule"], p["check"]
    if rule == "growth_class":
        return "not testable", "growth over table size is not observable in one workload run"
    state = q.get("state")
    if rule == "dropped_column_referenced":
        if c["mode"] == "star":  # shape is judged from column lists only; row counts and row equality say nothing about it
            b, a = q.get("columns_before"), q.get("columns_after")
            if state != "ok" or not isinstance(b, list) or not isinstance(a, list):
                return "not testable", "the workload result has no column lists for this query"
            had, has = c["column"].lower() in [x.lower() for x in b], c["column"].lower() in [x.lower() for x in a]
            return (("held", "the column is in the result before and not after") if had and not has else
                    ("did not hold", "the column is still in the result") if has else ("not testable", "the column was not in the result before"))
        if state == "breaks":
            return "held", "the query failed on the changed copy (cause not checked)"
        if state != "ok":
            return "not testable", "the changed copy was not available"
        return ("not testable", "the query still ran; a 'may' claim is not refuted by that") if c["strength"] == "may" else ("did not hold", "the query still ran")
    if state != "ok":
        return "not testable", "the query did not run on both sides"
    if rule == "scan_to_search":
        got = c["alias"] in [a.lower() for a in q["plan_diff"]["scan_to_search"]]
        return ("held", f"{c['alias']} went from scan to search") if got else ("did not hold", f"{c['alias']} did not go from scan to search")
    before, after = _index_uses(q["plan_before"], c["index"]), _index_uses(q["plan_after"], c["index"])
    if not before:
        return "not testable", "the measured plan did not use the index before the change"
    if c["mode"] == "drop":  # the index cannot appear after a drop, so only a changed plan is evidence
        return ("held", "the index is no longer in the plan and the plan changed") if q["plan_diff"]["changed"] and not after else ("not testable", "the plan did not change")
    if not after:
        return "held", "the plan no longer uses the index"
    return (("held", "the plan constrains fewer columns of the index") if len(after[0]) < len(before[0]) else ("did not hold", "the plan constrains as many columns as before"))


def predict_outcome(predictions, workload_result) -> dict:
    """Score a predict() result against a run_workload() result. The workload must be for the same queries, in order, and the same change;
    otherwise everything is not testable. Unknown = not testable."""
    pq, wq = predictions["per_query"], (workload_result or {}).get("queries") or []
    spec = ((workload_result or {}).get("change") or {}).get("spec")
    paired = (len(pq) == len(wq) and predictions.get("pairing") is not None
              and _pairing(spec, [q.get("sql") for q in wq]) == predictions["pairing"])
    out, n = [], {"held": 0, "not_held": 0, "not_testable": 0}
    for i, a in enumerate(pq):
        rows = []
        for p in a["predictions"]:
            try:
                o, d = _obs(p, wq[i]) if paired else ("not testable", "workload does not match this prediction")
            except Exception:  # an unexpected plan shape must never read as "held"
                o, d = "not testable", "the measured plan could not be read"
            n[{"held": "held", "did not hold": "not_held"}.get(o, "not_testable")] += 1
            rows.append({"rule": p["rule"], "predicted": p["claim"], "observed": o, "detail": d})
        out.append({"sql": a["sql"], "outcomes": rows})
    return {"badge": "PREDICTION SCORECARD", "per_query": out, "counts": n}
