"""Regression tests for docs/SECURITY-AUDIT.md (P11-1)."""
import glob, os, sqlite3, sys, threading, time
from pathlib import Path
import pytest
sys.path[:0] = [str(Path(__file__).parent.parent / "backend")]
from fastapi.testclient import TestClient
from queryverse import app as appmod
from test_backend import *  # noqa: F401,F403  (fixtures: ws, shop, sha)

Q = "select id, status from orders where customer_id = 5"
CI = dict(kind="create_index", table="orders", index="qv_sec", columns=["customer_id"])


@pytest.fixture
def client(tmp_path, monkeypatch):
    monkeypatch.setattr(appmod, "ws", appmod.Workspace(tmp_path / "w"))
    return TestClient(appmod.app)


def up(c, path, name="x.db", engine="sqlite", headers=None):
    with open(path, "rb") as f:
        return c.post("/api/dbs", files={"file": (name, f)}, data={"engine": engine}, headers=headers or {})


def make(path, script):
    k = sqlite3.connect(path)
    k.executescript(script)
    k.close()
    return path


def test_foreign_host_header_is_refused(client):  # DNS rebinding
    assert client.get("/api/dbs", headers={"host": "attacker.example:8000"}).status_code == 400
    for host in ("127.0.0.1:8000", "localhost:8000", "localhost:5173"):
        assert client.get("/api/dbs", headers={"host": host}).status_code == 200


@pytest.mark.parametrize("origin", ["https://evil.example", "null", "http://127.0.0.1.evil.example", "http://localhost.evil.example"])
def test_cross_site_writes_are_refused(client, shop, origin):
    assert up(client, shop, headers={"origin": origin}).status_code == 403
    assert client.delete("/api/dbs/00000000", headers={"origin": origin}).status_code == 403
    assert client.get("/api/dbs").json() == []


@pytest.mark.parametrize("origin", ["http://127.0.0.1:8000", "http://localhost:5173"])
def test_local_origins_can_write(client, shop, origin):
    assert up(client, shop, headers={"origin": origin}).status_code == 200


def test_oversized_body_is_refused_before_it_is_read(client, shop, monkeypatch):
    monkeypatch.setattr(appmod, "MAX_UPLOAD", 0)
    seen = []
    monkeypatch.setattr(appmod.tempfile, "TemporaryDirectory", lambda *a, **k: seen.append(1))
    r = client.post("/api/dbs", files={"file": ("x.db", b"0" * (2 << 20))})
    assert r.status_code == 413 and not seen


def test_like_cannot_outrun_the_timeout(client, shop):
    d = up(client, shop).json()["id"]
    sql = "select like('%' || printf('%.*c',20000,'a') || 'b', printf('%.*c',200000,'a'))"
    t = time.monotonic()
    r = client.post(f"/api/dbs/{d}/query", json={"sql": sql, "timeout": 1})
    assert r.status_code == 400 and time.monotonic() - t < 2
    ok = client.post(f"/api/dbs/{d}/query", json={"sql": "select count(*) from orders where status like '%a%'"})
    assert ok.status_code == 200


def test_endless_row_count_does_not_hang_schema(client, tmp_path):
    try:
        make(tmp_path / "h.db", """create view v(rowid, a) as with recursive r(x) as (select 1 union all select x+1 from r) select x, x from r;
                                   create virtual table f using fts5(a, content='v');""")
    except sqlite3.OperationalError:
        pytest.skip("this SQLite has no fts5")
    d = up(client, tmp_path / "h.db").json()["id"]
    out = []
    t = threading.Thread(target=lambda: out.append(client.get(f"/api/dbs/{d}/schema")), daemon=True)
    t.start()
    t.join(15)
    assert out, "schema still running after 15s"
    assert out[0].status_code == 200 and {x["table"]: x["rows"] for x in out[0].json()}["f"] is None


# ---- What-If is the one place writes are allowed (on copies): nothing may escape them ----

def evil(out):
    return [f"VACUUM INTO '{out}'", f"ATTACH '{out}' AS x", "PRAGMA writable_schema=ON",
            f"CREATE INDEX i ON orders(id); VACUUM INTO '{out}'", f"select 1; ATTACH '{out}' AS x"]


def snapshot(client, d, out_dir):
    return sha(appmod.ws.base_path(d)), sorted(os.listdir(out_dir))


def test_whatif_statements_cannot_escape_the_copy(client, shop, tmp_path):
    d = up(client, shop).json()["id"]
    out_dir = tmp_path / "outside"
    out_dir.mkdir()
    out = (out_dir / "leak.db").as_posix()
    before, src = snapshot(client, d, out_dir), sha(shop)
    u = f"/api/dbs/{d}/whatif"
    for s in evil(out):
        for r in (client.post(f"{u}/run", json={"queries": [Q], "change": s}),
                  client.post(f"{u}/scale", json={"sql": s, "table": "orders", "factors": [1, 2]}),
                  client.post(f"{u}/compare", json={"queries": [Q], "changes": [s, CI]})):
            assert r.status_code == 400, (s, r.status_code, r.text[:300])
        r = client.post(f"{u}/run", json={"queries": [s], "change": CI})
        assert r.status_code == 400 or r.json()["measured"]["queries"][0]["state"] != "ok", (s, r.text[:300])
    bad = f"1) ; ATTACH '{out}' AS x; --"
    for change in (dict(kind="add_constraint", table="orders", column="total", constraint="check", check=bad),
                   dict(kind="create_index", table=f'orders"; ATTACH \'{out}\' AS x; --', index="i", columns=["id"]),
                   dict(kind="add_column", table="orders", column="c", type=f"INT; ATTACH '{out}' AS x")):
        r = client.post(f"{u}/run", json={"queries": [Q], "change": change})
        assert r.status_code in (400, 422) or r.json()["measured"].get("blocked"), r.text[:300]
    assert snapshot(client, d, out_dir) == before and sha(shop) == src


def test_hostile_trigger_fires_only_inside_the_copy(client, tmp_path):
    p = make(tmp_path / "t.db", """create table orders(id integer primary key, customer_id int, status text, total int);
        create table log(x); insert into orders values(1,5,'a',1);
        create trigger tr after insert on orders begin insert into log values(1); end;
        create trigger tu after update on orders begin insert into log values(2); end;""")
    d = up(client, p).json()["id"]
    before = sha(appmod.ws.base_path(d))
    for change in (dict(kind="change_type", table="orders", column="total", new_type="TEXT"),
                   dict(kind="add_constraint", table="orders", column="total", constraint="not_null")):
        client.post(f"/api/dbs/{d}/whatif/run", json={"queries": [Q], "change": change})
    client.post(f"/api/dbs/{d}/whatif/scale", json={"sql": Q, "table": "orders", "factors": [1, 2]})
    assert sha(appmod.ws.base_path(d)) == before


def test_duckdb_whatif_cannot_write_outside(client, tmp_path):
    duckdb = pytest.importorskip("duckdb")
    k = duckdb.connect(str(tmp_path / "s.duckdb"))
    k.execute("create table orders(id int, customer_id int, status text)")
    k.execute("insert into orders values(1,5,'a')")
    k.close()
    d = up(client, tmp_path / "s.duckdb", "s.duckdb", "duckdb").json()["id"]
    out_dir = tmp_path / "outside"
    out_dir.mkdir()
    out = (out_dir / "leak").as_posix()
    before = snapshot(client, d, out_dir)
    for s in (f"COPY orders TO '{out}.csv'", f"ATTACH '{out}.db'", f"CREATE INDEX i ON orders(id); COPY orders TO '{out}.csv'"):
        for r in (client.post(f"/api/dbs/{d}/whatif/run", json={"queries": [Q], "change": s}),
                  client.post(f"/api/dbs/{d}/whatif/run", json={"queries": [s], "change": "CREATE INDEX i2 ON orders(id)"})):
            assert r.status_code == 400 or r.json()["measured"]["queries"][0]["state"] != "ok", (s, r.text[:300])
    assert snapshot(client, d, out_dir) == before
