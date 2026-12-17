import json, sqlite3, sys
from pathlib import Path
import pytest
from fastapi.testclient import TestClient
sys.path[:0] = [str(Path(__file__).parent.parent / "backend")]
from queryverse import app as appmod, engine as engmod, execsql, experiment
from queryverse.engine import Engine, Rejected, SqliteEngine, get_engine
from test_backend import shop, ws  # fixtures


def test_error_strings_pinned(shop, ws):
    con = ws.open_base(ws.add_sqlite(shop))
    with pytest.raises(Rejected) as e: execsql.run(con, "select 'x")
    assert str(e.value) == "incomplete statement"
    with pytest.raises(Rejected) as e: execsql.run(con, "  ")
    assert str(e.value) == "empty statement"
    eng = get_engine("sqlite")
    with pytest.raises(Rejected) as e: eng.validate_ddl(con, "create index i on orders(\"a")
    assert str(e.value) == "incomplete statement"
    with pytest.raises(Rejected) as e: eng.validate_ddl(con, "drop table orders;")
    assert str(e.value).startswith("not an acceptable CREATE INDEX: ")
    with pytest.raises(Rejected) as e: execsql.run(con, "with recursive r(n) as (select 1 union all select n+1 from r) select count(*) from r", timeout=0.2)
    assert str(e.value) == "timed out after 0.2s"
    with pytest.raises(Rejected) as e: experiment.validate_ddl(con, "x" * 2001)
    assert str(e.value) == "ddl must be 1..2000 characters"
    with pytest.raises(Rejected) as e: execsql.check_limits(5, 0)
    assert str(e.value) == "max_rows must be at least 1"


def test_check_sql_hook_called_and_sqlite_unchanged(shop, ws):
    con = ws.open_base(ws.add_sqlite(shop))
    calls = []
    class E(SqliteEngine):
        def check_sql(self, sql, con=None): calls.append(sql); raise Rejected("nope")
    engmod._ENGINES["fake"] = E()
    try:
        with pytest.raises(Rejected, match="nope"): execsql.run(con, "select 1", engine="fake")
    finally:
        del engmod._ENGINES["fake"]
    assert calls == ["select 1"]


def test_engine_requires_methods_and_capabilities():
    class Bare(Engine): name = "bare"; capabilities = {"indexes": False}
    with pytest.raises(NotImplementedError): Bare().guarded(None, 1)
    with pytest.raises(Rejected, match="indexes is not supported on bare"): Bare().require("indexes")


def test_routing_and_gating_by_db_engine(shop, ws, monkeypatch):
    monkeypatch.setattr(appmod, "ws", ws)
    cl = TestClient(appmod.app)
    i = ws.add_sqlite(shop)
    meta = ws.base_path(i).parent / "meta.json"
    meta.write_text(json.dumps({"engine": "nosuch"}))
    for path in ("query", "plan", "experiment", "arena", "diagnose"):
        assert cl.post(f"/api/dbs/{i}/{path}", json={"sql": "select 1", "ddl": "x", "candidates": []}).status_code == 400, path
    assert cl.get(f"/api/dbs/{i}/schema").status_code == 400
    # a known engine without the capability gets a clean 400, never SQLite code
    class NoIdx(SqliteEngine):
        capabilities = {k: False for k in SqliteEngine.capabilities}
    engmod._ENGINES["noidx"] = NoIdx()
    meta.write_text(json.dumps({"engine": "noidx"}))
    try:
        r = cl.post(f"/api/dbs/{i}/experiment", json={"sql": "select 1", "ddl": "create index i on orders(id)"})
        assert r.status_code == 400 and "not supported on sqlite" in r.text
        assert cl.get(f"/api/dbs/{i}/indexes").status_code == 400
        with pytest.raises(Rejected): experiment.experiment(ws.open_base(i), "select 1", "create index i on t(a)", engine="noidx")
    finally:
        del engmod._ENGINES["noidx"]
