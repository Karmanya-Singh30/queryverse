"""Regenerates the D4 fixtures from a real duckdb: python tests/fixtures/duckdb/capture_d4.py"""
import json, pathlib, duckdb
here = pathlib.Path(__file__).parent
con = duckdb.connect()
con.execute("create table big as select i id, i % 1000 k, (i*7919) % 100003 v from range(1000000) t(i)")
con.execute("create table small as select i id, 'n'||i name from range(50) t(i)")
con.execute("create table cust as select i id, 'c'||i name from range(20000) t(i)")
con.execute("create table ord as select i id, i % 20000 cust, (i % 7) amt from range(50000) t(i)")
Q = {
    "big_filter": "select * from big where k = 5 and v > 99990",
    "big_sort": "select * from big order by v",
    "cross": "select count(*) from small a, small b where a.id <> b.id",
    "skew": "select * from big where v % 7 = 3",
    "join_build": "select count(*) from cust c join ord o on c.id = o.cust where o.amt = 3",
}
Q["badbuild"] = "select count(*) from small s join big b on s.id = b.k"
for name, sql in Q.items():
    # badbuild: optimizer's own build-side choice is switched off so the plan puts the big table on the build side
    con.execute("set disabled_optimizers=''" if name != "badbuild" else "set disabled_optimizers='build_side_probe_side,join_order'")
    for mode, tag in (("EXPLAIN (FORMAT json)", "explain"), ("EXPLAIN ANALYZE (FORMAT json)", "explain_analyze")):
        cur = con.execute(f"{mode} {sql}")
        (here / f"{name}.{tag}.json.txt").write_text(json.dumps({"query": sql, "mode": mode, "cols": [d[0] for d in cur.description], "rows": [list(r) for r in cur.fetchall()]}, indent=1))
