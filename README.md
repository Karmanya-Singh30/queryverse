# QUERYVERSE

Local-first SQLite query optimisation lab. Import a SQLite file or CSV, run read-only queries, read the query plan, get index suggestions, and test an index on a disposable copy before you touch anything. Everything runs on your machine.

**Status: Phase 2.** Done: import, schema browser, safe SELECT execution, plan tree, plan diagnostics, index candidates, index experiments on copies, warm-run benchmark, experiment history. Not yet: rewrite experiments, multi-database comparison, report export. See [docs/LIMITS.md](docs/LIMITS.md) for what the results do and do not mean.

## What it does

- Import a `.db`/`.sqlite` file or a `.csv` (types inferred). The original is never modified: a copy goes into `workspace/` and is opened read-only.
- Browse tables, columns and row counts.
- Run one `SELECT` with a timeout (default 5s, max 30s) and a row cap (default 1000, max 10,000).
- See the plan from `EXPLAIN QUERY PLAN` as a tree, with full scans flagged.
- **Diagnostics tab:** findings read from the plan (full scans, temp b-trees) and candidate `CREATE INDEX` statements derived from the query text (parsed with sqlglot) and the plan, with the evidence for each. Existing indexes are listed.
- **Experiments tab:** apply one validated `CREATE INDEX` to a copy and compare before/after: plan, whether the result multiset is the same on this data, index size. An opt-in benchmark (1-50 warm runs, alternating order) reports median/min/max/spread and a verdict that is `before_faster`, `after_faster`, `noisy` or `inconclusive`. Every run is saved to a per-database history you can reopen or delete.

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

Tests: `python -m pytest -q` from the repo root (128 tests). CI (`.github/workflows/ci.yml`) runs the same plus `npm run build`.

## Safety model

- The original database is never modified: import copies it into `workspace/`, and queries open that copy read-only.
- Experiments run only on disposable copies in a temp dir, removed afterwards (stale `qv-exp-*` dirs older than 1 hour are swept at startup). The index DDL must be a single `CREATE INDEX`, checked by an authorizer allowlist; the build may add at most 256 MB and databases over 500 MB are refused.
- A query must be a single statement. An authorizer allows only SELECT/READ/functions; `load_extension` is blocked; the connection is read-only, defensive, with a 10 MB value limit.
- Execution stops at the wall-clock timeout (default 5s, max 30s) and the row cap (default 1000, max 10,000); the whole benchmark has a 20 s budget.
- Uploads are capped at 200 MB.

This is a local tool, not a hardened multi-tenant sandbox.

## API

All under `/api`:

| Method and path | Purpose |
|---|---|
| `GET /dbs`, `POST /dbs` | list databases; upload a `.db`/`.sqlite`/`.csv` |
| `DELETE /dbs/{id}` | remove a database and its history |
| `GET /dbs/{id}/schema` | tables, columns, row counts |
| `POST /dbs/{id}/query` | run one SELECT |
| `POST /dbs/{id}/plan` | `EXPLAIN QUERY PLAN` as a tree |
| `POST /dbs/{id}/diagnose` | findings from the plan |
| `GET /dbs/{id}/indexes` | existing indexes |
| `POST /dbs/{id}/candidates` | candidate `CREATE INDEX` statements with evidence |
| `POST /dbs/{id}/experiment` | try one index on a copy; body `sql`, `ddl`, optional `runs` |
| `GET /dbs/{id}/experiments`, `GET`/`DELETE /dbs/{id}/experiments/{exp_id}` | history list, open, delete |

## Measured on this machine

Real output, `samples/shop.db` (2,000 customers, 50,000 orders, no indexes), query `select c.id, count(*) n from customers c join orders o on o.customer_id=c.id where c.country='US' group by c.id` (491 rows), index `CREATE INDEX "qv_orders_customer_id" ON "orders" ("customer_id")`. Windows 11, Intel 16-thread CPU, Python 3.12.4, SQLite 3.45.3, 20 timed runs per side after 2 warm-up runs, three consecutive runs:

| Run | Verdict | Before median (min-max) ms | After median (min-max) ms |
|---|---|---|---|
| 1 | `noisy` (after side) | 19.56 (16.35-25.47) | 2.04 (1.76-3.95) |
| 2 | `noisy` (after side) | 18.89 (17.18-23.45) | 2.11 (1.75-4.97) |
| 3 | `after_faster`, median ratio 9.23 | 19.94 (16.32-23.84) | 2.16 (1.79-2.62) |

The medians agree across runs (about 19-20 ms before, about 2 ms after) but the tool only claims a speedup when the ranges are tight enough, and two of three runs were not. Warm-run only; one machine, one query, no cold-cache numbers. The result multiset was identical before and after (empirical, on this data).

## Screenshots

Phase 2 UI at 1280 and 375 px, light and dark, in `docs/screenshots/`: Diagnostics `p7-1280-light-diagnostics.png`, `p7-1280-dark-diagnostics.png`, `p7-375-light-diagnostics.png`, `p7-375-dark-diagnostics.png`; Experiments `p7-1280-light-experiments.png`, `p7-1280-dark-experiments.png`, `p7-375-light-experiments.png`, `p7-375-dark-experiments.png`. Earlier passes: `p6-*.png` and `shot-*.png`.

![Experiments, dark, 1280](docs/screenshots/p7-1280-dark-experiments.png)

## Known limits

- The plan is `EXPLAIN QUERY PLAN` text only. SQLite gives no per-operator row counts or costs, so the UI shows none.
- SQLite only. No authentication; bind to localhost. More in [docs/LIMITS.md](docs/LIMITS.md): equivalence is empirical, benchmarks are warm-run, thresholds are untuned.
- A query that spends a very long time inside one SQLite call cannot be interrupted before it returns; the 10 MB value limit covers the common cases (`zeroblob`, `printf`, `replace`), not every possible one.
