import sqlite3, sys
from pathlib import Path
from fastapi.testclient import TestClient
sys.path[:0] = [str(Path(__file__).parent.parent / "backend")]
from queryverse import diagnose
from queryverse.workspace import Workspace
from test_backend import shop, ws, sha  # fixtures + helper

JOIN = "select * from customers c join orders o on o.customer_id=c.id where c.country='US'"


def test_slow_join_points_at_orders_scan(shop, ws):
    before = sha(shop)
    id_ = ws.add_sqlite(shop)
    r = diagnose.diagnose(ws.open_base(id_), JOIN)
    scans = [f for f in r["findings"] if f["kind"] == "full_scan"]
    assert scans and all(f["evidence"].startswith("SCAN") for f in scans)
    assert any("orders" in f["evidence"] or "o" == f["evidence"].split()[-1] for f in scans)
    assert not any(i["table"] == "orders" and "customer_id" in i["columns"] for i in r["indexes"])
    assert sha(shop) == before


def test_index_inspection_and_covering(shop, ws):
    id_ = ws.add_sqlite(shop)
    eid, p = ws.experiment_copy(id_)
    c = sqlite3.connect(p); c.execute("create index oc on orders(customer_id)"); c.commit()
    idx = [i for i in diagnose.indexes(c) if i["name"] == "oc"]
    assert idx == [{"table": "orders", "name": "oc", "columns": ["customer_id"], "unique": False, "origin": "c", "partial": False}]
    cov = diagnose.diagnose(c, "select customer_id from orders where customer_id=5")
    assert not [f for f in cov["findings"] if f["kind"] in ("full_scan", "index_not_covering")]
    nc = diagnose.diagnose(c, "select * from orders where customer_id=5")
    assert [f["kind"] for f in nc["findings"]] == ["index_not_covering"]


def test_temp_btree_from_fixture_plan():
    from queryverse.plan import build_tree
    t = build_tree([(2, 0, 0, "SCAN orders"), (9, 0, 0, "USE TEMP B-TREE FOR ORDER BY")])
    f = diagnose.findings(t, {"orders"})
    assert [(x["kind"], x["table"]) for x in f] == [("full_scan", "orders"), ("temp_btree", None)]
    assert f[0]["evidence"] == "SCAN orders"


def test_api(shop, tmp_path, monkeypatch):
    from queryverse import app as a
    monkeypatch.setattr(a, "ws", Workspace(tmp_path / "w"))
    c = TestClient(a.app)
    id_ = c.post("/api/dbs", files={"file": ("shop.db", shop.read_bytes())}).json()["id"]
    r = c.post(f"/api/dbs/{id_}/diagnose", json={"sql": JOIN}).json()
    assert any(f["kind"] == "full_scan" for f in r["findings"]) and r["indexes"] == []
    assert c.get(f"/api/dbs/{id_}/indexes").json() == []
    assert c.post(f"/api/dbs/{id_}/diagnose", json={"sql": "drop table orders"}).status_code == 400
