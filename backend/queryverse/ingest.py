"""CSV ingestion (hostile input) and schema inspection."""
import csv, re, shutil
from .engine import get_engine
from .workspace import Workspace

MAX_CSV_ROWS = 1_000_000
MAX_COLS = 256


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


def add_csv(ws: Workspace, path, table="data") -> str:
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
    con = get_engine("sqlite").create(d / "base.db")
    try:
        t = _ident(table, "data")
        cols = ",".join('"%s" %s' % (n, k) for n, k in zip(names, types))
        con.execute(f'create table "{t}" ({cols})')
        con.executemany(
            f'insert into "{t}" values ({",".join("?" * len(names))})',
            ([(conv[k](v) if v != "" else None) for v, k in zip(row, types)] for row in _rows(path, len(names))),
        )
        con.commit()
        ws.set_meta(d, "sqlite")
    except Exception:
        con.close()
        shutil.rmtree(d, ignore_errors=True)  # no half-made DB left in ws.list()
        raise
    con.close()
    return id_


def schema(con) -> list[dict]:
    out = []
    for name, sql in con.execute("select name, sql from sqlite_master where type='table' and name not like 'sqlite_%' order by name"):
        q = name.replace('"', '""')
        cols = [{"name": c[1], "type": c[2], "pk": bool(c[5])} for c in con.execute(f'pragma table_info("{q}")')]
        idx = [i[1] for i in con.execute(f'pragma index_list("{q}")')]
        rows = con.execute(f'select count(*) from "{q}"').fetchone()[0]
        out.append({"table": name, "columns": cols, "indexes": idx, "rows": rows})
    return out
