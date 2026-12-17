"""Hostile T3 tests: each asserts the SAFE behaviour (from review-T3.md)."""
import sqlite3, sys, threading, time
from pathlib import Path
import pytest

R = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(R / "backend"), str(R / "samples")]
from fastapi.testclient import TestClient
from queryverse import execsql
from queryverse.workspace import Workspace
import make_samples

INF = "with recursive c(x) as (select 1 union all select x+1 from c) "


@pytest.fixture
def client(tmp_path, monkeypatch):
    from queryverse import app as a
    monkeypatch.setattr(a, "ws", Workspace(tmp_path / "w"))
    p = tmp_path / "shop.db"; make_samples.shop(p)
    c = TestClient(a.app)
    return c, c.post("/api/dbs", files={"file": ("shop.db", p.read_bytes())}).json()["id"]


def test_C1_nan_timeout_never_fires(client):
    c, id_ = client
    body = '{"sql":"' + INF + 'select count(*) from c","timeout":NaN}'
    out = {}
    t = threading.Thread(target=lambda: out.setdefault("r", c.post(f"/api/dbs/{id_}/query", content=body,
                         headers={"content-type": "application/json"})), daemon=True)
    t.start(); t.join(8)
    assert not t.is_alive(), "NaN timeout: query still running after 8s (thread leaked)"


def test_C2_negative_max_rows_removes_cap(client):
    c, id_ = client
    r = c.post(f"/api/dbs/{id_}/query", json={"sql": "select * from orders", "max_rows": -1})
    assert r.status_code == 400 or len(r.json()["rows"]) <= 10000, len(r.json()["rows"])


@pytest.fixture
def con(tmp_path):
    ws = Workspace(tmp_path / "ws"); p = tmp_path / "s.db"; make_samples.shop(p)
    return ws.open_base(ws.add_sqlite(p))


@pytest.mark.parametrize("sql", [
    "select zeroblob(200000000)",                                    # errors: string or blob too big
    "select printf('%.*c', 200000000, 'x')",                         # SQLite returns NULL when over the limit
    "select replace(printf('%.*c', 5000000, 'a'), 'a', 'bbb')",      # 15 MB result
])
def test_I1_huge_single_value_bounded(con, sql):
    """SQLITE_LIMIT_LENGTH (10 MB) bounds memory: the value is refused (Rejected) or NULL, never materialised."""
    try:
        r = execsql.run(con, sql)
    except execsql.Rejected:
        return
    assert r["rows"] == [(None,)], r["rows"]


def test_I1b_long_single_call_not_interruptible(con):
    t = time.time()
    try:
        execsql.run(con, "select length(randomblob(900000000))", timeout=0.05)
    except execsql.Rejected:
        pass
    assert time.time() - t < 1, f"single C call ran {time.time()-t:.1f}s past a 0.05s timeout"


def test_M_pragma_tvf_leaks_server_path(con):
    try:
        r = execsql.run(con, "select file from pragma_database_list")
    except execsql.Rejected:
        return
    assert not r["rows"], f"server path leaked: {r['rows']}"


def test_M_trailing_line_comment_wrongly_rejected(con):
    assert execsql.run(con, "select 1 -- note")["rows"] == [(1,)]


def test_M_blob_result_500(client):
    c, id_ = client
    r = c.post(f"/api/dbs/{id_}/query", json={"sql": "select x'ff'"})
    assert r.status_code != 500


def test_M_csv_keyword_header(tmp_path):
    from queryverse import ingest
    ws = Workspace(tmp_path / "w"); p = tmp_path / "k.csv"; p.write_text("order,from\n1,2\n")
    ingest.add_csv(ws, p)  # currently: syntax error, and a half-made dir stays in ws.list()


@pytest.mark.parametrize("sql", [
    "with x as (select 1) insert into customers select 1,'a','b'",
    "select * from orders; ", "select 1;;", "select 1 /* ; drop table orders */",
    "pragma_table_info", "select * from json_each('[1,2]')",
    "create temp table t(a)", "select fts3_tokenizer('simple')",
])
def test_ok_or_rejected_never_mutates(con, sql):
    try:
        execsql.run(con, sql)
    except execsql.Rejected:
        pass
    assert con.execute("select count(*) from orders").fetchone()[0] == 50000
    assert not con.execute("select 1 from sqlite_temp_master").fetchall()


def test_upload_over_cap_413(client, monkeypatch):
    from queryverse import app as a
    c, _ = client
    monkeypatch.setattr(a, "MAX_UPLOAD", 1024)
    r = c.post("/api/dbs", files={"file": ("big.db", b"x" * 4096)})
    assert r.status_code == 413
    assert len(a.ws.list()) == 1  # nothing half-imported
