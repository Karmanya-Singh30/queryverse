export type Column = { name: string; type: string; pk: boolean };
export type Table = { table: string; columns: Column[]; indexes: string[]; rows: number | null };
export type QueryResult = { columns: string[]; rows: unknown[][]; truncated: boolean; ms: number };
export type PlanNode = { id: number; detail: string; op: string; full_scan: boolean; children: PlanNode[]; est_rows?: number | null; actual_rows?: number | null; rows_scanned?: number | null; time?: number | null };

async function call<T>(url: string, init?: RequestInit): Promise<T> {
  const r = await fetch(url, init);
  if (!r.ok) {
    const body = await r.json().catch(() => null);
    // 422 validation errors return detail as a list of {msg}; 400/429 return a string.
    const raw = body?.detail;
    const d = typeof raw === "string" ? raw : Array.isArray(raw) ? raw.map((e) => e?.msg).filter(Boolean).join("; ") : "";
    const fail = (message: string) => Object.assign(new Error(message), { status: r.status });
    if (/not authorized/.test(d)) throw fail("That statement isn't allowed here. Only a single read-only SELECT can run; imported data is never changed.");
    throw fail(d || `Request failed (${r.status}). Is the backend running on port 8000?`);
  }
  return r.json();
}

const post = (body: unknown): RequestInit => ({ method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(body) });

export const listDbs = () => call<string[]>("/api/dbs");
export const getSchema = (id: string) => call<Table[]>(`/api/dbs/${id}/schema`);
export const runQuery = (id: string, sql: string, timeout: number, max_rows: number) => call<QueryResult>(`/api/dbs/${id}/query`, post({ sql, timeout, max_rows }));
export const getPlan = (id: string, sql: string, analyze = false) => call<PlanNode[]>(`/api/dbs/${id}/plan${analyze ? "?analyze=true" : ""}`, post({ sql }));
export type Caps = { indexes: boolean; explain_analyze: boolean; index_experiments: boolean; candidates: boolean; rewrites: boolean; schema: boolean };
export type DbInfo = { engine: string; capabilities: Caps };
export const getEngines = () => call<Record<string, Caps>>("/api/engines");
export const getInfo = (id: string) => call<DbInfo>(`/api/dbs/${id}/info`);
export type DuckBench = { engine: string; runs_ms: number[]; n: number; median_ms: number; min_ms: number; max_ms: number; spread_ms: number; runs_completed: number; warmup_runs: number; threads: number; variance_note: string; noise: string; note: string };
export const runBenchmark = (id: string, sql: string, timeout: number, runs: number) => call<DuckBench>(`/api/dbs/${id}/benchmark`, post({ sql, timeout, runs }));
export const importDb = (file: File, engine = "sqlite") => {
  const f = new FormData();
  f.append("file", file);
  f.append("engine", engine);
  return call<{ id: string }>("/api/dbs", { method: "POST", body: f });
};

export type Finding = { kind: string; evidence: string; node: number; table: string | null };
export type IndexInfo = { table: string; name: string; columns: string[]; unique: boolean; origin: string; partial: boolean };
export type Candidate = { table: string; columns: string[]; name: string; ddl: string; plan_evidence: string; query_evidence: { column: string; clause: string }[] };
export type Side = { runs_ms: number[]; n: number; median_ms: number; min_ms: number; max_ms: number; spread_ms: number; iqr_ms: number; mad_ms: number };
export type Bench = {
  label: string; skipped?: string; verdict?: string; reason?: string; basis?: string; median_ratio_faster_over_slower?: number;
  runs_requested?: number; runs_completed?: number; warmup_runs?: number; order?: string; before?: Side; after?: Side;
};
export type Size = { index_bytes: number; size_method: string; db_bytes_before: number; db_bytes_after: number };
export type Experiment = {
  index: { name: string; table: string; ddl: string; renamed_from: string | null };
  plan_before: PlanNode[]; plan_after: PlanNode[]; rows_before: number; rows_after: number; truncated: boolean;
  multiset_equal: boolean | null; rankable: boolean; sqlite_version: string; size: Size; bench?: Bench;
  saved?: boolean; experiment_id?: string; save_error?: string;
};
export type HistoryItem = { id: string; ts: string; sql: string; index: Experiment["index"]; rows_before: number; rows_after: number; multiset_equal: boolean | null; rankable: boolean; truncated: boolean; size: Size; bench_verdict?: string };

export const diagnose = (id: string, sql: string, timeout: number, analyze = false) => call<{ findings: Finding[]; indexes: IndexInfo[] }>(`/api/dbs/${id}/diagnose${analyze ? "?analyze=true" : ""}`, post({ sql, timeout }));
export const candidates = (id: string, sql: string, timeout: number) => call<{ candidates: Candidate[] }>(`/api/dbs/${id}/candidates`, post({ sql, timeout }));
export const runExperiment = (id: string, sql: string, ddl: string, timeout: number, runs: number | null) =>
  call<Experiment>(`/api/dbs/${id}/experiment`, post({ sql, ddl, timeout, ...(runs ? { runs } : {}) }));
export const listExperiments = (id: string) => call<{ total: number; items: HistoryItem[] }>(`/api/dbs/${id}/experiments`);
export const getExperiment = (id: string, exp: string) => call<Record<string, unknown>>(`/api/dbs/${id}/experiments/${exp}`);
export const deleteExperiment = (id: string, exp: string) => call<{ deleted: string }>(`/api/dbs/${id}/experiments/${exp}`, { method: "DELETE" });

export type Risk = { area: string; note: string };
export type Alt = { id: string; kind: string; title: string; source: string; sql: string; runnable: boolean; risk_level: string; equivalence_claim: string; risks: Risk[] };
export type Rewrites = { alternatives: Alt[]; skipped: { kind: string; reason: string }[]; original_nondeterministic: string[] };
export type ArenaInCand = { sql: string; label?: string; with_index?: boolean; source?: string; kind?: string; risks?: Risk[] };
export type Cell = [string, unknown];
export type Comparison = { verdict: string; reason: string; rankable: boolean; statement: string; note?: string; tolerance?: number; only_in_original?: Cell[][]; only_in_candidate?: Cell[][] };
export type ArenaBench = Bench & { sqlite_version?: string; ranges_overlap?: boolean };
export type ArenaCand = {
  id: string; label: string; sql: string; source: string; kind: string; with_index: boolean; risks: Risk[] | null; error: string | null;
  plan: PlanNode[] | null; plan_diff: { changed: boolean; removed: string[]; added: string[]; full_scans_before: number; full_scans_after: number } | null;
  rows: number | null; truncated: boolean; bench: ArenaBench | null; comparison: Comparison;
  tradeoffs: { time: string; plan_change: string; storage: string; complexity: string }; rank: number | null; rank_reason: string;
};
export type ArenaRun = {
  id?: string; ts?: string; arena_id?: string; saved?: boolean; save_error?: string;
  original: { sql: string; rows: number; truncated: boolean; ordered: boolean; plan: PlanNode[]; ms_first_run: number; nondeterministic: string[] };
  candidates: ArenaCand[]; index: Experiment["index"] | null; size: Size | null;
  ranking: { label: string; id: string; rank: number | null; reason: string }[];
  winner: { label: string; id: string; reason: string } | null; co_winners: string[] | null; winner_note: string | null;
  limits: { timeout_s: number; max_rows: number; runs: number | null; float_tolerance: number; total_budget_s: number; max_candidates: number };
  equivalence_wording: string; bench_label: string | null; elapsed_s: number;
};
export type ArenaItem = { id: string; ts: string; sql: string; candidates: number; same_on_this_data: number; same_within_float_tolerance: number; winner: string | null; runs: number | null };

export const getRewrites = (id: string, sql: string, timeout: number) => call<Rewrites>(`/api/dbs/${id}/rewrites`, post({ sql, timeout }));
export const runArena = (id: string, b: { sql: string; candidates: ArenaInCand[]; index_ddl: string | null; timeout: number; max_rows: number; runs: number | null; float_tol: number }) =>
  call<ArenaRun>(`/api/dbs/${id}/arena`, post(b));
export const listArena = (id: string) => call<{ total: number; items: ArenaItem[] }>(`/api/dbs/${id}/arena`);
export const getArena = (id: string, run: string) => call<ArenaRun>(`/api/dbs/${id}/arena/${run}`);
export const deleteArena = (id: string, run: string) => call<{ deleted: string }>(`/api/dbs/${id}/arena/${run}`, { method: "DELETE" });
export const reportUrl = (id: string, run: string, format: "html" | "json") => `/api/dbs/${id}/arena/${run}/report?format=${format}`;

// What-If (W1-W6). A change is a spec dict; run and compare also accept one raw CREATE INDEX string.
export type WChange = Record<string, unknown> | string;
export type WPrediction = { rule: string; claim: string; basis: string; check: Record<string, string>; strength?: string };
export type WPredict = { badge: string; note: string; change: Record<string, unknown>; per_query: { sql: string; predictions: WPrediction[] }[] };
export type WOutcome = { rule: string; predicted: string; observed: "held" | "did not hold" | "not testable"; detail: string };
export type WScorecard = { badge: string; per_query: { sql: string; outcomes: WOutcome[] }[]; counts: { held: number; not_held: number; not_testable: number } };
export type WSide = { runs_ms: number[]; n: number; median_ms: number; min_ms: number; max_ms: number; spread_ms: number };
export type WBench = { skipped?: string; label?: string; runs_requested?: number; runs_completed?: number; warmup_runs?: number; order?: string; before?: WSide; after?: WSide };
export type WQuery = {
  sql: string; state: "ok" | "breaks" | "unavailable"; error: string | null; result: string;
  plan_before: PlanNode[] | null; plan_after: PlanNode[] | null;
  plan_diff: { changed: boolean; removed: string[]; added: string[]; full_scans_before: number; full_scans_after: number; scan_to_search: number } | null;
  rows_before: number | null; rows_after: number | null; columns_before: string[] | null; columns_after: string[] | null;
  truncated: boolean | null; multiset_equal: boolean | null; bench: WBench | null;
};
export type WTotal = { aggregation: string; queries_counted: number; before_ms: number | null; after_ms: number | null; delta_ms: number | null };
export type WCounts = { ok: number; breaks: number; unavailable: number; changed_plan: number; rows_differ: number };
export type WMeasured = { change: Record<string, unknown>; engine: string; sqlite_version: string; queries: WQuery[]; total: WTotal; counts: WCounts };
export type WRun = { kind: "run"; prediction: WPredict; measured: WMeasured; scorecard: WScorecard; scorecard_note: string | null; saved: boolean; whatif_id: string | null };
export type WFactor = { factor: number; rows: number; db_bytes: number; analyzed: boolean; plan_flip: boolean; plan_removed: string[]; plan_added: string[]; full_scans: number; median_ms: number | null; min_ms: number | null; max_ms: number | null; runs_completed: number; noise: string; timing_note: string };
export type WScale = { kind: "scale"; synthetic: true; note: string; caveat: string; table: string; sql: string; change: Record<string, unknown> | null; analyze: boolean; base_rows: number; runs: number; timing: string; factors: WFactor[]; caps: { max_rows: number; max_db_mb: number }; engine: string; sqlite_version: string; plan_flip_note?: string; saved: boolean; whatif_id: string | null };
export type WCompareChange = { change: { kind?: string; spec?: Record<string, unknown>; index?: { name: string; table: string; ddl: string }; blocked?: unknown }; total: WTotal; counts: WCounts };
export type WCell = { state: string; result: string; plan_changed: boolean; before: number | null; after: number | null };
export type WCompare = { kind: "compare"; wording: string; aggregation: string; engine: string; changes: WCompareChange[]; matrix: { sql: string; cells: WCell[] }[]; saved: boolean; whatif_id: string | null };
export type WItem = { id: string; ts: string; kind: string; engine: string; queries: number; changes: string[] };
export type WList = { total: number; limit: number; offset: number; items: WItem[] };

export const whatifPredict = (id: string, b: { queries: string[]; change: Record<string, unknown> }) => call<WPredict>(`/api/dbs/${id}/whatif/predict`, post(b));
export const whatifRun = (id: string, b: { queries: string[]; change: WChange; timeout: number; max_rows: number; runs: number | null }) => call<WRun>(`/api/dbs/${id}/whatif/run`, post(b));
export const whatifScale = (id: string, b: { sql: string; table: string; factors: number[]; change: Record<string, unknown> | null; analyze: boolean; timeout: number; max_rows: number; runs: number | null }) => call<WScale>(`/api/dbs/${id}/whatif/scale`, post(b));
export const whatifCompare = (id: string, b: { queries: string[]; changes: WChange[]; timeout: number; max_rows: number; runs: number | null }) => call<WCompare>(`/api/dbs/${id}/whatif/compare`, post(b));
export const listWhatif = (id: string) => call<WList>(`/api/dbs/${id}/whatif`);
export const getWhatif = (id: string, run: string) => call<(WRun | WScale | WCompare) & { id: string; ts: string; sql?: string }>(`/api/dbs/${id}/whatif/${run}`);
export const deleteWhatif = (id: string, run: string) => call<{ deleted: string }>(`/api/dbs/${id}/whatif/${run}`, { method: "DELETE" });
export const whatifReportUrl = (id: string, run: string, format: "html" | "json") => `/api/dbs/${id}/whatif/${run}/report?format=${format}`;
