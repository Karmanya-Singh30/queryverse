"""Real What-If flow against samples/shop.db through the HTTP API. Writes JSON and the offline HTML report next to this script.
Usage (repo root): .venv/Scripts/python examples/whatif-shop/measure.py
Starts its own server on port 8123 with a throwaway workspace; the original shop.db is hashed before and after."""
import hashlib, json, os, platform, subprocess, sys, tempfile, threading, time
import httpx

ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))
OUT = os.path.dirname(os.path.abspath(__file__))
DB = os.path.join(ROOT, "samples", "shop.db")
PORT = 8123
B = f"http://127.0.0.1:{PORT}/api"
Q = "select c.id, count(*) n from customers c join orders o on o.customer_id=c.id where c.country='US' group by c.id"
CREATE = {"kind": "create_index", "table": "orders", "index": "qv_orders_customer_id", "columns": ["customer_id"]}
sha = lambda: hashlib.sha256(open(DB, "rb").read()).hexdigest()
before = sha()
ws = tempfile.mkdtemp(prefix="qv-w8-")
srv = subprocess.Popen([sys.executable, "-m", "uvicorn", "queryverse.app:app", "--port", str(PORT), "--log-level", "warning"],
                       cwd=os.path.join(ROOT, "backend"), env={**os.environ, "QV_WORKSPACE": ws})
c = httpx.Client(timeout=300)
try:
    for _ in range(100):
        try:
            c.get(B + "/dbs"); break
        except httpx.HTTPError:
            time.sleep(0.2)
    r = c.post(B + "/dbs", files={"file": ("shop.db", open(DB, "rb"))}); r.raise_for_status()
    db = r.json()["id"]; u = f"{B}/dbs/{db}"
    out = {"generated_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()), "machine": {"platform": platform.platform(), "cpu_count": os.cpu_count(), "python": sys.version.split()[0]},
           "query": Q, "change": CREATE, "status": {}}
    def call(k, path, body):
        r = c.post(u + path, json=body); out["status"][k] = r.status_code; out[k] = r.json(); return r
    call("predict", "/whatif/predict", {"queries": [Q], "change": CREATE})
    call("run", "/whatif/run", {"queries": [Q], "change": CREATE, "runs": 7})
    call("scale", "/whatif/scale", {"sql": Q, "table": "orders", "factors": [1, 2, 5, 10], "change": CREATE, "runs": 5})
    cmp_changes = [CREATE, {"kind": "create_index", "table": "customers", "index": "qv_customers_country", "columns": ["country"]},
                   {"kind": "create_index", "table": "orders", "index": "qv_orders_cust_total", "columns": ["customer_id", "total"]},
                   {"kind": "drop_column", "table": "orders", "column": "status"}]
    call("compare", "/whatif/compare", {"queries": [Q], "changes": cmp_changes, "runs": 5})
    for k in ("run", "scale", "compare"):
        rid = out[k].get("whatif_id")
        if rid:
            rep = c.get(f"{u}/whatif/{rid}/report?format=html"); out["status"][k + "_report"] = rep.status_code
            open(os.path.join(OUT, f"{k}-report.html"), "wb").write(rep.content)
    # 429: two heavy requests at once (scale at 10x holds the slot)
    codes = []
    def heavy():
        r = c.post(u + "/whatif/scale", json={"sql": Q, "table": "orders", "factors": [1, 2, 5, 10], "change": CREATE, "runs": 5})
        codes.append((r.status_code, None if r.status_code == 200 else r.json().get("detail")))
    ts = [threading.Thread(target=heavy) for _ in range(2)]
    [t.start() for t in ts]; [t.join() for t in ts]
    out["concurrent_heavy"] = sorted(codes, key=str)
    out["shop_db_sha256_before"], out["shop_db_sha256_after"] = before, sha()
    out["original_unchanged"] = before == out["shop_db_sha256_after"]
    json.dump(out, open(os.path.join(OUT, "measured.json"), "w"), indent=1)
    print(json.dumps({"status": out["status"], "concurrent": out["concurrent_heavy"], "unchanged": out["original_unchanged"]}))
finally:
    c.close(); srv.terminate()
