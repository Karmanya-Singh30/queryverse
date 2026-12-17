import hashlib, os, sqlite3, sys
from pathlib import Path
import pytest
sys.path[:0] = [str(Path(__file__).parent.parent / "backend")]
from queryverse import whatif_apply as wa
from queryverse.engine import Rejected, get_engine
from queryverse.whatif_apply import apply, discard, _Auth

CASES = (Path(__file__).parent / "fixtures" / "whatif" / "cases.sql").read_text()


def mk(tmp_path, script, name="b.db"):
    p = tmp_path / name
    c = sqlite3.connect(p)
    c.execute("pragma trusted_schema=on")
    c.executescript(script)
    c.commit(); c.close()
    return str(p)


@pytest.fixture
def db(tmp_path):
    return mk(tmp_path, """
        create table parent(id integer primary key, name text, code text);
        create table t(id integer primary key, a text, b text, qty text, note text, pid integer references parent(id));
        create index t_ab on t(a, b);
        create index t_qty on t(qty);
        create view vt as select a, qty from t;
        create table log(x);
        create trigger trg after insert on t begin insert into log values (new.note); end;
        insert into parent values (1,'p','c1'),(2,'q','c2');
        insert into t values (1,'x','y','3',null,1),(2,'x','z','abc','n',1),(3,'q','z','4.5','m',2);
    """)


def h(p):
    return hashlib.sha256(Path(p).read_bytes()).hexdigest()


def ok(db, spec, timeout=5):
    r = apply(db, spec, timeout)
    assert r["blocked"] is None, r["blocked"]
    return r


def after(r):
    return sqlite3.connect(r["copy_path"])


def test_each_kind(db):
    before = h(db)
    r = ok(db, dict(kind="create_index", table="t", index="t_n", columns=["note"]))
    assert r["size_after"] > r["size_before"] and any(i["name"] == "t_n" for i in r["after"]["indexes"])
    discard(r["copy_path"])
    r = ok(db, dict(kind="drop_index", table="t", index="t_qty"))
    assert not any(i["name"] == "t_qty" for i in r["after"]["indexes"])
    assert {"kind": "view", "name": "t_qty", "column": None} not in r["dependencies"]
    discard(r["copy_path"])
    r = ok(db, dict(kind="reorder_index", table="t", index="t_ab", columns=["b", "a"]))
    assert [i for i in r["after"]["indexes"] if i["name"] == "t_ab"][0]["columns"] == ["b", "a"]
    discard(r["copy_path"])
    r = ok(db, dict(kind="drop_column", table="t", column="pid"))
    assert "pid" not in [c["name"] for c in r["after"]["columns"]]
    assert {"kind": "fk", "name": "t -> parent", "column": "pid"} in r["dependencies"]
    discard(r["copy_path"])
    assert h(db) == before


def test_drop_column_blocked_reports_dependencies(db):
    r = apply(db, dict(kind="drop_column", table="t", column="qty"), 5)
    assert r["blocked"].startswith("blocked: ") and r["copy_path"] is None
    kinds = {(d["kind"], d["name"]) for d in r["dependencies"]}
    assert ("index", "t_qty") in kinds and ("view", "vt") in kinds


def test_change_type_rebuild(db):
    r = ok(db, dict(kind="change_type", table="t", column="qty", new_type="INTEGER"))
    assert r["counts"]["lossy_casts"] == 2 and r["warnings"]
    c = after(r)
    assert c.execute("select count(*) from t").fetchone()[0] == 3
    names = {x[0] for x in c.execute("select name from sqlite_master")}
    assert {"t_qty", "t_ab", "vt", "trg"} <= names and "t_whatif_new" not in names
    assert c.execute("pragma integrity_check").fetchone()[0] == "ok" and c.execute("pragma foreign_key_check").fetchall() == []
    c.close(); discard(r["copy_path"])
    r = ok(db, dict(kind="change_type", table="t", column="qty", new_type="REAL"))
    assert r["approximate"] is True
    discard(r["copy_path"])


def test_add_constraint(db):
    r = apply(db, dict(kind="add_constraint", table="t", column="note", constraint="not_null"), 5)
    assert r["blocked"] and r["counts"]["would_violate_not_null"] == 1 and r["copy_path"] is None
    r = apply(db, dict(kind="add_constraint", table="t", column="a", constraint="unique"), 5)
    assert r["blocked"] and r["counts"]["would_violate_unique"] == 1
    r = ok(db, dict(kind="add_constraint", table="t", column="note", constraint="unique"))
    assert r["counts"]["would_violate_unique"] == 0
    discard(r["copy_path"])
    r = ok(db, dict(kind="add_constraint", table="t", column="id", constraint="check", check="id > 0"))
    c = after(r)
    with pytest.raises(sqlite3.IntegrityError):
        c.execute("insert into t(id) values (-5)")
    c.close(); discard(r["copy_path"])


def test_fk_violation_rolls_back(tmp_path):
    p = mk(tmp_path, """
        create table parent(id integer primary key, code text unique);
        create table child(id integer primary key, pc text, foreign key(pc) references parent(code));
        insert into parent values (1,'a'); insert into child values (1,'a');
    """)
    r = apply(p, dict(kind="change_type", table="parent", column="code", new_type="INTEGER"), 5)  # 'a' -> 0 breaks the FK
    assert r["blocked"] and "foreign key" in r["blocked"] and r["copy_path"] is None


def test_refused_rebuild_is_blocked(tmp_path):
    p = mk(tmp_path, CASES)
    r = apply(p, dict(kind="change_type", table="t", column="d", new_type="TEXT"), 5)
    assert r["blocked"].startswith("blocked: rebuild would lose") and r["copy_path"] is None


def test_original_untouched_and_copy_cleaned_on_failure(db, monkeypatch):
    before = h(db)
    made = []
    real = wa.tempfile.mkdtemp
    monkeypatch.setattr(wa.tempfile, "mkdtemp", lambda **k: made.append(real(**k)) or made[-1])
    monkeypatch.setattr(wa, "_run", lambda *a: (_ for _ in ()).throw(Rejected("boom")))
    with pytest.raises(Rejected):
        apply(db, dict(kind="create_index", table="t", index="z", columns=["a"]), 5)
    assert made and not os.path.exists(made[0]) and h(db) == before


def test_blocked_cleans_copy(db):
    import tempfile
    n = lambda: {x for x in os.listdir(tempfile.gettempdir()) if x.startswith("qv-exp-")}
    b = n()
    apply(db, dict(kind="drop_column", table="t", column="qty"), 5)
    assert n() == b


@pytest.mark.parametrize("spec,msg", [
    (dict(kind="create_index", table="t", index='x"; drop table t; --', columns=["a"]), None),
    (dict(kind="create_index", table="t", index="ok", columns=['a"); drop table t; --']), "does not exist"),
    (dict(kind="add_constraint", table="t", column="a", constraint="check", check="a in (select 1)"), "subqueries"),
    (dict(kind="add_constraint", table="t", column="a", constraint="check", check="load_extension('x') = 1"), "not allowed"),
    (dict(kind="add_constraint", table="t", column="a", constraint="check", check="length(zeroblob(9e9)) > 0"), "not allowed"),
    (dict(kind="add_constraint", table="t", column="a", constraint="check", check="a = 1; drop table t"), "single expression"),
    (dict(kind="drop_index", table="t; drop table t", index="t_ab"), "does not exist"),
])
def test_hostile_specs(db, spec, msg):
    before = h(db)
    if msg is None:  # a name full of quotes is just a name
        r = ok(db, spec)
        c = after(r)
        assert c.execute("select count(*) from t").fetchone()[0] == 3 and c.execute("select 1 from sqlite_master where name=?", (spec["index"],)).fetchone()
        c.close(); discard(r["copy_path"])
    else:
        with pytest.raises(Rejected, match=msg):
            apply(db, spec, 5)
    assert h(db) == before


def test_authorizer_denies():
    c = sqlite3.connect(":memory:")
    c.executescript("create table t(a); create table u(a); insert into t values (1);")
    for kind, sql in [("create_index", "attach ':memory:' as x"), ("create_index", "delete from t"), ("create_index", "create table z(a)"),
                      ("create_index", "create temp table z(a)"), ("create_index", "insert into t values (2)"), ("create_index", "update t set a=2"),
                      ("create_index", "pragma journal_mode=wal"), ("create_index", "analyze"), ("create_index", "drop table t"),
                      ("create_index", "select load_extension('x')"), ("create_index", "create trigger tr after insert on t begin select 1; end"),
                      ("drop_column", "create index i on t(a)"), ("change_type", "pragma journal_mode=wal"), ("change_type", "delete from t"),
                      ("change_type", "create temp table z(a)"), ("change_type", "insert into t values (2)"), ("change_type", "update t set a=1")]:
        c.set_authorizer(_Auth(kind))
        with pytest.raises(sqlite3.DatabaseError):
            c.execute(sql)
    c.set_authorizer(None)
    assert c.execute("select count(*) from t").fetchone()[0] == 1


def test_authorizer_drop_vs_delete():
    c = sqlite3.connect(":memory:")
    c.executescript("create table t(a); insert into t values (1);")
    a = _Auth("change_type")
    c.set_authorizer(a)
    with pytest.raises(sqlite3.DatabaseError):
        c.execute("delete from t")
    a.dropped.clear()
    c.execute("drop table t")


def test_rebuild_does_not_fire_triggers(tmp_path):
    p = mk(tmp_path, """
        create table t(id integer primary key, a text, b text);
        create table log(x);
        create trigger tr after insert on t begin insert into log values (1); end;
        create view v as select a from t;
        insert into t values (1,'x','y');
    """)
    r = ok(p, dict(kind="change_type", table="t", column="a", new_type="TEXT"))
    c = after(r)
    assert c.execute("select count(*) from log").fetchone()[0] == 1  # only the fixture insert fired it
    assert c.execute("select count(*) from t").fetchone()[0] == 1
    c.close(); discard(r["copy_path"])


def test_growth_cap(db, monkeypatch):
    monkeypatch.setattr(wa, "MAX_GROWTH", 4096 * 2)
    big = sqlite3.connect(db)
    big.executescript("insert into t select id+100, a||id, b||id, qty, note, pid from t; " * 1 + "create table pad(x); " )
    big.executemany("insert into t(a,b,qty,note) values (?,?,?,?)", [("a" * 50 + str(i), "b" * 50 + str(i), "q" * 50, "n" * 50) for i in range(20000)])
    big.commit(); big.close()
    with pytest.raises(Rejected, match="grow"):
        apply(db, dict(kind="create_index", table="t", index="big", columns=["a", "b", "note", "qty"]), 30)


def test_timeout(db, monkeypatch):
    c = sqlite3.connect(db)
    c.executemany("insert into t(a,b,qty,note) values (?,?,?,?)", [(str(i), "b", "q", "n") for i in range(30000)])
    c.commit(); c.close()
    ticks = iter([0.0])  # deadline is set from the first reading; every later reading is far past it
    monkeypatch.setattr(wa.time, "monotonic", lambda: next(ticks, 1e12))
    with pytest.raises(Rejected, match="timed out"):
        apply(db, dict(kind="create_index", table="t", index="z", columns=["a"]), 5)


def test_size_cap(db, monkeypatch):
    monkeypatch.setattr(wa, "MAX_DB_BYTES", 100)
    with pytest.raises(Rejected, match="larger than"):
        apply(db, dict(kind="create_index", table="t", index="z", columns=["a"]), 5)


def test_duckdb_refused(db):
    pytest.importorskip("duckdb")
    with pytest.raises(Rejected, match="whatif_schema"):
        apply(db, dict(kind="create_index", table="t", index="z", columns=["a"]), 5, engine="duckdb")


def _smuggle(tmp_path, bodies):
    """A DB whose schema SQL was written straight into sqlite_master, so it holds bodies SQL would not let you CREATE."""
    p = mk(tmp_path, "create table t(id integer primary key, a text, b text); create table log(x); insert into t values (1,'1','x'),(2,'2','y');")
    c = sqlite3.connect(p)
    c.execute("pragma writable_schema=on")
    for typ, name, tbl, sql in bodies:
        c.execute("insert into sqlite_master(type,name,tbl_name,rootpage,sql) values (?,?,?,0,?)", (typ, name, tbl, sql))
    c.commit(); c.close()
    return p


@pytest.mark.parametrize("fn", ["load_extension('nope')", "fts3_tokenizer('x')"])
def test_dangerous_function_in_schema_bodies(tmp_path, fn):
    p = _smuggle(tmp_path, [("view", "vx", "vx", f"CREATE VIEW vx AS SELECT {fn} AS z, a FROM t"),
                            ("trigger", "tx", "t", f"CREATE TRIGGER tx AFTER INSERT ON t BEGIN SELECT {fn}; END")])
    before = h(p)
    for spec in (dict(kind="change_type", table="t", column="a", new_type="INTEGER"), dict(kind="create_index", table="t", index="ix", columns=["b"])):
        try:
            r = apply(p, spec, 5)
        except Rejected:
            continue  # refusing is fine; running the function is not
        if r["copy_path"]:
            c = after(r)
            assert [x[1] for x in c.execute("pragma database_list")] == ["main"]
            assert c.execute("select count(*) from log").fetchone()[0] == 0
            c.close(); discard(r["copy_path"])
    assert h(p) == before


def test_attach_in_schema_body_never_attaches(tmp_path):
    p = _smuggle(tmp_path, [("trigger", "ta", "t", "CREATE TRIGGER ta AFTER INSERT ON t BEGIN ATTACH 'evil.db' AS e; END")])
    before = h(p)
    try:
        r = apply(p, dict(kind="change_type", table="t", column="a", new_type="INTEGER"), 5)
    except (Rejected, sqlite3.DatabaseError):
        r = None  # the file's schema does not even parse: refused
    if r and r["copy_path"]:
        c = after(r)
        assert [x[1] for x in c.execute("pragma database_list")] == ["main"]
        c.close(); discard(r["copy_path"])
    assert h(p) == before and not (tmp_path / "evil.db").exists()


def test_timeout_during_rebuild(db, monkeypatch):
    c = sqlite3.connect(db)
    c.executemany("insert into t(a,b,qty,note) values (?,?,?,?)", [(str(i), "b", "q", "n") for i in range(30000)])
    c.commit(); c.close()
    ticks = iter([0.0])
    monkeypatch.setattr(wa.time, "monotonic", lambda: next(ticks, 1e12))
    with pytest.raises(Rejected, match="timed out"):
        apply(db, dict(kind="change_type", table="t", column="qty", new_type="INTEGER"), 5)


def test_instead_of_and_other_table_triggers_survive_rebuild(tmp_path):
    p = mk(tmp_path, """
        create table t(id integer primary key, a text);
        create table o(x);
        create view v as select a from t;
        create trigger tv instead of insert on v begin insert into t(a) values (new.a); end;
        create trigger tr after insert on o begin insert into t(a) values (new.x); end;
        insert into t values (1,'1');
    """)
    r = ok(p, dict(kind="change_type", table="t", column="a", new_type="INTEGER"))
    c = after(r)
    assert {x[0] for x in c.execute("select name from sqlite_master where type='trigger'")} == {"tv", "tr"}
    c.execute("insert into v values (5)"); c.execute("insert into o values (6)")
    assert c.execute("select count(*) from t").fetchone()[0] == 3
    c.close(); discard(r["copy_path"])


def test_temp_table_name_avoids_existing_names(tmp_path):
    p = mk(tmp_path, "create table t(id integer primary key, a text); create table T_WHATIF_NEW(z); create view t_whatif_new_ as select 1 as q;")
    r = ok(p, dict(kind="change_type", table="t", column="a", new_type="INTEGER"))
    c = after(r)
    assert {x[0] for x in c.execute("select name from sqlite_master")} >= {"T_WHATIF_NEW", "t_whatif_new_", "t"}
    c.close(); discard(r["copy_path"])


def test_no_leaked_temp_dirs(db):
    import tempfile
    n = lambda: {x for x in os.listdir(tempfile.gettempdir()) if x.startswith("qv-exp-")}
    b = n()
    for spec in (dict(kind="drop_column", table="t", column="qty"), dict(kind="add_constraint", table="t", column="note", constraint="not_null")):
        apply(db, spec, 5)
    assert n() == b
