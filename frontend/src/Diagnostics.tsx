import { useEffect, useState } from "react";
import * as api from "./api";
import type { Candidate, Finding, IndexInfo } from "./api";
import { I, Icon } from "./parts";

const KIND: Record<string, string> = { full_scan: "Full table scan", index_not_covering: "Index used, not covering", temp_btree: "Temporary sort or group structure", filtered_seq_scan: "Filtered scan reads many rows", cardinality_gap: "Row estimate far from actual", hash_build_larger: "Hash join builds on the larger side", sort_without_limit: "Large sort without LIMIT", cross_product: "Cross product" };

type Data = { findings: Finding[]; indexes: IndexInfo[]; candidates: Candidate[] };

export default function Diagnostics({ db, sql, timeout, onTry, duck }: { db: string; sql: string; timeout: number; onTry: (ddl: string) => void; duck: boolean }) {
  const [analyze, setAnalyze] = useState(false);
  const [data, setData] = useState<Data | null>(null);
  const [err, setErr] = useState("");
  const [busy, setBusy] = useState(false);
  useEffect(() => { setData(null); setErr(""); }, [db]);

  const run = async () => {
    if (!db || busy) return;
    setBusy(true); setErr("");
    try {
      const [d, c] = await Promise.all([api.diagnose(db, sql, timeout, duck && analyze), duck ? Promise.resolve({ candidates: [] as Candidate[] }) : api.candidates(db, sql, timeout)]);
      setData({ findings: d.findings, indexes: d.indexes, candidates: c.candidates });
    } catch (e) { setData(null); setErr((e as Error).message); }
    setBusy(false);
  };

  return (
    <div className="pane">
      <div className="bar">
        <button type="button" className="primary" onClick={run} disabled={!db}>
          {busy ? <span className="spin" aria-hidden="true" /> : <Icon d={I.play} />} Diagnose query
        </button>
        {duck && <label className="check"><input type="checkbox" checked={analyze} onChange={(e) => setAnalyze(e.target.checked)} /><span>Run the query to get actual row counts (on a copy)</span></label>}
        <span className="muted">{duck ? "Reads the DuckDB plan. Row counts are estimates unless you tick the box above." : "Reads the plan and the query text. SQLite gives no cost numbers, so nothing here is a cost estimate."}</span>
      </div>
      {err && <p className="err" role="alert">{err} Fix the SQL in the editor and diagnose again.</p>}
      {!data && !err && <p className="empty">{db ? "Diagnose the query in the editor to see slow spots" + (duck ? "." : " and index ideas.") : "Choose or import a database first."}</p>}
      {data && (
        <>
          <section aria-labelledby="h-find">
            <h2 id="h-find">Findings <span className="num muted">{data.findings.length}</span></h2>
            {data.findings.length ? (
              <ul className="rows">
                {data.findings.map((f) => (
                  <li key={`${f.kind}-${f.node}`}>
                    <span className="flag"><Icon d={I.warn} /> {KIND[f.kind] ?? f.kind}</span>
                    <code>{f.evidence}</code>
                    {f.table && <span className="muted">table {f.table}</span>}
                  </li>
                ))}
              </ul>
            ) : <p className="empty">{duck ? "No findings for this plan." : "No findings. The plan shows no full scan, no non-covering index and no temporary structure."}</p>}
          </section>

          {!duck && <section aria-labelledby="h-cand">
            <h2 id="h-cand">Candidate indexes <span className="num muted">{data.candidates.length}</span></h2>
            {data.candidates.length ? (
              <ul className="rows">
                {data.candidates.map((c) => (
                  <li key={c.name} className="cand">
                    <pre>{c.ddl}</pre>
                    <ul className="why">
                      <li className="muted">Plan: <code>{c.plan_evidence}</code></li>
                      {c.query_evidence.map((q) => <li key={q.column} className="muted"><code>{q.column}</code>: {q.clause}</li>)}
                    </ul>
                    <button type="button" onClick={() => onTry(c.ddl)}>Try this index</button>
                  </li>
                ))}
              </ul>
            ) : <p className="empty">No index suggested for this query.</p>}
          </section>}

          {!duck && <section aria-labelledby="h-idx">
            <h2 id="h-idx">Existing indexes <span className="num muted">{data.indexes.length}</span></h2>
            {data.indexes.length ? (
              <div className="scroll"><table>
                <thead><tr><th>Index</th><th>Table</th><th>Columns</th><th>Kind</th></tr></thead>
                <tbody>{data.indexes.map((x) => (
                  <tr key={x.name}><td>{x.name}</td><td>{x.table}</td><td>{x.columns.join(", ")}</td><td className="muted">{[x.unique && "unique", x.partial && "partial", x.origin === "pk" ? "primary key" : x.origin === "u" ? "constraint" : ""].filter(Boolean).join(", ") || "plain"}</td></tr>
                ))}</tbody>
              </table></div>
            ) : <p className="empty">This database has no indexes yet.</p>}
          </section>}
          {duck && <p className="muted">Index suggestions are not supported on DuckDB.</p>}
        </>
      )}
    </div>
  );
}
