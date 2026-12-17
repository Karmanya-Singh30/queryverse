import json, os, sys
from pathlib import Path
import pytest
from fastapi.testclient import TestClient

sys.path[:0] = [str(Path(__file__).parent.parent / "backend")]
from queryverse import app as appmod, history
from test_backend import shop, ws, sha  # fixtures + helper

JOIN = "select c.id, count(*) n from customers c join orders o on o.customer_id=c.id where c.country='US' group by c.id"
DDL = 'CREATE INDEX "qv_orders_customer_id" ON "orders" ("customer_id")'


@pytest.fixture
def env(shop, ws, monkeypatch):
    monkeypatch.setattr(appmod, "ws", ws)
    cl = TestClient(appmod.app)
    id_ = ws.add_sqlite(shop)
    return cl, id_, ws.base_path(id_).parent, shop


def run(cl, id_, **kw):
    return cl.post(f"/api/dbs/{id_}/experiment", json={"sql": JOIN, "ddl": DDL, **kw}).json()


def test_round_trip_and_summary(env):
    cl, id_, d, shop = env
    h = sha(shop)
    r = run(cl, id_, runs=3)
    assert r["saved"] is True
    rec = cl.get(f"/api/dbs/{id_}/experiments/{r['experiment_id']}").json()
    for k in ("ts", "db_id", "sql", "index", "plan_before", "plan_after", "rows_before", "rows_after", "multiset_equal",
              "rankable", "size", "bench", "sqlite_version"):
        assert k in rec, k
    assert rec["db_id"] == id_ and rec["sql"] == JOIN and rec["index"]["ddl"] == DDL
    lst = cl.get(f"/api/dbs/{id_}/experiments").json()
    assert lst["total"] == 1 and lst["items"][0]["id"] == r["experiment_id"]
    assert "plan_before" not in lst["items"][0] and lst["items"][0]["bench_verdict"] == rec["bench"]["verdict"]
    assert sha(shop) == h  # original untouched
    assert not list((d / "history").glob("*.tmp"))


def test_list_order_and_pagination(env):
    cl, id_, d, _ = env
    ids = [history.save(d, id_, f"q{i}", {"x": i})["id"] for i in range(5)]
    u = f"/api/dbs/{id_}/experiments"
    assert [i["id"] for i in cl.get(u).json()["items"]] == ids[::-1]
    p = cl.get(u + "?limit=2&offset=1").json()
    assert [i["id"] for i in p["items"]] == ids[::-1][1:3] and p["total"] == 5
    for bad in ("NaN", "inf", "-1", "0", "201", "99999999999", "1.5", "true", "", "1e3"):
        assert cl.get(u + f"?limit={bad}").status_code == 400, bad
    for bad in ("NaN", "-1", "99999999999", "true", "2.5"):
        assert cl.get(u + f"?offset={bad}").status_code == 400, bad
    assert cl.get(u + "?offset=100").json()["items"] == []


@pytest.mark.parametrize("bad", ["../x", "..%2F..%2Fbase.db", "A" * 32, "g" * 32, "a" * 31, "a" * 33, "%2e%2e", "a/b", "x.json"])
def test_malformed_ids_rejected(env, bad):
    cl, id_, d, _ = env
    (d / "secret.json").write_text("{}")
    for m in (cl.get, cl.delete):
        r = m(f"/api/dbs/{id_}/experiments/{bad}")
        assert r.status_code in (400, 404, 405), (bad, r.status_code)
    assert (d / "secret.json").exists() and (d / "base.db").exists()


def test_unknown_id_404_and_delete(env):
    cl, id_, d, _ = env
    u = f"/api/dbs/{id_}/experiments/" + "a" * 32
    assert cl.get(u).status_code == 404 and cl.delete(u).status_code == 404
    keep = history.save(d, id_, "k", {})["id"]
    gone = history.save(d, id_, "g", {})["id"]
    assert cl.delete(f"/api/dbs/{id_}/experiments/{gone}").status_code == 200
    assert cl.get(f"/api/dbs/{id_}/experiments/{gone}").status_code == 404
    assert cl.get(f"/api/dbs/{id_}/experiments/{keep}").status_code == 200
    assert (d / "base.db").exists()
    assert cl.get("/api/dbs/nope/experiments").status_code == 404


def test_cap_evicts_oldest(env, monkeypatch):
    _, id_, d, _ = env
    monkeypatch.setattr(history, "MAX_RECORDS", 3)
    ids = [history.save(d, id_, f"q{i}", {})["id"] for i in range(5)]
    left = [i["id"] for i in history.list_(d)["items"]]
    assert left == ids[:1:-1]  # newest 3, newest first


def test_record_size_cap(env, monkeypatch):
    _, id_, d, _ = env
    monkeypatch.setattr(history, "MAX_RECORD_BYTES", 100)
    r = history.save(d, id_, "x", {"big": "y" * 500})
    assert r["saved"] is False and "exceeds" in r["reason"] and history.list_(d)["total"] == 0


def test_nan_not_stored(env):
    _, id_, d, _ = env
    assert history.save(d, id_, "x", {"v": float("nan")})["saved"] is False


def test_atomic_write_failure_leaves_nothing(env, monkeypatch):
    _, id_, d, _ = env
    good = history.save(d, id_, "ok", {})["id"]
    def boom(*a): raise OSError("disk full")
    monkeypatch.setattr(history.os, "replace", boom)
    r = history.save(d, id_, "x", {})
    assert r["saved"] is False and "disk full" in r["reason"]
    assert sorted(p.name for p in (d / "history").iterdir() if not p.name.endswith(good + ".json")) == []  # no .tmp, no partial
    assert history.list_(d)["total"] == 1


def test_save_failure_does_not_break_experiment(env, monkeypatch):
    cl, id_, d, shop = env
    h = sha(shop)
    monkeypatch.setattr(history.os, "replace", lambda *a: (_ for _ in ()).throw(OSError("nope")))
    r = cl.post(f"/api/dbs/{id_}/experiment", json={"sql": JOIN, "ddl": DDL})
    assert r.status_code == 200
    j = r.json()
    assert j["saved"] is False and "nope" in j["save_error"] and j["rankable"] is True and "experiment_id" not in j
    assert sha(shop) == h


def test_db_delete_removes_history(env):
    cl, id_, d, _ = env
    assert run(cl, id_)["saved"] is True and (d / "history").is_dir()
    assert cl.delete(f"/api/dbs/{id_}").status_code == 200
    assert not d.exists() and cl.get(f"/api/dbs/{id_}/experiments").status_code == 404
    assert cl.delete(f"/api/dbs/{id_}").status_code == 404
    assert cl.delete("/api/dbs/..").status_code in (404, 405)


def test_delete_db_cannot_escape_workspace(env, ws):
    cl, id_, d, _ = env
    outside = ws.root.parent / "victim"; (outside / "x").mkdir(parents=True); (outside / "base.db").write_bytes(b"")
    for bad in ("..%2Fvictim", "../victim"):
        assert cl.delete(f"/api/dbs/{bad}").status_code in (404, 405)
    assert (outside / "base.db").exists()
