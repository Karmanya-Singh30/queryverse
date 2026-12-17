"""Reproducible arena report: JSON, and one self-contained HTML file (inline CSS, no scripts, no network assets).
Every value from the record is HTML-escaped; wording is taken from the record, never upgraded."""
import json
from html import escape as e

CSS = "body{font:14px/1.5 system-ui,sans-serif;max-width:60rem;margin:2rem auto;padding:0 1rem}table{border-collapse:collapse;width:100%;margin:.5rem 0}td,th{border:1px solid #bbb;padding:.25rem .5rem;text-align:left;vertical-align:top}pre{background:#f4f4f4;padding:.5rem;overflow:auto;white-space:pre-wrap}code{font-family:ui-monospace,monospace}.warn{background:#fff3cd;padding:.5rem}"


def json_(rec: dict) -> str:
    return json.dumps(rec, indent=2, sort_keys=True, allow_nan=False)


def _kv(d: dict) -> str:
    return "<table>" + "".join(f"<tr><th>{e(str(k))}</th><td>{e(json.dumps(v) if not isinstance(v, str) else v)}</td></tr>" for k, v in d.items()) + "</table>"


def html(rec: dict) -> str:
    o, cs = rec.get("original", {}), rec.get("candidates", [])
    rows = ""
    for c in cs:
        b = c.get("bench") or {}
        raw = b  # the whole bench record: raw per-run timings, order, stats, verdict
        rows += (f"<tr><td>{e(c['id'])}</td><td>{e(c['label'])}<br><small>{e(c.get('source', ''))}, {e(c.get('kind', ''))}</small>"
                 f"<pre>{e(c['sql'])}</pre></td><td>{e(c['comparison']['verdict'])}<br>{e(c['comparison']['reason'])}<br><small>{e(c['comparison']['statement'])}</small></td>"
                 f"<td>{e(str(c['rank']))}<br><small>{e(c['rank_reason'])}</small></td><td>{e(json.dumps(c.get('plan_diff')))}</td>"
                 f"<td>{e(json.dumps(raw))}</td><td>{e(json.dumps(c.get('tradeoffs')))}</td><td>{e(c.get('error') or '')}</td></tr>")
    w = rec.get("winner")
    return ("<!doctype html><html lang=en><head><meta charset=utf-8><title>QUERYVERSE arena report</title>"
            f"<style>{CSS}</style></head><body><h1>QUERYVERSE optimisation arena report</h1>"
            f"<p class=warn>{e(rec.get('equivalence_wording', ''))}</p>"
            f"<p>Run {e(str(rec.get('id')))} at {e(str(rec.get('ts')))}. {e({'duckdb': 'DuckDB'}.get(rec.get('engine'), 'SQLite'))} {e(str(rec.get('engine_version') or rec.get('sqlite_version')))}.</p>"
            f"<h2>Original</h2><pre>{e(rec.get('sql', ''))}</pre>{_kv({k: o.get(k) for k in ('columns', 'rows', 'truncated', 'ordered', 'nondeterministic')})}"
            f"<h2>Result</h2><p>{e('Winner: ' + w['label'] + ' (' + w['reason'] + ')' if w else rec.get('winner_note') or 'no winner')}</p>"
            f"<h2>Candidates</h2><table><tr><th>id</th><th>candidate</th><th>result vs original</th><th>rank</th><th>plan diff</th><th>raw benchmark</th><th>trade-offs</th><th>error</th></tr>{rows}</table>"
            f"<h2>Index</h2>{_kv({'index': rec.get('index'), 'size': rec.get('size')})}"
            f"<h2>Environment, limits and seeds</h2>{_kv({'environment': rec.get('environment'), 'limits': rec.get('limits'), 'seeds': rec.get('seeds'), 'benchmark': rec.get('bench_label')})}"
            "</body></html>")
