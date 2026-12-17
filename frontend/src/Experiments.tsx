import { useCallback, useEffect, useState } from "react";
import * as api from "./api";
import type { Experiment, HistoryItem, Side } from "./api";
import { I, Icon, PlanTree, details } from "./parts";

const fmt = (n: number) => n.toLocaleString(undefined, { maximumFractionDigits: 2 });
const bytes = (n: number) => (n >= 1048576 ? `${(n / 1048576).toFixed(2)} MB` : n >= 1024 ? `${(n / 1024).toFixed(1)} KB` : `${n} B`);
const SIZE_NOTE: Record<string, string> = { dbstat: "measured with dbstat", file_size_delta: "file size after minus before" };

function Equivalence({ e }: { e: Experiment }) {
  if (e.truncated || e.multiset_equal === null) return <p className="verdict warn-t"><Icon d={I.warn} /> Not comparable: a result hit the row cap, so the results were not compared. Not ranked.</p>;
  if (!e.multiset_equal) return <p className="verdict warn-t"><Icon d={I.warn} /> Results differ on this data. Not ranked.</p>;
  return <p className="verdict">Same result on this data: both versions return the same rows as a multiset ({e.rows_after.toLocaleString()} rows). This is an empirical check on this data, not a proof.</p>;
}

function Stats({ b, a }: { b: Side; a: Side }) {
  const rows: [string, keyof Side][] = [["Median", "median_ms"], ["Min", "min_ms"], ["Max", "max_ms"], ["Spread", "spread_ms"]];
  return (
    <div className="scroll"><table>
      <thead><tr><th>ms, {b.n} runs each</th><th className="num">Before</th><th className="num">After</th></tr></thead>
      <tbody>{rows.map(([l, k]) => <tr key={k}><td>{l}</td><td className="num">{fmt(b[k] as number)}</td><td className="num">{fmt(a[k] as number)}</td></tr>)}</tbody>
    </table></div>
  );
}

function Result({ e, sql }: { e: Experiment; sql: string }) {
  const before = details(e.plan_before), after = details(e.plan_after), bn = e.bench;
  return (
    <div className="result">
      <Equivalence e={e} />
      <p className="muted sqlline"><code>{sql}</code></p>
      <div className="split">
        <section aria-label="Plan before"><h3>Plan before</h3><PlanTree nodes={e.plan_before} other={after} /></section>
        <section aria-label="Plan after"><h3>Plan after</h3><PlanTree nodes={e.plan_after} other={before} /></section>
      </div>
      <dl className="facts">
        <div><dt>Rows before</dt><dd className="num">{e.rows_before.toLocaleString()}</dd></div>
        <div><dt>Rows after</dt><dd className="num">{e.rows_after.toLocaleString()}</dd></div>
        <div><dt>Index size</dt><dd className="num">{bytes(e.size.index_bytes)} <span className="muted">({SIZE_NOTE[e.size.size_method] ?? e.size.size_method})</span></dd></div>
        <div><dt>Database size</dt><dd className="num">{bytes(e.size.db_bytes_before)} → {bytes(e.size.db_bytes_after)}</dd></div>
      </dl>
      {e.index.renamed_from && <p className="muted">Index renamed from {e.index.renamed_from} to {e.index.name} to avoid a name clash.</p>}
      {bn && (
        <section aria-label="Benchmark">
          <h3>Benchmark</h3>
          <p className="muted">{bn.label}</p>
          {bn.skipped && <p className="empty">Skipped: {bn.skipped}</p>}
          {bn.before && bn.after && <Stats b={bn.before} a={bn.after} />}
          {bn.verdict && (
            <p className="verdict">Verdict: <code>{bn.verdict}</code>{bn.reason && <> — {bn.reason}</>}
              {bn.median_ratio_faster_over_slower != null && <> Median ratio {bn.median_ratio_faster_over_slower}.</>}
              {bn.basis && <> {bn.basis}.</>}</p>
          )}
          {bn.order && <p className="muted">Order of timed runs: {bn.order}. Warm-up runs: {bn.warmup_runs}.</p>}
        </section>
      )}
      {e.save_error && <p className="err" role="alert">This run was not saved to history: {e.save_error}</p>}
    </div>
  );
}

export default function Experiments({ db, sql, ddl, setDdl, timeout }: { db: string; sql: string; ddl: string; setDdl: (s: string) => void; timeout: number }) {
  const [runs, setRuns] = useState("");
  const [shown, setShown] = useState<{ e: Experiment; sql: string } | null>(null);
  const [hist, setHist] = useState<HistoryItem[]>([]);
  const [busy, setBusy] = useState(false);
  const [err, setErr] = useState("");
  const [confirm, setConfirm] = useState("");

  const load = useCallback(async () => {
    if (!db) { setHist([]); return; }
    try { setHist((await api.listExperiments(db)).items); } catch (x) { setErr((x as Error).message); }
  }, [db]);
  useEffect(() => { setShown(null); setErr(""); setConfirm(""); load(); }, [load]);

  const run = async () => {
    if (!db || busy) return;
    const n = runs.trim() ? Number(runs) : null;
    if (n !== null && !(Number.isInteger(n) && n >= 1 && n <= 50)) { setErr("Benchmark runs must be a whole number from 1 to 50, or blank to skip the benchmark."); return; }
    setBusy(true); setErr("");
    try { setShown({ e: await api.runExperiment(db, sql, ddl, timeout, n), sql }); await load(); }
    catch (x) { setErr((x as Error).message); }
    setBusy(false);
  };

  const open = async (id: string) => {
    setErr("");
    try { const r = (await api.getExperiment(db, id)) as unknown as Experiment & { sql: string }; setShown({ e: r, sql: r.sql }); }
    catch (x) { setErr((x as Error).message); }
  };
  const del = async (id: string) => {
    setConfirm("");
    try { await api.deleteExperiment(db, id); await load(); } catch (x) { setErr((x as Error).message); }
  };

  return (
    <div className="pane">
      <section aria-label="Run an experiment" className="runner">
        <label htmlFor="ddl">Index to try (one CREATE INDEX)</label>
        <textarea id="ddl" spellCheck={false} value={ddl} rows={2} onChange={(e) => setDdl(e.target.value)} placeholder='CREATE INDEX "idx_orders_customer" ON "orders" ("customer_id")' />
        <div className="bar">
          <button type="button" className="primary" onClick={run} disabled={!db || !ddl.trim()}>
            {busy ? <span className="spin" aria-hidden="true" /> : <Icon d={I.play} />} Run experiment on a copy
          </button>
          <label className="inline">Benchmark runs (1–50, blank = off)<input type="number" min={1} max={50} value={runs} onChange={(e) => setRuns(e.target.value)} /></label>
        </div>
        <p className="muted">Runs on copies of the database. Your original file is not touched. Uses the SQL in the editor.</p>
        {err && <p className="err" role="alert">{err}</p>}
      </section>

      {shown ? <Result e={shown.e} sql={shown.sql} /> : <p className="empty">{db ? "Run an experiment to compare the plan and results before and after the index." : "Choose or import a database first."}</p>}

      <section aria-labelledby="h-hist">
        <h2 id="h-hist">History <span className="num muted">{hist.length}</span></h2>
        {hist.length ? (
          <ul className="rows hist">
            {hist.map((h) => (
              <li key={h.id}>
                <button type="button" className="link" onClick={() => open(h.id)}>{h.index.name}</button>
                <span className="muted num">{h.ts.replace("T", " ").replace("Z", " UTC")}</span>
                <span>{h.multiset_equal === true ? "same result on this data" : h.multiset_equal === false ? "results differ" : "not comparable"}</span>
                {h.bench_verdict && <code>{h.bench_verdict}</code>}
                <span className="muted num">{bytes(h.size.index_bytes)}</span>
                {confirm === h.id ? (
                  <span className="confirm">Delete {h.index.name}? <button type="button" className="danger" onClick={() => del(h.id)}>Delete</button> <button type="button" onClick={() => setConfirm("")}>Cancel</button></span>
                ) : <button type="button" onClick={() => setConfirm(h.id)} aria-label={`Delete experiment ${h.index.name}`}>Delete</button>}
              </li>
            ))}
          </ul>
        ) : <p className="empty">No experiments yet. Run one above and it is saved here.</p>}
      </section>
    </div>
  );
}
