import { useCallback, useEffect, useRef, useState } from "react";
import * as api from "./api";
import type { Alt, ArenaCand, ArenaInCand, ArenaItem, ArenaRun, Cell, Rewrites, Side } from "./api";
import { I, Icon, PlanTree, details } from "./parts";

const fmt = (n: number) => n.toLocaleString(undefined, { maximumFractionDigits: 2 });
const bytes = (n: number) => (n >= 1048576 ? `${(n / 1048576).toFixed(2)} MB` : n >= 1024 ? `${(n / 1024).toFixed(1)} KB` : `${n} B`);
const SIZE_NOTE: Record<string, string> = { dbstat: "measured with dbstat", file_size_delta: "file size after minus before" };
// Mirrors TOTAL_BUDGET_S in backend arena.py; finished runs show the value the API returned in limits.total_budget_s.
const BUDGET_HINT_S = 120;
const MAX_CANDIDATES = 8;
const MAX_LABEL = 80;

type User = { key: number; label: string; sql: string; with_index: boolean };

const verdictLabel = (c: ArenaCand) => {
  const v = c.comparison.verdict;
  if (v === "same_on_this_data") return "Same result on this data";
  if (v === "same_within_float_tolerance") return `Same on this data within float tolerance (${c.comparison.tolerance ?? "1e-9"})`;
  if (v === "different") return "Different result on this data";
  if (v === "order_differs") return "Same rows, different order";
  return "Not comparable";
};
const benchLabel = (v?: string) => (v === "after_faster" ? "Faster than the original" : v === "before_faster" ? "Slower than the original" : v === "noisy" ? "No timing claim: too noisy" : v === "inconclusive" ? "No timing claim: inconclusive" : v);
const stamp = (ts?: string) => (ts ? ts.replace("T", " ").replace("Z", " UTC") : "");
const cell = (c: Cell) => (Array.isArray(c) ? (c[1] === null ? "NULL" : String(c[1])) : String(c));

function Samples({ title, rows }: { title: string; rows: Cell[][] }) {
  return (
    <section aria-label={title}>
      <h3>{title}</h3>
      {rows.length ? (
        <div className="scroll"><table><tbody>{rows.map((r, i) => <tr key={i}>{r.map((c, j) => <td key={j}>{cell(c)}</td>)}</tr>)}</tbody></table></div>
      ) : <p className="muted">None in the sample.</p>}
    </section>
  );
}

function Range({ label, s, lo, hi }: { label: string; s: Side; lo: number; hi: number }) {
  const span = hi - lo || 1;
  const pos = (v: number) => `${(((v - lo) / span) * 100).toFixed(2)}%`;
  return (
    <div className="trow">
      <span className="tl">{label}</span>
      <span className="track" role="img" aria-label={`${label}: min ${fmt(s.min_ms)} ms, median ${fmt(s.median_ms)} ms, max ${fmt(s.max_ms)} ms`}>
        <span className="seg" style={{ left: pos(s.min_ms), width: `max(2px, ${(((s.max_ms - s.min_ms) / span) * 100).toFixed(2)}%)` }} />
        <span className="tick" style={{ left: pos(s.median_ms) }} />
      </span>
      <span className="num tn">median {fmt(s.median_ms)} ms, min {fmt(s.min_ms)}, max {fmt(s.max_ms)}, spread {fmt(s.spread_ms)}, {s.n} runs</span>
    </div>
  );
}

function Detail({ run, c, runId, db }: { run: ArenaRun; c: ArenaCand; runId: string | undefined; db: string }) {
  const bn = c.bench, cmp = c.comparison, pd = c.plan_diff;
  const before = details(run.original.plan), after = c.plan ? details(c.plan) : new Set<string>();
  const lo = bn?.before && bn.after ? Math.min(bn.before.min_ms, bn.after.min_ms) : 0;
  const hi = bn?.before && bn.after ? Math.max(bn.before.max_ms, bn.after.max_ms) : 0;
  void db; void runId;
  return (
    <section className="result" aria-label={`Detail: ${c.label}`}>
      <h2>{c.label}</h2>
      <div className="vblock">
        <p className="verdict">{cmp.statement}</p>
        <p className="muted">{cmp.reason}</p>
        {cmp.note && <p className="muted">{cmp.note}</p>}
        <p className="muted">{c.source === "generated" ? `Generated rewrite (${c.kind}), not verified until run.` : "Your alternative."}</p>
        <div className="cand"><pre>{c.sql}</pre></div>
      </div>
      {c.error && <p className="err" role="alert">This candidate failed: {c.error}</p>}
      {cmp.verdict === "different" && (
        <div className="split">
          <Samples title="Only in the original (sample of up to 5 rows)" rows={cmp.only_in_original ?? []} />
          <Samples title="Only in the candidate (sample of up to 5 rows)" rows={cmp.only_in_candidate ?? []} />
        </div>
      )}
      {c.risks && c.risks.length > 0 && (
        <section aria-label="Risks">
          <h3>Risks, {c.source === "generated" ? "unverified" : "as supplied"}</h3>
          <ul className="why">{c.risks.map((r, i) => <li key={i}><span className="muted">{r.area}:</span> {r.note}</li>)}</ul>
        </section>
      )}
      <section aria-label="Plan comparison">
        <h3>Plan</h3>
        <p className="muted">{pd ? (pd.changed ? `Full scans ${pd.full_scans_before} to ${pd.full_scans_after}; ${pd.added.length} step(s) added, ${pd.removed.length} removed.` : `Plan unchanged; full scans ${pd.full_scans_before} to ${pd.full_scans_after}.`) : "Plan not available."}</p>
        {c.plan && (
          <div className="split">
            <section aria-label="Plan before"><h3>Plan before</h3><PlanTree nodes={run.original.plan} other={after} /></section>
            <section aria-label="Plan after"><h3>Plan after</h3><PlanTree nodes={c.plan} other={before} /></section>
          </div>
        )}
      </section>
      <section aria-label="Timing">
        <h3>Timing</h3>
        {bn?.skipped && <p className="muted">Not benchmarked: {bn.skipped}</p>}
        {!bn && <p className="muted">{c.tradeoffs.time}</p>}
        {bn?.before && bn.after && (
          <>
            <Range label="Original" s={bn.before} lo={lo} hi={hi} />
            <Range label="This candidate" s={bn.after} lo={lo} hi={hi} />
            <p className="muted">Each candidate is timed against the original in its own run; the original's range can differ between candidates. Bar: minimum to maximum, tick at the median, in ms.</p>
            {bn.label && <p className="muted">{bn.label}</p>}
            {bn.verdict && (
              <p className="verdict">{benchLabel(bn.verdict)}. <code>{bn.verdict}</code>{bn.reason && <> {bn.reason}</>}
                {(bn.verdict === "after_faster" || bn.verdict === "before_faster") && bn.median_ratio_faster_over_slower != null && <> Median ratio {bn.median_ratio_faster_over_slower}.</>}
                {bn.basis && <> {bn.basis}.</>}</p>
            )}
            {(bn.verdict === "noisy" || bn.verdict === "inconclusive") && <p className="muted">More benchmark runs may help; they may not.</p>}
            {bn.order && <p className="muted">Order of timed runs: {bn.order}. Warm-up runs: {bn.warmup_runs}.</p>}
            <details>
              <summary>Raw timings (ms)</summary>
              <p className="muted tn">Original: {bn.before.runs_ms.join(", ")}</p>
              <p className="muted tn">This candidate: {bn.after.runs_ms.join(", ")}</p>
            </details>
          </>
        )}
      </section>
      {c.with_index && run.index && run.size && (
        <section aria-label="Index">
          <h3>Index on the copy</h3>
          <p className="muted sqlline"><code>{run.index.ddl}</code></p>
          <dl className="facts">
            <div><dt>Index name</dt><dd>{run.index.name}</dd></div>
            <div><dt>Index size</dt><dd className="num">{bytes(run.size.index_bytes)} <span className="muted">({SIZE_NOTE[run.size.size_method] ?? run.size.size_method})</span></dd></div>
            <div><dt>Database size</dt><dd className="num">{bytes(run.size.db_bytes_before)} to {bytes(run.size.db_bytes_after)}</dd></div>
          </dl>
          {run.index.renamed_from && <p className="muted">Index renamed from {run.index.renamed_from} to {run.index.name} to avoid a name clash.</p>}
        </section>
      )}
    </section>
  );
}

function Leaderboard({ run, sel, setSel }: { run: ArenaRun; sel: string; setSel: (id: string) => void }) {
  const body = useRef<HTMLTableSectionElement>(null);
  const byId = new Map(run.candidates.map((c) => [c.id, c]));
  const order = run.ranking.map((r) => byId.get(r.id)).filter((c): c is ArenaCand => !!c);
  const key = (e: React.KeyboardEvent) => {
    const bs = Array.from(body.current?.querySelectorAll<HTMLButtonElement>("button.link") ?? []);
    const i = bs.indexOf(document.activeElement as HTMLButtonElement);
    const n = e.key === "ArrowDown" ? i + 1 : e.key === "ArrowUp" ? i - 1 : e.key === "Home" ? 0 : e.key === "End" ? bs.length - 1 : -1;
    if (n < 0 || !bs[Math.max(0, Math.min(bs.length - 1, n))]) return;
    e.preventDefault();
    const t = bs[Math.max(0, Math.min(bs.length - 1, n))];
    t.focus(); setSel(t.dataset.id || "");
  };
  return (
    <div className="scroll lb-wrap">
      <table className="lb">
        <thead><tr><th className="num">Rank</th><th>Candidate</th><th>Same result?</th><th>Time vs original</th><th>Plan</th><th>Extra storage</th><th>Complexity</th></tr></thead>
        <tbody ref={body} onKeyDown={key}>
          <tr className="base">
            <td className="num" data-label="Rank">Baseline</td>
            <td data-label="Candidate">Original <span className="muted">{run.original.rows.toLocaleString()} rows{run.original.truncated ? ", hit the row cap" : ""}</span></td>
            <td data-label="Same result?" className="muted">Reference</td><td data-label="Time vs original" className="muted">first run {fmt(run.original.ms_first_run)} ms</td><td data-label="Plan" /><td data-label="Extra storage" /><td data-label="Complexity" />
          </tr>
          {order.map((c) => (
            <tr key={c.id} aria-selected={sel === c.id} className={sel === c.id ? "on" : ""}>
              <td className="num" data-label="Rank">{c.rank != null ? `Rank ${c.rank}` : "Not ranked"}</td>
              <td data-label="Candidate">
                <button type="button" className="link" data-id={c.id} tabIndex={sel === c.id ? 0 : -1} aria-current={sel === c.id} onClick={() => setSel(c.id)}>{c.label.length > 40 ? `${c.label.slice(0, 40)}…` : c.label}</button>
                <span className="muted"> {c.source}, {c.kind}</span>
              </td>
              <td data-label="Same result?">{verdictLabel(c)}</td>
              <td data-label="Time vs original" className="wrap">{c.error ? `Failed: ${c.error}` : c.tradeoffs.time}</td>
              <td data-label="Plan" className="wrap">{c.tradeoffs.plan_change}</td>
              <td data-label="Extra storage" className="wrap">{c.tradeoffs.storage}</td>
              <td data-label="Complexity" className="wrap">{c.tradeoffs.complexity}</td>
            </tr>
          ))}
        </tbody>
      </table>
    </div>
  );
}

function Result({ run, db, runId, note }: { run: ArenaRun; db: string; runId?: string; note?: string }) {
  const [sel, setSel] = useState(run.ranking[0]?.id ?? run.candidates[0]?.id ?? "");
  const c = run.candidates.find((x) => x.id === sel) ?? run.candidates[0];
  const L = run.limits;
  return (
    <section aria-labelledby="h-res" className="result">
      <h2 id="h-res">Result</h2>
      {note && <p className="muted">{note}</p>}
      <p className="verdict" role="status">
        {run.winner ? `Rank 1: ${run.winner.label}. ${run.winner.reason}` : run.winner_note ?? "No winner is declared."}
      </p>
      {run.original.nondeterministic.length > 0 && <p className="verdict warn-t"><Icon d={I.warn} /> The original uses nondeterministic functions ({run.original.nondeterministic.join(", ")}); it cannot be compared reliably.</p>}
      <Leaderboard run={run} sel={c?.id ?? ""} setSel={setSel} />
      <div className="foot-block">
        <p className="muted">{run.equivalence_wording}</p>
        {run.bench_label && <p className="muted">Timings: {run.bench_label}.</p>}
        <p className="muted num">Limits: timeout {L.timeout_s} s, max rows {L.max_rows.toLocaleString()}, benchmark runs {L.runs ?? "off"}, float tolerance {L.float_tolerance}, time budget {L.total_budget_s} s. Took {run.elapsed_s} s.</p>
        {run.save_error && <p className="err" role="alert">This run was not saved to history: {run.save_error}</p>}
        <p className="reports">
          {runId ? (<><a href={api.reportUrl(db, runId, "html")} download>Download HTML report</a><a href={api.reportUrl(db, runId, "json")} download>Download JSON report</a><span className="muted">Run {runId}</span></>)
            : <span className="muted">Report unavailable: the run was not saved.</span>}
        </p>
      </div>
      {c && <Detail run={run} c={c} runId={runId} db={db} />}
    </section>
  );
}

export default function Arena({ db, sql, ddl, setDdl, timeout, maxRows, indexOk }: { db: string; sql: string; ddl: string; setDdl: (s: string) => void; timeout: number; maxRows: number; indexOk: boolean }) {
  const [rw, setRw] = useState<Rewrites | null>(null);
  const [inc, setInc] = useState<Set<string>>(new Set());
  const [users, setUsers] = useState<User[]>([]);
  const [idx, setIdx] = useState<Set<string>>(new Set());
  const [runs, setRuns] = useState("");
  const [tol, setTol] = useState("1e-9");
  const [shown, setShown] = useState<{ run: ArenaRun; id?: string; note?: string } | null>(null);
  const [hist, setHist] = useState<ArenaItem[]>([]);
  const [busy, setBusy] = useState(false);
  const [sug, setSug] = useState(false);
  const [err, setErr] = useState("");
  const [sugErr, setSugErr] = useState("");
  const [confirm, setConfirm] = useState("");
  const nextKey = useRef(1);
  const delBtn = useRef<Record<string, HTMLButtonElement | null>>({});

  const load = useCallback(async () => {
    if (!db) { setHist([]); return; }
    try { setHist((await api.listArena(db)).items); } catch (x) { setErr((x as Error).message); }
  }, [db]);
  useEffect(() => { setShown(null); setErr(""); setSugErr(""); setConfirm(""); setRw(null); setInc(new Set()); setUsers([]); setIdx(new Set()); load(); }, [load]);

  const total = inc.size + users.length;
  const full = total >= MAX_CANDIDATES;
  const locked = busy || sug;

  const suggest = async () => {
    if (!db || sug) return;
    setSug(true); setSugErr(""); setRw(null); setInc(new Set());
    try { setRw(await api.getRewrites(db, sql, timeout)); } catch (x) { setSugErr((x as Error).message); }
    setSug(false);
  };
  const toggle = (a: Alt) => setInc((s) => { const n = new Set(s); if (n.has(a.id)) n.delete(a.id); else if (total < MAX_CANDIDATES) n.add(a.id); return n; });
  const toggleIdx = (k: string) => setIdx((s) => { const n = new Set(s); if (n.has(k)) n.delete(k); else n.add(k); return n; });
  const addUser = () => { if (!full) setUsers((u) => [...u, { key: nextKey.current++, label: "", sql: "", with_index: false }]); };
  const setUser = (k: number, p: Partial<User>) => setUsers((u) => u.map((x) => (x.key === k ? { ...x, ...p } : x)));

  const run = async () => {
    if (!db || busy) return;
    const n = runs.trim() ? Number(runs) : null;
    if (n !== null && !(Number.isInteger(n) && n >= 1 && n <= 50)) { setErr("Benchmark runs must be a whole number from 1 to 50, or blank to skip the benchmark."); return; }
    const t = Number(tol);
    if (!(t >= 0 && t <= 1e-3)) { setErr("Float tolerance must be a number from 0 to 0.001."); return; }
    const cands: ArenaInCand[] = [
      ...(rw?.alternatives ?? []).filter((a) => inc.has(a.id)).map((a) => ({ sql: a.sql, label: a.title, with_index: idx.has(a.id), source: "generated", kind: a.kind, risks: a.risks })),
      ...users.map((u, i) => ({ sql: u.sql, label: u.label.trim() || `candidate ${inc.size + i + 1}`, with_index: idx.has(`u${u.key}`) })),
    ];
    if (!cands.length) { setErr("Include a suggested rewrite or add an alternative first."); return; }
    const empty = users.findIndex((u) => !u.sql.trim());
    if (empty >= 0) { setErr(`Alternative ${empty + 1} has no SQL. Fill it in or remove it.`); return; }
    if (indexOk && cands.some((c) => c.with_index) && !ddl.trim()) { setErr("A candidate is set to run with the index, but no index is entered. Add one CREATE INDEX statement or untick the option."); return; }
    setBusy(true); setErr("");
    try {
      const r = await api.runArena(db, { sql, candidates: cands, index_ddl: indexOk ? ddl.trim() || null : null, timeout, max_rows: maxRows, runs: n, float_tol: t });
      setShown({ run: r, id: r.arena_id }); await load();
    } catch (x) { setErr((x as Error).message); }
    setBusy(false);
  };

  const open = async (id: string, ts: string) => {
    setErr("");
    try { setShown({ run: await api.getArena(db, id), id, note: `Saved run from ${stamp(ts)}.` }); }
    catch (x) { setErr((x as Error).message); }
  };
  const del = async (id: string) => {
    setConfirm("");
    try { await api.deleteArena(db, id); if (shown?.id === id) setShown(null); await load(); } catch (x) { setErr((x as Error).message); }
  };
  const cancel = (id: string) => { setConfirm(""); requestAnimationFrame(() => delBtn.current[id]?.focus()); };

  return (
    <div className="pane" onKeyDown={(e) => { if ((e.ctrlKey || e.metaKey) && e.key === "Enter" && e.target instanceof HTMLTextAreaElement) { e.preventDefault(); run(); } }}>
      <section aria-label="Set up an arena run" className="runner arena-setup">
        <h2>Set up an arena run</h2>
        <p className="muted">Original: the SQL in the editor.</p>
        <p className="muted sqlline"><code>{sql}</code></p>

        <div className="bar">
          <button type="button" onClick={suggest} disabled={!db || locked}>{sug && <span className="spin" aria-hidden="true" />} Suggest rewrites</button>
          <span className="muted num" aria-live="polite">{total} of {MAX_CANDIDATES} candidates</span>
        </div>
        {sugErr && <p className="err" role="alert">{sugErr}</p>}
        {rw && (
          <div className="sugs">
            {rw.original_nondeterministic.length > 0 && <p className="verdict warn-t"><Icon d={I.warn} /> The original uses nondeterministic functions ({rw.original_nondeterministic.join(", ")}).</p>}
            {rw.alternatives.length === 0 && <p className="muted">No rewrites were suggested. You can still add your own alternatives.</p>}
            <ul className="rows">
              {rw.alternatives.map((a) => (
                <li key={a.id} className="cand">
                  <label className="check"><input type="checkbox" checked={inc.has(a.id)} disabled={locked || (!inc.has(a.id) && full) || !a.runnable} onChange={() => toggle(a)} />
                    <span><strong>{a.title}</strong> <span className="muted">{a.kind}, risk {a.risk_level}, not verified</span></span></label>
                  <pre>{a.sql}</pre>
                  <p className="muted">{a.equivalence_claim}</p>
                  <details><summary>Risks ({a.risks.length})</summary><ul className="why">{a.risks.map((r, i) => <li key={i}><span className="muted">{r.area}:</span> {r.note}</li>)}</ul></details>
                  {indexOk && <label className="check"><input type="checkbox" checked={idx.has(a.id)} disabled={locked} onChange={() => toggleIdx(a.id)} /><span>Run on the copy with this index</span></label>}
                </li>
              ))}
            </ul>
            {rw.skipped.length > 0 && (
              <details><summary>Not suggested ({rw.skipped.length})</summary>
                <ul className="why">{rw.skipped.map((s, i) => <li key={i}><code>{s.kind}</code> <span className="muted">{s.reason}</span></li>)}</ul></details>
            )}
          </div>
        )}

        <h3>Your alternatives</h3>
        {users.map((u, i) => (
          <div key={u.key} className="alt">
            <label>Label {i + 1} (up to {MAX_LABEL} characters)<input type="text" maxLength={MAX_LABEL} value={u.label} disabled={locked} onChange={(e) => setUser(u.key, { label: e.target.value })} /></label>
            <label>SQL {i + 1}<textarea spellCheck={false} rows={3} value={u.sql} disabled={locked} onChange={(e) => setUser(u.key, { sql: e.target.value })} /></label>
            <div className="bar">
              {indexOk && <label className="check"><input type="checkbox" checked={idx.has(`u${u.key}`)} disabled={locked} onChange={() => toggleIdx(`u${u.key}`)} /><span>Run on the copy with this index</span></label>}
              <button type="button" disabled={locked} onClick={() => setUsers((x) => x.filter((y) => y.key !== u.key))} aria-label={`Remove alternative ${i + 1}`}>Remove</button>
            </div>
          </div>
        ))}
        <div className="bar"><button type="button" onClick={addUser} disabled={!db || locked || full}>Add alternative</button></div>

        {indexOk ? (<>
        <label htmlFor="a-ddl">Index to try (optional, one CREATE INDEX)</label>
        <textarea id="a-ddl" spellCheck={false} value={ddl} rows={2} disabled={locked} onChange={(e) => setDdl(e.target.value)} placeholder='CREATE INDEX "idx_orders_customer" ON "orders" ("customer_id")' />
        </>) : <p className="muted">Index experiments are not supported on DuckDB, so the arena compares query rewrites only.</p>}

        <div className="bar">
          <label className="inline">Benchmark runs (1–50, blank = off)<input type="number" min={1} max={50} value={runs} disabled={locked} onChange={(e) => setRuns(e.target.value)} /></label>
          <details className="adv"><summary>Advanced</summary>
            <label className="inline">Float tolerance (0 to 0.001)<input type="text" inputMode="decimal" value={tol} disabled={locked} onChange={(e) => setTol(e.target.value)} /></label>
          </details>
        </div>
        <div className="bar">
          <button type="button" className="primary" onClick={run} disabled={!db}>
            {busy ? <span className="spin" aria-hidden="true" /> : <Icon d={I.play} />} Run arena on a copy
          </button>
          <kbd>Ctrl+Enter</kbd>
        </div>
        <p className="muted">Runs on a disposable copy of the database. Your original file is not touched. Max rows comes from the editor ({maxRows.toLocaleString()}).</p>
        {busy && <p className="muted" role="status">Running on a copy. This can take up to {BUDGET_HINT_S} s (the arena's time budget).</p>}
        {err && <p className="err" role="alert">{err}</p>}
      </section>

      {shown ? <Result key={shown.id ?? shown.run.elapsed_s} run={shown.run} db={db} runId={shown.id} note={shown.note} />
        : <p className="empty">{db ? "Run the arena to compare your query with its alternatives. Start with Suggest rewrites or Add alternative." : "Choose or import a database first."}</p>}

      <section aria-labelledby="h-ahist">
        <h2 id="h-ahist">History <span className="num muted">{hist.length}</span></h2>
        {hist.length ? (
          <ul className="rows hist">
            {hist.map((h) => {
              const nm = h.sql.length > 36 ? `${h.sql.slice(0, 36)}…` : h.sql;
              return (
                <li key={h.id}>
                  <button type="button" className="link" onClick={() => open(h.id, h.ts)}>{nm}</button>
                  <span className="muted num">{stamp(h.ts)}</span>
                  <span className="num">{h.candidates} candidates</span>
                  <span>{h.same_on_this_data > 0 && `${h.same_on_this_data} same on this data`}{h.same_on_this_data > 0 && h.same_within_float_tolerance > 0 && ", "}{h.same_within_float_tolerance > 0 && `${h.same_within_float_tolerance} same within float tolerance`}{h.same_on_this_data + h.same_within_float_tolerance === 0 && "none the same"}</span>
                  <span>{h.winner ? `Rank 1: ${h.winner}` : "no winner"}</span>
                  <span className="muted">{h.runs ? `${h.runs} runs` : "no benchmark"}</span>
                  <a href={api.reportUrl(db, h.id, "html")} download>HTML report</a>
                  <a href={api.reportUrl(db, h.id, "json")} download>JSON report</a>
                  {confirm === h.id ? (
                    <span className="confirm" onKeyDown={(e) => { if (e.key === "Escape") cancel(h.id); }}>Delete {nm}? <button type="button" className="danger" autoFocus onClick={() => del(h.id)}>Delete</button> <button type="button" onClick={() => cancel(h.id)}>Cancel</button></span>
                  ) : <button type="button" ref={(el) => { delBtn.current[h.id] = el; }} onClick={() => setConfirm(h.id)} aria-label={`Delete arena run ${nm}`}>Delete</button>}
                </li>
              );
            })}
          </ul>
        ) : <p className="empty">No arena runs yet. Run one above and it is saved here.</p>}
      </section>
    </div>
  );
}
