"""Rewrite generator for the Optimisation Arena: alternative SELECTs for one query, each with explicit risk notes.

Nothing here claims a rewrite is "equivalent". Every alternative carries `equivalence_claim` = not verified; only the
Arena (arena.py) can say "same result on this data" after running it. Rewrites are conservative: when a precondition
cannot be established (name capture, aggregates, LIMIT in the subquery, ...) the rewrite is listed under `skipped` with the reason.
"""
import contextvars, re
import sqlglot
from sqlglot.errors import SqlglotError
from sqlglot import exp
from sqlglot.optimizer.simplify import simplify
from . import execsql, plan
from .engine import get_engine
from .execsql import Rejected

_DIALECT = contextvars.ContextVar("qv_rewrite_dialect", default="sqlite")  # sqlglot dialect of the engine being rewritten for; set per call by generate()/arena()
_TIMEOUT = contextvars.ContextVar("qv_rewrite_timeout", default=5.0)  # the request's timeout, for the one data probe

MAX_SQL = 20000
CLAIM = "not verified: run it in the Arena to see whether the result is the same on this data"
AREAS = ("null", "duplicates", "ordering", "floats", "nondeterministic")
_NONDET_FUNCS = {"random", "rand", "randomblob", "current_timestamp", "current_date", "current_time",
                 "localtimestamp", "changes", "total_changes", "last_insert_rowid",
                 "now", "today", "uuid", "gen_random_uuid", "current_localtimestamp", "current_localdate", "get_current_timestamp"}  # last row: DuckDB
_NONDET_RE = re.compile(r"\b(" + "|".join(sorted(_NONDET_FUNCS)) + r")\b|'now'", re.I)


class _Skip(Exception):
    pass


def parse(sql: str) -> exp.Select:
    if not isinstance(sql, str) or not sql.strip() or len(sql) > MAX_SQL:
        raise Rejected(f"sql must be 1..{MAX_SQL} characters")
    try:
        t = sqlglot.parse_one(sql, read=_DIALECT.get())
    except SqlglotError as e:
        raise Rejected(f"cannot parse the query: {str(e)[:200]}") from e
    if not isinstance(t, exp.Select):
        raise Rejected("only a plain SELECT can be rewritten")
    return t


_NOARG_TIME = re.compile(r"\b(date|time|datetime|julianday|unixepoch|strftime\s*\(\s*'[^']*'\s*\)|)\s*\(\s*\)|\b(strftime)\s*\(\s*'[^']*'\s*\)", re.I)


def _time_now(sql: str) -> set:
    """date(), time(), datetime(), julianday(), unixepoch() and one-argument strftime() read the clock."""
    return {(m.group(1) or m.group(2)).lower().split("(")[0].strip() + "()" for m in _NOARG_TIME.finditer(sql) if (m.group(1) or m.group(2))}


def nondeterministic(sql: str) -> list[str]:
    """Names of nondeterministic functions/literals found. Parse failure falls back to a conservative text scan."""
    try:
        t = sqlglot.parse_one(sql, read=_DIALECT.get())
    except SqlglotError:
        t = None
    if t is None:
        return sorted({m.group(0).lower() for m in _NONDET_RE.finditer(sql)} | _time_now(sql))
    found = _time_now(sql) | ({"'now'"} if re.search(r"'now'", sql, re.I) else set())
    for n in t.walk():
        if isinstance(n, exp.Func):
            name = (n.name if isinstance(n, exp.Anonymous) else n.sql_name()).lower()
            if name in _NONDET_FUNCS or isinstance(n, (exp.Rand, exp.CurrentTimestamp, exp.CurrentDate, exp.CurrentTime)):
                found.add("random" if isinstance(n, exp.Rand) else name)  # sqlglot names SQLite random() "rand"
        elif isinstance(n, exp.Literal) and n.is_string and n.this.lower() == "now":
            found.add("'now'")
    return sorted(found)


def _risks(orig: str, alt: str, notes: dict, tree: exp.Expression | None) -> list[dict]:
    """One entry per area; `notes` overrides the generic text of an area."""
    has_order = tree is not None and tree.find(exp.Order) is not None
    floaty = tree is not None and tree.find(exp.Sum, exp.Avg, exp.Div) is not None
    nd = sorted(set(nondeterministic(orig)) | set(nondeterministic(alt)))
    base = {
        "null": "No NULL-specific change from this rewrite is known; NULL handling is not proven, only compared on this data.",
        "duplicates": "No duplicate-row change from this rewrite is known; row multiplicity is compared on this data only.",
        "ordering": ("The original has ORDER BY; the Arena compares row order too, and rows tied on the sort key may come back in another order."
                     if has_order else "The original has no ORDER BY, so row order is unspecified; the Arena compares results as an unordered multiset."),
        "floats": ("Sums, averages or divisions are present; evaluation order can change the last bits of a REAL result. The Arena compares floats with a tolerance and reports it."
                   if floaty else "No float aggregation detected; REAL values are still compared exactly unless the Arena's tolerance applies."),
        "nondeterministic": (f"Uses {', '.join(nd)}: results can differ between runs, so the Arena marks this not comparable."
                             if nd else "No nondeterministic functions detected."),
    }
    base.update({k: v for k, v in notes.items() if k != "nondeterministic" or not nd})
    return [{"area": a, "note": base[a]} for a in AREAS]


def _cand(kind, title, orig, sql, level, notes, tree, **extra) -> dict:
    return {"id": kind, "kind": kind, "title": title, "source": "generated", "sql": sql, "runnable": True,
            "risk_level": level, "equivalence_claim": CLAIM, "risks": _risks(orig, sql, notes, tree), **extra}


# --- helpers for the IN/EXISTS family -------------------------------------------------------------

def _simple_sub(sub) -> exp.Select:
    s = sub.this if isinstance(sub, exp.Subquery) else sub
    if not isinstance(s, exp.Select):
        raise _Skip("subquery is not a plain SELECT")
    if len(s.expressions) != 1 or isinstance(s.expressions[0].unalias(), exp.Star) or s.find(exp.Star):
        raise _Skip("subquery must select exactly one non-star column")
    for k in ("group", "having", "limit", "offset", "with_", "qualify", "windows"):
        if s.args.get(k):
            raise _Skip(f"subquery has {k.rstrip('_').upper()}")
    if s.find(exp.AggFunc, exp.Window) or s.find(exp.Union, exp.Intersect, exp.Except):
        raise _Skip("subquery has aggregates, windows or set operations")
    if not s.args.get("from_"):
        raise _Skip("subquery has no FROM")
    return s


def _tables(sel) -> list[exp.Table]:
    src = [sel.args["from_"].this] + [j.this for j in sel.args.get("joins") or []] if sel.args.get("from_") else []
    if not all(isinstance(t, exp.Table) for t in src):
        raise _Skip("FROM contains a subquery or join that is not a plain table")
    return src


def _cols_of(con, table: exp.Table) -> set[str]:
    q = table.name.replace('"', '""')
    return {r[1].lower() for r in con.execute(f'pragma table_info("{q}")').fetchall()}


def _bind_outer(x: exp.Expression, outer: exp.Select, inner: exp.Select, con) -> exp.Expression:
    """Copy of x safe to place inside the subquery: its columns must keep binding to the OUTER tables."""
    x = x.copy()
    inner_names = {t.alias_or_name.lower() for t in _tables(inner)} | {t.name.lower() for t in _tables(inner)}
    otabs = _tables(outer)
    for c in list(x.find_all(exp.Column)):
        if c.table:
            if c.table.lower() in inner_names:
                raise _Skip("outer column name is also used inside the subquery (name capture)")
            continue
        if len(otabs) != 1 or con is None:
            raise _Skip("outer column is unqualified; qualify it (alias.col) or run with a database so it can be resolved")
        if any(c.name.lower() in _cols_of(con, t) for t in _tables(inner)):
            raise _Skip(f"unqualified column {c.name} also exists in a subquery table (name capture)")
        c.set("table", exp.to_identifier(otabs[0].alias_or_name))
    return x


def _where_conjuncts(tree):
    w = tree.args.get("where")
    if not w:
        return []
    return list(w.this.flatten()) if isinstance(w.this, exp.And) else [w.this]


def _find_in(tree, negated: bool):
    """First `x [NOT] IN (subquery)` sitting directly in the root WHERE (only AND/OR/parentheses above it)."""
    w = tree.args.get("where")
    if not w:
        raise _Skip("no WHERE clause")
    for n in w.find_all(exp.In):
        if not n.args.get("query"):
            continue
        top, ok = n, True
        if negated:
            if not isinstance(n.parent, exp.Not):
                continue
            top = n.parent
        p = top.parent
        while p is not w:
            if not isinstance(p, (exp.And, exp.Or, exp.Paren)):
                ok = False
                break
            p = p.parent
        if not ok or (not negated and isinstance(n.parent, exp.Not)):
            continue
        return n, top
    raise _Skip("no IN-subquery directly in the WHERE clause" + (" under NOT" if negated else ""))


def _in_to_exists(tree, con, negated):
    tree = tree.copy()
    n, top = _find_in(tree, negated)
    sub = _simple_sub(n.args["query"]).copy()
    x = _bind_outer(n.this, tree, sub, con)
    y = sub.expressions[0].unalias().copy()
    sub.set("expressions", [exp.Literal.number(1)])
    sub.set("distinct", None)
    sub.where(exp.EQ(this=y, expression=x), copy=False)
    ex = exp.Exists(this=sub)
    top.replace(exp.Not(this=ex) if negated else ex)
    return tree


def _in_to_join(tree, con):
    tree = tree.copy()
    if any(isinstance(e, exp.Star) or (isinstance(e, exp.Column) and isinstance(e.this, exp.Star)) for e in tree.expressions):
        raise _Skip("SELECT * would also return the helper column added by the join; list the columns instead")
    n, top = _find_in(tree, False)
    conj = _where_conjuncts(tree)
    if not any(c is top for c in conj):
        raise _Skip("the IN is not a top-level AND term (it sits under OR or parentheses)")
    sub = _simple_sub(n.args["query"]).copy()
    y = sub.expressions[0].unalias().copy()
    sub.set("expressions", [exp.alias_(y, "qv_k")])
    sub.set("distinct", exp.Distinct())
    rest = [c for c in conj if c is not top]
    tree.set("where", exp.Where(this=exp.and_(*[c.copy() for c in rest])) if rest else None)
    on = exp.EQ(this=exp.column("qv_k", "qv_in"), expression=n.this.copy())
    tree.set("joins", [*(tree.args.get("joins") or []),
                       exp.Join(this=exp.Subquery(this=sub, alias=exp.TableAlias(this=exp.to_identifier("qv_in"))), on=on)])
    return tree


def _distinct_to_group(tree, con):
    if not tree.args.get("distinct"):
        raise _Skip("no DISTINCT")
    if isinstance(tree.args["distinct"], exp.Distinct) and tree.args["distinct"].args.get("on"):
        raise _Skip("DISTINCT ON")
    if tree.args.get("group") or tree.args.get("having"):
        raise _Skip("already has GROUP BY/HAVING")
    if tree.find(exp.Star) or tree.find(exp.AggFunc, exp.Window):
        raise _Skip("star projection, aggregate or window function present")
    t = tree.copy()
    t.set("distinct", None)
    t.set("group", exp.Group(expressions=[exp.Literal.number(i + 1) for i in range(len(t.expressions))]))
    return t


def _offset_to_keyset(tree, con):
    off, lim, order = tree.args.get("offset"), tree.args.get("limit"), tree.args.get("order")
    if not off:
        raise _Skip("no OFFSET")
    if not order or not isinstance(order.expressions[0].this, exp.Column):
        raise _Skip("needs ORDER BY with a plain column as the first key")
    if tree.args.get("distinct") or tree.args.get("group") or tree.args.get("having") or tree.find(exp.Window, exp.Union):
        raise _Skip("DISTINCT, GROUP BY, window or set operation present")
    if not (isinstance(off.expression, exp.Literal) and off.expression.is_int and int(off.expression.this) > 0):
        raise _Skip("OFFSET must be a positive integer literal")
    key_o = order.expressions[0]
    key = key_o.this
    if any(e.alias.lower() == key.name.lower() for e in tree.expressions if e.alias):
        raise _Skip("sort key is also a projection alias (would bind differently in WHERE)")
    m, desc = int(off.expression.this), bool(key_o.args.get("desc"))
    t = tree.copy()
    t.set("offset", None)
    if con is None:
        bound = exp.Placeholder(this="last_key")
    else:
        q = tree.copy()
        q.set("expressions", [key.copy()])
        q.set("limit", exp.Limit(expression=exp.Literal.number(1)))
        q.set("offset", exp.Offset(expression=exp.Literal.number(m - 1)))
        rows = execsql.run(con, q.sql(dialect=_DIALECT.get()), _TIMEOUT.get(), 1, raw=True, engine=_DIALECT.get())["rows"]
        if not rows or rows[0][0] is None or isinstance(rows[0][0], (bytes, bytearray)):
            raise _Skip("no non-NULL sort key at the page boundary on this data")
        bound = exp.convert(rows[0][0])
    t.where((exp.LT if desc else exp.GT)(this=key.copy(), expression=bound), copy=False)
    return t, con is not None


def _simplify(tree, con):
    w = tree.args.get("where")
    if not w:
        raise _Skip("no WHERE clause")
    t = tree.copy()
    new = simplify(t.args["where"].this.copy())
    if new.sql(dialect=_DIALECT.get()) == w.this.sql(dialect=_DIALECT.get()):
        raise _Skip("no redundant predicate found")
    if isinstance(new, exp.Boolean) and new.this is True:
        t.set("where", None)
    else:
        t.set("where", exp.Where(this=new))
    return t


_SPECS = [
    ("in_to_exists", "IN-subquery to EXISTS", "low", lambda t, c: _in_to_exists(t, c, False), {
        "null": "x IN (subquery) and EXISTS(... y = x) both drop rows where x is NULL when used as a WHERE filter, so NULL x gives the same outcome; this holds only because the IN is not negated.",
        "duplicates": "EXISTS never multiplies rows, matching IN; duplicates in the subquery do not matter."}),
    ("in_to_join", "IN-subquery to JOIN on DISTINCT keys", "medium", _in_to_join, {
        "null": "NULL keys never match in the join, same as IN in a WHERE filter.",
        "duplicates": "The subquery keys are made DISTINCT so duplicates do not multiply outer rows; a plain JOIN without that would.",
        "ordering": "Join order can change the order of rows; compare as a multiset unless the original has ORDER BY."}),
    ("not_in_to_not_exists", "NOT IN to NOT EXISTS", "high", lambda t, c: _in_to_exists(t, c, True), {
        "null": "NULL-UNSAFE: NOT IN yields no rows when the subquery column contains any NULL (and drops rows with NULL x); NOT EXISTS keeps them. Results differ whenever NULLs are present.",
        "duplicates": "No multiplicity change; the difference is NULL handling."}),
    ("distinct_to_group_by", "DISTINCT to GROUP BY", "low", _distinct_to_group, {
        "null": "Both treat NULLs as equal, so NULL rows collapse the same way.",
        "duplicates": "Both return one row per distinct combination of the selected columns.",
        "ordering": "GROUP BY may emit rows sorted by the grouped columns while DISTINCT does not; without ORDER BY neither order is guaranteed."}),
    ("offset_to_keyset", "OFFSET to keyset pagination", "high", _offset_to_keyset, {
        "null": "NON-EQUIVALENT in general: NULL sort keys are excluded by the key comparison.",
        "duplicates": "NON-EQUIVALENT in general: rows tied on the sort key at the page boundary can be skipped or repeated; correct only if the key is unique.",
        "ordering": "Needs a stable total order; the key must be unique for this to be a faithful page."}),
    ("simplify_predicates", "Remove redundant predicates", "low", _simplify, {
        "null": "Boolean simplification keeps three-valued logic; NULL outcomes are expected to stay the same but are not proven.",
        "floats": "Constant folding in the predicate can change float literals' text; values are compared in the Arena."}),
]


def generate(sql: str, con=None, timeout: float = 5.0, engine=None) -> dict:
    """-> {"alternatives": [...], "skipped": [{"kind", "reason"}], "original_nondeterministic": [...]}.
    With `con` (read-only), generated SQL is compile-checked through the SELECT allowlist and unqualified columns / keyset
    boundaries can be resolved; a candidate that does not compile is skipped, never returned."""
    eng = get_engine(engine)
    tok = _DIALECT.set(eng.name)  # sqlglot dialect names equal our engine names
    try:
        return _generate(sql, con, timeout, eng)
    finally:
        _DIALECT.reset(tok)


def _generate(sql, con, timeout, eng) -> dict:
    tree = parse(sql)
    _TIMEOUT.set(timeout)
    if con is not None:
        eng.explain(con, sql, timeout=timeout)  # the original must itself pass the allowlist
    out, skipped = [], []
    base = tree.sql(dialect=_DIALECT.get())
    for kind, title, level, fn, notes in _SPECS:
        extra = {}
        try:
            r = fn(tree, con)
            if isinstance(r, tuple):
                r, resolved = r
                if not resolved:
                    extra = {"runnable": False, "template": True, "template_note": "contains :last_key; bind the last key of the previous page. Not runnable in the Arena."}
            new_sql = r.sql(dialect=_DIALECT.get())
            if new_sql == base:
                raise _Skip("rewrite produced identical SQL")
            if con is not None and extra.get("runnable", True):
                eng.explain(con, new_sql, timeout=timeout)
        except _Skip as e:
            skipped.append({"kind": kind, "reason": str(e)})
            continue
        except (Rejected, SqlglotError) as e:
            skipped.append({"kind": kind, "reason": f"generated SQL rejected: {str(e)[:200]}"})
            continue
        c = _cand(kind, title, sql, new_sql, level, notes, tree, **extra)
        out.append(c)
    return {"alternatives": out, "skipped": skipped, "original_nondeterministic": nondeterministic(sql)}


def user_alternative(con, sql: str, label: str = "user alternative", original: str = "") -> dict:
    """A user-supplied alternative: must pass the SELECT allowlist (compiled via EXPLAIN, never executed here)."""
    if not isinstance(sql, str) or not sql.strip() or len(sql) > MAX_SQL:
        raise Rejected(f"sql must be 1..{MAX_SQL} characters")
    if not sqlite_complete(sql):
        raise Rejected("incomplete statement")
    plan.explain(con, sql)
    try:
        tree = sqlglot.parse_one(original, read=_DIALECT.get()) if original else None
    except SqlglotError:
        tree = None
    gen = {"null": "Unchecked: NULL handling of your alternative is compared on this data only.",
           "duplicates": "Unchecked: row multiplicity of your alternative is compared on this data only."}
    return {"id": "user", "kind": "user", "title": str(label)[:80], "source": "user", "sql": sql, "runnable": True,
            "risk_level": "unknown", "equivalence_claim": CLAIM, "risks": _risks(original, sql, gen, tree)}


def sqlite_complete(sql: str) -> bool:
    from .engine import get_engine
    return get_engine().complete(sql)
