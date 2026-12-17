import sys
from pathlib import Path
sys.path[:0] = [str(Path(__file__).parent.parent / "backend")]
from fastapi.testclient import TestClient
from queryverse import app as appmod


def test_engines_and_db_info(tmp_path, monkeypatch):
    monkeypatch.setattr(appmod, "ws", appmod.Workspace(tmp_path / "w"))
    c = TestClient(appmod.app)
    assert c.get("/api/engines").json()["sqlite"]["index_experiments"] is True
    id_ = c.post("/api/dbs", files={"file": ("a.csv", b"a,b\n1,2\n")}).json()["id"]
    j = c.get(f"/api/dbs/{id_}/info").json()
    assert j["engine"] == "sqlite" and j["capabilities"]["candidates"] is True
    assert c.get("/api/dbs/nope/info").status_code in (400, 404)
