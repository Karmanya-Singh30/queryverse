import glob, hashlib, os, sqlite3, sys, tempfile
from pathlib import Path
import pytest
sys.path[:0] = [str(Path(__file__).parent.parent / "backend")]
from queryverse import scale
from queryverse.execsql import Rejected
from test_backend import shop, ws  # fixtures

JOIN = "select t.pad, u.pad from t join u on u.a=t.a where t.pad='x' and u.pad='x'"


def sha(p): return hashlib.sha256(Path(p).read_bytes()).hexdigest()


def tmps(): return set(glob.glob(os.path.join(tempfile.gettempdir(), "qv-exp-*")))


def mk(tmp_path, *ddl, nt=40, nu=100):
    p = tmp_path / "s.db"
    c = sqlite3.connect(p)
    c.execute("create table t(id integer primary key, a int, pad text)")
    c.execute("create table u(id integer primary key, a int, pad text)")
    c.executemany("insert into t(a,pad) values(?,'x')", [(i,) for i in range(nt)])
    c.executemany("insert into u(a,pad) values(?,'x')", [(i,) for i in range(nu)])
    c.execute("create index ta on t(a)"); c.execute("create index ua on u(a)")
    for s in ddl:
        c.execute(s)
    c.commit(); c.close()
    return p


def ro(p): return sqlite3.connect(Path(p).resolve().as_uri() + "?mode=ro", uri=True)


def go(p, sql="select count(*) from t", table="t", **kw):
    b = ro(p)
    try:
        return scale.run_scale(b, sql, table, runs=1, **kw)
    finally:
        b.close()


def test_plan_flip_after_analyze_hash_and_no_leak(tmp_path):
    p, before = mk(tmp_path), tmps()
    h = sha(p)
    r = go(p, JOIN, analyze=True)
    assert [f["rows"] for f in r["factors"]] == [40, 80, 200, 400]
    assert r["plan_flips"] == [5, 10] and r["factors"][0]["plan"][0] == "SCAN t"
    assert r["factors"][2]["plan"][0] == "SCAN u" and r["factors"][2]["plan_added"]
    assert r["synthetic"] is True and "distribution not preserved" in r["note"] and r["caveat"] == "a guide, not a forecast"
    assert all(f["median_ms"] is not None and f["db_bytes"] > 0 for f in r["factors"])
    assert "equivalent" not in repr(r).lower() and "projected_ms" not in r
    assert sha(p) == h and tmps() == before


def test_no_flip_without_change_in_plan(tmp_path):
    assert go(mk(tmp_path))["plan_flips"] == []


def test_rowids_fresh_and_data_replicated(tmp_path, monkeypatch):
    p = mk(tmp_path)
    seen = {}
    real = scale._analyze
    monkeypatch.setattr(scale, "_analyze", lambda path, dl: (seen.setdefault("c", sqlite3.connect(path).execute("select count(*), count(distinct id), count(distinct a) from t").fetchone()), real(path, dl)))
    go(p, analyze=True, factors=[1, 5])
    assert seen["c"] == (40, 40, 40)  # first ANALYZE is at factor 1; check the larger one below
    monkeypatch.undo()
    got = []
    monkeypatch.setattr(scale, "_analyze", lambda path, dl: got.append(sqlite3.connect(path).execute("select count(*), count(distinct id), count(distinct a) from t").fetchone()))
    go(p, analyze=True, factors=[1, 5])
    assert got[-1] == (200, 200, 40)


def test_change_applied_to_copy(tmp_path):
    p = mk(tmp_path)
    r = go(p, "select count(*) from t where a=3", factors=[1, 2], change=dict(kind="drop_index", table="t", index="ta"))
    assert r["factors"][0]["plan"] == ["SCAN t"] and r["change"]["kind"] == "drop_index"
    assert ro(p).execute("select count(*) from sqlite_master where name='ta'").fetchone()[0] == 1


@pytest.mark.parametrize("ddl,pat", [
    ("create table w(a integer primary key, b) without rowid", "WITHOUT ROWID"),
    ("create table w(a text primary key, b)", "UNIQUE|non-integer"),
    ("create table w(a int, b unique)", "UNIQUE"),
    ("create table w(a int, b); create unique index wi on w(a)", "UNIQUE"),
    ("create table w(a int, b); create trigger tr after insert on w begin select 1; end", "triggers"),
    ("create table w(a int, b); create table c(x references w(a))", "foreign key"),
])
def test_refusals(tmp_path, ddl, pat):
    p = mk(tmp_path)
    c = sqlite3.connect(p); c.executescript(ddl); c.close()
    before = tmps()
    with pytest.raises(Rejected, match=pat):
        go(p, "select count(*) from w", table="w")
    assert tmps() == before


@pytest.mark.parametrize("kw,pat", [(dict(table="nope"), "does not exist"), (dict(factors=[1, 11]), "factors"),
                                    (dict(factors=[1, 2, 3, 4, 5, 6, 7]), "factors"), (dict(factors=[2, 5]), "include 1"),
                                    (dict(factors=[1, 1]), "factors"), (dict(factors=[1, True]), "factors"),
                                    (dict(factors=[1, 2.0]), "factors"), (dict(factors=[]), "factors")])
def test_refusals_misc(tmp_path, kw, pat):
    with pytest.raises(Rejected, match=pat):
        go(mk(tmp_path), **kw)


def test_empty_table_refused(tmp_path):
    p = mk(tmp_path, "create table e(a int)")
    with pytest.raises(Rejected, match="no rows"):
        go(p, "select count(*) from e", table="e")


def test_caps_refuse_before_building(tmp_path, monkeypatch):
    p = mk(tmp_path)
    before = tmps()
    monkeypatch.setattr(scale, "MAX_ROWS", 300)
    with pytest.raises(Rejected, match="exceed the caps"):
        go(p)  # largest factor 10 -> 400 rows
    assert go(p, factors=[1, 5])["factors"][-1]["rows"] == 200  # 200 <= 300 passes
    monkeypatch.setattr(scale, "MAX_ROWS", 2_000_000)
    monkeypatch.setattr(scale, "MAX_BYTES", 2_000_000)
    monkeypatch.setattr(scale, "_table_bytes", lambda *a: 1_000_000)  # host-independent: dbstat may or may not exist
    with pytest.raises(Rejected, match="exceed the caps|too large"):
        go(p)
    assert tmps() == before


def test_timeout_and_budget_cleanup(tmp_path, monkeypatch):
    p, before = mk(tmp_path), tmps()
    slow = "with recursive r(n) as (select 1 union all select n+1 from r) select count(*) from r"
    with pytest.raises(Rejected, match="timed out"):
        go(p, slow, timeout=0.05)
    assert tmps() == before
    monkeypatch.setattr(scale, "TOTAL_BUDGET_S", 0.2)
    with pytest.raises(Rejected, match="budget"):
        go(p)
    assert tmps() == before


def test_non_select_rejected(tmp_path):
    p = mk(tmp_path)
    with pytest.raises(Rejected):
        go(p, "delete from t")


def test_shop_orders_real_run(shop):
    h = sha(shop)
    r = go(shop, "select status, count(*) from orders group by status", table="orders")
    assert [f["rows"] for f in r["factors"]] == [50000, 100000, 250000, 500000] and sha(shop) == h


def test_duckdb_refused(tmp_path):
    pytest.importorskip("duckdb")
    with pytest.raises(Rejected, match="whatif_scale"):
        scale.run_scale(ro(mk(tmp_path)), "select 1", "t", engine="duckdb")


def test_trigger_refusal_is_case_insensitive_and_extreme_rowids_refused(tmp_path):
    (tmp_path / "a").mkdir(); (tmp_path / "b").mkdir()
    p = mk(tmp_path / "a", "create table W2(id integer primary key, x)", "insert into W2 values (1,1),(2,2)",
           "create trigger tr after insert on W2 begin insert into W2(x) values(9); end")
    with pytest.raises(Rejected):
        go(p, "select count(*) from w2", table="w2")
    q = mk(tmp_path / "b", "create table big(id integer primary key, x)", "insert into big values (-9223372036854775808,1)", "insert into big values (-1,2)")
    with pytest.raises(Rejected, match="overflow"):
        go(q, "select count(*) from big", table="big")
