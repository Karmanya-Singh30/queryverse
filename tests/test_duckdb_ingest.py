"""DuckDB ingest: .duckdb, CSV, Parquet uploads end up opened only through the sandbox."""
import hashlib, sqlite3, sys
from pathlib import Path
import pytest
duckdb = pytest.importorskip("duckdb")
sys.path[:0] = [str(Path(__file__).parent.parent / "backend")]
from fastapi.testclient import TestClient
from queryverse import app as appmod, ingest


@pytest.fixture
def c(tmp_path, monkeypatch):
    monkeypatch.setattr(appmod, "ws", appmod.Workspace(tmp_path / "w"))
    return TestClient(appmod.app)


@pytest.fixture
def dfile(tmp_path):
    p = tmp_path / "t.duckdb"
    k = duckdb.connect(str(p))
    k.execute("create table t as select range a from range(100)")
    k.close()
    return p


def up(c, name, data, engine=None):
    return c.post("/api/dbs", files={"file": (name, data)}, data={"engine": engine} if engine else None)


def sha(p):
    return hashlib.sha256(Path(p).read_bytes()).hexdigest()


def test_duckdb_upload_query_schema_original_unchanged(c, dfile):
    h = sha(dfile)
    r = up(c, "t.duckdb", dfile.read_bytes())
    assert r.status_code == 200, r.text
    id_ = r.json()["id"]
    assert appmod.ws.engine_name(id_) == "duckdb"
    assert c.get(f"/api/dbs/{id_}/schema").json()[0]["table"] == "t"
    assert c.get(f"/api/dbs/{id_}/schema").json()[0]["rows"] == 100
    assert c.post(f"/api/dbs/{id_}/query", json={"sql": "select count(*) from t"}).json()["rows"] == [[100]]
    for bad in ("copy t to 'x.csv'", "select * from read_csv('/etc/passwd')", "drop table t", "attach 'a.db'"):
        assert c.post(f"/api/dbs/{id_}/query", json={"sql": bad}).status_code == 400
    base = appmod.ws.base_path(id_)
    before = sha(base)
    c.post(f"/api/dbs/{id_}/query", json={"sql": "select * from t"})
    assert sha(base) == before and sha(dfile) == h


def test_corrupt_and_renamed_sqlite(c, tmp_path):
    assert up(c, "x.duckdb", b"garbage" * 100).status_code == 400
    assert up(c, "x.duckdb", b"").status_code == 400
    s = tmp_path / "s.db"
    k = sqlite3.connect(s); k.execute("create table a(x)"); k.commit(); k.close()
    assert up(c, "s.duckdb", s.read_bytes()).status_code == 400
    # header right, body truncated
    assert up(c, "x.duckdb", b"\0" * 8 + b"DUCK" + b"\0" * 50).status_code == 400
    assert appmod.ws.list() == []  # no half-made db left


@pytest.mark.parametrize("name", ["../../evil.duckdb", "/abs/evil.duckdb", "a\x00b.duckdb", "..\\x.duckdb"])
def test_hostile_names_are_inert(c, dfile, tmp_path, name):
    r = up(c, name, dfile.read_bytes())
    assert r.status_code in (200, 400, 422)
    assert not (tmp_path / "evil.duckdb").exists()
    assert all(p.name in ("base.db", "meta.json") or p.suffix == "" for p in (tmp_path / "w").rglob("*") if p.is_file())


def test_oversize(c, monkeypatch, dfile):
    monkeypatch.setattr(appmod, "MAX_UPLOAD", 10)
    assert up(c, "t.duckdb", dfile.read_bytes()).status_code == 413


def test_csv_duckdb_weird_headers(c):
    data = 'a b,a b,1x,,"x""y"\n1,2,3,4,5\n6,7.5,x,,\n'
    r = up(c, "w.csv", data.encode(), "duckdb")
    assert r.status_code == 200, r.text
    id_ = r.json()["id"]
    assert appmod.ws.engine_name(id_) == "duckdb"
    cols = [x["name"] for x in c.get(f"/api/dbs/{id_}/schema").json()[0]["columns"]]
    assert len(set(x.lower() for x in cols)) == 5 and cols[0] == "a_b"
    assert c.post(f"/api/dbs/{id_}/query", json={"sql": "select count(*) from data"}).json()["rows"] == [[2]]
    assert c.post(f"/api/dbs/{id_}/query", json={"sql": "select * from read_csv('x')"}).status_code == 400


def test_csv_default_engine_still_sqlite(c):
    id_ = up(c, "w.csv", b"a\n1\n").json()["id"]
    assert appmod.ws.engine_name(id_) == "sqlite"


def test_csv_empty_header_only_and_bad_engine(c):
    assert up(c, "e.csv", b"", "duckdb").status_code == 400
    assert up(c, "e.csv", b"a,b\n", "duckdb").status_code == 200
    assert up(c, "e.csv", b"a\n1\n", "oracle").status_code == 400


def test_csv_row_cap(c, monkeypatch):
    monkeypatch.setattr(ingest, "MAX_CSV_ROWS", 3)
    assert up(c, "e.csv", b"a\n1\n2\n3\n4\n", "duckdb").status_code == 400
    assert appmod.ws.list() == []


def test_parquet(c, tmp_path, monkeypatch):
    p = tmp_path / "p.parquet"
    k = duckdb.connect()
    k.execute(f"copy (select range as \"a b\", range*2 as \"a b \" from range(10)) to '{p.as_posix()}' (format parquet)")
    k.close()
    r = up(c, "p.parquet", p.read_bytes())
    assert r.status_code == 200, r.text
    id_ = r.json()["id"]
    assert c.post(f"/api/dbs/{id_}/query", json={"sql": "select count(*) from data"}).json()["rows"] == [[10]]
    assert c.post(f"/api/dbs/{id_}/query", json={"sql": "select * from read_parquet('x')"}).status_code == 400
    monkeypatch.setattr(ingest, "MAX_CSV_ROWS", 5)
    assert up(c, "p.parquet", p.read_bytes()).status_code == 400
    assert up(c, "bad.parquet", b"nope").status_code == 400
