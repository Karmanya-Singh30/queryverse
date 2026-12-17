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
    for cap in ("indexes", "index_experiments", "candidates", "rewrites"):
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
    r = execsql.run(ro, "select range(0, 3000000) l from range(20)", engine="duckdb")
    assert r["bytes_capped"] and len(r["rows"]) < 20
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
