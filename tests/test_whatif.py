import sqlite3, sys
from pathlib import Path
import pytest
sys.path[:0] = [str(Path(__file__).parent.parent / "backend")]
from queryverse.engine import Rejected, get_engine
from queryverse.whatif import statements, validate, q

E = get_engine("sqlite")


@pytest.fixture
def db(tmp_path):
    p = tmp_path / "w.db"
    c = sqlite3.connect(p)
    c.executescript("""
        create table parent(id integer primary key, name text);
        create table t(id integer primary key, a text, b text, qty text, note text, pid integer references parent(id));
        create index t_ab on t(a, b);
        create view vt as select a from t;
        create table "we""ird"("select" text, "ü;x" text);
        create table chk(id integer primary key, v integer check (v > 0));
        insert into parent values (1,'p');
        insert into t values (1,'x','y','3',null,1),(2,'x','z','abc','n',1),(3,'q','z','4.5','m',1);
    """)
    c.commit(); c.close()
    return p


def run(db, spec):
    con = E.open_ro(db)
    try:
        s = validate(con, spec, E)
        return s, statements(spec, s)
    finally:
        con.close()


def bad(db, spec, msg=""):
    with pytest.raises(Rejected, match=msg):
        run(db, spec)


def apply(db, out):
    c = sqlite3.connect(db, isolation_level=None)
    for st in out["statements"]:
        c.execute(st)
    return c


def test_create_drop_reorder(db):
    _, o = run(db, dict(kind="create_index", table="t", index="t_q", columns=["qty", "note"]))
    assert o["statements"] == ['CREATE INDEX "t_q" ON "t" ("qty", "note")']
    _, o = run(db, dict(kind="drop_index", table="t", index="t_ab"))
    assert o["statements"] == ['DROP INDEX "t_ab"']
    _, o = run(db, dict(kind="reorder_index", table="t", index="t_ab", columns=["b", "a"]))
    c = apply(db, o)
    assert [r[2] for r in c.execute("pragma index_info(t_ab)")] == ["b", "a"]


def test_index_invalid(db):
    for spec, m in [(dict(index="t_ab", columns=["a"]), "already exists"), (dict(index="n", columns=[]), "non-empty"),
                    (dict(index="n", columns=["nope"]), "does not exist"), (dict(index="n", columns=["a", "a"]), "duplicate"),
                    (dict(index="sqlite_x", columns=["a"]), "sqlite_")]:
        bad(db, dict(kind="create_index", table="t", **spec), m)
    bad(db, dict(kind="drop_index", table="t", index="nope"), "does not exist")
    bad(db, dict(kind="drop_index", table="t", index="sqlite_autoindex_parent_1"), "does not exist")
    bad(db, dict(kind="reorder_index", table="t", index="t_ab", columns=["a", "b"]), "different order")
    bad(db, dict(kind="reorder_index", table="t", index="t_ab", columns=["a", "qty"]), "different order")


def test_drop_column_and_unknowns(db):
    _, o = run(db, dict(kind="drop_column", table="t", column="note"))
    assert o["statements"] == ['ALTER TABLE "t" DROP COLUMN "note"']
    bad(db, dict(kind="drop_column", table="t", column="zz"), "does not exist")
    bad(db, dict(kind="drop_column", table="nope", column="a"), "does not exist")
    bad(db, dict(kind="explode", table="t"), "unknown kind")
    bad(db, "x", "object")
    bad(db, dict(kind="drop_column", table="sqlite_master", column="sql"), "does not exist")


def test_change_type_rebuild_runs(db):
    s, o = run(db, dict(kind="change_type", table="t", column="qty", new_type="integer"))
    con = sqlite3.connect(db)
    assert con.execute(o["count_sql"]["lossy"]).fetchone()[0] == 2  # 'abc' and '4.5'
    c = apply(db, o)
    assert c.execute("select typeof(qty) from t where id=1").fetchone()[0] == "integer"
    assert c.execute("select count(*) from vt").fetchone()[0] == 3
    assert c.execute("select count(*) from sqlite_master where name='t_ab'").fetchone()[0] == 1
    assert c.execute("pragma foreign_key_check").fetchall() == []
    bad(db, dict(kind="change_type", table="t", column="qty", new_type="VARCHAR(5)"), "type must be")
    bad(db, dict(kind="change_type", table="t", column="id", new_type="TEXT"), "primary key")


def test_add_constraints(db):
    _, o = run(db, dict(kind="add_constraint", table="t", column="note", constraint="not_null"))
    assert sqlite3.connect(db).execute(o["count_sql"]["would_violate"]).fetchone()[0] == 1
    _, o = run(db, dict(kind="add_constraint", table="t", column="a", constraint="unique"))
    assert sqlite3.connect(db).execute(o["count_sql"]["would_violate"]).fetchone()[0] == 1
    _, o = run(db, dict(kind="add_constraint", table="t", column="qty", constraint="check", check="length(qty) < 4 and qty <> 'abc'"))
    assert sqlite3.connect(db).execute(o["count_sql"]["would_violate"]).fetchone()[0] == 1
    c = sqlite3.connect(db, isolation_level=None)
    c.execute("delete from t where qty='abc'"); c.close()  # the counted violating row would make the rebuild itself fail
    c = apply(db, o)
    with pytest.raises(sqlite3.IntegrityError):
        c.execute("insert into t(qty) values ('abc')")
    bad(db, dict(kind="add_constraint", table="t", column="a", constraint="weird"), "constraint must")
    bad(db, dict(kind="add_constraint", table="chk", column="v", constraint="unique"), "would lose")


@pytest.mark.parametrize("expr,msg", [
    ("1; drop table t", "single expression"), ("qty > 1 -- x", "single expression"), ("qty /* x */ > 1", "single"),
    ("(select 1)", "subqueries"), ("load_extension('x')", "not allowed"), ("randomblob(9) is null", "not allowed"),
    ("1) , (2", "unbalanced"), ("qty > 'a", "unterminated"), ("nosuchcol_x(1)", "not allowed"), ("", "empty"),
    ("zeroblob(1)", "not allowed"), ("qty >", "does not compile"), ("x" * 600, "too long")])
def test_check_abuse(db, expr, msg):
    bad(db, dict(kind="add_constraint", table="t", column="qty", constraint="check", check=expr), msg)


def test_check_literals_not_scanned(db):
    run(db, dict(kind="add_constraint", table="t", column="qty", constraint="check", check="qty <> 'a;--(select'"))


def test_identifier_quoting(db):
    assert q('a"b') == '"a""b"' and q("ü;x") == '"ü;x"' and q("select") == '"select"'
    with pytest.raises(Rejected):
        q("a\x00b")
    with pytest.raises(Rejected):
        q("")
    _, o = run(db, dict(kind="drop_column", table='we"ird', column="select"))
    assert o["statements"] == ['ALTER TABLE "we""ird" DROP COLUMN "select"']
    _, o = run(db, dict(kind="create_index", table='we"ird', index='i"; drop table t; --', columns=["ü;x", "select"]))
    c = apply(db, o)
    assert c.execute("select count(*) from sqlite_master where name='t'").fetchone()[0] == 1
    assert c.execute("select count(*) from sqlite_master where name = ?", ('i"; drop table t; --',)).fetchone()[0] == 1
    _, o = run(db, dict(kind="change_type", table='we"ird', column="ü;x", new_type="TEXT"))
    apply(db, o)
    bad(db, dict(kind="drop_column", table="t", column='a"; --'), "does not exist")


def test_duckdb_refuses(db):
    pytest.importorskip("duckdb")
    d = get_engine("duckdb")
    assert (d.capabilities["whatif_schema"], d.capabilities["whatif_scale"], d.capabilities["whatif_predict"]) == (False, False, True)
    assert E.capabilities["whatif_schema"] and E.capabilities["whatif_scale"] and E.capabilities["whatif_predict"]
    with pytest.raises(Rejected, match="whatif_schema is not supported on duckdb"):
        validate(None, dict(kind="drop_index", table="t", index="i"), d)
