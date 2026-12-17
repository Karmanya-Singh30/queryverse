export type Column = { name: string; type: string; pk: boolean };
export type Table = { table: string; columns: Column[]; indexes: string[]; rows: number };
export type QueryResult = { columns: string[]; rows: unknown[][]; truncated: boolean; ms: number };
export type PlanNode = { id: number; detail: string; op: string; full_scan: boolean; children: PlanNode[] };

async function call<T>(url: string, init?: RequestInit): Promise<T> {
  const r = await fetch(url, init);
  if (!r.ok) {
    const body = await r.json().catch(() => null);
    const d = typeof body?.detail === "string" ? body.detail : "";
    if (/not authorized/.test(d)) throw new Error("That statement isn't allowed here. Only a single read-only SELECT can run; imported data is never changed.");
    throw new Error(d || `Request failed (${r.status}). Is the backend running on port 8000?`);
  }
  return r.json();
}

const post = (body: unknown): RequestInit => ({ method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(body) });

export const listDbs = () => call<string[]>("/api/dbs");
export const getSchema = (id: string) => call<Table[]>(`/api/dbs/${id}/schema`);
export const runQuery = (id: string, sql: string, timeout: number, max_rows: number) => call<QueryResult>(`/api/dbs/${id}/query`, post({ sql, timeout, max_rows }));
export const getPlan = (id: string, sql: string) => call<PlanNode[]>(`/api/dbs/${id}/plan`, post({ sql }));
export const importDb = (file: File) => {
  const f = new FormData();
  f.append("file", file);
  return call<{ id: string }>("/api/dbs", { method: "POST", body: f });
};
