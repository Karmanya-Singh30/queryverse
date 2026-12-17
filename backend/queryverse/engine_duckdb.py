"""DuckDB engine: same contract as SqliteEngine, hostile-input sandbox instead of an authorizer.

Walls: (1) enable_external_access=false + lock_configuration (no file/URL/extension access, user can't re-enable),
(2) statement allowlist (one SELECT/WITH), (3) memory_limit + threads, (4) wall-clock interrupt, (5) read-only open.
duckdb is imported lazily so a SQLite-only install works.
"""
import contextlib, os, re, shutil, threading
from .engine import Engine, Rejected

MEMORY_LIMIT, THREADS, TEMP_LIMIT = "512MB", 2, "1GB"
# catalog/introspection names that expose host paths, env or the user name (found by sweeping duckdb_functions(); getenv is absent in 2.0.1 but kept)
_DENY = re.compile(r"\b(duckdb_\w*|pragma_\w*|current_setting|getenv|getvariable)\b")


def _duckdb():
    try:
        import duckdb
    except ImportError:
        raise Rejected("duckdb not installed (pip install duckdb)") from None
    return duckdb


class DuckDbEngine(Engine):
    name = "duckdb"
    capabilities = {"indexes": False, "explain_analyze": True, "index_experiments": False, "candidates": False, "rewrites": True, "schema": True, "whatif_schema": False, "whatif_scale": False, "whatif_predict": True}

    @property
    def Error(self):  # lazy: resolved only when duckdb is installed
        return _duckdb().Error

    @property
    def version(self) -> str:
        return _duckdb().__version__

    def _connect(self, path, read_only):
        duckdb = _duckdb()
        con = duckdb.connect(str(path), read_only=read_only, config={
            "enable_external_access": False, "autoinstall_known_extensions": False, "autoload_known_extensions": False,
            "memory_limit": MEMORY_LIMIT, "threads": THREADS, "max_temp_directory_size": TEMP_LIMIT,
            "python_enable_replacements": False, "lock_configuration": True})  # in the config (not a SET) so a second connect to an already-open instance still works
        return con

    def open_ro(self, path):
        return self._connect(path, True)

    def create(self, path):
        """Writable connection to a new database file (ingest); same sandbox, trusted caller only."""
        return self._connect(path, False)

    def check_sql(self, sql: str, con=None) -> None:
        duckdb = _duckdb()
        try:
            stmts = duckdb.extract_statements(sql)
        except duckdb.Error as e:
            raise Rejected(str(e)) from e
        if len(stmts) != 1:
            raise Rejected("exactly one statement is allowed")
        if stmts[0].type != duckdb.StatementType.SELECT:  # also rejects ATTACH/COPY/PRAGMA/SET/CALL/INSTALL/LOAD/DDL/DML/EXPORT
            raise Rejected(f"only SELECT/WITH is allowed, got {stmts[0].type.name}")
        # shortcut: text scan (also hits string literals), quotes stripped so "duckdb_settings"() is caught; upgrade to json_serialize_sql if false positives appear
        if _DENY.search(sql.lower().replace('"', "")):
            raise Rejected("catalog/introspection functions are not allowed")
        if con is not None:  # the text scan misses names built at bind time (query('..'||'..'), views, macros, pg_settings): scan the bound plan too
            try:
                with self.guarded(con, 5.0):  # binding can constant-fold (e.g. range(40000000)): bound and interruptible
                    plan = con.execute(f"EXPLAIN (FORMAT json) {sql}").fetchall()[0][1]
            except duckdb.Error as e:
                raise Rejected(str(e)) from e
            if _DENY.search(plan.lower()):
                raise Rejected("catalog/introspection functions are not allowed")

    def prepare(self, con, sql, cap):
        """Python converts a whole cell before any cap sees it and the timer can't interrupt that: refuse oversized cells in DuckDB itself."""
        cols = con.execute("describe " + sql.rstrip().rstrip(";") + "\n").fetchall()
        names = [c[0] for c in cols]
        if len(set(names)) != len(names):  # can't address duplicate names; left unbounded (documented)
            return sql
        big = lambda t: bool(re.match(r"(VARCHAR|BLOB|JSON|BIT|STRUCT|MAP|UNION)|.*\]$", t))
        if not any(big(c[1]) for c in cols):
            return sql
        sel = []
        for n, t in ((c[0], c[1]) for c in cols):
            q = '"%s"' % n.replace('"', '""')
            if big(t):
                if t.endswith("]"):  # list/array: element count is O(1); casting a huge list to text is itself slow and uninterruptible
                    cond = f"len({q}) > {cap // 8}"
                elif t.startswith("BLOB"):
                    cond = f"octet_length({q}) > {cap}"
                elif t.startswith("VARCHAR"):
                    cond = f"strlen({q}) > {cap}"
                else:  # struct/map/union/json/bit: a text cast is the only size measure (nested lists inside are not counted separately)
                    cond = f"strlen(cast({q} as varchar)) > {cap}"
                sel.append(f"case when {cond} then error('result cell too large') else {q} end as {q}")
            else:
                sel.append(q)
        return f"select {', '.join(sel)} from ({sql.rstrip().rstrip(';')}\n) _qv"

    @contextlib.contextmanager
    def guarded(self, con, timeout):
        duckdb = _duckdb()
        fired = []
        def stop():
            fired.append(1)
            con.interrupt()
        timer = threading.Timer(timeout, stop)
        timer.start()
        try:
            yield
        except duckdb.Error as e:
            raise Rejected(f"timed out after {timeout}s" if isinstance(e, duckdb.InterruptException) else str(e)) from e  # only a real interrupt is a timeout
        finally:
            timer.cancel()
            timer.join()  # stop() may be mid-flight
            if fired:  # consume the interrupt so it can't hit the next query on this connection
                try:
                    con.execute("select 1").fetchall()
                except duckdb.Error:
                    pass

    def explain(self, con, sql, params=(), timeout=5.0, analyze=False) -> list:
        """Raw rows of EXPLAIN (FORMAT json); analyze=True executes the query, so use it on a disposable copy only."""
        self.check_sql(sql, con)
        with self.guarded(con, timeout):
            q = f"EXPLAIN (ANALYZE, FORMAT json) {sql}" if analyze else f"EXPLAIN (FORMAT json) {sql}"
            return con.execute(q, params).fetchall()

    def copy(self, src, dst_path) -> None:
        path = src.execute("select path from duckdb_databases() where database_name=current_database()").fetchone()[0]
        shutil.copyfile(path, dst_path)  # file copy; source stays read-only
        if os.path.exists(path + ".wal"):  # un-checkpointed writes (crashed ingest) live only in the WAL
            shutil.copyfile(path + ".wal", str(dst_path) + ".wal")

    def db_bytes(self, con) -> int:
        return con.execute("select block_size*total_blocks from pragma_database_size()").fetchone()[0]

    def names(self, con) -> set:
        return {r[0].lower() for r in con.execute("select table_name from duckdb_tables() union all select view_name from duckdb_views() where not internal").fetchall()}

