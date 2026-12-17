import re, sqlite3, sys
from pathlib import Path
import pytest
sys.path[:0] = [str(Path(__file__).parent.parent / "backend")]
from queryverse import predict as P, workload
from queryverse.engine import get_engine
from queryverse.execsql import Rejected
from test_backend import shop, ws  # fixtures
from test_experiment import JOIN, DDL, con

CI = dict(kind="create_index", table="orders", index="qv_o_cust", columns=["customer_id"])
SELECT_ALL = "select * from orders where id < 5"


@pytest.fixture
def idx(shop):
    c = sqlite3.connect(shop)
    c.execute("create index ix_cs on orders(customer_id, status)"); c.execute("create index ix_t on orders(total)"); c.commit(); c.close()
    return shop


def rules(r, i=0): return [p["rule"] for p in r["per_query"][i]["predictions"]]
def run(c, qs, spec): return P.predict(c, qs, spec, "sqlite")


# R1
def test_r1_holds_join_key_and_scorecard_agrees(shop, ws):
    c = con(shop, ws)
    r = run(c, [JOIN], CI)
    assert "scan_to_search" in rules(r) and r["badge"] == "PREDICTION"
    w = workload.run_workload(c, [JOIN], CI, max_rows=10000)
    s = P.predict_outcome(r, w)
    assert s["counts"]["held"] == 1 and s["per_query"][0]["outcomes"][0]["observed"] == "held"


@pytest.mark.parametrize("sql", [
    "select * from orders where total > 5",                                  # other column
    "select * from orders where customer_id = 3 or status = 'new'",          # OR defeats the index
    "select * from orders where abs(customer_id) = 3",                       # function on the column
    "select * from customers where id = 3",                                  # other table
    "select * from orders where id = 3",                                     # already a search (primary key)
])
def test_r1_does_not_hold(shop, ws, sql):
    assert "scan_to_search" not in rules(run(con(shop, ws), [sql], CI))


def test_r1_not_held_is_scored_not_held(shop, ws):
    c = con(shop, ws)
    q = "select * from orders where customer_id = 3 or status = 'new'"
    r = run(c, [q], CI)
    r["per_query"][0]["predictions"].append(P._p("scan_to_search", "x", "y", alias="orders"))  # a wrong prediction must score as not held
    s = P.predict_outcome(r, workload.run_workload(c, [q], CI, max_rows=10000))
    assert s["per_query"][0]["outcomes"][-1]["observed"] == "did not hold" and s["counts"]["not_held"] == 1


def test_r1_reorder_leading_column(idx, ws):
    c = con(idx, ws)
    q = "select * from orders where status = 'new'"
    spec = dict(kind="reorder_index", table="orders", index="ix_cs", columns=["status", "customer_id"])
    assert "scan_to_search" in rules(run(c, [q], spec))
    assert "scan_to_search" not in rules(run(c, ["select * from orders where customer_id = 2"], spec))


# R2
def test_r2_drop_used_index_holds_and_scores(idx, ws):
    c = con(idx, ws)
    q, spec = "select * from orders where total > 490", dict(kind="drop_index", table="orders", index="ix_t")
    r = run(c, [q], spec)
    assert "dropped_index_used" in rules(r)
    s = P.predict_outcome(r, workload.run_workload(c, [q], spec, max_rows=10000))
    assert s["per_query"][0]["outcomes"][0]["observed"] == "held"


def test_r2_drop_unused_index_does_not_fire(idx, ws):
    spec = dict(kind="drop_index", table="orders", index="ix_t")
    assert "dropped_index_used" not in rules(run(con(idx, ws), ["select * from orders where status = 'new'"], spec))


def test_r2_reorder_loses_prefix_and_not(idx, ws):
    c = con(idx, ws)
    spec = dict(kind="reorder_index", table="orders", index="ix_cs", columns=["status", "customer_id"])
    q = "select * from orders where customer_id = 2 and status = 'new'"  # both columns used: any order matches both
    assert "dropped_index_used" not in rules(run(c, [q], spec))
    q2 = "select * from orders where customer_id = 2"                    # uses the old prefix only
    r = run(c, [q2], spec)
    assert "dropped_index_used" in rules(r)
    s = P.predict_outcome(r, workload.run_workload(c, [q2], spec, max_rows=10000))
    assert s["counts"]["held"] >= 1


# R3
D = dict(kind="drop_column", table="orders", column="total")


@pytest.mark.parametrize("sql,strength", [
    ("select total from orders", "will"), ("select o.total from orders o", "will"),
    ("select id from orders where total > 3", "will"), ("select total from orders o join customers c on c.id = o.customer_id", "will"),
])
def test_r3_explicit_will_fail(shop, ws, sql, strength):
    p = [x for x in run(con(shop, ws), [sql], D)["per_query"][0]["predictions"] if x["rule"] == "dropped_column_referenced"]
    assert p and p[0]["check"]["strength"] == strength and "will fail" in p[0]["claim"]


@pytest.mark.parametrize("sql", [
    "select id, status from orders",
    "select count(*) from orders",
    "select o.id from orders o join customers c on c.id = o.customer_id",
    "select total from (select 1 as total)",                                  # no orders table in the query
])
def test_r3_not_referenced(shop, ws, sql):
    assert "dropped_column_referenced" not in rules(run(con(shop, ws), [sql], D))


def test_r3_ambiguous_name_is_may(shop, ws):
    c = con(shop, ws)
    for sql in ("select id as total from orders order by total",              # select alias with the dropped column's name
                "select total from orders o join (select 1 as k) s on s.k = o.id",  # opaque source in the same scope
                ):
        p = [x for x in run(c, [sql], D)["per_query"][0]["predictions"] if x["rule"] == "dropped_column_referenced"]
        assert p and p[0]["check"]["strength"] == "may" and "may fail" in p[0]["claim"], sql


def test_r3_star_is_shape_change_scored_from_column_lists_only(shop, ws):
    c = con(shop, ws)
    r = run(c, [SELECT_ALL], D)
    p = [x for x in r["per_query"][0]["predictions"] if x["rule"] == "dropped_column_referenced"]
    assert p and "result shape changes" in p[0]["claim"]
    w = workload.run_workload(c, [SELECT_ALL], D, max_rows=10000)
    obs = lambda w: P.predict_outcome(r, w)["per_query"][0]["outcomes"][0]["observed"]
    assert obs(w) == "held"                                                    # the real workload now carries column lists
    for k in ("columns_before", "columns_after"):
        w["queries"][0].pop(k)
    assert obs(w) == "not testable"                                            # without column lists: no guessing from rows
    for rows_before in (0, 4):                                                 # row count and emptiness must not matter
        w["queries"][0].update(rows_before=rows_before, columns_before=["id", "customer_id", "total", "status"], columns_after=["id", "customer_id", "status"])
        assert obs(w) == "held"
    w["queries"][0].update(columns_after=["id", "customer_id", "total", "status"])
    assert obs(w) == "did not hold"


def test_r3_star_only_in_outermost_select_list(shop, ws):
    c = con(shop, ws)
    for sql in ("select id from (select * from orders)", "select id from customers c where exists (select * from orders o where o.customer_id = c.id)",
                "select * from customers where id in (select customer_id from orders)"):
        assert not [p for p in run(c, [sql], D)["per_query"][0]["predictions"] if p["check"].get("mode") == "star"], sql
    assert [p for p in run(c, ["select o.* from orders o join customers c on c.id = o.customer_id"], D)["per_query"][0]["predictions"] if p["check"].get("mode") == "star"]


def test_r3_cte_shadow_and_scopes(shop, ws):
    c = con(shop, ws)
    ex = lambda sql, sp=D: [p for p in run(c, [sql], sp)["per_query"][0]["predictions"] if p["check"].get("mode") == "explicit"]
    assert not ex("with orders as (select 1 as total) select orders.total from orders")        # a CTE named like the table, qualified ref
    assert not ex("with orders as (select 1 as total) select total from orders")
    # alias x is orders in the outer scope and customers in the subquery: the outer x.id is not customers.id
    dc = dict(kind="drop_column", table="customers", column="id")
    assert not ex("select x.id from orders x where exists (select 1 from customers x)", dc)
    assert ex("select x.id from customers x where exists (select 1 from orders x)", dc)[0]["check"]["strength"] == "will"
    assert ex("select x.total from customers c join orders x on x.customer_id = c.id")[0]["check"]["strength"] == "will"


def test_r3_explicit_scores_held_and_other_query_unaffected(shop, ws):
    c = con(shop, ws)
    qs = ["select total from orders where id < 3", "select id from orders where id < 3"]
    r = run(c, qs, D)
    s = P.predict_outcome(r, workload.run_workload(c, qs, D, max_rows=10000))
    assert s["per_query"][0]["outcomes"][0]["observed"] == "held" and not [o for o in s["per_query"][1]["outcomes"] if o["rule"] == "dropped_column_referenced"]


# R4
def test_r4_classes(shop, ws):
    c = con(shop, ws)
    cls = lambda q: [p["check"]["cls"] for p in run(c, [q], D)["per_query"][0]["predictions"] if p["rule"] == "growth_class"]
    assert cls("select * from orders where status = 'new'") == ["linear"]
    assert cls("select * from orders where status = 'new' order by total") == ["n_log_n"]
    assert cls("select * from orders a, customers b") == ["product"]
    assert cls("select * from orders where id = 3") == []                      # a search: no class claimed


def test_r4_never_testable(shop, ws):
    c = con(shop, ws)
    q = "select * from orders where status = 'new'"
    s = P.predict_outcome(run(c, [q], CI), workload.run_workload(c, [q], CI, max_rows=10000))
    assert s["counts"] == {"held": 0, "not_held": 0, "not_testable": 1}


def test_unknown_observation_is_not_testable(shop, ws):
    r = run(con(shop, ws), [JOIN], CI)
    w = {"queries": [{"state": "unavailable"}]}
    s = P.predict_outcome(r, w)
    assert s["counts"]["held"] == 0 and s["counts"]["not_testable"] == len(r["per_query"][0]["predictions"])
    w = {"queries": [{"state": "ok", "plan_diff": None}]}                       # malformed: never "held"
    assert P.predict_outcome(r, w)["counts"]["held"] == 0


def test_breaking_query_other_state_scores_not_testable_for_index_rules(idx, ws):
    r = run(con(idx, ws), ["select * from orders where total > 490"], dict(kind="drop_index", table="orders", index="ix_t"))
    s = P.predict_outcome(r, {"queries": [{"state": "breaks"}]})
    assert s["per_query"][0]["outcomes"][0]["observed"] == "not testable"


# boundaries
def test_reads_only_and_bounds(idx, ws):
    c = con(idx, ws)
    before = Path(idx).read_bytes()
    run(c, [JOIN], CI)
    assert Path(idx).read_bytes() == before
    with pytest.raises(Rejected): run(c, [], CI)
    with pytest.raises(Rejected): run(c, ["select 1"] * 11, CI)
    with pytest.raises(Rejected): run(c, ["delete from orders"], CI)
    with pytest.raises(Rejected): run(c, [JOIN], dict(CI, columns=["nope"]))


def test_unhandled_kind_only_growth(shop, ws):
    r = run(con(shop, ws), ["select * from orders where status = 'new'"], dict(kind="change_type", table="orders", column="total", new_type="TEXT"))
    assert rules(r) == ["growth_class"] and "No rule covers" in r["note"]


def test_duckdb_runs_growth_only(tmp_path):
    duckdb = pytest.importorskip("duckdb")
    from queryverse.engine import get_engine as ge
    eng = ge("duckdb")
    con_ = duckdb.connect(str(tmp_path / "d.duckdb"))
    con_.execute("create table t as select range a, range % 7 b from range(1000)")
    r = P.predict(con_, ["select * from t where b = 3"], None, "duckdb")
    assert rules(r) == ["growth_class"] and "only the growth-class rule" in r["note"]


# language scrub
BAD = [re.compile(x, re.I) for x in (r"\d+(\.\d+)?\s*(ms|s|sec|seconds|milliseconds)\b", r"equivalent", r"faster by", r"speedup", r"x faster", r"guarantee", r"\bfaster\b", r"\bslower\b")]


def _strings(o):
    if isinstance(o, str): yield o
    elif isinstance(o, dict): yield from (s for k, v in o.items() if k != "sql" for s in _strings(v))
    elif isinstance(o, (list, tuple)): yield from (s for v in o for s in _strings(v))


def test_language_scrub_all_rules(idx, ws):
    c = con(idx, ws)
    cases = [(CI, [JOIN, "select * from orders where status = 'new' order by total"]),
             (dict(kind="reorder_index", table="orders", index="ix_cs", columns=["status", "customer_id"]),
              ["select * from orders where status = 'new'", "select * from orders where customer_id = 2"]),
             (dict(kind="drop_index", table="orders", index="ix_t"), ["select * from orders where total > 490"]),
             (D, ["select total from orders", SELECT_ALL, "select o.id from orders o join customers c on c.id = o.customer_id"]),
             (D, ["select total from (select total from orders)"])]
    seen = set()
    for spec, qs in cases:
        r = run(c, qs, spec)
        w = workload.run_workload(c, qs, spec, max_rows=10000)
        seen |= {p["rule"] for a in r["per_query"] for p in a["predictions"]}
        for obj in (r, P.predict_outcome(r, w)):
            for s in _strings(obj):
                assert not any(b.search(s) for b in BAD), s
    assert seen == {"scan_to_search", "dropped_index_used", "dropped_column_referenced", "growth_class"}


# C1: pairing
def test_scorecard_requires_matching_workload(shop, ws):
    c = con(shop, ws)
    qs = ["select total from orders where id < 3", "select id from orders where id < 3"]
    r = run(c, qs, D)
    w = workload.run_workload(c, qs, D, max_rows=10000)
    assert P.predict_outcome(r, w)["counts"]["held"] == 1
    other = workload.run_workload(c, qs, dict(D, column="status"), max_rows=10000)    # same queries, different change
    swapped = {**w, "queries": w["queries"][::-1]}                                        # same change, different order
    for bad in (other, swapped, {**w, "queries": w["queries"][:1]}, {"queries": w["queries"]}, {}):
        s = P.predict_outcome(r, bad)
        assert s["counts"]["held"] == 0 and s["counts"]["not_held"] == 0
        assert all(o["observed"] == "not testable" and o["detail"] == "workload does not match this prediction" for a in s["per_query"] for o in a["outcomes"])


# I3
def test_r4_product_needs_a_join_not_union_or_subquery(shop, ws):
    c = con(shop, ws)
    cls = lambda q: [p["check"]["cls"] for p in run(c, [q], D)["per_query"][0]["predictions"] if p["rule"] == "growth_class"]
    assert cls("select * from orders a, customers b") == ["product"]
    assert "product" not in cls("select id from orders where status = 'new' union all select id from customers")
    assert "product" not in cls("select id from orders where status = 'new' and id in (select id from customers where name = 'x')")
    b = run(c, ["select * from orders a, customers b"], D)["per_query"][0]["predictions"][-1]["basis"]
    assert "may rescan" in b and "nested" not in b


def test_r4_duckdb_hash_join_is_not_product(tmp_path):
    duckdb = pytest.importorskip("duckdb")
    k = duckdb.connect(str(tmp_path / "d.duckdb"))
    k.execute("create table t as select range a from range(1000)"); k.execute("create table u as select range a from range(1000)")
    r = P.predict(k, ["select * from t join u on t.a = u.a"], None, "duckdb")
    assert [p["check"]["cls"] for p in r["per_query"][0]["predictions"]] == ["linear"]
    with pytest.raises(Rejected): P.predict(k, ["delete from t"], None, "duckdb")


# I4, I5, non-select
def test_r2_reorder_is_case_insensitive():
    plan = [{"detail": "SEARCH o USING INDEX ix_cs (customer_id=? AND status=?)", "children": []}]
    spec = dict(kind="reorder_index", table="orders", index="ix_cs", columns=["STATUS", "CUSTOMER_ID"])
    assert P._r2(plan, spec, None) == []                                      # both columns still match: nothing lost
    assert P._r2(plan, dict(spec, columns=["STATUS", "OTHER"]), None)         # a real loss is still found


def test_r2_drop_held_needs_changed_plan(idx, ws):
    c = con(idx, ws)
    q, spec = "select * from orders where total > 490", dict(kind="drop_index", table="orders", index="ix_t")
    r = run(c, [q], spec)
    w = workload.run_workload(c, [q], spec, max_rows=10000)
    assert P.predict_outcome(r, w)["per_query"][0]["outcomes"][0]["observed"] == "held"
    w["queries"][0]["plan_diff"] = dict(w["queries"][0]["plan_diff"], changed=False)
    assert P.predict_outcome(r, w)["per_query"][0]["outcomes"][0]["observed"] == "not testable"


def test_non_select_rejected_by_predict(shop, ws):
    for q in ("delete from orders", "pragma table_info(orders)", "create index zz on orders(id)"):
        with pytest.raises(Rejected): run(con(shop, ws), [q], CI)
