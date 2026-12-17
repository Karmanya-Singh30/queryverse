import sqlite3, sys, tempfile
from pathlib import Path
import pytest
from fastapi.testclient import TestClient
sys.path[:0] = [str(Path(__file__).parent.parent / "backend")]
from queryverse import app as appmod, execsql, experiment
from test_backend import shop, ws, sha  # fixtures + helper
JOIN = "select c.id, count(*) n from customers c join orders o on o.customer_id=c.id where c.country='US' group by c.id"  # <=2000 rows: under the cap, still SCAN o

DDL = 'CREATE INDEX "qv_orders_customer_id" ON "orders" ("customer_id")'


@pytest.fixture
def made(monkeypatch):
    """Records every temp dir the runner creates, so tests can prove it is gone."""
    dirs = []
    real = tempfile.mkdtemp
    monkeypatch.setattr(experiment.tempfile, "mkdtemp", lambda **k: dirs.append(real(**k)) or dirs[-1])
    return dirs


def con(shop, ws): return ws.open_base(ws.add_sqlite(shop))


def test_slow_join_scan_becomes_search(shop, ws, made):
    h = sha(shop)
    c = con(shop, ws)
    r = experiment.experiment(c, JOIN, DDL, max_rows=10000)
    flat = lambda ns: [x["detail"] for n in ns for x in [n, *flat(n["children"])]]
    assert any(d.startswith("SCAN o") for d in flat(r["plan_before"]))
    assert any("SEARCH o" in d and "qv_orders_customer_id" in d for d in flat(r["plan_after"]))
    assert r["multiset_equal"] is True and r["rankable"] and r["rows_before"] == r["rows_after"] > 0
    assert r["size"]["index_bytes"] > 0 and r["size"]["size_method"] in ("dbstat", "file_size_delta")
    assert r["sqlite_version"] == sqlite3.sqlite_version
    assert sha(shop) == h
    assert len(made) == 1 and not Path(made[0]).exists()
    assert "qv_orders_customer_id" not in {x[0] for x in c.execute("select name from sqlite_master")}  # base untouched


def test_candidates_output_runs(shop, ws):
    from queryverse import candidates
    c = con(shop, ws)
    d = candidates.candidates(c, JOIN)["candidates"][0]["ddl"]
    assert experiment.experiment(c, JOIN, d, max_rows=10000)["multiset_equal"] is True


@pytest.mark.parametrize("ddl", [
    DDL + "; DROP TABLE orders",
    "DROP TABLE orders",
    "ATTACH DATABASE ':memory:' AS x",
    "PRAGMA writable_schema=1",
    "CREATE TABLE t(a)",
    "CREATE TEMP INDEX i ON orders(status)",
    "CREATE INDEX i ON orders(load_extension('x'))",
    "CREATE INDEX i ON nope(a)",
    "DELETE FROM orders",
    "", "   ",
    "CREATE INDEX i ON orders(status" + " " * 3000 + ")",
])
def test_hostile_ddl_rejected_and_cleaned(shop, ws, made, ddl):
    h = sha(shop)
    with pytest.raises(execsql.Rejected):
        experiment.experiment(con(shop, ws), JOIN, ddl)
    assert sha(shop) == h and all(not Path(d).exists() for d in made)


def test_non_select_query_rejected(shop, ws, made):
    with pytest.raises(execsql.Rejected):
        experiment.experiment(con(shop, ws), "delete from orders", DDL)
    assert all(not Path(d).exists() for d in made)


@pytest.mark.parametrize("t,m", [(float("nan"), 10), (float("inf"), 10), (-1, 10), (1, 0), (1, -5)])
def test_bad_limits(shop, ws, t, m):
    with pytest.raises(execsql.Rejected):
        experiment.experiment(con(shop, ws), JOIN, DDL, t, m)


def test_timeout_cleans_up(shop, ws, made):
    slow = "with recursive r(n) as (select 1 union all select n+1 from r) select count(*) from r"
    with pytest.raises(execsql.Rejected, match="timed out"):
        experiment.experiment(con(shop, ws), slow, DDL, timeout=0.2)
    assert len(made) == 1 and not Path(made[0]).exists()


def test_failure_midway_cleans_up(shop, ws, made, monkeypatch):
    monkeypatch.setattr(experiment, "explain", lambda *a, **k: (_ for _ in ()).throw(RuntimeError("boom")))
    with pytest.raises(RuntimeError):
        experiment.experiment(con(shop, ws), JOIN, DDL)
    assert not Path(made[0]).exists()


def test_mismatch_flagged_not_rankable(shop, ws, monkeypatch):
    real, n = experiment.run, []
    def fake(c, sql, t, m, *a, **k):
        r = real(c, sql, t, m, *a, **k); n.append(1)
        if len(n) == 3:  # validation, before, after
            r = {**r, "rows": r["rows"][:-1]}
        return r
    monkeypatch.setattr(experiment, "run", fake)
    r = experiment.experiment(con(shop, ws), JOIN, DDL, max_rows=10000)
    assert r["multiset_equal"] is False and r["rankable"] is False and "must not be ranked" in r["warning"]


def test_multiset_is_order_insensitive_but_counts_duplicates(shop, ws):
    r = experiment.experiment(con(shop, ws), "select status, count(*) from orders group by status order by random()", 'CREATE INDEX "i" ON "orders" ("status")', max_rows=10000)
    assert r["multiset_equal"] is True  # same rows, different order


def test_truncated_not_comparable(shop, ws):
    r = experiment.experiment(con(shop, ws), "select * from orders", DDL, max_rows=5)
    assert r["truncated"] and r["multiset_equal"] is None and r["rankable"] is False


def test_name_collision_renamed(shop, ws):
    c = con(shop, ws)
    for taken in ("orders", "customers"):  # collides with a table name
        r = experiment.experiment(c, JOIN, f'CREATE INDEX "{taken}" ON "orders" ("customer_id")')
        assert r["index"]["renamed_from"] == taken and r["index"]["name"].startswith(taken + "_qvexp")
        assert r["multiset_equal"] is True
    # collision with an existing index, case-insensitively
    wp = ws.base_path(ws.list()[0])
    s = sqlite3.connect(wp); s.execute('create index "Dup" on orders(status)'); s.commit(); s.close()
    r = experiment.experiment(ws.open_base(ws.list()[0]), JOIN, 'CREATE INDEX "dup" ON "orders" ("customer_id")')
    assert r["index"]["renamed_from"] == "dup"


def test_bench_gets_two_ro_handles(shop, ws, monkeypatch):
    seen = {}
    def fake(b, a, *args, **kw):
        seen["b"] = len(experiment._names(b)); seen["a"] = len(experiment._names(a))
        with pytest.raises(sqlite3.OperationalError):
            a.execute("create table z(x)")
        return {"ok": 1}
    monkeypatch.setattr(experiment.bench, "bench", fake)
    r = experiment.experiment(con(shop, ws), JOIN, DDL, runs=3)
    assert r["bench"] == {"ok": 1} and seen["a"] == seen["b"] + 1


def test_endpoint(shop, ws, monkeypatch):
    monkeypatch.setattr(appmod, "ws", ws)
    cl = TestClient(appmod.app)
    i = ws.add_sqlite(shop)
    r = cl.post(f"/api/dbs/{i}/experiment", json={"sql": JOIN, "ddl": DDL, "max_rows": 10000})
    assert r.status_code == 200 and r.json()["multiset_equal"] is True
    assert cl.post(f"/api/dbs/{i}/experiment", json={"sql": JOIN, "ddl": "DROP TABLE orders"}).status_code == 400
    assert cl.post(f"/api/dbs/nope/experiment", json={"sql": JOIN, "ddl": DDL}).status_code == 404
    assert cl.post(f"/api/dbs/{i}/experiment", content='{"sql": "select 1", "ddl": "%s", "timeout": 1e999}' % DDL.replace('"', '\\"'), headers={"content-type": "application/json"}).status_code in (400, 422)


def test_multiset_type_strict():
    m = experiment._multiset
    assert m([(1,)]) != m([(1.0,)]) and m([("1",)]) != m([(1,)]) and m([(0.0,)]) != m([(-0.0,)])
    assert m([(float("nan"),)]) == m([(float("nan"),)]) and m([(b"a",)]) != m([(b"b",)])


def test_oversize_inputs_rejected_before_copy(shop, ws, made):
    with pytest.raises(execsql.Rejected):
        experiment.experiment(con(shop, ws), JOIN, DDL + " " * 3000)
    with pytest.raises(execsql.Rejected):
        experiment.experiment(con(shop, ws), "select 1 " + " " * 30000, DDL)
    assert made == []


def test_zeroblob_index_cannot_fill_disk(shop, ws, made):
    with pytest.raises(execsql.Rejected):
        experiment.experiment(con(shop, ws), JOIN, 'CREATE INDEX "z" ON "orders" (zeroblob(9000000))', timeout=10)
    assert not Path(made[0]).exists()


def test_endpoint_rejects_huge_body(shop, ws, monkeypatch):
    monkeypatch.setattr(appmod, "ws", ws)
    i = ws.add_sqlite(shop)
    assert TestClient(appmod.app).post(f"/api/dbs/{i}/experiment", json={"sql": JOIN, "ddl": "x" * 100000}).status_code == 422


def test_sweep_stale_removes_only_old_qv_exp_dirs():
    import os, time
    old, new, other = (tempfile.mkdtemp(prefix=p) for p in ("qv-exp-", "qv-exp-", "keep-"))
    os.utime(old, (time.time() - 7200,) * 2)
    os.utime(other, (time.time() - 7200,) * 2)
    try:
        experiment.sweep_stale()
        assert not os.path.exists(old) and os.path.exists(new) and os.path.exists(other)
    finally:
        for d in (old, new, other):
            os.path.exists(d) and os.rmdir(d)
