"""Static predictions for a What-If change, read from the current plan and the SQL text only. Nothing is applied or executed.

Words are limited on purpose: no timings, no speedup numbers, no "equivalent". Each prediction says "likely"/"may"/"will" only where the
rule proves the claim from the plan or the parse tree, and carries its basis. predict_outcome() then scores them against a measured workload run.
Rules: scan_to_search (R1), dropped_index_used (R2), dropped_column_referenced (R3), growth_class (R4, plan shape only, SQLite or DuckDB).
"""
import re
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
    """Parse facts about one query: sources by alias, whether sources are opaque (CTE/subquery), select aliases."""
    def __init__(self, con, sql):
        self.tree = sqlglot.parse_one(sql, read="sqlite")
        self.amap = {}
        self.count = {}
        for t in self.tree.find_all(exp.Table):
            self.amap[(t.alias_or_name or "").lower()] = t.name.lower()
            self.count[t.name.lower()] = self.count.get(t.name.lower(), 0) + 1
        self.opaque = any(True for _ in self.tree.find_all(exp.CTE, exp.Subquery))
        self.cols = {}
        for tn in self.count:
            try:
                self.cols[tn] = _tcols(con, tn)
            except Exception:  # unknown table or CTE name: treated as opaque
                self.cols[tn] = set(); self.opaque = True
        self.sel_alias = {a.alias.lower() for a in self.tree.find_all(exp.Alias)}

    def alias_of(self, col, table):
        """The alias of `table` this Column refers to, "?" if it may refer to it, None if it does not."""
        q = col.table.lower()
        if q:
            return q if self.amap.get(q) == table else None
        n = col.name.lower()
        if n not in self.cols.get(table, ()):
            return None
        if any(n in c for t, c in self.cols.items() if t != table) or self.count[table] > 1 or n in self.sel_alias:
            return "?"
        return "?" if self.opaque else next(a for a, t in self.amap.items() if t == table)


def _lead_preds(q, table, lead):
    """Aliases of `table` where an equality/range/IN predicate or join key sits on column `lead`, outside OR/NOT, and the reference is certain."""
    out = set()
    for p in q.tree.find_all(*_PRED, exp.Between, exp.In):
        if p.find_ancestor(exp.Or, exp.Not):
            continue
        sides = [p.this, p.args.get("expression")] if isinstance(p, exp.EQ) else [p.this]
        for s in sides:
            if isinstance(s, exp.Column) and s.name.lower() == lead.lower():
                a = q.alias_of(s, table)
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
        while k < len(new) and new[k] in cols:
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
    if t not in q.count:
        return out
    for c in q.tree.find_all(exp.Column):
        if c.name.lower() == col:
            a = q.alias_of(c, t)
            if a:
                sure = a != "?"
                out.append(_p("dropped_column_referenced",
                              f"The query {'will' if sure else 'may'} fail: it {'references' if sure else 'may reference'} {spec['column']}, which the change drops.",
                              "Parse tree: a column reference named " + spec["column"] + (" is qualified to this table." if c.table else
                              " resolves to this table." if sure else " may resolve to this table (ambiguous name, alias or subquery)."),
                              mode="explicit", strength="will" if sure else "may"))
                break
    for s in q.tree.find_all(exp.Star):
        if isinstance(s.parent, exp.Count):
            continue
        qual = s.parent.table.lower() if isinstance(s.parent, exp.Column) else ""
        if (qual and q.amap.get(qual) == t) or (not qual and t in q.count):
            out.append(_p("dropped_column_referenced", f"The result shape changes: SELECT * also returns {spec['column']} today and will not after the change.",
                          "Parse tree: the query selects all columns of this table.", mode="star", strength="will"))
            break
    return out


def _r4(plan):
    nodes = list(_walk(plan))
    scans = [n for n in nodes if n["full_scan"]]
    sort = any("TEMP B-TREE" in n["detail"] or n.get("name") in ("ORDER_BY", "TOP_N") for n in nodes)
    if len(scans) > 1:
        c, cls = "Work likely grows with the product of the sizes of the scanned tables as rows grow.", "product"
        b = "Plan shows more than one full scan, so a join without an index probes one scan per row of the other."
    elif sort:
        c, cls = "Work likely grows roughly as n log n as rows grow.", "n_log_n"
        b = "Plan sorts without an index (a temp sort step)."
    elif scans:
        c, cls = "Work likely grows roughly linearly as rows grow.", "linear"
        b = "Plan shows one full scan and no sort step."
    else:
        return []
    return [_p("growth_class", c, b + " Growth class only; no size or time is implied.", cls=cls)]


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
    for sql in queries:
        plan = plan_duckdb.explain(con, sql) if eng.name == "duckdb" else explain(con, sql, engine=eng.name)
        preds = []
        if sqlite and kind in ("create_index", "reorder_index", "drop_index", "drop_column"):
            try:
                q = _Q(con, sql)
            except SqlglotError as e:
                per.append({"sql": sql, "predictions": _r4(plan), "skipped": f"could not parse the query: {e}"})
                continue
            if kind in ("create_index", "reorder_index"):
                preds += _r1(q, plan, spec, schema)
            if kind in ("drop_index", "reorder_index"):
                preds += _r2(plan, spec, schema)
            if kind == "drop_column":
                preds += _r3(q, spec)
        per.append({"sql": sql, "predictions": preds + _r4(plan)})
    return {"badge": "PREDICTION", "per_query": per, "note": note}


def _obs(p, q):
    """(observed, detail) for one prediction against one workload query result."""
    rule, c = p["rule"], p["check"]
    if rule == "growth_class":
        return "not testable", "growth over table size is not observable in one workload run"
    state = q.get("state")
    if rule == "dropped_column_referenced":
        if state == "breaks":
            return "held", "the query failed on the changed copy"
        if state != "ok":
            return "not testable", "the changed copy was not available"
        if c["mode"] == "star":
            eq = q.get("multiset_equal")
            return (("did not hold", "the rows are the same on this data") if eq else ("held", "the rows differ on this data")) if eq is not None else ("not testable", "result was truncated")
        return ("not testable", "the query still ran; a 'may' claim is not refuted by that") if c["strength"] == "may" else ("did not hold", "the query still ran")
    if state != "ok":
        return "not testable", "the query did not run on both sides"
    if rule == "scan_to_search":
        got = c["alias"] in [a.lower() for a in q["plan_diff"]["scan_to_search"]]
        return ("held", f"{c['alias']} went from scan to search") if got else ("did not hold", f"{c['alias']} did not go from scan to search")
    before, after = _index_uses(q["plan_before"], c["index"]), _index_uses(q["plan_after"], c["index"])
    if not before:
        return "not testable", "the measured plan did not use the index before the change"
    if c["mode"] == "drop":
        return ("held", "the index is gone and the plan changed") if not after else ("did not hold", "the index still appears in the plan")
    if not after:
        return "held", "the plan no longer uses the index"
    return (("held", "the plan constrains fewer columns of the index") if len(after[0]) < len(before[0]) else ("did not hold", "the plan constrains as many columns as before"))


def predict_outcome(predictions, workload_result) -> dict:
    """Score a predict() result against a run_workload() result for the same queries, in the same order. Unknown = not testable."""
    pq, wq = predictions["per_query"], workload_result["queries"]
    if len(pq) != len(wq):
        raise Rejected("predictions and workload cover a different number of queries")
    out, n = [], {"held": 0, "not_held": 0, "not_testable": 0}
    for a, q in zip(pq, wq):
        rows = []
        for p in a["predictions"]:
            try:
                o, d = _obs(p, q)
            except Exception:  # an unexpected plan shape must never read as "held"
                o, d = "not testable", "the measured plan could not be read"
            n[{"held": "held", "did not hold": "not_held"}.get(o, "not_testable")] += 1
            rows.append({"rule": p["rule"], "predicted": p["claim"], "observed": o, "detail": d})
        out.append({"sql": a["sql"], "outcomes": rows})
    return {"badge": "PREDICTION SCORECARD", "per_query": out, "counts": n}
