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
    for sql in ("select total from (select total from orders)",               # subquery source: cannot resolve with certainty
                "select id as total from orders order by total"):             # select alias with the dropped column's name
        p = [x for x in run(c, [sql], D)["per_query"][0]["predictions"] if x["rule"] == "dropped_column_referenced"]
        assert p and p[0]["check"]["strength"] == "may" and "may fail" in p[0]["claim"], sql


def test_r3_star_is_shape_change_and_scores(shop, ws):
    c = con(shop, ws)
    r = run(c, [SELECT_ALL], D)
    p = [x for x in r["per_query"][0]["predictions"] if x["rule"] == "dropped_column_referenced"]
    assert p and "result shape changes" in p[0]["claim"]
    s = P.predict_outcome(r, workload.run_workload(c, [SELECT_ALL], D, max_rows=10000))
    assert s["per_query"][0]["outcomes"][0]["observed"] == "held"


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
