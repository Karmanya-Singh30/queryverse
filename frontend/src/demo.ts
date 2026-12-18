// Recorded-replay mode (GitHub Pages): answers /api/* from responses captured by examples/demo/record.py.
// Nothing runs here. Anything not recorded gets a clear error instead of a made-up result.
type Rec = { method: string; path: string; body: unknown; status: number; text: string };
const IGNORE = new Set(["timeout", "max_rows", "runs", "float_tol", "factors"]);
const canon = (v: unknown): unknown =>
  typeof v === "string" ? v.replace(/\s+/g, " ").replace(/;\s*$/, "").trim()
  : Array.isArray(v) ? v.map(canon)
  : v && typeof v === "object" ? Object.fromEntries(Object.entries(v).filter(([k]) => !IGNORE.has(k)).sort(([a], [b]) => a.localeCompare(b)).map(([k, x]) => [k, canon(x)]))
  : v;
const key = (m: string, p: string, b: unknown) => `${m} ${p}\n${JSON.stringify(canon(b ?? null))}`;

export async function installReplay() {
  const base = import.meta.env.BASE_URL;
  const recs: Rec[] = await (await fetch(`${base}demo/recorded.json`)).json();
  const map = new Map(recs.map((r) => [key(r.method, r.path, r.body), r]));
  const real = window.fetch.bind(window);
  const reply = (status: number, text: string) => new Response(text, { status, headers: { "content-type": "application/json" } });
  window.fetch = async (input, init) => {
    const url = typeof input === "string" ? input : input instanceof URL ? input.href : input.url;
    if (!url.startsWith("/api")) return real(input, init);
    const method = (init?.method ?? "GET").toUpperCase();
    if (method === "POST" && url === "/api/dbs") return reply(403, JSON.stringify({ detail: "Uploads are off in the recorded demo. Run QUERYVERSE locally to import your own database." }));
    let body: unknown = null;
    if (typeof init?.body === "string") try { body = JSON.parse(init.body); } catch { /* keep null */ }
    const hit = map.get(key(method, url, body));
    if (hit) return reply(hit.status, hit.text);
    const msg = method === "GET" || method === "DELETE" ? "This is a recorded demo: nothing was changed." : "Not in the recorded demo. It replays a fixed set of runs on samples/shop.db; run QUERYVERSE locally to try other SQL.";
    return reply(method === "DELETE" ? 403 : 404, JSON.stringify({ detail: msg }));
  };
}
