"""Hostile-input tests for the DuckDB engine sandbox."""
import hashlib, sys, time
from pathlib import Path
import pytest
duckdb = pytest.importorskip("duckdb")
sys.path[:0] = [str(Path(__file__).parent.parent / "backend")]
from queryverse import execsql
from queryverse.engine import Rejected, get_engine

E = get_engine("duckdb")


@pytest.fixture
def db(tmp_path):
    p = tmp_path / "t.duckdb"
    c = duckdb.connect(str(p))
    c.execute("create table t as select range a from range(1000)")
    c.close()
    return p


@pytest.fixture
def ro(db):
    c = E.open_ro(db)
    yield c
    c.close()


def _sha(p):
    return hashlib.sha256(open(p, "rb").read()).hexdigest()


def test_basic_and_caps(ro):
    assert execsql.run(ro, "select count(*) from t", engine="duckdb")["rows"] == [(1000,)]
    r = execsql.run(ro, "select * from t", max_rows=5, engine="duckdb")
    assert len(r["rows"]) == 5 and r["truncated"]
    assert E.names(ro) == {"t"} and E.db_bytes(ro) > 0 and E.version


@pytest.mark.parametrize("sql", [
    "attach 'x.db' as y", "detach y", "copy t to 'o.csv'", "copy t from 'o.csv'", "copy (select 1) to 'o.csv'", "install httpfs", "load httpfs",
    "pragma version", "pragma database_list", "set enable_external_access=true", "set memory_limit='100GB'", "create table z(a int)", "insert into t values (1)",
    "update t set a=1", "delete from t", "drop table t", "alter table t add column b int", "export database 'd'", "import database 'd'",
    "call pragma_version()", "select 1; select 2", "select 1; drop table t", "", "-- only comment", "explain select 1", "explain analyze select 1",
    "with x as (select 1) insert into t select * from x",
])
def test_statement_allowlist(ro, sql):
    with pytest.raises(Rejected):
        execsql.run(ro, sql, engine="duckdb")


WIN = "C:/Windows/win.ini" if sys.platform == "win32" else "/etc/passwd"
LEAKS = [f"select * from read_csv('{WIN}')", f"select * from read_csv_auto('{WIN}')", f"select * from read_parquet('{WIN}')",
         f"select * from parquet_scan('{WIN}')", f"select * from read_text('{WIN}')", f"select * from read_blob('{WIN}')",
         f"select * from sniff_csv('{WIN}')", "select * from glob('*')", f"select * from '{WIN}'", "select * from 'x.csv'",
         "select * from duckdb_extensions()", "select * from duckdb_secrets()", "select * from read_json('http://example.com/x.json')"]


@pytest.mark.parametrize("sql", LEAKS)
def test_file_and_extension_access_blocked(ro, sql):
    with pytest.raises(Rejected, match="(?i)disabled|permission|cannot|not|error"):
        execsql.run(ro, sql, engine="duckdb")


def test_detector_sees_leak_when_external_access_on(tmp_path):
    """Control: the leak tests above would notice a leak; with the sandbox off, the same query reads the file."""
    f = tmp_path / "secret.csv"
    f.write_text("a\nTOPSECRET\n")
    c = duckdb.connect(":memory:")
    assert c.execute(f"select * from read_csv('{f.as_posix()}')").fetchall() == [("TOPSECRET",)]
    s = duckdb.connect(":memory:", config={"enable_external_access": False})
    with pytest.raises(duckdb.Error):
        s.execute(f"select * from read_csv('{f.as_posix()}')")


def test_settings_locked(ro):
    for q in ["set enable_external_access=true", "set lock_configuration=false", "set memory_limit='64GB'", "set autoload_known_extensions=true"]:
        with pytest.raises(duckdb.Error):
            ro.execute(q)  # bypasses check_sql on purpose: the lock must hold even if the allowlist is bypassed
    with pytest.raises(duckdb.Error):
        ro.execute("attach 'x.db' as y")
    with pytest.raises(duckdb.Error):
        ro.execute("copy (select 1) to 'o.csv'")


def test_read_only_file_untouched(db):
    before = _sha(db)
    c = E.open_ro(db)
    for q in ["insert into t values (1)", "drop table t", "create table z(a int)"]:
        with pytest.raises(duckdb.Error):
            c.execute(q)
    execsql.run(c, "select sum(a) from t", engine="duckdb")
    c.close()
    assert _sha(db) == before


def test_memory_bomb_contained(ro):
    t0 = time.time()
    with pytest.raises(Rejected):
        execsql.run(ro, "select list(a) from range(1000000000) r(a)", timeout=20, engine="duckdb")
    with pytest.raises(Rejected):
        execsql.run(ro, "select string_agg(repeat('x',1000000),',') from range(100000)", timeout=20, engine="duckdb")
    assert time.time() - t0 < 60
    assert execsql.run(ro, "select 1", engine="duckdb")["rows"] == [(1,)]  # process and connection survive


def test_row_cap_on_huge_result(ro):
    r = execsql.run(ro, "select a, a from range(10000000000) r(a)", max_rows=100, engine="duckdb")
    assert len(r["rows"]) == 100 and r["truncated"]


def test_timeout_interrupts(ro):
    t0 = time.time()
    with pytest.raises(Rejected, match="timed out"):
        execsql.run(ro, "select sum(a*a) from range(10000000000) r(a)", timeout=1.0, engine="duckdb")
    assert time.time() - t0 < 10
    assert execsql.run(ro, "select 1", engine="duckdb")["rows"] == [(1,)]  # connection usable after interrupt


def test_explain_and_copy(db, ro, tmp_path):
    rows = E.explain(ro, "select * from t where a=1")
    assert rows and "t" in str(rows)
    dst = tmp_path / "copy.duckdb"
    before = _sha(db)
    E.copy(ro, dst)
    assert _sha(db) == before
    c = E.create(dst)
    rows = E.explain(c, "select count(*) from t", analyze=True)
    assert rows and E.names(c) == {"t"}
    c.close()


def test_unsupported_capabilities():
    for cap in ("indexes", "index_experiments", "candidates"):
        with pytest.raises(Rejected):
            E.require(cap)
    E.require("explain_analyze")
    E.require("schema")


def test_missing_duckdb_gives_clear_error(monkeypatch):
    monkeypatch.setitem(sys.modules, "duckdb", None)  # makes `import duckdb` raise ImportError
    with pytest.raises(Rejected, match="duckdb not installed"):
        get_engine("duckdb")
    assert get_engine("sqlite").name == "sqlite"


def test_nested_values_hit_byte_cap(ro):
    r = execsql.run(ro, "select range(0, 800000) l from range(20)", engine="duckdb")
    assert r["bytes_capped"] and len(r["rows"]) < 20
    with pytest.raises(Rejected, match="too large"):
        execsql.run(ro, "select range(0, 3000000) l", engine="duckdb")
    r = execsql.run(ro, "select [repeat('x', 1000000)] l from range(100)", engine="duckdb")
    assert r["bytes_capped"]


def test_temp_cap_and_lock(ro):
    assert ro.execute("select current_setting('max_temp_directory_size')").fetchone()[0] in ("1GB", "953.6 MiB", "1.0 GiB")
    with pytest.raises(duckdb.Error):
        ro.execute("set max_temp_directory_size='100GB'")


def test_open_ro_twice_and_concurrently(db):
    a, b = E.open_ro(db), E.open_ro(db)
    assert execsql.run(b, "select count(*) from t", engine="duckdb")["rows"] == [(1000,)]
    import concurrent.futures as cf
    with cf.ThreadPoolExecutor(8) as ex:
        cons = list(ex.map(lambda _: E.open_ro(db), range(8)))
    assert all(execsql.run(c, "select 1", engine="duckdb")["rows"] == [(1,)] for c in cons)
    with pytest.raises(duckdb.Error):
        b.execute("set enable_external_access=true")


def test_stale_interrupt_does_not_poison(ro):
    for _ in range(200):
        try:
            execsql.run(ro, "select sum(a) from range(200000) r(a)", timeout=0.001, engine="duckdb")
        except Rejected:
            pass
    assert execsql.run(ro, "select 42", engine="duckdb")["rows"] == [(42,)]


@pytest.mark.parametrize("sql", [
    "select path from duckdb_databases()", "select * from duckdb_settings()", "select current_setting('temp_directory')",
    "select * from \"DuckDB_Temporary_Files\"()", "select getenv('PATH')", "select * from pragma_platform()", "select * from duckdb_coordinate_systems()",
    "select CURRENT_SETTING ('home_directory')", "select * from \"pragma_database_size\"()",
])
def test_introspection_denied(ro, sql):
    with pytest.raises(Rejected):
        execsql.run(ro, sql, engine="duckdb")


# ---- D3 minors M1-M6 ----
def test_m1_unrelated_error_not_labelled_timeout(ro):
    """M1: a non-interrupt error while the timer fired must keep its own message."""
    import threading
    class Boom(duckdb.Error):
        pass
    with pytest.raises(Rejected) as ei:
        with E.guarded(ro, 0.01):
            time.sleep(0.1)  # timer fires
            raise Boom("disk exploded")
    assert "disk exploded" in str(ei.value) and "timed out" not in str(ei.value)
    assert not [t for t in threading.enumerate() if isinstance(t, threading.Timer)]


def test_m1_real_interrupt_still_timeout(ro):
    with pytest.raises(Rejected, match="timed out"):
        execsql.run(ro, "select count(*) from range(100000000000) a, range(1000000) b", timeout=0.3, engine="duckdb")
    assert execsql.run(ro, "select 1", engine="duckdb")["rows"] == [(1,)]  # connection still usable


def test_m2_copy_includes_wal(tmp_path):
    """M2: a base with un-checkpointed WAL (crashed ingest) must copy with its data."""
    import subprocess
    p = tmp_path / "a.duckdb"
    subprocess.run([sys.executable, "-c", f"import duckdb,os;c=duckdb.connect(r'{p}');c.execute('create table t(i int)');c.execute('insert into t select range from range(1000)');os._exit(0)"], check=True)
    assert (tmp_path / "a.duckdb.wal").exists()
    ro = E.open_ro(p)
    assert ro.execute("select count(*) from t").fetchone() == (1000,)
    dst = tmp_path / "b.duckdb"
    E.copy(ro, dst)
    ro.close()
    c = E.open_ro(dst)
    assert c.execute("select count(*) from t").fetchone() == (1000,)
    c.close()


def test_m3_arena_opens_one_copy_on_duckdb(tmp_path, monkeypatch):
    """M3: memory/thread caps are per instance; pin that a DuckDB arena run opens exactly one extra instance (base + 1 copy), not one per candidate."""
    from queryverse import arena
    p = tmp_path / "t.duckdb"
    k = duckdb.connect(str(p)); k.execute("create table t as select range a from range(1000)"); k.close()
    opened = []
    orig = type(E)._connect
    monkeypatch.setattr(type(E), "_connect", lambda self, path, ro: (opened.append(str(path)), orig(self, path, ro))[1])
    base = E.open_ro(p)
    cands = [{"sql": f"select a from t where a < {n}", "label": f"c{n}", "with_index": False} for n in (10, 20, 30)]
    j = arena.arena(base, "select a from t where a < 5", cands, engine="duckdb")
    base.close()
    assert j is not None and len(opened) == 2  # base + one copy


def test_m4_replacement_scans_off(db):
    """M4: a Python variable in the caller's frame must not be reachable as a table."""
    leak = duckdb.sql("select 42 secret")  # noqa: F841
    c = E.open_ro(db)
    with pytest.raises(Exception):
        c.execute("select * from leak").fetchall()
    c.close()


def test_m5_hostile_file_view_is_blocked(tmp_path):
    """M5: an uploaded .duckdb carrying a view over read_text must not read the file."""
    sec = tmp_path / "secret.txt"; sec.write_text("TOPSECRET")
    p = tmp_path / "h.duckdb"
    k = duckdb.connect(str(p)); k.execute(f"create view v as select * from read_text('{sec.as_posix()}')"); k.close()
    c = E.open_ro(p)
    with pytest.raises(Exception, match="(?i)permission|disabled|not allowed|external"):
        execsql.run(c, "select * from v", engine="duckdb")
    c.close()


@pytest.mark.parametrize("fn", ["read_json", "read_ndjson", "read_json_objects", "read_text", "read_csv", "read_parquet"])
def test_m6_file_readers_blocked_on_local_file(tmp_path, db, fn):
    f = tmp_path / "s.txt"; f.write_text("SECRET")
    c = E.open_ro(db)
    with pytest.raises(Exception):
        execsql.run(c, f"select * from {fn}('{f.as_posix()}')", engine="duckdb")
    c.close()


def test_m6_query_table_functions_and_locked_config(db):
    c = E.open_ro(db)
    # query()/query_table() run inside the same sandbox: nothing they can reach is outside it
    assert execsql.run(c, "select * from query_table('t') limit 1", engine="duckdb")["rows"]
    with pytest.raises(Exception):
        execsql.run(c, "select * from query('select * from read_text(''x'')')", engine="duckdb")
    for s in ["reset threads", "set threads=64", "set enable_external_access=true", "set memory_limit='64GB'"]:
        with pytest.raises(Exception):
            c.execute(s)
    with pytest.raises(Rejected):
        E.check_sql("select getenv('PATH')")
    c.close()


# ---- second review (round 2) ----
@pytest.fixture
def hostile(tmp_path):
    import duckdb
    p = tmp_path / "h.duckdb"
    k = duckdb.connect(str(p))
    k.execute("create table t as select range a from range(10)")
    k.execute("create view leak as select * from duckdb_settings()")
    k.execute("create macro m() as table select * from duckdb_settings()")
    k.execute("create schema s"); k.execute("create table s.u(a int)")
    k.close()
    return str(p)


@pytest.mark.parametrize("sql", ["select * from leak", "select * from m()", "select * from pg_settings",
                                 "select * from query('select * from '||'duck'||'db_settings()')"])
def test_r2_bound_plan_denies_introspection(hostile, sql):
    from queryverse import engine as E, execsql
    from queryverse.engine_duckdb import DuckDbEngine
    ro = DuckDbEngine().open_ro(hostile)
    with pytest.raises(E.Rejected):
        execsql.run(ro, sql, engine="duckdb")


def test_r2_arena_nested_values_do_not_crash(hostile):
    from queryverse import arena
    from queryverse.engine_duckdb import DuckDbEngine
    ro = DuckDbEngine().open_ro(hostile)
    j = arena.arena(ro, "select [1,2] l", [{"sql": "select [1,2] l", "label": "x", "with_index": False}], engine="duckdb")
    assert j["engine"] == "duckdb"


def test_r2_schema_lists_non_main_schema(hostile):
    from queryverse import ingest
    from queryverse.engine_duckdb import DuckDbEngine
    out = ingest.schema(DuckDbEngine().open_ro(hostile), "duckdb")
    assert {"t", "s.u"} <= {x["table"] for x in out}


def test_r2_csv_big_int_and_double(tmp_path):
    from queryverse import ingest
    from queryverse.workspace import Workspace
    c = tmp_path / "x.csv"; c.write_text("a,b\n3000000000,0.1\n1,0.2\n")
    w = Workspace(tmp_path / "ws")
    r = w.open_base(ingest.add_csv(w, str(c), "x", engine="duckdb"))
    assert r.execute("select max(a), min(b) from x").fetchone() == (3000000000, 0.1)


# ---- I1/I3/I4 ----
def test_i1_huge_cells_refused_or_timed_out(hostile):
    from queryverse import engine as E, execsql
    from queryverse.engine_duckdb import DuckDbEngine
    ro = DuckDbEngine().open_ro(hostile)
    with pytest.raises(E.Rejected, match="too large"):
        execsql.run(ro, "select repeat('x',50000000) from range(100)", engine="duckdb")
    with pytest.raises(E.Rejected, match="timed out"):  # constant folding at bind time is now bounded too
        execsql.run(ro, "select range(40000000)", timeout=1, engine="duckdb")
    assert execsql.run(ro, "select a, [a] l from t", engine="duckdb")["rows"][0] == (0, [0])
    assert execsql.run(ro, "select a, a from t", engine="duckdb")["rows"]  # duplicate names left alone


def test_i3_analyze_copy_takes_heavy_slot_and_size_cap(tmp_path, monkeypatch):
    from queryverse import plan_duckdb, experiment, engine as E
    from queryverse.workspace import Workspace
    import duckdb
    w = Workspace(tmp_path / "ws"); id_, d = w._new()
    duckdb.connect(str(d / "base.db")).close(); w.set_meta(d, "duckdb")
    monkeypatch.setattr(experiment, "MAX_DB_BYTES", 1)
    with pytest.raises(E.Rejected, match="too large"):
        plan_duckdb.explain_analyze_copy(w, id_, "select 1")
    import os; assert not [f for f in os.listdir(d) if f.startswith("exp-")]


def test_i3_experiment_copy_includes_wal(tmp_path):
    from queryverse.workspace import Workspace
    w = Workspace(tmp_path / "ws"); id_, d = w._new(); (d / "base.db").write_bytes(b"x"); (d / "base.db.wal").write_bytes(b"w")
    _, p = w.experiment_copy(id_)
    assert open(str(p) + ".wal", "rb").read() == b"w"


def test_i4_parquet_import_cannot_read_other_files(tmp_path, monkeypatch):
    import duckdb
    from queryverse import ingest, experiment
    from queryverse.workspace import Workspace
    pq = (tmp_path / "a.parquet").as_posix(); duckdb.sql(f"copy (select range a from range(1000)) to '{pq}' (format parquet)")
    w = Workspace(tmp_path / "ws")
    assert w.open_base(ingest.add_parquet(w, pq, "x"), ).execute("select count(*) from x").fetchone() == (1000,)
    monkeypatch.setattr(ingest, "MAX_DB_BYTES", 1)
    with pytest.raises(ValueError, match="expanded"):
        ingest.add_parquet(w, pq, "y")
    assert len(w.list()) == 1  # failed import leaves no directory
