# QUERYVERSE

**Find out why a SQL query is slow, then test the fix on a disposable copy before you touch your data.**

[![CI](https://github.com/Karmanya-Singh30/queryverse/actions/workflows/ci.yml/badge.svg)](https://github.com/Karmanya-Singh30/queryverse/actions/workflows/ci.yml)
![Python](https://img.shields.io/badge/Python-3.12+-blue)
![Engines](https://img.shields.io/badge/SQLite-DuckDB_optional-lightgrey)
![Tests](https://img.shields.io/badge/tests-532_passing-brightgreen)
![Runs](https://img.shields.io/badge/runs-local_only,_no_LLM-informational)

Import a SQLite file or a CSV (or a `.duckdb` file or Parquet into DuckDB), run a read-only query and read its plan.
QUERYVERSE suggests indexes and rewrites, applies them to a copy, checks whether the result is the same on your data, benchmarks both and exports an offline report.
Everything runs on your machine, uses no paid model, and never writes to the original database.

**[Live UI, recorded replay](https://karmanya-singh30.github.io/queryverse/)** ·
**[What it does not claim](docs/LIMITS.md)** ·
**[Offline report example](examples/whatif-shop/run-report.html)**

![The What-If tab on samples/shop.db, 1280 px](docs/screenshots/w7-1280-whatif.png)

> **Research prototype.** One developer, one main test machine (Windows 11, SQLite 3.45.3). "Same result on this data" is a check on your snapshot, not a proof of equivalence. Predictions are claims, never times. Timings are warm runs. The demo link is the real UI answering from recorded API responses, not a live server.

## Try it

Needs Python 3.12+ and Node 22+ (Node is only used once, to build the UI).

```powershell
git clone https://github.com/Karmanya-Singh30/queryverse.git
cd queryverse
python start.py
```

`start.py` makes a `.venv`, installs the Python packages, builds the UI on first run, writes a sample `samples/shop.db` (an unindexed join to optimise), and opens http://127.0.0.1:8000. Import that file from the sidebar and go. It listens on localhost only. Set `QV_PORT` to change the port.

For development with hot reload, see [Run](#run).

## What it does

- Import a `.db`/`.sqlite` file or a `.csv` (types inferred). The original is never modified: a copy goes into `workspace/` and is opened read-only.
- Browse tables, columns and row counts.
- Run one `SELECT` with a timeout (default 5s, max 30s) and a row cap (default 1000, max 10,000).
- See the plan from `EXPLAIN QUERY PLAN` as a tree, with full scans flagged.
- **Diagnostics tab:** findings read from the plan (full scans, temp b-trees) and candidate `CREATE INDEX` statements derived from the query text (parsed with sqlglot) and the plan, with the evidence for each. Existing indexes are listed.
- **Experiments tab:** apply one validated `CREATE INDEX` to a copy and compare before/after: plan, whether the result multiset is the same on this data, index size. An opt-in benchmark (1-50 warm runs, alternating order) reports median/min/max/spread and a verdict that is `before_faster`, `after_faster`, `noisy` or `inconclusive`. Every run is saved to a per-database history you can reopen or delete.
- **What-If tab:** predict, run on a copy, scale and compare one structured change; see [What-If Laboratory](#what-if-laboratory).
- **Arena tab:** give the SQL in the editor a set of candidates and see which ones return the same result on this data and which are faster. Candidates are rewrites the tool suggests (`IN` to `EXISTS`, `IN` to `JOIN` on distinct keys, `NOT IN` to `NOT EXISTS`, `DISTINCT` to `GROUP BY`, `OFFSET` to keyset pagination, redundant-predicate removal; each with its risks listed, and kinds that do not apply are listed as not suggested), your own alternative SQL, and optionally one `CREATE INDEX` applied on the copy for chosen candidates. Everything runs on disposable copies. Runs are saved per database and can be downloaded as HTML or JSON.

## Optimisation Arena

1. Put a `SELECT` in the editor and open the **Arena** tab. Raise *Max rows* if the original returns more than the cap: a truncated result cannot be compared.
2. **Suggest rewrites**, tick the ones you want, and/or **Add alternative** with your own SQL (up to 8 candidates in all). To try an index, enter one `CREATE INDEX` and tick *Run on the copy with this index* on the candidates that should get it.
3. Set benchmark runs (1-50, blank = no benchmark) and **Run arena on a copy** (Ctrl+Enter also works). The whole run has a 120 s budget; only one experiment or arena run executes at a time (a second request gets HTTP 429).
4. Read the leaderboard, open a candidate for its comparison, risks, plan diff and timing spread, and download the report.

How the result is worded, and why:

- A candidate is **"same result on this data"** when both queries returned the same multiset of rows on this snapshot (`same_within_float_tolerance` if you set a float tolerance). The tool never says "equivalent": it did not prove anything about other data. Other verdicts are `different`, `order_differs` (same rows, different order) and `not_comparable` (for example the result hit the row cap).
- A candidate gets a **rank only with the benchmark verdict `after_faster`**: it must also be "same on this data", the timing ranges must not overlap and the median ratio must be at least 1.10. Candidates are each benchmarked against the original, not head to head; ratios within 10% share a rank (`co_winners`). If nothing qualifies the tab says "no winner" and why.
- Timings are warm runs in one process: not a cold-cache or production measurement.

Measured example (real output, `samples/shop.db`, 7 warm runs per candidate, SQLite 3.45.3, Windows 11, one machine, run once). Original: `select id from orders where customer_id in (select id from customers where id between 100 and 400)`, 7,667 rows. The *before* median differed slightly between candidates (5.03-5.39 ms) because each candidate has its own benchmark against the original.

| Candidate | Result vs original | After median | Verdict | Rank |
|---|---|---|---|---|
| `IN` to `EXISTS` (suggested) | same on this data | 10.71 ms | `before_faster`, 2.07x slower | none |
| `IN` to `JOIN` on distinct keys (suggested) | same on this data | 4.93 ms | `inconclusive` (ranges overlap) | none |
| Remove redundant predicates (suggested) | same on this data | 4.95 ms | `inconclusive` (ranges overlap) | none |
| hand-written `EXISTS` | same on this data | 11.07 ms | `before_faster`, 2.17x slower | none |
| same SQL + `CREATE INDEX` on `orders(customer_id)` | same on this data | 2.51 ms | `after_faster`, 2.14x faster | 1 (+520,192 bytes on the copy) |

On this data the index helped and the rewrites did not. Two other states, from the same database: two candidates with the same speed-up tie for rank 1 (`co_winners`, ratios 2.01x and 2.03x, screenshot below), and a candidate that returns the same rows in a different order is `order_differs` and gets no rank.

Screenshots in `docs/screenshots/` (`a4-<width>-*.png` for widths 375, 768 and 1280: `empty`, `setup`, `running`, `result`, `history-confirm`; `a5-<width>-co-winners.png`, `a5-<width>-order-differs.png`):

![Arena result, 1280](docs/screenshots/a4-1280-result.png)
![Arena co-winners, 375](docs/screenshots/a5-375-co-winners.png)

Not tried: a real cold-cache run, other SQLite versions, databases over a few hundred MB, concurrent users.

## What-If Laboratory

The **What-If tab** takes 1 to 10 `SELECT`s and one structured schema change, and answers three questions on a disposable copy: what does the plan reading predict, what happens when the change is applied, and how does that scale. The original database is never written; every change runs on a copy in `qv-exp-*` temp folders.

- **Changes (six, structured, not free SQL):** `create_index`, `drop_index`, `reorder_index`, `drop_column`, `change_type`, `add_constraint` (`not_null`, `unique`, `check`). Run and Compare also accept one `CREATE INDEX` string.
- **Predict:** static rules over the current plan and the SQL text (for example "the plan may switch from a full scan to an index search"). A prediction is a claim, never a time. Nothing is copied or run.
- **Run on a copy:** applies the change, runs the workload before and after, compares plans and result rows ("same result on this data", multiset match), reports the dependent objects, size change and warnings, and scores each prediction `held`, `did not hold` or `not testable`.
- **Scale:** replicates the table's rows at factors 1 to 10 (up to 6 distinct, 1 required as the baseline) and times the query at each. Capped at 2,000,000 rows or 500 MB. Timings are labelled *synthetic: rows replicated, distribution not preserved* and *a guide, not a forecast*; only measured factors are shown, nothing is extrapolated.
- **Compare:** 2 to 4 changes against the same queries, one row per query, one cell per change.
- **History and report:** each run is saved under the database's `whatif/history/` and removed with it; a self-contained HTML report (no scripts, no external links) or JSON can be downloaded.
- **DuckDB:** gets predictions and the rewrite Arena only; no schema changes are applied there.
- One heavy run at a time (HTTP 429 otherwise). Warm runs only.

### Measured on `samples/shop.db`

Reproduce: `.venv/Scripts/python examples/whatif-shop/measure.py` (starts its own server on port 8123 and a throwaway workspace). Captured output: [`examples/whatif-shop/measured.json`](examples/whatif-shop/measured.json) and the three offline reports next to it. One machine (16 CPUs, Windows, Python 3.12.4, SQLite 3.45.3), one run of the script; the numbers are a record, not a benchmark suite.

Query `select c.id, count(*) n from customers c join orders o on o.customer_id=c.id where c.country='US' group by c.id` (491 rows).

| What | Measured |
|---|---|
| Predict (`create index on orders(customer_id)`) | `scan_to_search` and `growth_class`; no milliseconds |
| Run on a copy, 7 warm runs | scan_to_search held; growth_class not testable; same result on this data; median 18.74 ms before, 2.09 ms after, verdict `after_faster` (ratio of medians 8.97; the after side's spread/median was 0.49) |
| Scale with the index (5 warm runs each) | 50,000 rows 1.34 ms; 100,000 rows 2.85 ms; 250,000 rows 7.89 ms; 500,000 rows 15.41 ms; all `stable`, no plan flip (analyze off, which is weak evidence) |
| Compare, 4 changes (5 runs) | index on `orders(customer_id)`: 20.2 to 1.9 ms; index on `orders(customer_id, total)`: 21.3 to 2.0 ms; drop column `orders.status`: plan unchanged, 13.5 to 15.2 ms; index on `customers(country)`: plan changed and the after median was 1611.6 ms against 18.9 ms before. Why that plan is slower was not investigated. |
| Offline reports (the three saved HTML files, opened in a browser and text-searched) | 0 `<script>`, 0 `src=`, 0 `http(s)://` in each; every compare cell returned the same result on this data |
| Two heavy scale requests at once | one returned 200, the other 429 |
| `samples/shop.db` SHA-256 before and after | identical |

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

Tests: `python -m pytest -q` from the repo root (359 tests with DuckDB installed; the DuckDB tests skip without it). CI (`.github/workflows/ci.yml`) has a `backend` job without DuckDB, a separate `duckdb` job with it, and a `frontend` build.

## DuckDB (optional)

DuckDB is an optional dependency, so the SQLite install works without it:

```powershell
.venv/Scripts/pip install -r backend/requirements-duckdb.txt
```

Then pick "DuckDB" as the engine for new imports and import a `.duckdb` file, a Parquet file or a CSV. The engine is stored per workspace and shown as a badge; the UI hides what an engine cannot do.

| | SQLite | DuckDB |
|---|---|---|
| Plan | `EXPLAIN QUERY PLAN` text | `EXPLAIN` JSON tree with estimated rows; **Analyze** adds actual rows, rows scanned and time per operator, run on a disposable copy |
| Diagnostics | full scans, temp b-trees, index candidates | filtered scan, estimate vs actual gap, hash build on the larger side, sort without LIMIT, cross product |
| Index experiments, index candidates | yes | no (refused, not simulated) |
| Arena | rewrites and index variants | rewrites only |
| Benchmark | inside Experiments and Arena | own tab; warm runs, median/min/max/spread and thread count |

DuckDB databases are opened through a sandbox: external file access off, extension install/load off, one SELECT or WITH statement only, a memory limit, a timeout through `interrupt`, and row and byte caps. The sandbox was tested against `ATTACH`, `COPY`, `read_csv`/`read_parquet` on arbitrary paths and `INSTALL`/`LOAD`. Import itself runs in a short-lived connection that reads only the uploaded file.

Measured once, one machine (2M rows, 2 DuckDB threads, DuckDB 2.0.1; data in `tests/fixtures/duckdb/d5_measured.json`): a benchmark of one query gave median 16.5 ms (min 8.5, max 19.1, 10 runs) and was flagged noisy, so it supports no speedup claim. In the Arena, `IN` to `EXISTS` returned the same result on this data and was slower (original 18.0 ms, rewrite 68.0 ms median; unranked); `IN` to `JOIN` was noisy and no claim is made. Warm runs only.

Browser check of the UI at 375, 768 and 1280 px: `docs/screenshots/d6-*.png`. Limits: [docs/LIMITS.md](docs/LIMITS.md).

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
| `POST /dbs/{id}/rewrites` | suggested rewrites with risks, plus the kinds that were skipped and why |
| `POST /dbs/{id}/arena` | run candidates on copies; body `sql`, `candidates`, optional `index_ddl`, `runs`, `max_rows`, `float_tol` |
| `GET /dbs/{id}/arena`, `GET`/`DELETE /dbs/{id}/arena/{run}` | arena history list, open, delete |
| `GET /dbs/{id}/arena/{run}/report?format=html\|json` | downloadable report |
| `POST /dbs/{id}/whatif/predict`, `.../run`, `.../scale`, `.../compare` | What-If: static predictions (read-only); run a change on a copy; scale; compare 2-4 changes |
| `GET /dbs/{id}/whatif`, `GET /dbs/{id}/whatif/{run}`, `GET .../{run}/report?format=html\|json` | What-If history, open, offline report |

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
- SQLite and (optionally) DuckDB. No authentication; bind to localhost. More in [docs/LIMITS.md](docs/LIMITS.md): same-result checks are empirical, benchmarks are warm-run, thresholds are untuned. What-If limits (rebuild refusals, scale caveats, untested paths) are listed there too.
- A new index can make a query much slower when the database has no statistics: measured 19 ms to 1612 ms on `samples/shop.db`, about 5 ms after `ANALYZE` (details in LIMITS.md).
- A query that spends a very long time inside one SQLite call cannot be interrupted before it returns; the 10 MB value limit covers the common cases (`zeroblob`, `printf`, `replace`), not every possible one.

## Has it been tried?

Yes, by tests and by hand, on this machine only:

- 532 backend tests pass (`python -m pytest -q`), and CI runs a backend job, a DuckDB job and a frontend build.
- The UI was checked in a browser at 375, 768 and 1280 px (`docs/screenshots/`). The What-If numbers above come from `examples/whatif-shop/measure.py`, run once.
- The sandbox was tested against `ATTACH`, `COPY`, `read_csv`/`read_parquet` on arbitrary paths and `INSTALL`/`LOAD` on DuckDB, and against hostile SQL on SQLite.

Not tried: cold-cache runs, other SQLite versions, databases over a few hundred MB, concurrent users, other operating systems, and a Predict result on DuckDB in the browser. There are no frontend tests.

## Project layout

```
backend/queryverse/   FastAPI app: ingest, engines (SQLite, DuckDB), plan, diagnose, experiment,
                      arena, rewrites, bench, predict, whatif, scale, report
frontend/src/         React + Vite UI: Diagnostics, Experiments, Arena, Benchmark, What-If
tests/                pytest suite and fixtures
samples/              make_samples.py (generates shop.db and weather.csv)
examples/whatif-shop/ measure.py, measured.json and three offline reports
docs/                 LIMITS.md and screenshots
examples/demo/         records the API responses the Pages demo replays (frontend/src/demo.ts)
```

## Docs

- [docs/LIMITS.md](docs/LIMITS.md): what the results do and do not mean.
- `examples/whatif-shop/measured.json`: the captured What-If run.

## Author

Karmanya Singh ([@Karmanya-Singh30](https://github.com/Karmanya-Singh30)). No licence file has been added yet, so by default all rights are reserved.
