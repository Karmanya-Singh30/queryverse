"""D5: DuckDB benchmark and rewrite-only arena (no index candidates), through the sandbox."""
import sys
from pathlib import Path
import pytest
duckdb = pytest.importorskip("duckdb")
sys.path[:0] = [str(Path(__file__).parent.parent / "backend")]
from fastapi.testclient import TestClient
from queryverse import app as appmod, bench, rewrites

Q = "select cust, count(*) n from orders where cust in (select id from vip) group by cust"


@pytest.fixture
def cd(tmp_path, monkeypatch):
    monkeypatch.setattr(appmod, "ws", appmod.Workspace(tmp_path / "w"))
    p = tmp_path / "t.duckdb"
    k = duckdb.connect(str(p))
    k.execute("create table orders as select i id, i % 100 cust from range(20000) t(i)")
    k.execute("create table vip as select i id from range(0, 100, 10) t(i)")
    k.close()
    c = TestClient(appmod.app)
    with open(p, "rb") as f:
        return c, c.post("/api/dbs", files={"file": ("t.duckdb", f)}).json()["id"]


def test_benchmark_warm_runs_threads_and_spread(cd):
    c, d = cd
    r = c.post(f"/api/dbs/{d}/benchmark", json={"sql": Q, "runs": 6})
    assert r.status_code == 200, r.text
    j = r.json()
    assert j["engine"] == "duckdb" and j["warmup_runs"] == 1 and j["runs_completed"] == 6 and len(j["runs_ms"]) == 6
    assert j["threads"] >= 1 and "variance is expected" in j["variance_note"]
    assert j["min_ms"] <= j["median_ms"] <= j["max_ms"] and "stdev_ms" in j and "spread_over_median" in j
    assert "speedup" in j["note"] and "sqlite_version" not in j


def test_benchmark_rejects_non_select_and_bad_runs(cd):
    c, d = cd
    assert c.post(f"/api/dbs/{d}/benchmark", json={"sql": "drop table orders", "runs": 3}).status_code == 400
    assert c.post(f"/api/dbs/{d}/benchmark", json={"sql": Q, "runs": 0}).status_code == 400
    assert c.post(f"/api/dbs/{d}/query", json={"sql": "select count(*) from orders"}).json()["rows"] == [[20000]]  # base untouched


def test_rewrites_use_duckdb_dialect(cd):
    c, d = cd
    r = c.post(f"/api/dbs/{d}/rewrites", json={"sql": Q})
    assert r.status_code == 200, r.text
    assert "in_to_exists" in [a["kind"] for a in r.json()["alternatives"]]
    assert rewrites._DIALECT.get() == "sqlite"  # context restored


def test_arena_rewrite_only_and_records_engine(cd):
    c, d = cd
    alts = c.post(f"/api/dbs/{d}/rewrites", json={"sql": Q}).json()["alternatives"]
    r = c.post(f"/api/dbs/{d}/arena", json={"sql": Q, "candidates": [{"sql": a["sql"], "label": a["kind"]} for a in alts], "runs": 5})
    assert r.status_code == 200, r.text
    j = r.json()
    assert j["engine"] == "duckdb" and "sqlite_version" not in j and j["environment"]["threads"] >= 1
    assert j["candidates"] and all(x["comparison"]["verdict"] in ("same_on_this_data", "same_within_float_tolerance") for x in j["candidates"])
    assert all(x["bench"]["engine"] == "duckdb" for x in j["candidates"])
    assert "equivalent" not in j["candidates"][0]["comparison"]["statement"].replace("equivalence", "").replace("not a proof of ", "")
    assert c.get(f"/api/dbs/{d}/arena").json()["items"][0]["engine"] == "duckdb"
    assert c.get(f"/api/dbs/{d}/arena/{j['arena_id']}").json()["engine"] == "duckdb"
    rep = c.get(f"/api/dbs/{d}/arena/{j['arena_id']}/report").text
    assert "DuckDB" in rep and "SQLite" not in rep


def test_arena_refuses_index_candidates_on_duckdb(cd):
    c, d = cd
    for body in ({"sql": Q, "candidates": [Q], "index_ddl": "create index i on orders(cust)"},
                 {"sql": Q, "candidates": [{"sql": Q, "with_index": True}], "index_ddl": "create index i on orders(cust)"}):
        r = c.post(f"/api/dbs/{d}/arena", json=body)
        assert r.status_code == 400 and "not supported on duckdb" in r.text, r.text
    r = c.post(f"/api/dbs/{d}/experiment", json={"sql": Q, "ddl": "create index i on orders(cust)"})
    assert r.status_code == 400 and "not supported on duckdb" in r.text
    assert c.post(f"/api/dbs/{d}/candidates", json={"sql": Q}).status_code == 400


def test_arena_flags_a_different_rewrite(cd):
    c, d = cd
    r = c.post(f"/api/dbs/{d}/arena", json={"sql": Q, "candidates": ["select cust, count(*) n from orders group by cust"]})
    assert r.json()["candidates"][0]["comparison"]["verdict"] == "different" and r.json()["winner"] is None


def test_bench_stats_and_sqlite_unchanged():
    s = bench.stats([1.0, 2.0, 3.0])
    assert s["stdev_ms"] == 1.0 and s["spread_over_median"] == 1.0
    assert bench._warmup("sqlite") == bench.WARMUP and bench._warmup("duckdb") == 1
