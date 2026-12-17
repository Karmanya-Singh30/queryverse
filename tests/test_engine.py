import json, sqlite3, sys
from pathlib import Path
import pytest
sys.path[:0] = [str(Path(__file__).parent.parent / "backend")]
from queryverse.engine import SqliteEngine, get_engine
from queryverse.workspace import Workspace


def test_registry_and_capabilities():
    e = get_engine("sqlite")
    assert isinstance(e, SqliteEngine) and get_engine() is e and get_engine(None) is e
    assert e.capabilities["indexes"] is True and e.capabilities["explain_analyze"] is False


def test_unknown_engine():
    with pytest.raises(ValueError, match="unknown engine"):
        get_engine("oracle")


def test_metadata_engine_and_legacy_default(tmp_path):
    src = tmp_path / "s.db"
    c = sqlite3.connect(src); c.execute("create table t(a)"); c.commit(); c.close()
    ws = Workspace(tmp_path / "ws")
    id_ = ws.add_sqlite(src)
    assert json.loads((ws.base_path(id_).parent / "meta.json").read_text()) == {"engine": "sqlite"}
    (ws.base_path(id_).parent / "meta.json").unlink()  # workspace made before engines existed
    assert ws.engine_name(id_) == "sqlite"
    assert ws.open_base(id_).execute("select count(*) from t").fetchone() == (0,)
