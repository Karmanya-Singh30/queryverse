import json, sys
from pathlib import Path
import pytest
sys.path[:0] = [str(Path(__file__).parent.parent / "backend")]
from queryverse import bench, experiment, workload
from queryverse.engine import get_engine
from queryverse.execsql import Rejected
from test_backend import shop, ws  # fixtures
from test_experiment import JOIN, DDL, con

GOLDEN = json.loads((Path(__file__).parent / "fixtures" / "whatif" / "experiment_golden.json").read_text())
CASES = {"join": (JOIN, DDL, 10000), "truncated": ("select * from orders", DDL, 5),
         "collision": (JOIN, 'CREATE INDEX "orders" ON "orders" ("customer_id")', 10000),
         "status": ("select status, count(*) from orders group by status", 'CREATE INDEX "i" ON "orders" ("status")', 10000)}
DROP = dict(kind="drop_column", table="orders", column="total")
Q = "select id, status from orders where id < 20"


def test_experiment_output_matches_pre_refactor_golden(shop, ws):
    c = con(shop, ws)
    for k, (sql, ddl, m) in CASES.items():
        r = json.loads(json.dumps(experiment.experiment(c, sql, ddl, max_rows=m)))  # golden was captured before the refactor
        for v in (r, GOLDEN[k]):
            v.pop("sqlite_version", None); v.pop("size", None)  # machine-specific: sqlite build and dbstat availability differ between hosts
        assert r == GOLDEN[k], k


def test_one_and_ten_queries_index(shop, ws):
    c = con(shop, ws)
    r = workload.run_workload(c, [JOIN], DDL, max_rows=10000)
    q = r["queries"][0]
    assert q["state"] == "ok" and q["result"] == "same result on this data" and q["plan_diff"]["changed"] and q["plan_diff"]["scan_to_search"] == ["o"]
    assert r["counts"] == {"ok": 1, "breaks": 0, "unavailable": 0, "changed_plan": 1, "rows_differ": 0}
    r = workload.run_workload(c, [JOIN] * 10, DDL, max_rows=10000)
    assert len(r["queries"]) == 10 and r["counts"]["ok"] == 10


@pytest.mark.parametrize("qs", [[], [Q] * 11])
def test_query_count_rejected(shop, ws, qs):
    with pytest.raises(Rejected, match="1..10"):
        workload.run_workload(con(shop, ws), qs, DDL)


def test_non_select_rejected(shop, ws):
    with pytest.raises(Rejected):
        workload.run_workload(con(shop, ws), [Q, "delete from orders"], DDL)


def test_drop_column_breaks_reports_error_not_exception(shop, ws):
    r = workload.run_workload(con(shop, ws), ["select id, total from orders where id < 5", Q], DROP, max_rows=100)
    a, b = r["queries"]
    assert a["state"] == "breaks" and "total" in a["error"] and a["result"] == "unavailable" and a["plan_after"] is None
    assert b["state"] == "ok" and b["result"] == "same result on this data"
    assert r["counts"]["breaks"] == 1 and r["counts"]["ok"] == 1


def test_rows_differ(shop, ws):
    spec = dict(kind="change_type", table="orders", column="status", new_type="INTEGER")
    r = workload.run_workload(con(shop, ws), [Q], spec, max_rows=100)
    assert r["queries"][0]["result"] == "rows differ" and r["counts"]["rows_differ"] == 1
    assert "equivalent" not in json.dumps(r).lower()


def test_truncated_is_unavailable(shop, ws):
    r = workload.run_workload(con(shop, ws), ["select * from orders"], DROP, max_rows=5)
    assert r["queries"][0]["result"] == "unavailable" and r["queries"][0]["state"] == "ok"


def test_aggregation_sums_per_query_medians_skipping_breaks(shop, ws, monkeypatch):
    med = iter([(10.0, 4.0), (20.0, 5.0)])
    def fake(b, a, *args, **kw):
        x, y = next(med)
        return {"before": {"median_ms": x}, "after": {"median_ms": y}}
    monkeypatch.setattr(bench, "bench", fake)
    qs = [Q, "select id, total from orders where id < 5", "select id from orders where id < 9"]
    r = workload.run_workload(con(shop, ws), qs, DROP, max_rows=100, runs=3)
    t = r["total"]
    assert t["aggregation"] == "sum of per-query warm medians" and t["queries_counted"] == 2
    assert (t["before_ms"], t["after_ms"], t["delta_ms"], t["ratio"]) == (30.0, 9.0, -21.0, 0.3)
    assert r["queries"][1]["bench"] == {"skipped": "query breaks on the changed copy"}


def test_duckdb_refuses_schema_spec(tmp_path):
    duckdb = pytest.importorskip("duckdb")
    p = tmp_path / "d.duckdb"
    c = duckdb.connect(str(p)); c.execute("create table t(a int, b int)"); c.close()
    h = get_engine("duckdb").open_ro(str(p))
    with pytest.raises(Rejected, match="whatif_schema"):
        workload.run_workload(h, ["select a from t"], dict(kind="drop_column", table="t", column="b"), engine="duckdb")


def test_experiment_keeps_400_contract_when_query_fails_on_changed_copy(shop, ws, monkeypatch):
    fake = {"queries": [{"state": "breaks", "error": "no such column: x"}]}
    monkeypatch.setattr(workload, "run_workload", lambda *a, **k: fake)
    with pytest.raises(Rejected, match="no such column"):
        experiment.experiment(con(shop, ws), JOIN, DDL)
