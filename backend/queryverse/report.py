"""Reproducible arena report: JSON, and one self-contained HTML file (inline CSS, no scripts, no network assets).
Every value from the record is HTML-escaped; wording is taken from the record, never upgraded."""
import json
from html import escape as e

CSS = "body{font:14px/1.5 system-ui,sans-serif;max-width:60rem;margin:2rem auto;padding:0 1rem}table{border-collapse:collapse;width:100%;margin:.5rem 0}td,th{border:1px solid #bbb;padding:.25rem .5rem;text-align:left;vertical-align:top}pre{background:#f4f4f4;padding:.5rem;overflow:auto;white-space:pre-wrap}code{font-family:ui-monospace,monospace}.warn{background:#fff3cd;padding:.5rem}.pred{border:2px dashed #666;padding:.5rem;margin:1rem 0}.meas{border:2px solid #000;padding:.5rem;margin:1rem 0}"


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


def _j(v) -> str:
    return e(json.dumps(v))


def _pred_sec(p) -> str:  # dashed box, no timings: predictions carry none
    h = f"<div class=pred><h2>PREDICTION</h2><p>{e(p.get('note', ''))}</p>"
    for q in p.get("per_query") or []:
        ps = q.get("predictions") or []
        h += (f"<h3><code>{e(q['sql'])}</code></h3>" + (f"<p>{e(q['skipped'])}</p>" if q.get("skipped") else "") +
              ("<ul>" + "".join(f"<li>{e(x['claim'])}<br><small>{e(x['basis'])}</small></li>" for x in ps) + "</ul>" if ps else "<p>no prediction for this query</p>"))
    return h + "</div>"


def _score_sec(sc, note) -> str:
    if not sc:
        return f"<div class=pred><h2>PREDICTION SCORECARD</h2><p>{e(note or 'no scorecard')}</p></div>"
    rows = "".join(f"<tr><td><code>{e(q['sql'])}</code></td><td>{e(o['predicted'])}</td><td>{e(o['observed'])}</td><td>{e(o['detail'])}</td></tr>"
                   for q in sc["per_query"] for o in q["outcomes"])
    return (f"<div class=pred><h2>PREDICTION SCORECARD</h2><p>Each prediction checked against the measured run below. {_j(sc['counts'])}</p>"
            f"<table><tr><th>query</th><th>PREDICTED</th><th>observed</th><th>detail</th></tr>{rows}</table></div>")


def _measured_sec(wl) -> str:
    rows = "".join(f"<tr><td><code>{e(q['sql'])}</code></td><td>{e(q['state'])}</td><td>{e(q['result'])}</td><td>{_j((q.get('plan_diff') or {}).get('changed'))}</td>"
                   f"<td>{_j(q.get('bench'))}</td><td>{e(q.get('error') or '')}</td></tr>" for q in wl["queries"])
    return (f"<div class=meas><h2>MEASURED</h2><p>Change</p>{_kv({'change': wl['change']})}<p>Total ({e(wl['total']['aggregation'])})</p>{_kv(wl['total'])}"
            f"<table><tr><th>query</th><th>state</th><th>result</th><th>plan changed</th><th>raw benchmark</th><th>error</th></tr>{rows}</table>"
            f"{_kv({'counts': wl['counts']})}<p>\"same result on this data\" is a multiset match on this data only; it says nothing about other data.</p></div>")


def _scale_sec(r) -> str:
    rows = "".join(f"<tr><td>{e(str(f['factor']))}</td><td>{e(str(f['rows']))}</td><td>{e(str(f.get('median_ms')))}</td><td>{_j(f['plan_flip'])}</td><td>{e('; '.join(f['plan']))}</td></tr>" for f in r["factors"])
    return (f"<div class=meas><h2>MEASURED on synthetic data</h2><p class=warn><b>{e(r['note'])}</b>. {e(r['caveat'])}.</p><p>Table {e(r['table'])}, analyze {_j(r['analyze'])}, {e(r['timing'])}.</p>"
            f"<pre>{e(r['sql'])}</pre><table><tr><th>factor</th><th>rows</th><th>median ms</th><th>plan flip</th><th>plan</th></tr>{rows}</table>"
            f"{'<p class=warn>' + e(r['plan_flip_note']) + '</p>' if r.get('plan_flip_note') else ''}{_kv({'change': r.get('change'), 'caps': r.get('caps')})}</div>")


def _compare_sec(r) -> str:
    n = len(r["changes"])
    tot = "".join(f"<tr><td>{i + 1}</td><td>{_j(c['change'].get('kind'))} {_j(c['change'].get('spec'))}</td><td>{_j(c['total']['before_ms'])}</td><td>{_j(c['total']['after_ms'])}</td>"
                  f"<td>{_j(c['total']['ratio'])}</td><td>{_j(c['counts'])}</td></tr>" for i, c in enumerate(r["changes"]))
    mx = "".join(f"<tr><td><code>{e(m['sql'])}</code></td>" + "".join(f"<td>{e(c['state'])}<br>{e(c['result'])}<br>plan changed: {_j(c['plan_changed'])}<br>{_j(c.get('before'))} to {_j(c.get('after'))} ms</td>" for c in m["cells"]) + "</tr>" for m in r["matrix"])
    return (f"<div class=meas><h2>MEASURED, {n} changes side by side</h2><p class=warn>{e(r['wording'])}</p><p>Aggregation: {e(r['aggregation'])}.</p>"
            f"<table><tr><th>#</th><th>change</th><th>before ms</th><th>after ms</th><th>ratio after / before</th><th>counts</th></tr>{tot}</table>"
            f"<table><tr><th>query</th>{''.join(f'<th>change {i + 1}</th>' for i in range(n))}</tr>{mx}</table></div>")


def whatif_html(rec: dict) -> str:
    k = rec.get("kind")
    body = (_pred_sec(rec["prediction"]) + _score_sec(rec.get("scorecard"), rec.get("scorecard_note")) + _measured_sec(rec["measured"]) if k == "run" and rec.get("prediction") else
            _score_sec(None, rec.get("scorecard_note")) + _measured_sec(rec["measured"]) if k == "run" else
            _scale_sec(rec) if k == "scale" else _compare_sec(rec) if k == "compare" else "<p>unknown record kind</p>")
    return ("<!doctype html><html lang=en><head><meta charset=utf-8><title>QUERYVERSE what-if report</title>"
            f"<style>{CSS}</style></head><body><h1>QUERYVERSE what-if report ({e(str(k))})</h1>"
            f"<p>Run {e(str(rec.get('id')))} at {e(str(rec.get('ts')))}. Dashed boxes are PREDICTION (static reading, nothing run); solid boxes are MEASURED.</p>{body}</body></html>")
