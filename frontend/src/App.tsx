import { useCallback, useEffect, useRef, useState } from "react";
import * as api from "./api";
import type { PlanNode, QueryResult, Table } from "./api";
import { I, Icon, PlanTree } from "./parts";
import Diagnostics from "./Diagnostics";
import Experiments from "./Experiments";
import Arena from "./Arena";
import WhatIf from "./WhatIf";
import Benchmark from "./Benchmark";

type Tab = "results" | "plan" | "diagnostics" | "experiments" | "arena" | "whatif" | "benchmark";
const TABS: [Tab, string][] = [["results", "Results"], ["plan", "Plan"], ["diagnostics", "Diagnostics"], ["experiments", "Experiments"], ["arena", "Arena"], ["whatif", "What-If"], ["benchmark", "Benchmark"]];
const names = (): Record<string, string> => JSON.parse(localStorage.getItem("qv-names") || "{}");
const DEFAULT_SQL = "select c.country, count(*) as orders\nfrom orders o join customers c on c.id = o.customer_id\ngroup by c.country;";


function SchemaTree({ tables }: { tables: Table[] }) {
  return (
    <ul className="tree" aria-label="Tables">
      {tables.map((t) => (
        <li key={t.table}>
          <details>
            <summary>
              <span className="name">{t.table}</span>
              <span className="num muted">{t.rows?.toLocaleString() ?? "?"}</span>
            </summary>
            <ul>
              {t.columns.map((c) => (
                <li key={c.name} className="col">
                  <span>{c.name}{c.pk && <abbr title="Primary key" className="pk"> PK</abbr>}</span>
                  <span className="muted">{c.type || "any"}</span>
                </li>
              ))}
              {t.indexes.map((i) => (
                <li key={i} className="col"><span>{i}</span><span className="muted">index</span></li>
              ))}
            </ul>
          </details>
        </li>
      ))}
    </ul>
  );
}

function Grid({ r }: { r: QueryResult }) {
  if (!r.columns.length) return <p className="empty">The statement ran and returned no columns.</p>;
  return (
    <>
      <div className="scroll">
        <table>
          <thead><tr>{r.columns.map((c, j) => <th key={c} className={typeof r.rows[0]?.[j] === "number" ? "num" : ""}>{c}</th>)}</tr></thead>
          <tbody>
            {r.rows.map((row, i) => (
              <tr key={i}>
                {row.map((v, j) => (
                  <td key={j} className={typeof v === "number" ? "num" : v === null ? "muted" : ""}>{v === null ? "NULL" : String(v)}</td>
                ))}
              </tr>
            ))}
          </tbody>
        </table>
      </div>
      <p className="foot num" role="status">
        {r.rows.length.toLocaleString()} rows, {r.ms} ms{r.truncated && ` — stopped at the row cap; raise Max rows to see more`}
      </p>
    </>
  );
}

export default function App() {
  const [dbs, setDbs] = useState<string[]>([]);
  const [db, setDb] = useState("");
  const [tables, setTables] = useState<Table[]>([]);
  const [sql, setSql] = useState(DEFAULT_SQL);
  const [timeout, setTimeout_] = useState(5);
  const [maxRows, setMaxRows] = useState(1000);
  const [tab, setTab] = useState<Tab>("results")
  const [ddl, setDdl] = useState("");
  const [result, setResult] = useState<QueryResult | null>(null);
  const [plan, setPlan] = useState<PlanNode[] | null>(null);
  const [error, setError] = useState("");
  const [importErr, setImportErr] = useState("");
  const [busy, setBusy] = useState(false);
  const [info, setInfo] = useState<api.DbInfo | null>(null);
  const [engines, setEngines] = useState<string[]>(["sqlite"]);
  const [engine, setEngine] = useState("sqlite");
  const file = useRef<HTMLInputElement>(null);

  const select = useCallback(async (id: string) => {
    setDb(id); setResult(null); setPlan(null); setError(""); setInfo(null);
    if (id) api.getInfo(id).then(setInfo).catch((e) => setImportErr(e.message));
    try { setTables(id ? await api.getSchema(id) : []); } catch (e) { setImportErr((e as Error).message); }
  }, []);

  useEffect(() => { api.getEngines().then((e) => setEngines(Object.keys(e))).catch(() => {}); }, []);
  useEffect(() => {
    api.listDbs().then((l) => { setDbs(l); if (l[0]) select(l[0]); }).catch((e) => setImportErr(e.message));
  }, [select]);

  const run = async () => {
    if (!db || busy) return;
    setBusy(true); setError("");
    const [q, p] = await Promise.allSettled([api.runQuery(db, sql, timeout, maxRows), api.getPlan(db, sql)]);
    if (q.status === "fulfilled") { setResult(q.value); setTab("results"); } else { setResult(null); setError(q.reason.message); }
    setPlan(p.status === "fulfilled" ? p.value : null);
    setBusy(false);
  };

  const duck = info?.engine === "duckdb";
  const caps = info?.capabilities;
  const tabs = TABS.filter(([t]) => t !== "benchmark" || duck);
  const analyzePlan = async () => {
    if (!db || busy) return;
    setBusy(true);
    try { setPlan(await api.getPlan(db, sql, true)); setError(""); } catch (e) { setError((e as Error).message); }
    setBusy(false);
  };

  const upload = async (f?: File) => {
    if (!f) return;
    setImportErr("");
    try {
      const { id } = await api.importDb(f, engine);
      localStorage.setItem("qv-names", JSON.stringify({ ...names(), [id]: f.name }));
      setDbs(await api.listDbs());
      await select(id);
    } catch (e) { setImportErr((e as Error).message); }
    if (file.current) file.current.value = "";
  };

  return (
    <div className="app">
      <aside aria-label="Schema">
        <header>
          <h1>QUERYVERSE</h1>
        </header>
        <div className="side-controls">
          <label>Database
            <select value={db} onChange={(e) => select(e.target.value)} disabled={!dbs.length}>
              {!dbs.length && <option value="">None imported</option>}
              {dbs.map((d) => <option key={d} value={d}>{names()[d] ?? d}</option>)}
            </select>
          </label>
          {engines.includes("duckdb") && (
            <label>Engine for new imports
              <select value={engine} onChange={(e) => setEngine(e.target.value)}>
                <option value="sqlite">SQLite (default)</option>
                <option value="duckdb">DuckDB</option>
              </select>
            </label>
          )}
          <button type="button" onClick={() => file.current?.click()}><Icon d={I.file} /> {engine === "duckdb" ? "Import DuckDB, Parquet or CSV" : "Import SQLite or CSV"}</button>
          <input ref={file} type="file" accept={engine === "duckdb" ? ".duckdb,.parquet,.csv" : ".db,.sqlite,.sqlite3,.csv"} hidden onChange={(e) => upload(e.target.files?.[0])} />
          {importErr && <p className="err" role="alert">{importErr}</p>}
        </div>
        {info && <p className="muted engine-line">Engine:<span className="badge" title={`This database runs on ${duck ? "DuckDB" : "SQLite"}`}>{duck ? "DuckDB" : "SQLite"}</span></p>}
        {tables.length ? <SchemaTree tables={tables} /> : <p className="empty">Import a database to see its tables. The original file is never modified; a copy is stored in the workspace.</p>}
      </aside>

      <main>
        <section className="editor" aria-label="SQL">
          <label htmlFor="sql">SQL (one SELECT statement)</label>
          <textarea id="sql" spellCheck={false} value={sql} onChange={(e) => setSql(e.target.value)}
            onKeyDown={(e) => { if ((e.ctrlKey || e.metaKey) && e.key === "Enter") { e.preventDefault(); run(); } }} />
          <div className="bar">
            <button type="button" className="primary" onClick={run} disabled={!db}>
              {busy ? <span className="spin" aria-hidden="true" /> : <Icon d={I.play} />} Run <kbd>Ctrl+Enter</kbd>
            </button>
            <label className="inline">Timeout (s)<input type="number" min={1} max={30} value={timeout} onChange={(e) => setTimeout_(+e.target.value || 1)} /></label>
            <label className="inline">Max rows<input type="number" min={1} max={10000} value={maxRows} onChange={(e) => setMaxRows(+e.target.value || 1)} /></label>
          </div>
          {error && <p className="err" role="alert">{error}</p>}
        </section>

        <section className="out" aria-label="Output">
          <div role="tablist" aria-label="Output">
            {tabs.map(([t, label], i) => (
              <button key={t} role="tab" aria-selected={tab === t} tabIndex={tab === t ? 0 : -1} onClick={() => setTab(t)}
                onKeyDown={(e) => { if (e.key === "ArrowRight" || e.key === "ArrowLeft") { const n = (i + (e.key === "ArrowRight" ? 1 : tabs.length - 1)) % tabs.length; setTab(tabs[n][0]); e.currentTarget.parentElement?.querySelectorAll<HTMLElement>("[role=tab]")[n]?.focus(); } }}>{label}</button>
            ))}
          </div>
          <div role="tabpanel" className="panel">
            {tab === "results" && (result ? <Grid r={result} /> : <p className="empty">{db ? "Run a query to see rows here." : "Choose or import a database first."}</p>)}
            {tab === "plan" && (plan ? (
              <>
                <PlanTree nodes={plan} />
                {duck ? (
                  <div className="bar">
                    <button type="button" onClick={analyzePlan} disabled={busy}>Analyze (runs the query on a copy)</button>
                    <span className="muted">Estimated rows are shown by default; Analyze adds actual rows, rows scanned and time per step.</span>
                  </div>
                ) : <p className="foot">SQLite plan text only. Per-step row counts and costs are not available from SQLite here.</p>}
              </>
            ) : <p className="empty">{error ? "No plan: the query was rejected. Fix the error above." : `Run a query to see how ${duck ? "DuckDB" : "SQLite"} will execute it.`}</p>)}
            <div hidden={tab !== "diagnostics"}><Diagnostics key={db} db={db} duck={duck} sql={sql} timeout={timeout} onTry={(d) => { setDdl(d); setTab("experiments"); }} /></div>
            <div hidden={tab !== "experiments"}>{caps && !caps.index_experiments ? <p className="empty">Index experiments are not supported on DuckDB. Use the Arena to compare query rewrites instead.</p> : <Experiments db={db} sql={sql} ddl={ddl} setDdl={setDdl} timeout={timeout} />}</div>
            <div hidden={tab !== "arena"}><Arena db={db} sql={sql} ddl={ddl} setDdl={setDdl} timeout={timeout} maxRows={maxRows} indexOk={!caps || caps.index_experiments} /></div>
            <div hidden={tab !== "whatif"}><WhatIf db={db} sql={sql} timeout={timeout} maxRows={maxRows} duck={duck} /></div>
            {duck && <div hidden={tab !== "benchmark"}><Benchmark db={db} sql={sql} timeout={timeout} /></div>}
          </div>
        </section>
      </main>
    </div>
  );
}
