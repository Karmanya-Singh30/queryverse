"""CSV ingestion (hostile input) and schema inspection."""
import csv, itertools, os, re, shutil, sqlite3, time
from .engine import get_engine
from .engine_duckdb import _duckdb
from .experiment import MAX_DB_BYTES
from .workspace import Workspace

MAX_CSV_ROWS = 1_000_000
MAX_COLS = 256
COUNT_BUDGET_S = 5.0  # schema row counts; past it a table shows rows=null


def _ident(s: str, fallback: str) -> str:
    s = re.sub(r"\W+", "_", s.strip()).strip("_")[:64] or fallback
    return "_" + s if s[0].isdigit() else s


def _rows(path, ncols):
    """Stream data rows, padded/truncated to ncols; the row cap applies on every pass."""
    with open(path, newline="", encoding="utf-8-sig") as f:
        r = csv.reader(f)
        next(r, None)
        for i, row in enumerate(r):
            if i >= MAX_CSV_ROWS:
                raise ValueError("csv exceeds %d rows" % MAX_CSV_ROWS)
            yield (row + [""] * ncols)[:ncols]


def add_csv(ws: Workspace, path, table="data", engine="sqlite") -> str:
    eng = get_engine(engine)  # unknown engine / missing duckdb fails before any file is touched
    csv.field_size_limit(1 << 20)
    with open(path, newline="", encoding="utf-8-sig") as f:
        head = next(csv.reader(f), None)
    if not head or len(head) > MAX_COLS:
        raise ValueError("csv needs a header row of at most %d columns" % MAX_COLS)
    names, seen = [], set()
    for i, h in enumerate(head):
        n = _ident(h, f"col{i}")
        while n.lower() in seen:
            n += "_"
        seen.add(n.lower()); names.append(n)
    # pass 1: type inference without holding the file in memory
    ok = [{"INTEGER": True, "REAL": True} for _ in names]
    for row in _rows(path, len(names)):
        for i, v in enumerate(row):
            if v == "":
                continue
            for t, f in (("INTEGER", int), ("REAL", float)):
                if ok[i][t]:
                    try:
                        f(v)
                    except ValueError:
                        ok[i][t] = False
    types = ["INTEGER" if o["INTEGER"] else "REAL" if o["REAL"] else "TEXT" for o in ok]
    conv = {"INTEGER": int, "REAL": float, "TEXT": str}
    id_, d = ws._new()
    con = eng.create(d / "base.db")  # duckdb: sandboxed handle, values arrive as bound params only, no file is ever read by SQL
    try:
        t = _ident(table, "data")
        wide = {"INTEGER": "BIGINT", "REAL": "DOUBLE"} if engine == "duckdb" else {}  # duckdb INTEGER is int32 and REAL float32
        cols = ",".join('"%s" %s' % (n, wide.get(k, k)) for n, k in zip(names, types))
        con.execute(f'create table "{t}" ({cols})')
        ins = f'insert into "{t}" values ({",".join("?" * len(names))})'
        data = ([(conv[k](v) if v != "" else None) for v, k in zip(row, types)] for row in _rows(path, len(names)))
        if engine == "duckdb":  # executemany is row-at-a-time in duckdb; batch multi-row VALUES instead
            for batch in iter(lambda: list(itertools.islice(data, 200)), []):
                con.execute(f'insert into "{t}" values ' + ",".join(["(" + ",".join("?" * len(names)) + ")"] * len(batch)), [x for r in batch for x in r])
        else:
            con.executemany(ins, data)
            con.commit()
        ws.set_meta(d, engine)
    except Exception:
        con.close()
        shutil.rmtree(d, ignore_errors=True)  # no half-made DB left in ws.list()
        raise
    con.close()
    if engine == "duckdb" and os.path.getsize(d / "base.db") > MAX_DB_BYTES:
        shutil.rmtree(d, ignore_errors=True)
        raise ValueError("imported csv is larger than %d MB once stored" % (MAX_DB_BYTES >> 20))
    return id_


def add_parquet(ws: Workspace, path, table="data") -> str:
    """Trusted import connection reads only the uploaded temp file; the stored db is afterwards opened only via the sandboxed engine."""
    eng = get_engine("duckdb")
    duckdb = _duckdb()
    id_, d = ws._new()
    try:
        con = duckdb.connect(str(d / "base.db"), config={"memory_limit": "512MB", "threads": 2, "max_temp_directory_size": "1GB",
                                                          "autoinstall_known_extensions": False, "autoload_known_extensions": False})
        try:
            con.execute("set allowed_paths=['%s']" % str(path).replace("\\", "/").replace("'", "''"))  # only the uploaded file is readable
            con.execute("set enable_external_access=false")
            cols = [r[0] for r in con.execute("describe select * from read_parquet(?)", [str(path)]).fetchall()]
            if not cols or len(cols) > MAX_COLS:
                raise ValueError("parquet needs 1..%d columns" % MAX_COLS)
            names, seen = [], set()
            for i, c in enumerate(cols):
                n = _ident(c, f"col{i}")
                while n.lower() in seen:
                    n += "_"
                seen.add(n.lower()); names.append(n)
            sel = ",".join('"%s" as "%s"' % (c.replace('"', '""'), n) for c, n in zip(cols, names))
            con.execute(f'create table "{_ident(table, "data")}" as select {sel} from read_parquet(?) limit {MAX_CSV_ROWS + 1}', [str(path)])
            if con.execute(f'select count(*) from "{_ident(table, "data")}"').fetchone()[0] > MAX_CSV_ROWS:
                raise ValueError("parquet exceeds %d rows" % MAX_CSV_ROWS)
        finally:
            con.close()
        if os.path.getsize(d / "base.db") > MAX_DB_BYTES:  # rows are capped, expanded bytes were not
            raise ValueError("imported parquet is larger than %d MB once expanded" % (MAX_DB_BYTES >> 20))
        eng.open_ro(d / "base.db").close()  # must reopen under the sandbox
        ws.set_meta(d, "duckdb")
    except Exception:
        shutil.rmtree(d, ignore_errors=True)
        raise
    return id_


def schema(con, engine="sqlite") -> list[dict]:
    if engine == "duckdb":
        out = []
        for sch, t in con.execute("select schema_name, table_name from duckdb_tables() where not internal order by 1, 2").fetchall():
            cols = [{"name": n, "type": ty, "pk": False} for n, ty in con.execute("select column_name, data_type from duckdb_columns() where schema_name=? and table_name=? order by column_index", [sch, t]).fetchall()]
            q = t.replace('"', '""'); sq = sch.replace('"', '""')
            try:
                n = con.execute(f'select count(*) from "{sq}"."{q}"').fetchone()[0]
            except Exception:  # a hostile/odd table must not 500 the whole schema
                n = None
            out.append({"table": t if sch == "main" else f"{sch}.{t}", "columns": cols, "indexes": [], "rows": n})
        return out
    out = []
    deadline = time.monotonic() + COUNT_BUDGET_S  # one budget for all counts: a hostile virtual table can count forever
    for name, sql in con.execute("select name, sql from sqlite_master where type='table' and name not like 'sqlite_%' order by name"):
        q = name.replace('"', '""')
        cols = [{"name": c[1], "type": c[2], "pk": bool(c[5])} for c in con.execute(f'pragma table_info("{q}")')]
        idx = [i[1] for i in con.execute(f'pragma index_list("{q}")')]
        con.set_progress_handler(lambda: time.monotonic() > deadline, 1000)
        try:
            rows = con.execute(f'select count(*) from "{q}"').fetchone()[0]
        except sqlite3.Error:
            rows = None
        finally:
            con.set_progress_handler(None, 0)
        out.append({"table": name, "columns": cols, "indexes": idx, "rows": rows})
    return out
