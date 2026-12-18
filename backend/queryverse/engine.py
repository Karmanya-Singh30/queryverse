"""Engine adapter: every engine-specific primitive (connect, guard, explain, copy, index DDL checks) lives behind one object.

Modules call `get_engine(name)`; SQLite-only logic (EQP parsing, index DDL, candidates) stays SQLite-specific and is gated by `capabilities`.
"""
import contextlib, sqlite3, time
from pathlib import Path

DEFAULT = "sqlite"
MAX_GROWTH = 256 << 20  # an index build may add at most this much to the experiment copy
_OK = {sqlite3.SQLITE_SELECT, sqlite3.SQLITE_READ, sqlite3.SQLITE_FUNCTION, sqlite3.SQLITE_RECURSIVE}
_BAD_FUNCS = {"load_extension", "fts3_tokenizer"}
_DDL_OK = {sqlite3.SQLITE_CREATE_INDEX, sqlite3.SQLITE_READ, sqlite3.SQLITE_REINDEX}


class Rejected(Exception):
    pass


def limit_like(con) -> None:
    """LIKE/GLOB matching never reaches the progress handler, so a huge pattern would ignore the timeout."""
    con.setlimit(sqlite3.SQLITE_LIMIT_LIKE_PATTERN_LENGTH, 100)


class Engine:
    """Interface; every method below must be provided by an engine (missing ones raise NotImplementedError, not AttributeError)."""
    name: str
    capabilities: dict
    Error: type = Exception  # driver error base class

    version: str = ""

    def require(self, cap: str) -> None:
        """Gate for engine-specific paths: refuse cleanly when this engine lacks the capability."""
        if not self.capabilities.get(cap):
            raise Rejected(f"{cap} is not supported on {self.name}")

    def _missing(self, *a, **k):
        raise NotImplementedError(f"{self.name} engine does not implement this")

    open_ro = create = complete = check_sql = guarded = explain = copy = db_bytes = names = validate_ddl = apply_ddl = index_bytes = _missing


class SqliteEngine(Engine):
    name = "sqlite"
    capabilities = {"indexes": True, "explain_analyze": False, "index_experiments": True, "candidates": True, "rewrites": True, "schema": True, "whatif_schema": True, "whatif_scale": True, "whatif_predict": True}
    Error = sqlite3.Error

    @property
    def version(self) -> str:
        return sqlite3.sqlite_version

    def open_ro(self, path):
        con = sqlite3.connect(Path(path).resolve().as_uri() + "?mode=ro", uri=True)
        limit_like(con)
        con.setlimit(sqlite3.SQLITE_LIMIT_LENGTH, 10_000_000)  # zeroblob/printf/replace blowups error out instead of eating RAM
        con.setconfig(sqlite3.SQLITE_DBCONFIG_DEFENSIVE, True)
        con.execute("pragma trusted_schema=off")  # views/triggers in an untrusted file can't call unsafe functions
        return con

    def create(self, path):
        """Writable connection to a new database file (CSV ingest)."""
        return sqlite3.connect(path)

    def complete(self, sql: str) -> bool:
        return sqlite3.complete_statement(sql.rstrip() + "\n;")  # newline so a trailing -- comment can't swallow the ;

    def prepare(self, con, sql: str, cap: int) -> str:
        """SQL to actually execute; an engine may bound a single result cell here."""
        return sql

    def check_sql(self, sql: str, con=None) -> None:
        """Called before every user statement runs; an engine rejects multi-statement/unsafe SQL here."""
        if not self.complete(sql):
            raise Rejected("incomplete statement")

    @staticmethod
    def _auth(action, a1, a2, db, src):
        if action == sqlite3.SQLITE_FUNCTION and (a2 or "").lower() in _BAD_FUNCS:
            return sqlite3.SQLITE_DENY
        return sqlite3.SQLITE_OK if action in _OK else sqlite3.SQLITE_DENY  # denies ATTACH, PRAGMA, DDL, DML

    @contextlib.contextmanager
    def guarded(self, con, timeout):
        """Authorizer + wall-clock deadline around one statement; errors become Rejected."""
        con.set_authorizer(self._auth)
        deadline = time.monotonic() + timeout
        con.set_progress_handler(lambda: time.monotonic() > deadline, 1000)  # truthy aborts
        try:
            yield
        except sqlite3.OperationalError as e:
            raise Rejected(f"timed out after {timeout}s" if "interrupted" in str(e) else str(e)) from e
        except (sqlite3.Warning, sqlite3.DatabaseError) as e:
            raise Rejected(str(e)) from e
        finally:
            con.set_progress_handler(None, 0)
            con.set_authorizer(None)

    def explain(self, con, sql, params=(), timeout=5.0) -> list:
        """Raw plan rows (id, parent, notused, detail)."""
        with self.guarded(con, timeout):
            return con.execute("EXPLAIN QUERY PLAN " + sql, params).fetchall()

    def copy(self, src, dst_path) -> None:
        dst = sqlite3.connect(dst_path)
        try:
            src.backup(dst)  # backup API: consistent snapshot, source stays read-only
        finally:
            dst.close()

    def db_bytes(self, con) -> int:
        return con.execute("pragma page_count").fetchone()[0] * con.execute("pragma page_size").fetchone()[0]

    def names(self, con) -> set:
        return {r[0].lower() for r in con.execute("select name from sqlite_master")}

    @staticmethod
    def _ddl_auth(seen):
        def auth(action, a1, a2, db, src):
            if action == sqlite3.SQLITE_CREATE_INDEX:
                seen.append((a1, a2))
                return sqlite3.SQLITE_OK
            if action == sqlite3.SQLITE_FUNCTION:
                return sqlite3.SQLITE_DENY if (a2 or "").lower() in _BAD_FUNCS else sqlite3.SQLITE_OK
            if action in (sqlite3.SQLITE_INSERT, sqlite3.SQLITE_UPDATE) and a1 == "sqlite_master":
                return sqlite3.SQLITE_OK  # how CREATE INDEX registers itself
            return sqlite3.SQLITE_OK if action in _DDL_OK else sqlite3.SQLITE_DENY  # denies ATTACH, PRAGMA, DROP, temp index, DML
        return auth

    def validate_ddl(self, con, ddl: str) -> tuple[str, str]:
        """Exactly one CREATE INDEX, checked by compiling it (EXPLAIN never executes) under an authorizer. -> (index, table)."""
        if not self.complete(ddl):
            raise Rejected("incomplete statement")
        seen: list = []
        con.set_authorizer(self._ddl_auth(seen))
        try:
            con.execute("EXPLAIN " + ddl).fetchall()  # sqlite3 refuses a second statement here
        except sqlite3.Error as e:
            raise Rejected(f"not an acceptable CREATE INDEX: {e}") from e
        finally:
            con.set_authorizer(None)
        if len(seen) != 1:
            raise Rejected("ddl must be exactly one CREATE INDEX statement")
        return seen[0]

    def apply_ddl(self, path: str, ddl: str, timeout: float) -> None:
        """Build the (already validated) CREATE INDEX on a disposable writable copy, with growth, length and time bounds."""
        w = sqlite3.connect(path)
        try:
            limit_like(w)
            w.setlimit(sqlite3.SQLITE_LIMIT_LENGTH, 1_000_000)  # zeroblob()/printf() index expressions error out instead of filling the disk
            w.setconfig(sqlite3.SQLITE_DBCONFIG_DEFENSIVE, True)
            w.execute("pragma trusted_schema=off")
            psz = w.execute("pragma page_size").fetchone()[0]
            w.execute(f"pragma max_page_count={w.execute('pragma page_count').fetchone()[0] + MAX_GROWTH // psz}")  # SQLITE_FULL beyond that
            deadline = time.monotonic() + timeout
            w.set_progress_handler(lambda: time.monotonic() > deadline, 1000)
            w.set_authorizer(self._ddl_auth([]))
            try:
                w.execute(ddl)
                w.commit()
            except sqlite3.Error as e:
                raise Rejected("index build timed out" if "interrupted" in str(e) else f"index build failed: {e}") from e
            finally:
                w.set_progress_handler(None, 0)
                w.set_authorizer(None)
        finally:
            w.close()

    def index_bytes(self, path: str, name: str):
        """The index's own page bytes via dbstat, or None when unavailable."""
        con = sqlite3.connect(Path(path).resolve().as_uri() + "?mode=ro", uri=True)
        try:
            try:
                n = con.execute("select sum(pgsize) from dbstat where name=?", (name,)).fetchone()[0]
                return None if n is None else int(n)
            except sqlite3.Error:
                return None
        finally:
            con.close()


from .engine_duckdb import DuckDbEngine, _duckdb  # noqa: E402  (module imports duckdb lazily)

_ENGINES = {"sqlite": SqliteEngine(), "duckdb": DuckDbEngine()}


def get_engine(name=None) -> Engine:
    name = name or DEFAULT
    if name == "duckdb":
        _duckdb()  # clear 'duckdb not installed' Rejected
    try:
        return _ENGINES[name]
    except (KeyError, TypeError):
        raise ValueError(f"unknown engine: {name!r}") from None
