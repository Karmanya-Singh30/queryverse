import sqlite3, sys
from pathlib import Path
import pytest
from fastapi.testclient import TestClient
sys.path[:0] = [str(Path(__file__).parent.parent / "backend")]
from queryverse import candidates, diagnose, execsql
from queryverse.workspace import Workspace
from test_backend import shop, ws, sha  # fixtures + helper
from test_diagnose import JOIN


def test_slow_join_suggests_orders_customer_id(shop, ws):
    before = sha(shop)
    con = ws.open_base(ws.add_sqlite(shop))
    c = candidates.candidates(con, JOIN)["candidates"]
    assert [(x["table"], x["columns"]) for x in c] == [("orders", ["customer_id"])]
    assert c[0]["ddl"] == 'CREATE INDEX "qv_orders_customer_id" ON "orders" ("customer_id")'
    assert c[0]["plan_evidence"] == "SCAN o" and c[0]["query_evidence"][0]["clause"].startswith("column = column")
    assert sha(shop) == before


def test_alias_resolved_in_findings(shop, ws):
    con = ws.open_base(ws.add_sqlite(shop))
    assert [f["table"] for f in diagnose.diagnose(con, JOIN)["findings"] if f["kind"] == "full_scan"] == ["orders"]


def test_eq_then_range_then_order(shop, ws):
    con = ws.open_base(ws.add_sqlite(shop))
    c = candidates.candidates(con, "select * from orders where status='paid' and total > 10 order by id")["candidates"]
    assert c[0]["columns"] == ["status", "total"]
    c = candidates.candidates(con, "select * from orders where status='paid' order by total")["candidates"]
    assert c[0]["columns"] == ["status", "total"]


def test_existing_index_prefix_dedupe(shop, ws):
    eid, p = ws.experiment_copy(ws.add_sqlite(shop))
    c = sqlite3.connect(p); c.execute("create index i on orders(status, total)"); c.commit()
    q = "select * from orders where status='paid'"
    assert candidates.candidates(c, q)["candidates"] == []  # served by the index, no scan, no candidate
    # prefix rule itself, independent of the planner:
    assert candidates._covered(["status"], [{"columns": ["status", "total"], "partial": False}])
    assert not candidates._covered(["total"], [{"columns": ["status", "total"], "partial": False}])
    assert not candidates._covered(["status"], [{"columns": ["status"], "partial": True}])


@pytest.mark.parametrize("sql", ["selec x from", "select * from", "", "drop table orders", "select 1; select 2"])
def test_bad_sql_is_rejected_not_crashed(shop, ws, sql):
    with pytest.raises(execsql.Rejected):
        candidates.candidates(ws.open_base(ws.add_sqlite(shop)), sql)


def test_hostile_identifiers(tmp_path):
    p = tmp_path / "h.db"
    c = sqlite3.connect(p)
    c.execute('create table "t""; drop table x; --"("c ""q""" int, "o;x" int)')
    c.execute("create table x(a)")
    c.executemany('insert into "t""; drop table x; --" values(?,?)', [(i, i) for i in range(50)])
    c.commit()
    sql = 'select * from "t""; drop table x; --" where "c ""q""" = 3 order by "o;x"'
    cand = candidates.candidates(c, sql)["candidates"]
    assert len(cand) == 1 and cand[0]["columns"] == ['c "q"', "o;x"]
    c.execute(cand[0]["ddl"])  # single statement, runs, drops nothing
    assert c.execute("select count(*) from x").fetchone() == (0,)
    assert c.execute("select count(*) from sqlite_master where type='index'").fetchone() == (1,)


def test_api(shop, tmp_path, monkeypatch):
    from queryverse import app as a
    monkeypatch.setattr(a, "ws", Workspace(tmp_path / "w"))
    c = TestClient(a.app)
    id_ = c.post("/api/dbs", files={"file": ("shop.db", shop.read_bytes())}).json()["id"]
    r = c.post(f"/api/dbs/{id_}/candidates", json={"sql": JOIN}).json()
    assert r["candidates"][0]["ddl"].startswith("CREATE INDEX")
    assert c.post(f"/api/dbs/{id_}/candidates", json={"sql": "selec"}).status_code == 400
