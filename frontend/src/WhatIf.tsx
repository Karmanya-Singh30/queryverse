import { useEffect, useState } from "react";
import * as api from "./api";
import type { WChange, WCompare, WItem, WMeasured, WPredict, WQuery, WRun, WScale, WScorecard } from "./api";

type Kind = "create_index" | "drop_index" | "reorder_index" | "drop_column" | "change_type" | "add_constraint" | "raw";
type Draft = { kind: Kind; table: string; index: string; columns: string; column: string; new_type: string; constraint: string; check: string; raw: string };
type Stored = (WRun | WScale | WCompare) & { id?: string; ts?: string };

const blank: Draft = { kind: "create_index", table: "", index: "", columns: "", column: "", new_type: "", constraint: "not_null", check: "", raw: "" };
const KINDS: [Kind, string][] = [
  ["create_index", "Create index"],
  ["drop_index", "Drop index"],
  ["reorder_index", "Reorder index columns"],
  ["drop_column", "Drop column"],
  ["change_type", "Change column type"],
  ["add_constraint", "Add constraint"],
  ["raw", "Raw CREATE INDEX statement (no prediction)"],
];
const SPEC_KINDS = KINDS.map(([k]) => k).filter((k) => k !== "raw");
const ALL_KINDS = KINDS.map(([k]) => k);

const splitCols = (s: string) => s.split(",").map((x) => x.trim()).filter(Boolean);
const parseQueries = (t: string) => t.split("\n").map((x) => x.trim()).filter(Boolean);
const fmt = (ms: number | null | undefined) => (ms == null ? "n/a" : `${ms.toFixed(2)} ms`);
const stamp = (ts?: string) => (ts ? ts.replace("T", " ").replace("Z", " UTC") : "");

// Raw statements come back as a string; a spec comes back as a dict. Empty fields give null.
function toChange(d: Draft): WChange | null {
  if (d.kind === "raw") return d.raw.trim() || null;
  const table = d.table.trim();
  if (!table) return null;
  switch (d.kind) {
    case "create_index": return { kind: d.kind, table, index: d.index.trim(), columns: splitCols(d.columns) };
    case "drop_index": return { kind: d.kind, table, index: d.index.trim() };
    case "reorder_index": return { kind: d.kind, table, index: d.index.trim(), columns: splitCols(d.columns) };
    case "drop_column": return { kind: d.kind, table, column: d.column.trim() };
    case "change_type": return { kind: d.kind, table, column: d.column.trim(), new_type: d.new_type.trim() };
    case "add_constraint":
      return { kind: d.kind, table, column: d.column.trim(), constraint: d.constraint, ...(d.constraint === "check" ? { check: d.check.trim() } : {}) };
  }
}

function ChangeFields({ id, d, set, kinds }: { id: string; d: Draft; set: (p: Partial<Draft>) => void; kinds: Kind[] }) {
  const field = (k: "table" | "index" | "columns" | "column" | "new_type" | "check" | "raw", label: string, hint?: string) => (
    <label>
      {label}
      <input id={`${id}-${k}`} value={d[k]} placeholder={hint} onChange={(e) => set({ [k]: e.target.value } as Partial<Draft>)} />
    </label>
  );
  const k = d.kind;
  return (
    <>
      <label>
        Change
        <select id={`${id}-kind`} value={k} onChange={(e) => set({ kind: e.target.value as Kind })}>
          {KINDS.filter(([v]) => kinds.includes(v)).map(([v, l]) => <option key={v} value={v}>{l}</option>)}
        </select>
      </label>
      {k === "raw" ? field("raw", "CREATE INDEX statement", "CREATE INDEX name ON table (column)") : (
        <>
          {field("table", "Table")}
          {(k === "create_index" || k === "drop_index" || k === "reorder_index") && field("index", "Index name")}
          {(k === "create_index" || k === "reorder_index") && field("columns", "Columns, comma separated")}
          {(k === "drop_column" || k === "change_type" || k === "add_constraint") && field("column", "Column")}
          {k === "change_type" && field("new_type", "New type", "e.g. TEXT")}
          {k === "add_constraint" && (
            <label>
              Constraint
              <select id={`${id}-constraint`} value={d.constraint} onChange={(e) => set({ constraint: e.target.value })}>
                <option value="not_null">Not null</option>
                <option value="unique">Unique</option>
                <option value="check">Check</option>
              </select>
            </label>
          )}
          {k === "add_constraint" && d.constraint === "check" && field("check", "Check expression")}
        </>
      )}
    </>
  );
}

function Prediction({ p }: { p: WPredict }) {
  return (
    <section aria-label="Prediction" className="wi-pred">
      <h3><span className="badge">PREDICTION</span> static reading, nothing applied or run</h3>
      {p.per_query.map((q, i) => (
        <div key={i} className="wi-q">
          <p className="sqlline">{q.sql}</p>
          {q.predictions.length === 0 ? (
            <p className="muted">No rule covers this change kind; only the growth-class rule runs.</p>
          ) : (
            <ul className="rows">
              {q.predictions.map((x, j) => (
                <li key={j}>
                  <strong>{x.rule}</strong>: {x.claim}{x.strength ? ` (${x.strength})` : ""}
                  <br /><span className="muted">Basis: {x.basis.replace(/\.$/, "")}. Check: {Object.entries(x.check).map(([k, v]) => `${k} = ${v}`).join(", ")}</span>
                </li>
              ))}
            </ul>
          )}
        </div>
      ))}
      <p className="muted">{p.note}</p>
    </section>
  );
}

function QueryRow({ q, maxRows }: { q: WQuery; maxRows: number }) {
  const b = q.bench;
  return (
    <li className="wi-q">
      <p className="sqlline">{q.sql}</p>
      {q.state === "breaks" && <p className="flag">Breaks on the copy: {q.error}</p>}
      {q.state === "unavailable" && <p className="muted">Not measured: {q.error ?? "unavailable"}</p>}
      {q.state === "ok" && (
        <p>
          {q.result}. {q.plan_diff?.changed ? "Plan changed." : "Plan unchanged."}
          {q.rows_before != null && q.rows_after != null && ` Rows ${q.rows_before} before, ${q.rows_after} after.`}
          {q.multiset_equal === false && " Rows differ."}
          {q.truncated && ` Result truncated at ${maxRows} rows; the row comparison is partial.`}
        </p>
      )}
      {b?.skipped && <p className="muted">Timing skipped: {b.skipped}.</p>}
      {b?.before && b?.after && <p className="muted">Median before {fmt(b.before.median_ms)}, after {fmt(b.after.median_ms)}.</p>}
    </li>
  );
}

function Measured({ m, maxRows }: { m: WMeasured; maxRows: number }) {
  const ran = Math.max(0, ...m.queries.map((q) => q.bench?.runs_completed ?? 0));
  return (
    <section aria-label="Measured results" className="wi-meas">
      <h3><span className="badge">{ran > 0 ? `MEASURED, warm median of ${ran} runs` : "MEASURED, plan and result only (timing off)"}</span></h3>
      {ran > 0 && (
        <>
          <p className="muted">{m.queries.find((q) => q.bench?.label)?.bench?.label}</p>
          <p>
            Sum of per-query warm medians over {m.total.queries_counted} {m.total.queries_counted === 1 ? "query" : "queries"}: before {fmt(m.total.before_ms)}, after {fmt(m.total.after_ms)}.
          </p>
        </>
      )}
      <p className="muted">
        {m.counts.ok} ok, {m.counts.breaks} breaks, {m.counts.unavailable} unavailable, {m.counts.changed_plan} plan changed, {m.counts.rows_differ} rows differ.
      </p>
      <ul className="rows">{m.queries.map((q, i) => <QueryRow key={i} q={q} maxRows={maxRows} />)}</ul>
    </section>
  );
}

function Scorecard({ s, note }: { s: WScorecard; note?: string | null }) {
  return (
    <section aria-label="Prediction scorecard">
      <h3>Prediction scorecard</h3>
      <p>
        <span className="flag">Held {s.counts.held}</span>{" "}
        <span className="flag">Did not hold {s.counts.not_held}</span>{" "}
        <span className="flag">Not testable {s.counts.not_testable}</span>
      </p>
      {s.per_query.map((q, i) => (
        <div key={i} className="wi-q">
          <p className="sqlline">{q.sql}</p>
          <ul className="rows">
            {q.outcomes.map((o, j) => (
              <li key={j}><span className="flag">{o.observed}</span> {o.rule}: predicted {o.predicted.replace(/\.$/, "")}. {o.detail}</li>
            ))}
          </ul>
        </div>
      ))}
      {note && <p className="muted">{note}</p>}
    </section>
  );
}

function ScaleView({ out }: { out: WScale }) {
  return (
    <section aria-label="Scale results" className="wi-scale">
      <h3><span className="badge">SYNTHETIC</span> Scale on {out.table}</h3>
      <p>{out.note}.</p>
      <p className="muted">{out.caveat}.</p>
      {out.plan_flip_note && <p className="muted">{out.plan_flip_note}</p>}
      <div className="wi-matrix" role="region" aria-label="Scale factors, scrolls sideways" tabIndex={0}>
        <table className="lb">
          <thead>
            <tr><th scope="col">Factor</th><th scope="col">Rows</th><th scope="col">DB size</th><th scope="col">Full scans</th><th scope="col">Plan flip</th><th scope="col">Median</th></tr>
          </thead>
          <tbody>
            {out.factors.map((f) => (
              <tr key={f.factor}>
                <td data-label="Factor">{f.factor}x</td>
                <td data-label="Rows" className="num">{f.rows}</td>
                <td data-label="DB size" className="num">{(f.db_bytes / 1048576).toFixed(2)} MB</td>
                <td data-label="Full scans" className="num">{f.full_scans}</td>
                <td data-label="Plan flip">{f.plan_flip ? "Changed" : "Same"}</td>
                <td data-label="Median" className="num">{fmt(f.median_ms)}</td>
              </tr>
            ))}
          </tbody>
        </table>
      </div>
    </section>
  );
}

const changeLabel = (c: WCompare["changes"][number]["change"]) => c.index?.name ?? c.kind ?? "change";

function CompareView({ out }: { out: WCompare }) {
  return (
    <section aria-label="Compare results" className="wi-compare">
      <h3>Compare</h3>
      <p className="muted">{out.wording}</p>
      <p className="muted">{out.aggregation}</p>
      <ul className="rows">
        {out.changes.map((c, i) => (
          <li key={i}>{changeLabel(c.change)}: before {fmt(c.total.before_ms)}, after {fmt(c.total.after_ms)}, {c.counts.breaks} breaks</li>
        ))}
      </ul>
      <div className="wi-matrix" role="region" aria-label="Result matrix, scrolls sideways" tabIndex={0}>
        <table className="lb">
          <thead>
            <tr><th scope="col">Query</th>{out.changes.map((c, i) => <th scope="col" key={i}>{changeLabel(c.change)}</th>)}</tr>
          </thead>
          <tbody>
            {out.matrix.map((row, r) => (
              <tr key={r}>
                <th scope="row">{row.sql}</th>
                {row.cells.map((cell, i) => (
                  <td key={i} data-label={changeLabel(out.changes[i].change)}>
                    {cell.result}{cell.plan_changed ? ". Plan changed" : ""} ({fmt(cell.before)} to {fmt(cell.after)})
                  </td>
                ))}
              </tr>
            ))}
          </tbody>
        </table>
      </div>
    </section>
  );
}

function ScaleSection({ db, sql, timeout, maxRows, duck }: { db: string; sql: string; timeout: number; maxRows: number; duck: boolean }) {
  const [d, setD] = useState<Draft>(blank);
  const [withChange, setWithChange] = useState(false);
  const [factors, setFactors] = useState<number[]>([1, 2, 5, 10]);
  const [analyze, setAnalyze] = useState(false);
  const [busy, setBusy] = useState(false);
  const [err, setErr] = useState("");
  const [out, setOut] = useState<WScale | null>(null);
  const change = withChange ? toChange(d) : null;

  async function go() {
    if (factors.length === 0) return setErr("Pick at least one factor.");
    if (withChange && (change === null || typeof change === "string")) return setErr("Fill in a change spec, or untick Include the change.");
    setBusy(true); setErr("");
    try {
      setOut(await api.whatifScale(db, { sql, table: d.table.trim(), factors: [...factors].sort((a, b) => a - b), change: change as Record<string, unknown> | null, analyze, timeout, max_rows: maxRows, runs: null }));
    } catch (x) { setErr((x as Error).message); } finally { setBusy(false); }
  }

  return (
    <details className="wi-section">
      <summary>Scale: replicate the table to see how the plan moves</summary>
      <fieldset className="wi-change">
        <legend>Table and factors</legend>
        <label>Table to replicate<input id="wi-scale-table" value={d.table} onChange={(e) => setD({ ...d, table: e.target.value })} /></label>
        <fieldset>
          <legend>Factors</legend>
          {[1, 2, 5, 10].map((f) => (
            <label key={f} className="inline">
              <input type="checkbox" checked={factors.includes(f)} onChange={(e) => setFactors(e.target.checked ? [...factors, f] : factors.filter((x) => x !== f))} /> {f}x
            </label>
          ))}
        </fieldset>
        <label className="inline"><input type="checkbox" checked={analyze} onChange={(e) => setAnalyze(e.target.checked)} /> Run ANALYZE on each copy (slower, fresher plans)</label>
        <label className="inline"><input type="checkbox" checked={withChange} onChange={(e) => setWithChange(e.target.checked)} /> Include the change</label>
        {withChange && <ChangeFields id="wi-scale" d={d} set={(p) => setD((x) => ({ ...x, ...p }))} kinds={SPEC_KINDS} />}
      </fieldset>
      <div className="inline">
        <button className="primary" disabled={busy || duck || !d.table.trim()} onClick={go}>
          {busy && <span className="spin" aria-hidden="true" />} Run scale
        </button>
      </div>
      {busy && <p className="muted" role="status">Scaling the copies. This can take up to 120 s (the time budget).</p>}
      {err && <p className="err" role="alert">{err}</p>}
      {out && <ScaleView out={out} />}
    </details>
  );
}

function CompareSection({ db, queries, timeout, maxRows, duck }: { db: string; queries: string[]; timeout: number; maxRows: number; duck: boolean }) {
  const [drafts, setDrafts] = useState<Draft[]>([{ ...blank }, { ...blank, kind: "drop_index" }]);
  const [busy, setBusy] = useState(false);
  const [err, setErr] = useState("");
  const [out, setOut] = useState<WCompare | null>(null);

  async function go() {
    const changes = drafts.map(toChange);
    if (changes.some((c) => c === null)) return setErr("Fill in every change, or remove the empty row.");
    setBusy(true); setErr("");
    try {
      setOut(await api.whatifCompare(db, { queries, changes: changes as WChange[], timeout, max_rows: maxRows, runs: null }));
    } catch (x) { setErr((x as Error).message); } finally { setBusy(false); }
  }

  const setAt = (i: number, p: Partial<Draft>) => setDrafts((ds) => ds.map((x, j) => (j === i ? { ...x, ...p } : x)));
  return (
    <details className="wi-section">
      <summary>Compare: two to four changes side by side</summary>
      {drafts.map((d, i) => (
        <fieldset key={i} className="wi-change">
          <legend>Change {i + 1}</legend>
          <ChangeFields id={`wi-cmp-${i}`} d={d} set={(p) => setAt(i, p)} kinds={ALL_KINDS} />
          <button disabled={drafts.length <= 2} onClick={() => setDrafts(drafts.filter((_, j) => j !== i))}>Remove change {i + 1}</button>
        </fieldset>
      ))}
      <div className="inline">
        <button disabled={drafts.length >= 4} onClick={() => setDrafts([...drafts, { ...blank }])}>Add change</button>
        <button className="primary" disabled={busy || duck} onClick={go}>
          {busy && <span className="spin" aria-hidden="true" />} Run compare
        </button>
      </div>
      {busy && <p className="muted" role="status">Comparing. The changes share one 120 s budget.</p>}
      {err && <p className="err" role="alert">{err}</p>}
      {out && <CompareView out={out} />}
    </details>
  );
}

type Props = { db: string; sql: string; timeout: number; maxRows: number; duck: boolean };

export default function WhatIf({ db, sql, timeout, maxRows, duck }: Props) {
  // One query per line here, so the editor's multi-line SQL is joined into a single line.
  const [text, setText] = useState(() => sql.replace(/\s*\n\s*/g, " ").trim());
  const [d, setD] = useState<Draft>(blank);
  const [runs, setRuns] = useState("");
  const [busy, setBusy] = useState<"" | "predict" | "run">("");
  const [err, setErr] = useState("");
  const [note, setNote] = useState("");
  const [pred, setPred] = useState<WPredict | null>(null);
  const [shown, setShown] = useState<Stored | null>(null);
  const [hist, setHist] = useState<WItem[]>([]);
  const [histErr, setHistErr] = useState("");
  const [confirmId, setConfirmId] = useState<string | null>(null);
  const [qTouched, setQTouched] = useState(false);

  const queries = parseQueries(text);
  const change = toChange(d);
  const isRaw = d.kind === "raw";
  const qErr = queries.length < 1 || queries.length > 10 ? "Enter 1 to 10 queries, one per line." : "";
  const runsN = runs.trim() === "" ? null : Number(runs);
  const runsErr = runsN !== null && !Number.isInteger(runsN) ? "Runs must be a whole number." : "";
  const specOk = change !== null && typeof change !== "string";
  const blocked = !!busy || !!qErr || !!runsErr || change === null;

  const loadHist = async () => {
    if (!db) { setHist([]); return; }
    try { setHist((await api.listWhatif(db)).items); setHistErr(""); } catch (x) { setHistErr((x as Error).message); }
  };
  useEffect(() => { setShown(null); setPred(null); setNote(""); loadHist(); }, [db]);

  async function predict() {
    if (!specOk) return;
    setBusy("predict"); setErr(""); setNote("");
    try { setPred(await api.whatifPredict(db, { queries, change: change as Record<string, unknown> })); setShown(null); }
    catch (x) { setErr((x as Error).message); } finally { setBusy(""); }
  }

  async function run() {
    setBusy("run"); setErr(""); setNote("");
    try {
      const r = await api.whatifRun(db, { queries, change: change as WChange, timeout, max_rows: maxRows, runs: runsN });
      setShown({ ...r, id: r.whatif_id ?? undefined });
      setPred(null);
      if (!r.saved) setNote("This run was not saved to history.");
      await loadHist();
    } catch (x) { setErr((x as Error).message); } finally { setBusy(""); }
  }

  async function open(id: string) {
    setErr(""); setNote("");
    try { const r = await api.getWhatif(db, id); setShown({ ...r, id }); setPred(null); setNote(`Saved run from ${stamp(r.ts)}.`); }
    catch (x) { setErr((x as Error).message); }
  }

  async function del(id: string) {
    try {
      await api.deleteWhatif(db, id);
      if (shown?.id === id) setShown(null);
      setConfirmId(null);
      await loadHist();
    } catch (x) { setErr((x as Error).message); }
  }

  const cancelDel = (id: string) => {
    setConfirmId(null);
    requestAnimationFrame(() => document.getElementById(`wi-del-${id}`)?.focus());
  };

  return (
    <div className="whatif">
      {duck && <p className="muted" role="note">This database runs on DuckDB. Only Predict is available; run, scale and compare need SQLite.</p>}
      <section aria-label="Set up a what-if change" className="runner arena-setup">
        <label>
          Queries, one per line (1 to 10)
          <textarea id="wi-queries" rows={4} value={text} onChange={(e) => { setText(e.target.value); setQTouched(false); }} onBlur={() => setQTouched(true)} />
        </label>
        {qTouched && qErr && <p className="err" role="alert">{qErr}</p>}
        <fieldset className="wi-change">
          <legend>Change</legend>
          <ChangeFields id="wi" d={d} set={(p) => setD((x) => ({ ...x, ...p }))} kinds={ALL_KINDS} />
        </fieldset>
        <label>
          Runs (optional)
          <input id="wi-runs" inputMode="numeric" value={runs} onChange={(e) => setRuns(e.target.value)} />
        </label>
        {runsErr && <p className="muted">{runsErr}</p>}
        {isRaw && <p className="muted">Predict needs a change spec, not a raw statement. Run still works on a copy.</p>}
        {change === null && !isRaw && <p className="muted">Fill in the change to enable Predict and Run on a copy.</p>}
        <div className="inline">
          <button id="wi-predict" disabled={blocked || !specOk} onClick={predict}>
            {busy === "predict" && <span className="spin" aria-hidden="true" />} Predict
          </button>
          <button className="primary" disabled={blocked || duck} onClick={run}>
            {busy === "run" && <span className="spin" aria-hidden="true" />} Run on a copy
          </button>
        </div>
        {busy === "run" && <p className="muted" role="status">Running on a copy. This can take up to 120 s (the time budget).</p>}
        {err && <p className="err" role="alert">{err}</p>}
      </section>

      {note && <p className="muted" role="status">{note}</p>}
      {pred && <Prediction p={pred} />}
      {shown?.kind === "run" && (
        <section aria-label="What-if result" className="result">
          <Prediction p={shown.prediction} />
          <Measured m={shown.measured} maxRows={maxRows} />
          <Scorecard s={shown.scorecard} note={shown.scorecard_note} />
        </section>
      )}
      {shown?.kind === "scale" && <ScaleView out={shown} />}
      {shown?.kind === "compare" && <CompareView out={shown} />}
      {shown?.id && (
        <div className="reports">
          <a href={api.whatifReportUrl(db, shown.id, "html")} download>Download HTML report</a>{" "}
          <a href={api.whatifReportUrl(db, shown.id, "json")} download>Download JSON report</a>
        </div>
      )}

      <ScaleSection db={db} sql={queries[0] ?? sql} timeout={timeout} maxRows={maxRows} duck={duck} />
      <CompareSection db={db} queries={queries} timeout={timeout} maxRows={maxRows} duck={duck} />

      <section aria-labelledby="h-whist" className="history">
        <h2 id="h-whist">Saved what-if runs ({hist.length})</h2>
        {histErr && <p className="err" role="alert">{histErr}</p>}
        {hist.length === 0 ? (
          <p className="empty">No saved what-if runs yet. Run a change to save one.</p>
        ) : (
          <ul className="rows hist">
            {hist.map((it) => (
              <li key={it.id}>
                <button className="link" onClick={() => open(it.id)}>
                  {it.kind} · {stamp(it.ts)} · {it.engine} · {it.queries} {it.queries === 1 ? "query" : "queries"}{it.changes.length ? ` · ${it.changes.join(", ")}` : ""}
                </button>
                {confirmId === it.id ? (
                  <span className="confirm" onKeyDown={(e) => { if (e.key === "Escape") cancelDel(it.id); }}>
                    Delete this saved run? This cannot be undone.{" "}
                    <button className="danger" autoFocus onClick={() => del(it.id)}>Delete</button>{" "}
                    <button onClick={() => cancelDel(it.id)}>Cancel</button>
                  </span>
                ) : (
                  <span className="inline">
                    <a href={api.whatifReportUrl(db, it.id, "html")} download>HTML</a>{" "}
                    <a href={api.whatifReportUrl(db, it.id, "json")} download>JSON</a>{" "}
                    <button id={`wi-del-${it.id}`} onClick={() => setConfirmId(it.id)}>Delete</button>
                  </span>
                )}
              </li>
            ))}
          </ul>
        )}
      </section>
    </div>
  );
}
