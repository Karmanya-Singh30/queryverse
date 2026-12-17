"""DuckDB plan normaliser + diagnostics: real captured fixtures (tests/fixtures/duckdb) and live duckdb."""
import json, sys
from pathlib import Path
import pytest
duckdb = pytest.importorskip("duckdb")
sys.path[:0] = [str(Path(__file__).parent.parent / "backend")]
from fastapi.testclient import TestClient
from queryverse import app as appmod, plan_duckdb as pd

FX = Path(__file__).parent / "fixtures" / "duckdb"


def tree(name, tag):
    return pd.build_tree(json.loads((FX / f"{name}.{tag}.json.txt").read_text())["rows"][-1][1])


def kinds(t):
    return {f["kind"] for f in pd.findings(t)}


def test_both_shapes_same_model_and_wrappers_stripped():
    for tag in ("explain", "explain_analyze"):
        t = tree("filter_scan", tag)
        assert t[0]["name"] == "PROJECTION" and t[0]["id"] == 1 and t[0]["children"][0]["id"] == 2
        scan = t[0]["children"][0]
        assert scan["op"] == "scan" and scan["full_scan"] and scan["est_rows"] == 25000
        assert {"id", "detail", "children", "op", "full_scan"} <= set(scan)
    assert tree("filter_scan", "explain_analyze")[0]["children"][0]["rows_scanned"] == 100000
    assert tree("filter_scan", "explain")[0]["children"][0]["actual_rows"] is None


def test_findings_from_real_operators():
    f = {x["kind"]: x for x in pd.findings(tree("big_filter", "explain_analyze"))}
    assert "scanned 962560 rows, produced 0" in f["filtered_seq_scan"]["evidence"] and f["filtered_seq_scan"]["table"] == "big"
    assert "estimated 9 rows, actual 142856" in {x["kind"]: x for x in pd.findings(tree("skew", "explain_analyze"))}["cardinality_gap"]["evidence"]
    assert "ORDER_BY (v ASC) sorts 1000000 rows" in pd.findings(tree("big_sort", "explain"))[0]["evidence"]
    assert "NESTED_LOOP_JOIN of 50 x 50" in pd.findings(tree("cross", "explain_analyze"))[0]["evidence"]
    hb = [x for x in pd.findings(tree("badbuild", "explain")) if x["kind"] == "hash_build_larger"]
    assert "main.big with 1000000 rows" in hb[0]["evidence"] and "main.small has 50 rows" in hb[0]["evidence"]


def test_no_false_findings_and_no_index_advice():
    assert pd.findings(tree("point", "explain")) == []
    assert [f["kind"] for f in pd.findings(tree("point", "explain_analyze"))] == ["filtered_seq_scan"]  # real: 16032 rows scanned for 1 produced
    assert "hash_build_larger" not in kinds(tree("join_agg", "explain_analyze"))  # optimizer put the small table on the build side
    assert not any("index" in k for k in kinds(tree("badbuild", "explain_analyze")))


@pytest.fixture
def c(tmp_path, monkeypatch):
    monkeypatch.setattr(appmod, "ws", appmod.Workspace(tmp_path / "w"))
    p = tmp_path / "t.duckdb"
    k = duckdb.connect(str(p))
    k.execute("create table t as select i a, i % 10 b from range(50000) x(i)")
    k.close()
    cl = TestClient(appmod.app)
    return cl, cl.post("/api/dbs", files={"file": ("t.duckdb", p.read_bytes())}).json()["id"]


def test_live_routes(c):
    cl, id_ = c
    sql = "select * from t where b = 3"
    plain = cl.post(f"/api/dbs/{id_}/plan", json={"sql": sql}).json()
    assert plain[0]["actual_rows"] is None
    ana = cl.post(f"/api/dbs/{id_}/plan?analyze=true", json={"sql": sql}).json()
    assert ana[0]["actual_rows"] == 5000
    d = cl.post(f"/api/dbs/{id_}/diagnose?analyze=true", json={"sql": sql}).json()
    assert d["indexes"] == [] and any(f["kind"] == "filtered_seq_scan" and "scanned 50000 rows, produced 5000" in f["evidence"] for f in d["findings"])
    assert cl.post(f"/api/dbs/{id_}/diagnose", json={"sql": "drop table t"}).status_code == 400
    # analyze ran on a copy: no leftover files, base untouched
    assert [p.name for p in appmod.ws.base_path(id_).parent.iterdir() if p.name.startswith("exp-")] == []
