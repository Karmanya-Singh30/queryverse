import type { PlanNode } from "./api";

export const Icon = ({ d }: { d: string }) => (
  <svg width="14" height="14" viewBox="0 0 16 16" fill="none" stroke="currentColor" strokeWidth="1.5" strokeLinecap="round" strokeLinejoin="round" aria-hidden="true"><path d={d} /></svg>
);
export const I = { warn: "M8 2 1.5 13.5h13zM8 6.5v3.5M8 12v.01", file: "M4 1.5h5l3 3v10H4zM9 1.5v3h3M8 8v4M6 10h4", play: "M4 3l9 5-9 5z" };

export function PlanTree({ nodes, other }: { nodes: PlanNode[]; other?: Set<string> }) {
  return (
    <ul className="plan">
      {nodes.map((n) => (
        <li key={n.id}>
          <div className="step">
            <code>{n.detail}</code>
            {(n.est_rows != null || n.actual_rows != null || n.rows_scanned != null || n.time != null) && (
              <span className="muted num">
                {[n.est_rows != null && `est ${n.est_rows.toLocaleString()} rows`, n.actual_rows != null && `actual ${n.actual_rows.toLocaleString()} rows`, n.rows_scanned != null && `${n.rows_scanned.toLocaleString()} scanned`, n.time != null && `${(n.time * 1000).toFixed(2)} ms`].filter(Boolean).join(", ")}
              </span>
            )}
            {n.full_scan && <span className="flag"><Icon d={I.warn} /> Full scan</span>}
            {other && !other.has(n.detail) && <span className="chg">Changed</span>}
          </div>
          {n.children.length > 0 && <PlanTree nodes={n.children} other={other} />}
        </li>
      ))}
    </ul>
  );
}

export const details = (nodes: PlanNode[]): Set<string> => new Set(nodes.flatMap((n) => [n.detail, ...details(n.children)]));
