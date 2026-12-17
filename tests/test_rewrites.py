import sqlite3, sys
from pathlib import Path
import pytest
sys.path[:0] = [str(Path(__file__).parent.parent / "backend")]
from queryverse import execsql, rewrites
from queryverse.experiment import _multiset
from queryverse.workspace import open_ro


@pytest.fixture
def con(tmp_path):
    p = tmp_path / "t.db"
    c = sqlite3.connect(p)
    c.executescript("""
    create table a(id integer primary key, x int, k int, name text);
    create table b(y int, z int);
    insert into a values (1,1,10,'p'),(2,2,20,'q'),(3,NULL,30,'r'),(4,4,40,'s'),(5,2,50,'t'),(6,5,50,'u');
    insert into b values (1,1),(1,2),(2,1),(NULL,1),(4,0);   -- duplicate key 1, a NULL key
    create table c(y int);
    insert into c values (1),(2),(4);                         -- NULL-free
    """)
    c.commit(); c.close()
    return open_ro(p)


def rows(con, sql):
    return _multiset(execsql.run(con, sql, 5, 10000, raw=True)["rows"])


def alts(con, sql):
    g = rewrites.generate(sql, con)
    return {a["kind"]: a for a in g["alternatives"]}, {s["kind"]: s["reason"] for s in g["skipped"]}


def test_in_to_exists_and_join_same_on_data_despite_duplicates_and_nulls(con):
    sql = "select id, x from a where x in (select y from b)"
    al, _ = alts(con, sql)
    assert "EXISTS" in al["in_to_exists"]["sql"] and "a.x" in al["in_to_exists"]["sql"]  # unqualified x bound to the outer table
    for k in ("in_to_exists", "in_to_join"):
        assert rows(con, al[k]["sql"]) == rows(con, sql), k
    assert "DISTINCT" in al["in_to_join"]["sql"]  # plain JOIN would multiply the duplicate key 1


def test_not_in_to_not_exists_differs_when_null_present_and_is_flagged(con):
    sql = "select id from a where x not in (select y from b)"
    al, _ = alts(con, sql)
    c = al["not_in_to_not_exists"]
    assert c["risk_level"] == "high" and "NULL-UNSAFE" in next(r["note"] for r in c["risks"] if r["area"] == "null")
    assert rows(con, sql) == _multiset([])  # NULL in b.y: NOT IN returns nothing
    assert rows(con, c["sql"]) != rows(con, sql)  # the flagged difference is real
    # NULL-free subquery column and no NULL x: same
    sql2 = "select id from a where x is not null and x not in (select y from c)"
    c2 = alts(con, sql2)[0]["not_in_to_not_exists"]
    assert rows(con, c2["sql"]) == rows(con, sql2)


def test_distinct_to_group_by(con):
    sql = "select distinct x, k > 25 from a"
    al, _ = alts(con, sql)
    assert "GROUP BY 1, 2" in al["distinct_to_group_by"]["sql"]
    assert rows(con, al["distinct_to_group_by"]["sql"]) == rows(con, sql)  # NULL x collapses to one row in both


def test_offset_to_keyset_is_flagged_and_wrong_on_ties(con):
    sql = "select id, k from a order by k limit 2 offset 5"  # k has a tie (50, 50) at the boundary
    al, _ = alts(con, sql)
    c = al["offset_to_keyset"]
    assert c["risk_level"] == "high" and "NON-EQUIVALENT" in c["risks"][1]["note"] and "k > 50" in c["sql"] and "OFFSET" not in c["sql"]
    assert len(rows(con, sql)) == 1 and rows(con, c["sql"]) != rows(con, sql)  # the tied row is skipped: the flag is real
    ok = alts(con, "select id, k from a order by k limit 2 offset 3")[0]["offset_to_keyset"]  # unique boundary key: same here
    assert rows(con, ok["sql"]) == rows(con, "select id, k from a order by k limit 2 offset 3")


def test_offset_without_connection_is_a_non_runnable_template():
    g = rewrites.generate("select id from a order by k limit 2 offset 3")
    c = next(a for a in g["alternatives"] if a["kind"] == "offset_to_keyset")
    assert c["runnable"] is False and ":last_key" in c["sql"]


def test_simplify_predicates(con):
    sql = "select id from a where x = 2 and x = 2 and 1 = 1"
    al, _ = alts(con, sql)
    assert al["simplify_predicates"]["sql"].count("x = 2") == 1
    assert rows(con, al["simplify_predicates"]["sql"]) == rows(con, sql)


def test_skips_with_reasons(con):
    _, sk = alts(con, "select id from a where x in (select max(y) from b)")
    assert "aggregates" in sk["in_to_exists"]
    _, sk = alts(con, "select id from a where x in (select y from b limit 1)")
    assert "LIMIT" in sk["in_to_join"]
    _, sk = alts(con, "select id from a where not (x in (select y from b))")
    assert "in_to_exists" in sk  # IN under NOT is not the plain IN form
    _, sk = alts(con, "select id from a where x in (select y from b) or k = 1")
    assert "top-level" in sk["in_to_join"]


def test_name_capture_is_refused(con):
    # b has column z; outer a has none, but outer-qualified alias reused inside is the capture case
    _, sk = alts(con, "select a.id from a where a.x in (select y from b, a)")
    assert "capture" in sk["in_to_exists"]


def test_every_alternative_has_all_five_risk_areas_and_never_says_equivalent(con):
    g = rewrites.generate("select distinct x from a where x in (select y from b) and 1=1", con)
    assert g["alternatives"]
    for a in g["alternatives"]:
        assert [r["area"] for r in a["risks"]] == list(rewrites.AREAS)
        assert a["equivalence_claim"].startswith("not verified")
        assert "equivalent" not in (a["equivalence_claim"] + a["title"]).lower().replace("non-equivalent", "")


def test_nondeterministic_detection():
    assert "random" in rewrites.nondeterministic("select random() from a")
    assert "'now'" in rewrites.nondeterministic("select datetime('now')")
    assert "current_timestamp" in rewrites.nondeterministic("select current_timestamp")
    assert rewrites.nondeterministic("select 'random' from a") == []
    assert rewrites.nondeterministic("selec random(") == ["random"]  # unparsable: conservative text scan
    g = rewrites.generate("select id, random() r from a where x in (select y from b)")
    assert "random" in next(r for r in g["alternatives"][0]["risks"] if r["area"] == "nondeterministic")["note"]


def test_user_alternative_goes_through_the_allowlist(con):
    ok = rewrites.user_alternative(con, "select id from a where x = 2", "mine", "select id from a")
    assert ok["source"] == "user" and ok["risk_level"] == "unknown" and len(ok["risks"]) == 5
    for bad in ("delete from a", "select 1; select 2", "pragma table_info(a)", "attach database 'x' as y", "", "   ",
                "select load_extension('x')", "insert into a values (9,9,9,'z')", "select * from nope", "x" * 20001,
                "create table z(a)", "with t as (select 1) delete from a"):
        with pytest.raises(execsql.Rejected):
            rewrites.user_alternative(con, bad)
    assert con.execute("select count(*) from a").fetchone()[0] == 6


def test_bad_original_rejected(con):
    for bad in ("", "delete from a", "select 1 union select 2", "not sql at all ((", "pragma user_version"):
        with pytest.raises(execsql.Rejected):
            rewrites.generate(bad, con)
