"""Real measured run for D5 (run by hand): builds a ~2M-row DuckDB file, runs the benchmark and the rewrite arena on it,
and writes d5_measured.json next to this script. Usage: .venv/Scripts/python tests/fixtures/duckdb/d5_measure.py"""
import json, os, platform, sys, tempfile, time
sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "..", "..", "backend"))
import duckdb
from queryverse import arena, experiment
from queryverse.engine import get_engine

N = 2_000_000
Q = "select cust_id, count(*) n, sum(amount) s from orders where cust_id in (select id from vip) group by cust_id"
CANDS = [{"label": "IN to EXISTS (generated)", "sql": None}]  # filled from rewrites below
d = tempfile.mkdtemp(prefix="qv-d5-")
path = os.path.join(d, "big.duckdb")
w = duckdb.connect(path)
w.execute(f"create table orders as select i as id, (hash(i) % 100000)::int as cust_id, ((hash(i*7) % 100000)/100.0)::double as amount from range({N}) t(i)")
w.execute("create table vip as select i as id from range(0, 100000, 50) t(i)")
w.close()
eng = get_engine("duckdb")
base = eng.open_ro(path)
from queryverse import rewrites
alts = rewrites.generate(Q, base, 10, "duckdb")
out = {"machine": {"platform": platform.platform(), "cpu_count": os.cpu_count(), "python": sys.version.split()[0], "duckdb": eng.version,
                   "threads_used": __import__("queryverse.engine_duckdb", fromlist=["x"]).THREADS},
       "rows": N, "query": Q, "generated_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
       "benchmark": experiment.benchmark(base, Q, 20, 10000, 10, "duckdb"),
       "rewrites_skipped": alts["skipped"]}
cands = [{"label": a["title"], "sql": a["sql"], "source": "generated", "kind": a["kind"]} for a in alts["alternatives"]]
if cands:
    a = arena.arena(base, Q, cands, None, 20, 10000, 10, engine="duckdb")
    out["arena"] = {k: a[k] for k in ("winner", "co_winners", "winner_note", "ranking", "limits", "environment", "elapsed_s")}
    out["arena"]["candidates"] = [{k: c.get(k) for k in ("label", "sql", "comparison", "rank", "bench", "error")} for c in a["candidates"]]
base.close()
json.dump(out, open(os.path.join(os.path.dirname(__file__), "d5_measured.json"), "w"), indent=1, default=str)
print(json.dumps({"bench": {k: out["benchmark"].get(k) for k in ("median_ms", "min_ms", "max_ms", "spread_over_median", "noise", "threads")},
                  "arena": [(c["label"], c["comparison"]["verdict"], c["rank"], (c["bench"] or {}).get("verdict"), (c["bench"] or {}).get("median_ratio_faster_over_slower")) for c in out.get("arena", {}).get("candidates", [])],
                  "skipped": [s["kind"] for s in alts["skipped"]]}, indent=1))
