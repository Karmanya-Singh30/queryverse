import re, sys
from pathlib import Path
import pytest
sys.path[:0] = [str(Path(__file__).parent.parent / "backend")]
from fastapi.testclient import TestClient
from queryverse import app as appmod
from test_backend import *  # noqa: F401,F403  (fixtures: ws, shop, sha)

SQL = "select id from orders where customer_id = 5"
BODY = {"sql": SQL, "candidates": [SQL, {"sql": "select id from orders", "label": "all"}], "runs": 5}


@pytest.fixture
def client(tmp_path, monkeypatch):
    monkeypatch.setattr(appmod, "ws", appmod.Workspace(tmp_path / "w"))
    c = TestClient(appmod.app)
    src = Path(__file__).parent.parent / "samples" / "shop.db"
    with open(src, "rb") as f:
        r = c.post("/api/dbs", files={"file": ("shop.db", f)})
    return c, r.json()["id"]


def test_run_list_get_report_delete(client):
    c, d = client
    r = c.post(f"/api/dbs/{d}/arena", json=BODY)
    assert r.status_code == 200, r.text
    out = r.json()
    assert out["saved"] and re.fullmatch(r"[0-9a-f]{32}", out["arena_id"])
    rid = out["arena_id"]
    ls = c.get(f"/api/dbs/{d}/arena").json()
    assert ls["total"] == 1 and ls["items"][0]["id"] == rid and ls["items"][0]["candidates"] == 2
    assert c.get(f"/api/dbs/{d}/experiments").json()["total"] == 0  # separate from experiment history
    rec = c.get(f"/api/dbs/{d}/arena/{rid}").json()
    assert rec["candidates"][1]["comparison"]["verdict"] == "not_comparable"  # 50000 rows > max_rows: truncated, never compared
    h = c.get(f"/api/dbs/{d}/arena/{rid}/report?format=html")
    assert h.status_code == 200 and h.headers["content-type"].startswith("text/html") and "attachment" in h.headers["content-disposition"]
    page = h.text
    assert not re.search(r"https?://|//[a-z]", page, re.I) and "<script" not in page.lower() and "<link" not in page.lower() and "src=" not in page.lower()
    for need in ("SQLite", "not a proof of equivalence", "Environment", "raw benchmark", rec["candidates"][0]["sql"]):
        assert need in page
    j = c.get(f"/api/dbs/{d}/arena/{rid}/report?format=json")
    assert j.json()["id"] == rid
    assert c.get(f"/api/dbs/{d}/arena/{rid}/report?format=pdf").status_code == 400
    assert c.delete(f"/api/dbs/{d}/arena/{rid}").status_code == 200
    assert c.get(f"/api/dbs/{d}/arena/{rid}").status_code == 404
    assert c.delete(f"/api/dbs/{d}/arena/{rid}").status_code == 404


def test_html_escapes_hostile_sql(client):
    c, d = client
    evil = "select '<script>alert(1)</script>' as \"<img src=x onerror=1>\""
    rid = c.post(f"/api/dbs/{d}/arena", json={"sql": evil, "candidates": [evil]}).json()["arena_id"]
    page = c.get(f"/api/dbs/{d}/arena/{rid}/report").text
    assert "<script" not in page.lower() and "<img" not in page.lower()


@pytest.mark.parametrize("bad", ["../x", "x" * 32, "A" * 32, "0" * 31, "0" * 33, "%2e%2e"])
def test_strict_ids(client, bad):
    c, d = client
    for m in ("get", "delete"):
        assert getattr(c, m)(f"/api/dbs/{d}/arena/{bad}").status_code in (400, 404, 405)
    assert c.get(f"/api/dbs/{d}/arena/{'0' * 32}").status_code == 404
    assert c.get(f"/api/dbs/{d}/arena/{'g' * 32}").status_code == 400
    assert c.get(f"/api/dbs/{'0' * 32}/arena").status_code == 404


@pytest.mark.parametrize("q", ["limit=0", "limit=-1", "limit=2.5", "limit=nan", "offset=-1", "limit=9999"])
def test_list_paging_validated(client, q):
    c, d = client
    assert c.get(f"/api/dbs/{d}/arena?{q}").status_code == 400


@pytest.mark.parametrize("body", [
    {"sql": SQL, "candidates": []}, {"sql": SQL, "candidates": [SQL] * 9}, {"sql": "delete from orders", "candidates": [SQL]},
    {"sql": SQL, "candidates": [SQL], "timeout": 0}, {"sql": SQL, "candidates": [SQL], "runs": 0}, {"sql": SQL, "candidates": [SQL], "runs": True},
    {"sql": SQL, "candidates": [SQL], "index_ddl": "drop table orders"}, {"sql": SQL, "candidates": [SQL], "float_tol": 5},
    {"sql": "x" * 20001, "candidates": [SQL]}, {"sql": SQL, "candidates": [{"sql": SQL, "with_index": True}]}])
def test_bad_bodies(client, body):
    c, d = client
    assert c.post(f"/api/dbs/{d}/arena", json=body).status_code in (400, 422)
    assert c.get(f"/api/dbs/{d}/arena").json()["total"] == 0


def test_hostile_candidate_does_not_touch_db_and_rewrites_endpoint(client):
    c, d = client
    r = c.post(f"/api/dbs/{d}/arena", json={"sql": SQL, "candidates": ["delete from orders", "drop table orders", SQL]})
    assert r.status_code == 200 and [x["rank"] for x in r.json()["candidates"][:2]] == [None, None]
    assert c.post(f"/api/dbs/{d}/query", json={"sql": "select count(*) from orders"}).json()["rows"][0][0] == 50000
    g = c.post(f"/api/dbs/{d}/rewrites", json={"sql": "select id from customers where id in (select customer_id from orders)"}).json()
    assert g["alternatives"]
    assert c.post(f"/api/dbs/{d}/rewrites", json={"sql": "delete from orders"}).status_code == 400


def test_delete_db_removes_arena_history(client):
    c, d = client
    c.post(f"/api/dbs/{d}/arena", json={"sql": "select 1", "candidates": ["select 1"]})
    assert c.delete(f"/api/dbs/{d}").status_code == 200
    assert c.get(f"/api/dbs/{d}/arena").status_code == 404
