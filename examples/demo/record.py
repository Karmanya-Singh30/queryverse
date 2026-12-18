"""Record real API responses on samples/shop.db for the GitHub Pages replay.
Run from repo root: .venv/Scripts/python examples/demo/record.py
Starts its own server on port 8124 with a throwaway workspace; the sample DB is only read."""
import json, os, subprocess, sys, tempfile, time
import httpx

ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))
DB = os.path.join(ROOT, "samples", "shop.db")
OUT = os.path.join(ROOT, "frontend", "public", "demo", "recorded.json")
PORT = 8124
B = f"http://127.0.0.1:{PORT}/api"
D = "select c.country, count(*) as orders\nfrom orders o join customers c on c.id = o.customer_id\ngroup by c.country;"
Q = "select c.id, count(*) n from customers c join orders o on o.customer_id=c.id where c.country='US' group by c.id"
IN = "select id from orders where customer_id in (select id from customers where id between 100 and 400)"
IDX = 'CREATE INDEX "qv_orders_customer_id" ON "orders" ("customer_id")'
CREATE = {"kind": "create_index", "table": "orders", "index": "qv_orders_customer_id", "columns": ["customer_id"]}
CHANGES = [CREATE, {"kind": "create_index", "table": "customers", "index": "qv_customers_country", "columns": ["country"]},
           {"kind": "create_index", "table": "orders", "index": "qv_orders_cust_total", "columns": ["customer_id", "total"]},
           {"kind": "drop_column", "table": "orders", "column": "status"}]
ws = tempfile.mkdtemp(prefix="qv-demo-")
srv = subprocess.Popen([sys.executable, "-m", "uvicorn", "queryverse.app:app", "--port", str(PORT), "--log-level", "warning"],
                       cwd=os.path.join(ROOT, "backend"), env={**os.environ, "QV_WORKSPACE": ws})
c = httpx.Client(timeout=300)
rec = []
try:
    for _ in range(100):
        try: c.get(B + "/dbs"); break
        except httpx.HTTPError: time.sleep(0.2)
    db = c.post(B + "/dbs", files={"file": ("shop.db", open(DB, "rb"))}).json()["id"]
    u = f"{B}/dbs/{db}"
    def go(method, path, body=None, base=None):
        r = c.request(method, (base or u) + path, json=body)
        txt = r.text.replace(db, "shop")
        rec.append({"method": method, "path": ("/api/dbs/shop" + path) if base is None else path, "body": body, "status": r.status_code, "text": txt})
        return r
    go("GET", "/dbs", base=B); rec[-1]["path"] = "/api/dbs"
    go("GET", "/engines", base=B); rec[-1]["path"] = "/api/engines"
    for p in ("/schema", "/info", "/indexes"): go("GET", p)
    for sql in (D, Q, IN):
        go("POST", "/query", {"sql": sql, "timeout": 5, "max_rows": 1000})
        go("POST", "/plan", {"sql": sql})
        go("POST", "/diagnose", {"sql": sql, "timeout": 5})
        go("POST", "/candidates", {"sql": sql, "timeout": 5})
        go("POST", "/rewrites", {"sql": sql, "timeout": 5})
    go("POST", "/experiment", {"sql": Q, "ddl": IDX, "timeout": 5, "runs": 7})
    go("GET", "/experiments")
    rw = next(json.loads(e["text"]) for e in rec if e["path"].endswith("/rewrites") and e["body"]["sql"] == IN)
    cands = [{"sql": a["sql"], "label": a["title"], "source": a["source"], "kind": a["kind"], "risks": a["risks"]} for a in rw["alternatives"] if a["runnable"]]
    cands.append({"sql": IN, "label": "same SQL + index on orders(customer_id)", "with_index": True, "source": "user"})
    go("POST", "/arena", {"sql": IN, "candidates": cands, "index_ddl": IDX, "timeout": 5, "max_rows": 10000, "runs": 7, "float_tol": 0})
    go("GET", "/arena")
    go("POST", "/whatif/predict", {"queries": [Q], "change": CREATE})
    go("POST", "/whatif/run", {"queries": [Q], "change": CREATE, "runs": 7})
    go("POST", "/whatif/scale", {"sql": Q, "table": "orders", "factors": [1, 2, 5, 10], "change": CREATE, "runs": 5})
    go("POST", "/whatif/compare", {"queries": [Q], "changes": CHANGES, "runs": 5})
    go("GET", "/whatif")
    lst = json.loads(rec[-1]["text"])
    for it in lst.get("items", []): go("GET", f"/whatif/{it['id']}")
    for e in rec:
        if e["path"].endswith("/arena") and e["method"] == "GET":
            for it in json.loads(e["text"]).get("items", []): go("GET", f"/arena/{it['id']}")
            break
    for e in list(rec):
        if e["path"].endswith("/experiments") and e["method"] == "GET":
            for it in json.loads(e["text"]).get("items", []): go("GET", f"/experiments/{it['id']}")
            break
finally:
    srv.terminate()
json.dump(rec, open(OUT, "w", encoding="utf-8"))
print(len(rec), "entries;", sum(1 for e in rec if e["status"] >= 400), "errors;", os.path.getsize(OUT), "bytes")
for e in rec:
    if e["status"] >= 400: print(e["status"], e["method"], e["path"], e["text"][:120])
