import glob, hashlib, sqlite3, sys, tempfile, os
from pathlib import Path
import pytest
sys.path[:0] = [str(Path(__file__).parent.parent / "backend")]
from queryverse import arena, rewrites
from queryverse.execsql import Rejected
from queryverse.workspace import open_ro


PATHS = {}


@pytest.fixture
def con(tmp_path):
    p = tmp_path / "t.db"
    c = sqlite3.connect(p)
    c.executescript("""
    create table a(id integer primary key, x int, k int, f real, name text);
    create table b(y int);
    insert into a values (1,1,10,0.1,'p'),(2,2,20,0.2,'q'),(3,NULL,30,0.3,'r'),(4,4,40,0.4,'s'),(5,2,50,0.5,'t');
    insert into b values (1),(1),(2),(NULL);
    """)
    c.commit(); c.close()
    c = open_ro(p)
    PATHS[id(c)] = p
    return c


def go(con, sql, cands, **kw):
    return arena.arena(con, sql, cands, **kw)


def verdicts(r):
    return [c["comparison"]["verdict"] for c in r["candidates"]]


def test_same_different_and_not_in_null_trap(con):
    sql = "select id from a where x in (select y from b)"
    r = go(con, sql, [
        "select id from a where exists (select 1 from b where b.y = a.x)",
        "select id from a where x not in (select y from b)",
        "select id from a"])
    assert verdicts(r) == [arena.SAME, arena.DIFFERENT, arena.DIFFERENT]
    assert "different" in r["candidates"][1]["comparison"]["statement"].lower()
    assert r["winner"] is None and all(c["rank"] is None for c in r["candidates"])  # no runs: no time ranking
    assert all("is equivalent" not in c["comparison"]["statement"].lower() for c in r["candidates"])


def test_ordering_only_when_order_by(con):
    r = go(con, "select id from a order by id", ["select id from a order by id desc"])
    assert verdicts(r) == [arena.ORDER_DIFFERS] and not r["candidates"][0]["comparison"]["rankable"]
    r = go(con, "select id from a", ["select id from a order by id desc"])
    assert verdicts(r) == [arena.SAME]


def test_float_tolerance(con):
    r = go(con, "select f from a", ["select f + 1e-12 from a"])
    assert verdicts(r) == [arena.SAME_TOL]
    r = go(con, "select f from a", ["select f + 1e-3 from a"])
    assert verdicts(r) == [arena.DIFFERENT]


def test_nondeterministic_truncated_error_not_comparable(con):
    r = go(con, "select id, random() from a", ["select id, random() from a"])
    assert verdicts(r) == [arena.NOT_COMPARABLE] and "nondeterministic" in r["candidates"][0]["comparison"]["reason"]
    r = go(con, "select id from a", ["select id, random() from a", "select id from nope", "select id from a"], max_rows=3)
    assert verdicts(r) == [arena.NOT_COMPARABLE] * 3  # original truncated at 3 rows
    r = go(con, "select id from a", ["select id from nope"])
    assert r["candidates"][0]["error"] and r["candidates"][0]["rank"] is None


def test_candidate_nondeterminism_blocks_ranking(con):
    r = go(con, "select id from a", ["select id from a where random() > -1"], runs=5)
    assert verdicts(r) == [arena.NOT_COMPARABLE] and "skipped" in r["candidates"][0]["bench"] and r["winner"] is None


def test_index_candidate_plan_diff_and_size(con):
    sql = "select id from a where k = 30"
    r = go(con, sql, [{"sql": sql, "with_index": True, "label": "with idx"}, sql], index_ddl="create index ix_k on a(k)")
    c0, c1 = r["candidates"]
    assert c0["plan_diff"]["changed"] and c0["plan_diff"]["full_scans_after"] < c0["plan_diff"]["full_scans_before"]
    assert not c1["plan_diff"]["changed"]
    assert r["index"]["name"] == "ix_k" and r["size"]["index_bytes"] >= 0
    assert "storage" in c0["tradeoffs"] and c0["tradeoffs"]["storage"].startswith("+")
    assert c1["tradeoffs"]["storage"] == "no extra storage"
    with pytest.raises(Rejected):
        go(con, sql, [{"sql": sql, "with_index": True}])  # index requested, no ddl


def test_benchmark_rank_only_with_gates(con):
    sql = "select id from a where k = 30"
    r = go(con, sql, [sql, "select id from a"], runs=5)
    for c in r["candidates"]:
        b = c["bench"]
        assert b is not None
        if c["rank"] is not None:
            assert b["verdict"] == "after_faster" and c["comparison"]["rankable"]
        assert "time" in c["tradeoffs"]
    assert r["candidates"][1]["bench"].get("skipped")  # different result: never benchmarked
    assert r["candidates"][1]["rank"] is None
    assert r["bench_label"]


@pytest.mark.parametrize("bad", [
    "delete from a", "select 1; select 2", "pragma table_info(a)", "attach database 'x.db' as y",
    "select load_extension('x')", "insert into a values (9,9,9,9,'z')", "create table z(i)",
    "with t as (select 1) delete from a", "x" * 20001])
def test_hostile_candidates_error_not_rank(con, bad):
    r = None
    try:
        r = go(con, "select id from a", [bad, "select id from a"])
    except Rejected:
        return  # oversize is rejected up front
    assert r["candidates"][0]["error"] and r["candidates"][0]["rank"] is None
    assert verdicts(r)[1] == arena.SAME
    assert con.execute("select count(*) from a").fetchone()[0] == 5


@pytest.mark.parametrize("kw", [{"timeout": 0}, {"timeout": 1e10}, {"timeout": float("nan")}, {"max_rows": 0}, {"max_rows": -5},
                                {"runs": 0}, {"runs": 10**6}, {"float_tol": float("inf")}, {"float_tol": -1}, {"float_tol": True}])
def test_bad_limits(con, kw):
    with pytest.raises(Rejected):
        go(con, "select 1", ["select 1"], **kw)


@pytest.mark.parametrize("cands", [[], ["select 1"] * 9, "select 1", [1], [{"sql": ""}], [{"sql": "select 1", "with_index": "yes"}]])
def test_bad_candidates(con, cands):
    with pytest.raises(Rejected):
        go(con, "select 1", cands)


def test_bad_original_and_bad_index_ddl(con):
    for sql in ("delete from a", "select * from nope", ""):
        with pytest.raises(Rejected):
            go(con, sql, ["select 1"])
    for ddl in ("drop table a", "create index i on nope(x)", "create table t(i)", "create index i on a(x); drop table a"):
        with pytest.raises(Rejected):
            go(con, "select 1", [{"sql": "select 1", "with_index": True}], index_ddl=ddl)


def test_timeout_is_a_candidate_error(con):
    slow = "with recursive r(n) as (select 1 union all select n+1 from r) select count(*) from r"
    r = go(con, "select 1", [slow, "select 1"], timeout=0.2)
    assert r["candidates"][0]["error"] and r["candidates"][0]["rank"] is None and verdicts(r)[1] == arena.SAME


def test_original_untouched_and_tempdirs_cleaned(con):
    sha = lambda: hashlib.sha256(Path(PATHS[id(con)]).read_bytes()).hexdigest()
    before, dirs = sha(), set(glob.glob(os.path.join(tempfile.gettempdir(), "qv-exp-*")))
    go(con, "select id from a where k=30", [{"sql": "select id from a where k=30", "with_index": True}], index_ddl="create index ix on a(k)", runs=5)
    with pytest.raises(Rejected):
        go(con, "select 1", [{"sql": "select 1", "with_index": True}], index_ddl="drop table a")
    assert sha() == before
    assert set(glob.glob(os.path.join(tempfile.gettempdir(), "qv-exp-*"))) == dirs


def test_report_fields(con):
    r = go(con, "select 1", ["select 1"])
    assert r["environment"]["sqlite_version"] and r["seeds"]["random"] is None and "proof" in r["equivalence_wording"]
    assert r["limits"]["max_candidates"] == 8


def test_limits_are_clamped(con):
    r = go(con, "select 1", ["select 1"], timeout=1e9, max_rows=10**9)
    assert r["limits"]["timeout_s"] <= 30 and r["limits"]["max_rows"] <= 10000


def test_review_fixes():
    from queryverse import rewrites
    assert arena._has_order("select a from t union select a from u order by a")[0]
    nd = rewrites.nondeterministic("select date(), datetime(), strftime('%Y'), date('now') from t")
    assert {"date()", "datetime()", "strftime()", "'now'"} <= set(nd)
    assert arena._sig(0) is None and arena._sig(1e-9) == 10
    big = {"rows": [(123456789.0,)], "columns": ["x"], "truncated": False}
    near = {"rows": [(123456789.4,)], "columns": ["x"], "truncated": False}
    assert arena.compare(big, near, False, [], 1e-9)["verdict"] == arena.DIFFERENT
    assert arena.compare(big, near, False, [], 0)["verdict"] == arena.DIFFERENT
