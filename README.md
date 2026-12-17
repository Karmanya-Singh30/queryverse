# QUERYVERSE

Local-first SQLite query optimisation lab. Import a SQLite file or CSV, run read-only queries, and read the query plan. Everything runs on your machine.

**Status: Phase 1.** Done: import, schema browser, safe SELECT execution, plan tree. Not yet: index/rewrite experiments on copies, benchmarking, comparison, report export.

## What it does

- Import a `.db`/`.sqlite` file or a `.csv` (types inferred). The original is never modified: a copy goes into `workspace/` and is opened read-only.
- Browse tables, columns and row counts.
- Run one `SELECT` with a timeout (default 5s, max 30s) and a row cap (default 1000, max 10,000).
- See the plan from `EXPLAIN QUERY PLAN` as a tree, with full scans flagged.

## Run

Needs Python 3.12+ and Node 22+.

```powershell
python -m venv .venv
.venv/Scripts/pip install -r backend/requirements.txt -r backend/requirements-dev.txt
cd backend; ../.venv/Scripts/python -m uvicorn queryverse.app:app --port 8000
```

In a second terminal:

```powershell
cd frontend; npm ci; npm run dev
```

Open http://localhost:5173. `python samples/make_samples.py <dir>` writes `shop.db` (an unindexed join to optimise) and `weather.csv`. Set `QV_WORKSPACE` to move the workspace folder.

Tests: `python -m pytest -q` from the repo root. CI runs the same plus `npm run build`.

## Safety model

A query must be a single statement. An authorizer allows only SELECT/READ/functions; `load_extension` is blocked; the connection is read-only, defensive, with a 10 MB value limit; execution stops at the wall-clock timeout; uploads are capped at 200 MB. This is a local tool, not a hardened multi-tenant sandbox.

## Known limits

- The plan is `EXPLAIN QUERY PLAN` text only. SQLite gives no per-operator row counts or costs, so the UI shows none.
- SQLite only (Phase 1). No authentication; bind to localhost.
- A query that spends a very long time inside one SQLite call cannot be interrupted before it returns; the 10 MB value limit covers the common cases (`zeroblob`, `printf`, `replace`), not every possible one.
