import { useEffect, useState } from "react";
import * as api from "./api";
import type { DuckBench } from "./api";
import { I, Icon } from "./parts";

const fmt = (n: number) => n.toLocaleString(undefined, { maximumFractionDigits: 2 });

export default function Benchmark({ db, sql, timeout }: { db: string; sql: string; timeout: number }) {
  const [runs, setRuns] = useState("5");
  const [res, setRes] = useState<DuckBench | null>(null);
  const [err, setErr] = useState("");
  const [busy, setBusy] = useState(false);
  useEffect(() => { setRes(null); setErr(""); }, [db]);

  const go = async () => {
    if (!db || busy) return;
    const n = Number(runs);
    if (!(Number.isInteger(n) && n >= 1 && n <= 50)) { setErr("Runs must be a whole number from 1 to 50."); return; }
    setBusy(true); setErr("");
    try { setRes(await api.runBenchmark(db, sql, timeout, n)); } catch (x) { setRes(null); setErr((x as Error).message); }
    setBusy(false);
  };

  return (
    <div className="pane">
      <div className="bar">
        <button type="button" className="primary" onClick={go} disabled={!db}>
          {busy ? <span className="spin" aria-hidden="true" /> : <Icon d={I.play} />} Benchmark query
        </button>
        <label className="inline">Runs (1–50)<input type="number" min={1} max={50} value={runs} disabled={busy} onChange={(e) => setRuns(e.target.value)} /></label>
        <span className="muted">Times the editor query on a disposable copy after one warm-up run.</span>
      </div>
      {err && <p className="err" role="alert">{err}</p>}
      {!res && !err && <p className="empty">{db ? "Benchmark the query in the editor to see its timing spread." : "Choose or import a database first."}</p>}
      {res && (
        <section aria-label="Benchmark result" role="status">
          <div className="scroll"><table>
            <thead><tr><th>ms, {res.runs_completed} timed runs</th><th className="num">Value</th></tr></thead>
            <tbody>
              <tr><td>Median</td><td className="num">{fmt(res.median_ms)}</td></tr>
              <tr><td>Min</td><td className="num">{fmt(res.min_ms)}</td></tr>
              <tr><td>Max</td><td className="num">{fmt(res.max_ms)}</td></tr>
              <tr><td>Spread (max minus min)</td><td className="num">{fmt(res.spread_ms)}</td></tr>
              <tr><td>Threads</td><td className="num">{res.threads}</td></tr>
            </tbody>
          </table></div>
          {res.noise === "noisy" && <p className="verdict warn-t"><Icon d={I.warn} /> The spread is large compared with the median, so this timing is noisy.</p>}
          <p className="muted">{res.variance_note}. This is one query's timing and says nothing about speedup.</p>
        </section>
      )}
    </div>
  );
}
