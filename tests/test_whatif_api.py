import glob, os, re, sys, tempfile
from pathlib import Path
import pytest
sys.path[:0] = [str(Path(__file__).parent.parent / "backend")]
from fastapi.testclient import TestClient
from queryverse import app as appmod, arena
from test_backend import *  # noqa: F401,F403  (fixtures: ws, shop, sha)

Q = "select id, status from orders where customer_id = 5"
CI = dict(kind="create_index", table="orders", index="qv_o_cust", columns=["customer_id"])
DROP = dict(kind="drop_column", table="orders", column="total")
DDL = 'CREATE INDEX "qv_o_c2" ON "orders" ("customer_id")'
RUN = {"queries": [Q, "select * from orders where id < 20"], "change": CI, "runs": 3}
base = f"/api/dbs/%s/whatif"
tmpdirs = lambda: set(glob.glob(os.path.join(tempfile.gettempdir(), "qv-exp-*")))


@pytest.fixture
def client(tmp_path, monkeypatch, shop):
    monkeypatch.setattr(appmod, "ws", appmod.Workspace(tmp_path / "w"))
    c = TestClient(appmod.app)
    with open(shop, "rb") as f:
        r = c.post("/api/dbs", files={"file": ("shop.db", f)})
    return c, r.json()["id"], shop


def test_predict_is_read_only_and_unsaved(client):
    c, d, _ = client
    r = c.post(f"/api/dbs/{d}/whatif/predict", json={"queries": [Q], "change": CI})
    assert r.status_code == 200 and r.json()["badge"] == "PREDICTION"
    assert c.get(f"/api/dbs/{d}/whatif").json()["total"] == 0


def test_run_scorecard_save_list_get_report_delete(client):
    c, d, shop = client
    h, dirs = sha(shop), tmpdirs()
    r = c.post(f"/api/dbs/{d}/whatif/run", json=RUN)
    assert r.status_code == 200, r.text
    out = r.json()
    assert out["saved"] and re.fullmatch(r"[0-9a-f]{32}", out["whatif_id"])
    assert out["prediction"]["badge"] == "PREDICTION" and out["scorecard"]["badge"] == "PREDICTION SCORECARD"
    assert out["scorecard"]["counts"]["held"] >= 1  # scan_to_search on the customer_id lookup
    rid = out["whatif_id"]
    ls = c.get(f"/api/dbs/{d}/whatif").json()
    assert ls["total"] == 1 and ls["items"][0]["kind"] == "run" and ls["items"][0]["queries"] == 2 and ls["items"][0]["changes"] == ["create_index"]
    assert c.get(f"/api/dbs/{d}/arena").json()["total"] == 0 and c.get(f"/api/dbs/{d}/experiments").json()["total"] == 0
    assert c.get(f"/api/dbs/{d}/whatif/{rid}").json()["id"] == rid
    h_ = c.get(f"/api/dbs/{d}/whatif/{rid}/report")
    assert h_.status_code == 200 and h_.headers["content-type"].startswith("text/html") and "attachment" in h_.headers["content-disposition"]
    page = h_.text
    assert not re.search(r"https?://|//[a-z]", page, re.I) and not re.search(r"<script|<link|src=", page, re.I)
    for need in ("PREDICTION", "MEASURED", "PREDICTION SCORECARD", "class=pred", "class=meas", "not a proof of equivalence"):
        assert need in page
    pred = page.split("<div class=pred>")[1].split("</div>")[0]  # first dashed box: the prediction itself
    assert not re.search(r"\b\d+(\.\d+)?\s*ms\b|median_ms", pred)
    assert c.get(f"/api/dbs/{d}/whatif/{rid}/report?format=json").json()["id"] == rid
    assert c.get(f"/api/dbs/{d}/whatif/{rid}/report?format=pdf").status_code == 400
    assert c.delete(f"/api/dbs/{d}/whatif/{rid}").status_code == 200
    assert c.get(f"/api/dbs/{d}/whatif/{rid}").status_code == 404 and c.delete(f"/api/dbs/{d}/whatif/{rid}").status_code == 404
    assert sha(shop) == h and tmpdirs() == dirs


def test_run_star_scorecard_uses_column_lists(client):
    c, d, _ = client
    out = c.post(f"/api/dbs/{d}/whatif/run", json={"queries": ["select * from orders where id < 5"], "change": DROP}).json()
    q = out["measured"]["queries"][0]
    assert "total" in q["columns_before"] and "total" not in q["columns_after"]
    assert [o["observed"] for o in out["scorecard"]["per_query"][0]["outcomes"] if o["rule"] == "dropped_column_referenced"] == ["held"]


def test_run_ddl_string_has_no_scorecard(client):
    c, d, _ = client
    out = c.post(f"/api/dbs/{d}/whatif/run", json={"queries": [Q], "change": DDL}).json()
    assert out["scorecard"] is None and out["measured"]["counts"]["ok"] == 1
    assert "PREDICTION" in c.get(f"/api/dbs/{d}/whatif/{out['whatif_id']}/report").text


def test_scale_labels_and_weak_flip_note(client):
    c, d, _ = client
    body = {"sql": Q, "table": "orders", "factors": [1, 2], "runs": 1}
    out = c.post(f"/api/dbs/{d}/whatif/scale", json=body).json()
    assert out["synthetic"] and out["note"] == "synthetic: rows replicated, distribution not preserved" and "plan_flip_note" in out
    assert "plan_flip_note" not in c.post(f"/api/dbs/{d}/whatif/scale", json={**body, "analyze": True}).json()
    page = c.get(f"/api/dbs/{d}/whatif/{out['whatif_id']}/report").text
    assert "synthetic: rows replicated, distribution not preserved" in page and "a guide, not a forecast" in page and "weak" in page
    assert not re.search(r"https?://|<script|<link|src=", page, re.I)
    assert c.get(f"/api/dbs/{d}/whatif").json()["items"][-1]["kind"] == "scale"


def test_compare_side_by_side_and_report(client):
    c, d, shop = client
    h, dirs = sha(shop), tmpdirs()
    r = c.post(f"/api/dbs/{d}/whatif/compare", json={"queries": [Q, "select id from orders where id < 9"], "changes": [CI, DROP], "runs": 3})
    assert r.status_code == 200, r.text
    out = r.json()
    assert out["kind"] == "compare" and len(out["changes"]) == 2 and len(out["matrix"]) == 2 and len(out["matrix"][0]["cells"]) == 2
    assert out["changes"][0]["total"]["aggregation"] == "sum of per-query warm medians"
    assert "equivalent" not in out["wording"].replace("proof of equivalence", "")
    page = c.get(f"/api/dbs/{d}/whatif/{out['whatif_id']}/report").text
    assert "side by side" in page and not re.search(r"https?://|<script|<link|src=", page, re.I)
    assert c.get(f"/api/dbs/{d}/whatif").json()["items"][0]["changes"] == ["create_index", "drop_column"]
    assert sha(shop) == h and tmpdirs() == dirs


def test_compare_shares_one_budget(client, monkeypatch):
    c, d, _ = client
    monkeypatch.setattr(arena, "TOTAL_BUDGET_S", 0.2)
    dirs = tmpdirs()
    r = c.post(f"/api/dbs/{d}/whatif/compare", json={"queries": [Q], "changes": [CI, DROP]})
    assert r.status_code == 400 and "budget" in r.text and tmpdirs() == dirs
    assert c.get(f"/api/dbs/{d}/whatif").json()["total"] == 0


@pytest.mark.parametrize("path,body", [("run", RUN), ("scale", {"sql": Q, "table": "orders", "runs": 1}),
                                       ("compare", {"queries": [Q], "changes": [CI, DROP]})])
def test_busy_slot_is_429(client, path, body):
    c, d, _ = client
    assert appmod._HEAVY.acquire(blocking=False)
    try:
        assert c.post(f"/api/dbs/{d}/whatif/{path}", json=body).status_code == 429
        assert c.post(f"/api/dbs/{d}/whatif/predict", json={"queries": [Q], "change": CI}).status_code == 200  # predict never needs the slot
    finally:
        appmod._HEAVY.release()
    assert appmod._HEAVY.acquire(blocking=False)  # the 429 path did not leak or double-release
    appmod._HEAVY.release()


@pytest.mark.parametrize("path,body", [
    ("predict", {"queries": [Q], "change": {"kind": "nope", "table": "orders"}}),
    ("predict", {"queries": ["drop table orders"], "change": CI}),
    ("run", {"queries": ["delete from orders"], "change": CI}),
    ("run", {**RUN, "max_rows": 0}),
    ("run", {"queries": [Q], "change": {"kind": "drop_index", "table": "orders", "index": "missing"}}),
    ("scale", {"sql": Q, "table": "nope"}),
    ("scale", {"sql": Q, "table": "orders", "factors": [0]}),
    ("compare", {"queries": [Q], "changes": [CI, {"kind": "bad", "table": "orders"}]})])
def test_rejected_is_400(client, path, body):
    c, d, _ = client
    assert c.post(f"/api/dbs/{d}/whatif/{path}", json=body).status_code == 400
    assert appmod._HEAVY.acquire(blocking=False); appmod._HEAVY.release()  # slot released after a 400


@pytest.mark.parametrize("path,body", [("predict", {"queries": [], "change": CI}), ("predict", {"queries": [Q] * 11, "change": CI}),
                                       ("run", {"queries": [Q]}), ("compare", {"queries": [Q], "changes": [CI]}),
                                       ("compare", {"queries": [Q], "changes": [CI] * 5}), ("scale", {"sql": Q})])
def test_schema_violations_are_422(client, path, body):
    c, d, _ = client
    assert c.post(f"/api/dbs/{d}/whatif/{path}", json=body).status_code == 422


@pytest.mark.parametrize("bad", ["../x", "g" * 32])
def test_strict_ids_paging_and_unknown_db(client, bad):
    c, d, _ = client
    assert c.get(f"/api/dbs/{d}/whatif/{bad}").status_code in (400, 404)
    assert c.get(f"/api/dbs/{d}/whatif/{'0' * 32}").status_code == 404
    assert c.get(f"/api/dbs/{'0' * 32}/whatif").status_code == 404
    for q in ("limit=0", "limit=nan", "offset=-1"):
        assert c.get(f"/api/dbs/{d}/whatif?{q}").status_code == 400


def test_html_escapes_hostile_sql(client):
    c, d, _ = client
    evil = "select '<script>alert(1)</script>' as \"<img src=x onerror=1>\""
    rid = c.post(f"/api/dbs/{d}/whatif/run", json={"queries": [evil], "change": CI}).json()["whatif_id"]
    page = c.get(f"/api/dbs/{d}/whatif/{rid}/report").text
    assert "<script" not in page.lower() and "<img" not in page.lower()


def test_record_removed_with_db(client, tmp_path):
    c, d, _ = client
    c.post(f"/api/dbs/{d}/whatif/run", json=RUN)
    assert list((tmp_path / "w").rglob("whatif"))
    assert c.delete(f"/api/dbs/{d}").status_code == 200
    assert not list((tmp_path / "w").rglob("whatif"))


def test_duckdb_predict_allowed_rest_refused(tmp_path, monkeypatch):
    pytest.importorskip("duckdb")
    monkeypatch.setattr(appmod, "ws", appmod.Workspace(tmp_path / "w"))
    c = TestClient(appmod.app)
    d = c.post("/api/dbs", files={"file": ("w.csv", b"a,b\n1,2\n3,4\n")}, data={"engine": "duckdb"}).json()["id"]
    q = "select * from data"
    r = c.post(f"/api/dbs/{d}/whatif/predict", json={"queries": [q], "change": {}}); assert r.status_code == 200, r.text
    for path, body in (("run", {"queries": [q], "change": CI}), ("run", {"queries": [q], "change": DDL}),
                       ("scale", {"sql": q, "table": "data"}), ("compare", {"queries": [q], "changes": [CI, DROP]})):
        r = c.post(f"/api/dbs/{d}/whatif/{path}", json=body)
        assert r.status_code == 400, (path, r.text)
