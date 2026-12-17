"""CSV ingestion (hostile input) and schema inspection."""
import csv, re, sqlite3
from .workspace import Workspace

MAX_CSV_ROWS = 1_000_000
MAX_COLS = 256


def _ident(s: str, fallback: str) -> str:
    s = re.sub(r"\W+", "_", s.strip()).strip("_")[:64] or fallback
    return "_" + s if s[0].isdigit() else s


def _kind(vals) -> str:
    vals = [v for v in vals if v != ""]
    for t, f in (("INTEGER", int), ("REAL", float)):
        try:
            [f(v) for v in vals]
            return t
        except ValueError:
            pass
    return "TEXT"


def add_csv(ws: Workspace, path, table="data") -> str:
    csv.field_size_limit(1 << 20)
    with open(path, newline="", encoding="utf-8-sig") as f:
        r = csv.reader(f)
        head = next(r, None)
        if not head or len(head) > MAX_COLS:
            raise ValueError("csv needs a header row of at most %d columns" % MAX_COLS)
        names, seen = [], set()
        for i, h in enumerate(head):
            n = _ident(h, f"col{i}")
            while n.lower() in seen:
                n += "_"
            seen.add(n.lower()); names.append(n)
        rows = []
        for row in r:
            if len(rows) >= MAX_CSV_ROWS:
                raise ValueError("csv exceeds %d rows" % MAX_CSV_ROWS)
            rows.append((row + [""] * len(names))[: len(names)])
    types = [_kind([row[i] for row in rows]) for i in range(len(names))]
    conv = {"INTEGER": int, "REAL": float, "TEXT": str}
    id_, d = ws._new()
    con = sqlite3.connect(d / "base.db")
    try:
        t = _ident(table, "data")
        con.execute(f'create table "{t}" ({",".join(f"{n} {k}" for n, k in zip(names, types))})')
        con.executemany(
            f'insert into "{t}" values ({",".join("?" * len(names))})',
            ([(conv[k](v) if v != "" else None) for v, k in zip(row, types)] for row in rows),
        )
        con.commit()
    finally:
        con.close()
    return id_


def schema(con: sqlite3.Connection) -> list[dict]:
    out = []
    for name, sql in con.execute("select name, sql from sqlite_master where type='table' and name not like 'sqlite_%' order by name"):
        q = name.replace('"', '""')
        cols = [{"name": c[1], "type": c[2], "pk": bool(c[5])} for c in con.execute(f'pragma table_info("{q}")')]
        idx = [i[1] for i in con.execute(f'pragma index_list("{q}")')]
        rows = con.execute(f'select count(*) from "{q}"').fetchone()[0]
        out.append({"table": name, "columns": cols, "indexes": idx, "rows": rows})
    return out
