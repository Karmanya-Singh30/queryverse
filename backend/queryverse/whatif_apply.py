"""Sandboxed apply of a what-if change: run the W1 statements on a disposable COPY under a per-kind authorizer, with growth,
time and size bounds. The base database is opened read-only only. SQLite only (whatif_schema capability).

Result keys: copy_path (caller removes it with discard()), blocked (None or 'blocked: <reason>'), before/after (schema summary),
size_before/size_after (page_count*page_size; after VACUUM when the change leaves free pages), counts, approximate, dependencies, warnings.
"""
import collections, os, re, shutil, sqlite3, tempfile, time
from . import whatif
from .engine import MAX_GROWTH, Rejected, get_engine, limit_like
from .experiment import MAX_DB_BYTES

S = sqlite3
_BAD_FUNCS = {"load_extension", "fts3_tokenizer"}
_PRAGMAS = {"foreign_keys", "foreign_key_check", "legacy_alter_table"}
_COMMON = {S.SQLITE_READ, S.SQLITE_SELECT, S.SQLITE_RECURSIVE, S.SQLITE_TRANSACTION, S.SQLITE_SAVEPOINT}
_CODES = {
    "create_index": {S.SQLITE_CREATE_INDEX, S.SQLITE_REINDEX},
    "drop_index": {S.SQLITE_DROP_INDEX},
    "reorder_index": {S.SQLITE_CREATE_INDEX, S.SQLITE_REINDEX, S.SQLITE_DROP_INDEX},
    "drop_column": {S.SQLITE_ALTER_TABLE},
    "rebuild": {S.SQLITE_CREATE_TABLE, S.SQLITE_DROP_TABLE, S.SQLITE_DROP_VIEW, S.SQLITE_CREATE_VIEW, S.SQLITE_CREATE_INDEX,
                S.SQLITE_CREATE_TRIGGER, S.SQLITE_ALTER_TABLE, S.SQLITE_REINDEX, S.SQLITE_DROP_TRIGGER, S.SQLITE_DROP_INDEX},
}
_REBUILD = {"change_type", "add_constraint"}


class _Auth:
    """Stateful authorizer. DELETE is allowed only on sqlite_master and on a table/view this statement is dropping (DROP and
    DELETE FROM raise the same code); INSERT only on sqlite_master and on the table this run created (the rebuild's INSERT SELECT)."""
    def __init__(self, kind):
        self.rebuild = kind in _REBUILD
        self.codes = _CODES["rebuild" if self.rebuild else kind]
        self.created, self.dropped = set(), set()

    def __call__(self, action, a1, a2, db, src):
        if action == S.SQLITE_FUNCTION:
            return S.SQLITE_DENY if (a2 or "").lower() in _BAD_FUNCS else S.SQLITE_OK
        if action in _COMMON:
            return S.SQLITE_OK
        if action == S.SQLITE_PRAGMA:
            return S.SQLITE_OK if self.rebuild and (a1 or "").lower() in _PRAGMAS else S.SQLITE_DENY
        if action in self.codes:
            if action == S.SQLITE_ALTER_TABLE and a1 != "main":
                return S.SQLITE_DENY
            if action == S.SQLITE_CREATE_TABLE:
                self.created.add((a1 or "").lower())
            elif action in (S.SQLITE_DROP_TABLE, S.SQLITE_DROP_VIEW):
                self.dropped.add((a1 or "").lower())
            return S.SQLITE_OK
        if action in (S.SQLITE_INSERT, S.SQLITE_UPDATE, S.SQLITE_DELETE):
            t = (a1 or "").lower()
            if t == "sqlite_master" or (action == S.SQLITE_UPDATE and t == "sqlite_temp_master" and S.SQLITE_ALTER_TABLE in self.codes) or (action == S.SQLITE_INSERT and t in self.created) or (action == S.SQLITE_DELETE and t in self.dropped):
                return S.SQLITE_OK
        return S.SQLITE_DENY  # ATTACH/DETACH, ANALYZE, temp objects, virtual tables, other PRAGMAs, DML on user data


def _word(name, sql) -> bool:
    return bool(sql) and re.search(r"(?<!\w)" + re.escape(name) + r"(?!\w)", sql, re.I) is not None


def dependencies(con, s, spec) -> list:
    """Objects that mention the column (or index) the change touches, found by name in their SQL text (approximate for views/triggers)."""
    t, kind, out = s["table"], spec["kind"], []
    views = s["views"]
    trig = con.execute("select name, tbl_name, sql from sqlite_master where type='trigger' and sql is not null").fetchall()
    if kind in ("drop_index", "reorder_index"):
        ix = spec["index"]
        out += [dict(kind="view", name=n, column=None) for n, sql in views if _word(ix, sql)]
        out += [dict(kind="trigger", name=n, column=None) for n, _, sql in trig if _word(ix, sql)]
        return out
    if kind == "create_index":
        return out
    c = spec["column"]
    for i in s["indexes"]:
        if c in i["cols"] or _word(c, i["sql"]):
            out.append(dict(kind="index", name=i["name"], column=c))
    out += [dict(kind="view", name=n, column=c) for n, sql in views if _word(c, sql) and _word(t, sql)]
    out += [dict(kind="trigger", name=n, column=c) for n, tb, sql in trig if _word(c, sql) and (tb == t or _word(t, sql))]
    pk = [x["name"] for x in s["columns"] if x["pk"]]
    for f in s["fks"]:
        if c.lower() in [x.lower() for x in f["frm"]]:
            out.append(dict(kind="fk", name=f"{t} -> {f['ref']}", column=c))
    for (other,) in con.execute("select name from sqlite_master where type='table'").fetchall():
        for r in con.execute("select \"table\", \"from\", \"to\" from pragma_foreign_key_list(?)", (other,)).fetchall():
            if r[0].lower() == t.lower() and ((r[2] or "").lower() == c.lower() or (r[2] is None and pk == [c])):
                out.append(dict(kind="fk", name=f"{other}({r[1]}) -> {t}", column=c))
    return out


def _summary(con, table) -> dict:
    s = whatif.introspect(con, table)
    return dict(sql=s["sql"], columns=[dict(name=c["name"], type=c["type"], notnull=c["notnull"], pk=bool(c["pk"])) for c in s["columns"]],
                indexes=[dict(name=i["name"], columns=i["cols"], unique=i["unique"]) for i in s["indexes"]])


def _size(con) -> int:
    return con.execute("pragma page_count").fetchone()[0] * con.execute("pragma page_size").fetchone()[0]


def discard(copy_path) -> None:
    """Remove a copy returned by apply() together with its temp directory."""
    if copy_path:
        shutil.rmtree(os.path.dirname(copy_path), ignore_errors=True)


def _fk(w) -> collections.Counter:
    return collections.Counter((r[0], r[2], r[3]) for r in w.execute("pragma foreign_key_check").fetchall())


def _blocked(res, why):
    res["blocked"] = "blocked: " + why
    res["copy_path"] = None
    return res


def _run(path, spec, plan, timeout, res):
    """Execute the statements on the copy; returns a blocked reason or None. Raises Rejected on timeout/growth/other failure."""
    kind, t = spec["kind"], spec["table"]
    w = sqlite3.connect(path, isolation_level=None)
    try:
        limit_like(w)
        w.setlimit(S.SQLITE_LIMIT_LENGTH, 1_000_000)
        w.setconfig(S.SQLITE_DBCONFIG_DEFENSIVE, True)
        w.execute("pragma trusted_schema=off")
        psz, pc = w.execute("pragma page_size").fetchone()[0], w.execute("pragma page_count").fetchone()[0]
        w.execute(f"pragma max_page_count={pc + MAX_GROWTH // psz}")
        deadline = time.monotonic() + timeout
        w.set_progress_handler(lambda: time.monotonic() > deadline, 1000)
        auth = _Auth(kind)
        rows_before = fk_before = None
        if auth.rebuild:
            rows_before = w.execute(f"select count(*) from {whatif.q(t)}").fetchone()[0]
            fk_before = _fk(w)
        try:
            for st in plan["statements"]:
                w.set_authorizer(None)
                if auth.rebuild and st == "PRAGMA foreign_key_check":
                    new = _fk(w) - fk_before  # shortcut: keyed (table, parent, fk id), not rowid: rowids may renumber in a rebuild
                    if new:
                        return f"the rebuild would leave {sum(new.values())} new foreign key violation(s)"
                    if w.execute(f"select count(*) from {whatif.q(t)}").fetchone()[0] != rows_before:
                        return "the rebuilt table has a different row count; nothing was changed"
                    continue
                auth.dropped.clear()
                w.set_authorizer(auth)
                w.execute(st)
        except S.Error as e:
            msg = str(e)
            if "interrupted" in msg:
                raise Rejected(f"apply timed out after {timeout}s") from e
            if "full" in msg:
                raise Rejected(f"apply would grow the copy by more than {MAX_GROWTH >> 20} MB") from e
            if kind == "drop_column" or isinstance(e, S.IntegrityError):
                return f"SQLite refuses this change: {msg}"
            raise Rejected(f"apply failed: {msg}") from e
        finally:
            w.set_authorizer(None)
        if kind != "create_index" and w.execute("pragma freelist_count").fetchone()[0]:
            try:
                w.execute("VACUUM")  # fixed statement, run without the authorizer (VACUUM attaches a temp db); only for size_after
            except S.Error as e:
                raise Rejected("apply timed out during VACUUM" if "interrupted" in str(e) else f"VACUUM failed: {e}") from e
            res["warnings"].append("size_after was measured after VACUUM")
        res["size_after"] = _size(w)
        return None
    finally:
        w.set_progress_handler(None, 0)
        w.close()


def apply(base_path, spec, timeout, engine=None) -> dict:
    eng = get_engine(engine)
    eng.require("whatif_schema")
    if not isinstance(timeout, (int, float)) or isinstance(timeout, bool) or not 0 < timeout <= 120:
        raise Rejected("timeout must be between 0 and 120 seconds")
    src = eng.open_ro(base_path)
    d = None
    try:
        s = whatif.validate(src, spec, eng)
        if eng.db_bytes(src) > MAX_DB_BYTES:
            raise Rejected(f"database is larger than {MAX_DB_BYTES >> 20} MB; refusing to copy it")
        res = dict(copy_path=None, blocked=None, before=_summary(src, spec["table"]), after=None, size_before=eng.db_bytes(src), size_after=None,
                   counts={}, approximate=False, dependencies=dependencies(src, s, spec), warnings=[])
        try:
            plan = whatif.statements(spec, s)
        except Rejected as e:
            return _blocked(res, str(e))
        for name, sql in plan["count_sql"].items():  # read-only, before anything is changed
            with eng.guarded(src, timeout):
                n = src.execute(sql).fetchone()[0]
            res["counts"]["lossy_casts" if name == "lossy" else f"would_violate_{spec['constraint']}"] = n
        if spec.get("new_type", "").upper() in ("REAL", "NUMERIC"):
            res["approximate"] = True
        c = res["counts"]
        if c.get("lossy_casts"):
            res["warnings"].append(f"{c['lossy_casts']} value(s) would change when cast to {spec['new_type'].upper()}"
                                   + (" (count is approximate for REAL/NUMERIC)" if res["approximate"] else ""))
        v = c.get(f"would_violate_{spec.get('constraint')}")
        if v:
            return _blocked(res, f"{v} row(s) would violate the {spec['constraint']} constraint")
        if spec["kind"] in ("change_type", "add_constraint") and s["views"]:
            res["warnings"].append(f"{len(s['views'])} view(s) are dropped and recreated during the rebuild")
        d = tempfile.mkdtemp(prefix="qv-exp-")
        path = os.path.join(d, "whatif.db")
        eng.copy(src, path)
        why = _run(path, spec, plan, timeout, res)
        if why:
            shutil.rmtree(d, ignore_errors=True)
            return _blocked(res, why)
        chk = eng.open_ro(path)
        try:
            res["after"] = _summary(chk, spec["table"])
        finally:
            chk.close()
        res["copy_path"] = path
        return res
    except BaseException:
        if d:
            shutil.rmtree(d, ignore_errors=True)
        raise
    finally:
        src.close()
