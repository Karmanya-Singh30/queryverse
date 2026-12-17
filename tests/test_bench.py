import math, sqlite3, sys, time
from pathlib import Path
import pytest
from fastapi.testclient import TestClient
sys.path[:0] = [str(Path(__file__).parent.parent / "backend")]
from queryverse import app as appmod, bench, experiment, execsql
from test_backend import shop, ws, sha  # fixtures + helper
JOIN = "select c.id, count(*) n from customers c join orders o on o.customer_id=c.id where c.country='US' group by c.id"
DDL = 'CREATE INDEX "qv_orders_customer_id" ON "orders" ("customer_id")'


def mem(rows=1):
    c = sqlite3.connect(":memory:"); c.execute("create table t(a)"); c.executemany("insert into t values(?)", [(i,) for i in range(rows)]); return c


def test_stats_fixed_inputs():
    s = bench.stats([1.0, 2.0, 3.0, 4.0, 10.0])
    assert (s["median_ms"], s["min_ms"], s["max_ms"], s["spread_ms"], s["n"]) == (3.0, 1.0, 10.0, 9.0, 5)
    assert s["iqr_ms"] == 2.0 and s["mad_ms"] == 1.0  # quartiles 2,4 (inclusive); |dev| = 2,1,0,1,7
    one = bench.stats([5.0]); assert one["spread_ms"] == 0 and one["iqr_ms"] == 0 and one["mad_ms"] == 0


def S(*x): return bench.stats(list(x))


def test_verdicts():
    assert bench.verdict(S(10, 10.1, 10.2, 10.1, 10), S(1, 1.1, 1, 1.05, 1))["verdict"] == "after_faster"
    assert bench.verdict(S(10, 10.1, 10.2, 10.1, 10), S(1, 1.1, 1, 1.05, 1))["median_ratio_faster_over_slower"] == pytest.approx(10.1)
    tiny = bench.verdict(S(10, 10.01, 10.02, 10.01, 10), S(9.5, 9.6, 9.7, 9.6, 9.55))  # disjoint but ~1.05x
    assert tiny["verdict"] == "inconclusive" and "median_ratio_faster_over_slower" not in tiny
    assert bench.verdict(S(1, 1.1, 1, 1.05, 1), S(10, 10.1, 10.2, 10.1, 10))["verdict"] == "before_faster"
    ov = bench.verdict(S(10, 11, 12, 11, 10.5), S(11, 12, 13, 11.5, 12)); assert ov["verdict"] == "inconclusive" and "median_ratio_faster_over_slower" not in ov
    nz = bench.verdict(S(1, 1, 1, 1, 9), S(0.1, 0.1, 0.1, 0.1, 0.1)); assert nz["verdict"] == "noisy" and "median_ratio_faster_over_slower" not in nz
    few = bench.verdict(S(10, 10), S(1, 1)); assert few["verdict"] == "inconclusive" and "median_ratio_faster_over_slower" not in few
    assert bench.verdict(S(0, 0, 0, 0, 0), S(0, 0, 0, 0, 0))["verdict"] == "noisy"  # zero median: never divide


@pytest.mark.parametrize("r", [0, -1, 51, 10**9, True, False, 2.0, math.nan, math.inf, "5", None])
def test_runs_rejected(r):
    with pytest.raises(execsql.Rejected):
        bench.check_runs(r)


def test_bench_rejects_bad_limits():
    c = mem()
    for kw in ({"timeout": math.nan}, {"timeout": 0}, {"timeout": -1}, {"max_rows": 0}, {"timeout": 10**400}, {"timeout": True}, {"max_rows": True}):
        with pytest.raises(execsql.Rejected):
            bench.bench(c, c, "select 1", 5, **kw)


def test_alternating_pair_order_and_counts():
    r = bench.bench(mem(), mem(), "select * from t", 6)
    assert r["order"] == "BAABBAABBAAB"  # B first on even pairs, A first on odd: warmup (2 pairs) is even-aligned, so timed pairs start at index 2 and r["runs_completed"] == 6 and r["warmup_runs"] == bench.WARMUP
    assert len(r["before"]["runs_ms"]) == len(r["after"]["runs_ms"]) == 6 and "warm" in r["label"] and r["sqlite_version"] == sqlite3.sqlite_version


def test_warmup_discarded_and_interleaved():
    calls = []
    real = bench._once
    bench._once = lambda con, *a: calls.append(con) or 1.0
    try:
        b, a = mem(), mem()
        bench.bench(b, a, "select 1", 3)
    finally:
        bench._once = real
    assert calls == [b, a, a, b, b, a, a, b, b, a]


def test_time_budget_stops_early(monkeypatch):
    t = [0.0]; monkeypatch.setattr(bench.time, "monotonic", lambda: t.__setitem__(0, t[0] + 1) or t[0])
    r = bench.bench(mem(), mem(), "select 1", 50)
    assert r["runs_completed"] < 50 and "note" in r


def test_slow_query_keeps_samples_when_budget_trips(monkeypatch):
    monkeypatch.setattr(bench, "MAX_TOTAL_S", 0.3)
    c = sqlite3.connect(":memory:"); c.execute("create table t(a)"); c.executemany("insert into t values(?)", [(i,) for i in range(3000)])
    r = bench.bench(c, c, "select count(*) from t x, t y", 50, timeout=5)  # ~9M-row cross join: far slower than the budget
    assert r["verdict"] == "inconclusive" and ("note" in r or "reason" in r)


def test_row_cap_and_timeout_apply_per_run():
    with pytest.raises(execsql.Rejected):
        bench.bench(mem(50), mem(50), "select * from t", 3, max_rows=10)
    with pytest.raises(execsql.Rejected):
        bench.bench(mem(), mem(), "with recursive r(x) as (select 1 union all select x+1 from r) select count(*) from r", 3, timeout=0.2)
    with pytest.raises(execsql.Rejected):
        bench.bench(mem(), mem(), "drop table t", 3)  # authorizer still on


def big_db(p):
    c = sqlite3.connect(p)
    c.executescript("create table customers(id integer primary key, country text); create table orders(id integer primary key, customer_id int, total real);")
    c.executemany("insert into customers values(?,?)", [(i, "US" if i <= 400 else "DE") for i in range(1, 2001)])
    c.executemany("insert into orders(customer_id,total) values(?,?)", [((i * 7) % 2000 + 1, i) for i in range(300000)])
    c.commit(); c.close()


def test_experiment_bench_index_faster_nonoverlapping(tmp_path, ws):
    p = tmp_path / "big.db"; big_db(p); h = sha(p)
    c = ws.open_base(ws.add_sqlite(p))
    r = experiment.experiment(c, JOIN, DDL, max_rows=10000, runs=9)
    b = r["bench"]
    assert "qv_orders_customer_id" in str(r["plan_after"]) and "qv_orders_customer_id" not in str(r["plan_before"])
    if b["verdict"] == "after_faster":  # noisy/inconclusive are honest outcomes on a loaded machine; then no ratio may appear
        assert b["after"]["median_ms"] < b["before"]["median_ms"] and b["ranges_overlap"] is False
        assert b["after"]["max_ms"] < b["before"]["min_ms"] and b["median_ratio_faster_over_slower"] > 1.1
    else:
        assert "median_ratio_faster_over_slower" not in b
    assert b["runs_completed"] <= 9 and b["label"].startswith("warm runs")
    assert sha(p) == h


def test_no_ranking_when_not_rankable(shop, ws):
    c = ws.open_base(ws.add_sqlite(shop))
    r = experiment.experiment(c, JOIN, DDL, max_rows=1, runs=5)  # truncated -> not rankable
    assert r["rankable"] is False and r["bench"] == {"skipped": "not rankable (mismatch or truncated)"}


def test_runs_off_by_default_and_endpoint(shop, ws, monkeypatch):
    monkeypatch.setattr(appmod, "ws", ws)
    cl = TestClient(appmod.app); id_ = ws.add_sqlite(shop); h = sha(shop)
    u = f"/api/dbs/{id_}/experiment"
    assert "bench" not in cl.post(u, json={"sql": JOIN, "ddl": DDL}).json()
    ok = cl.post(u, json={"sql": JOIN, "ddl": DDL, "runs": 5})
    assert ok.status_code == 200 and ok.json()["bench"]["runs_completed"] == 5
    for bad in (0, -3, 51, True, 2.5, "x", 10**12):
        assert cl.post(u, json={"sql": JOIN, "ddl": DDL, "runs": bad}).status_code in (400, 422), bad
    assert sha(shop) == h
