import hashlib, sqlite3, sys, time
from pathlib import Path
import pytest
from fastapi.testclient import TestClient

sys.path[:0] = [str(Path(__file__).parent.parent / "backend"), str(Path(__file__).parent.parent / "samples")]
from queryverse import execsql, ingest, plan
from queryverse.workspace import Workspace
import make_samples


@pytest.fixture
def shop(tmp_path):
    p = tmp_path / "shop.db"; make_samples.shop(p); return p


@pytest.fixture
def ws(tmp_path):
    return Workspace(tmp_path / "ws")


def sha(p): return hashlib.sha256(Path(p).read_bytes()).hexdigest()


def test_original_untouched_and_ro(shop, ws):
    before = sha(shop)
    id_ = ws.add_sqlite(shop)
    assert sha(shop) == before
    with pytest.raises(sqlite3.OperationalError):
        ws.open_base(id_).execute("create table x(a)")
    eid, p = ws.experiment_copy(id_)
    sqlite3.connect(p).execute("create index i on orders(customer_id)")
    assert not ws.open_base(id_).execute("select 1 from sqlite_master where name='i'").fetchall()


def test_bad_ids_and_non_db(ws, tmp_path):
    with pytest.raises(KeyError): ws.base_path("../x")
    junk = tmp_path / "junk.db"; junk.write_text("not a database")
    with pytest.raises(sqlite3.DatabaseError): ws.add_sqlite(junk)
    assert ws.list() == []  # failed import leaves nothing behind


def test_csv_and_schema(ws, tmp_path):
    p = tmp_path / "w.csv"; make_samples.csv_sample(p)
    s = ingest.schema(ws.open_base(ingest.add_csv(ws, p)))
    assert s[0]["rows"] == 500 and [c["name"] for c in s[0]["columns"]] == ["city", "temp_c", "year"]
    assert s[0]["columns"][2]["type"] == "INTEGER"


def test_csv_hostile_names(ws, tmp_path):
    p = tmp_path / "h.csv"; p.write_text('a"; drop table x;--,a,1\n1,2,3\n')
    cols = ingest.schema(ws.open_base(ingest.add_csv(ws, p, 'ta"ble')))[0]["columns"]
    assert len({c["name"].lower() for c in cols}) == 3


@pytest.fixture
def con(shop, ws): return ws.open_base(ws.add_sqlite(shop))


def test_select_ok_and_row_cap(con):
    r = execsql.run(con, "select * from orders", max_rows=10)
    assert len(r["rows"]) == 10 and r["truncated"]


@pytest.mark.parametrize("sql", [
    "insert into customers values(99999,'x','US')", "drop table orders", "create table t(a)",
    "attach database ':memory:' as m", "pragma writable_schema=1", "select load_extension('x')",
    "select 1; select 2", "vacuum", "delete from orders", "", "select readfile('/etc/passwd')",
])
def test_hostile_rejected(con, sql):
    with pytest.raises(execsql.Rejected): execsql.run(con, sql)
    assert con.execute("select count(*) from orders").fetchone()[0] == 50000


def test_timeout(con):
    t = time.time()
    with pytest.raises(execsql.Rejected, match="timed out"):
        execsql.run(con, "with recursive c(x) as (select 1 union all select x+1 from c) select count(*) from c", timeout=0.3)
    assert time.time() - t < 3


def test_plan_tree_shows_scan_then_search(shop, ws):
    id_ = ws.add_sqlite(shop)
    q = "select * from customers c join orders o on o.customer_id=c.id where c.country='US'"
    flat = lambda ns: [x for n in ns for x in [n, *flat(n["children"])]]
    before = flat(plan.explain(ws.open_base(id_), q))
    assert any(n["full_scan"] and "orders" in n["detail"] for n in before) or any(n["op"] == "scan" for n in before)
    eid, p = ws.experiment_copy(id_)
    c = sqlite3.connect(p); c.execute("create index i on orders(customer_id)"); c.commit()
    after = flat(plan.explain(c, q))
    assert any("INDEX" in n["detail"] for n in after)


def test_build_tree_nesting():
    t = plan.build_tree([(2, 0, 0, "SCAN a"), (3, 2, 0, "SEARCH b USING INDEX i (x=?)")])
    assert t[0]["children"][0]["op"] == "search" and t[0]["full_scan"]


def test_api(shop, tmp_path, monkeypatch):
    from queryverse import app as a
    monkeypatch.setattr(a, "ws", Workspace(tmp_path / "w"))
    c = TestClient(a.app)
    id_ = c.post("/api/dbs", files={"file": ("shop.db", shop.read_bytes())}).json()["id"]
    assert c.get(f"/api/dbs/{id_}/schema").json()[0]["table"] == "customers"
    assert c.post(f"/api/dbs/{id_}/query", json={"sql": "select count(*) from orders"}).json()["rows"] == [[50000]]
    assert c.post(f"/api/dbs/{id_}/query", json={"sql": "drop table orders"}).status_code == 400
    assert c.post(f"/api/dbs/{id_}/plan", json={"sql": "select * from orders"}).json()[0]["op"] == "scan"
    assert c.get("/api/dbs/nope/schema").status_code == 404
    assert c.post("/api/dbs", files={"file": ("x.db", b"junk")}).status_code == 400
