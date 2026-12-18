# Limits

What QUERYVERSE does not guarantee, each stated with what was and was not tested.

- **Same result is empirical.** "Same result on this data" means both versions returned the same result *multiset* on this data (row order ignored, duplicates counted). It is never a proof of semantic equivalence and says nothing about other data. When a result is truncated by the row cap, equivalence is not claimed.
- **Benchmarks are warm-run only.** Runs happen in one process with a warm page cache, on copies of your database. Not a cold-cache or production measurement. A ratio is reported only when the before/after min..max ranges do not overlap, neither side is noisy, and the median ratio is at least 1.10. Otherwise the verdict is `noisy` or `inconclusive`. The ratio is a ratio of medians, not a confidence interval. See "Measured on this machine" in the README for real runs, including noisy ones.
- **Plans are text only.** The bundled SQLite is 3.45.3. It exposes `EXPLAIN QUERY PLAN` text; no per-operator row counts or costs (no scanstatus), so nothing in the UI is a cost estimate.
- **Thresholds are untuned.** The minimum of 5 runs per side for a verdict, the noisy cutoff (spread/median above 0.5) and the minimum effect (1.10) were chosen by judgement, not calibrated against other machines or workloads. Tests check the gating logic, not that these values are right.
- **Alternation is BAAB, not strict ABAB.** Pairs alternate order (before,after / after,before / ...) so the order observed is B A A B B A A B. This cancels first-vs-second bias but is not the strict ABAB sequence.
- **Temp dirs are swept only at startup, and only when old.** Experiments run on copies in `qv-exp-*` directories under the system temp dir and are removed in a `finally`. A crash can leave one behind; `qv-exp-*` dirs older than 1 hour are removed when the server starts. A hard kill followed by no restart leaves them. Tested: the sweep removes an old dir and keeps a new one and unrelated dirs. Not tested: a real crash.
- **History size.** Each experiment record is capped at 1 MB (larger records are not saved, and the experiment response says so) and at most 200 records are kept per database, so worst case is about 200 MB per database. Not tested at that volume.
- **Deleting a database on Windows.** Deletion removes the database folder including its history. Open handles block deletion on Windows, so handles are closed before it. Tested on Windows only; Linux CI runs the same tests but that platform's behavior with open handles is different.
- **Upload cap.** Uploads are limited to 200 MB (HTTP 413 above it). The over-cap path is tested by lowering the cap to 1 KB; a real 200 MB upload was not tested. Experiments also refuse databases over 500 MB, and an index build may add at most 256 MB to the copy.
- **Not a sandbox.** Single user, local, no authentication; bind to localhost. A query that spends a very long time inside one SQLite call cannot be interrupted before it returns. SQLite `LIKE`/`GLOB` patterns are limited to 100 characters for that reason. The API answers only to `127.0.0.1`/`localhost`. See [SECURITY-AUDIT.md](SECURITY-AUDIT.md).

## Optimisation Arena limits

- **Same result is empirical only.** "Same result on this data" compares result rows on one snapshot of one database. A rewrite can still differ on other data; the tool never proves equivalence and never uses that word for a candidate. Results over the row cap are `not_comparable`, so a wrong rewrite can pass unnoticed when both results are truncated (see the example above).
- **Nondeterministic functions.** Queries using time or random functions are flagged (`original_nondeterministic`); two runs of such a query can differ for reasons unrelated to the rewrite. The comparison does not control for this beyond the flag.
- **`NOT IN` is not null-safe.** `NOT IN` to `NOT EXISTS` is offered with a high-risk note: they differ whenever the subquery column holds NULL. If your data has no NULLs today, the comparison says "same on this data" and will be wrong once one appears.
- **Keyset pagination is flagged as possibly changing the result.** `OFFSET` to keyset changes which rows a page returns when keys are not unique or rows are inserted; it is suggested with a high-risk note, not as a drop-in rewrite.
- **Memory and time caps.** A result held in memory is capped at 32 MB per query and 128 MB per arena run (a capped result is truncated, hence not comparable). One wall-clock budget of 120 s covers copies, index build, size scan, explain and benchmarks; a run that exceeds it is aborted and its temp dirs removed.
- **One heavy run at a time.** Experiments and arena runs share one slot; a second request while one runs gets HTTP 429. This is a single-user local tool design, not a queue.
- **Warm-cache only.** Candidates are timed in one process with a warm page cache, each against the original in its own benchmark, not head to head. Ranks within 10% are shared. No cold-cache or production measurement.
- **No scanstatus; SQLite 3.45.3 only.** Plans are `EXPLAIN QUERY PLAN` text; the plan diff is a text diff of that. Results were produced and tested with the bundled SQLite 3.45.3 only; other versions can choose different plans.
- **UI states not covered by automated tests.** The Arena UI has no frontend tests (CI runs backend pytest and `npm run build`); it was checked by hand in a browser at 375, 768 and 1280 px.

## Optimisation Arena: one measured example

Run once on the generated `samples/shop.db` (2,000 customers, 50,000 orders), SQLite 3.45.3, 7 warm runs per candidate, on the author's Windows laptop. Your numbers will differ; these are warm-run medians on one machine, not a cold-cache or production measurement.

Original: `select id from orders where customer_id in (select id from customers where id between 100 and 400)` returns 7,667 rows, median 5.0 ms.

| Candidate | Result vs original | Median | Ratio | Rank |
|---|---|---|---|---|
| `EXISTS` rewrite | same on this data | 10.9 ms | 2.16x slower | none |
| `JOIN` rewrite | same on this data | 8.7 ms | 1.74x slower | none |
| same SQL + `create index on orders(customer_id)` | same on this data | 2.5 ms | 2.02x faster | 1 (+520 KB index) |
| drops the filter (a wrong rewrite) | not comparable: result hit the 10,000-row cap | n/a | n/a | none |

Read it as: on this data, this index helped and the rewrites did not. "Same on this data" is a comparison of result rows on this snapshot, not a proof that the queries always agree. The wrong rewrite was not caught as "different" because both results were truncated at the row cap, so equality was not checked; raise `max_rows` to compare large results.

Bounds: one wall-clock budget (120 s) covers copies, index build, size scan, explain and benchmarks; a result held in memory is capped at 32 MB per query and 128 MB per arena run (a capped result is reported as truncated, hence not comparable).

## What-If Laboratory limits

Measured example and how to reproduce it: README, "What-If Laboratory"; captured output in `examples/whatif-shop/`.

**Schema changes (SQLite only; DuckDB gets predictions and the Arena only)**
- **Table rebuild refuses:** tables with `CHECK` constraints, `AUTOINCREMENT`, `WITHOUT ROWID`, generated columns or named constraints (drop_column, change_type, add_constraint are blocked on them rather than rebuilt wrongly).
- **`reorder_index` refuses** partial indexes, indexes with `DESC` columns and indexes with `COLLATE`.
- **Lossy-cast count is approximate** for `REAL` and `NUMERIC` targets (`change_type` reports a count of values that would change; for these types it is an estimate, flagged `approximate`).
- **Untested sources for the sandboxed apply:** WAL-mode source databases, foreign keys with `ON DELETE` actions, and `AUTOINCREMENT` tables have no test. A fixed `VACUUM` statement runs outside the SQL authorizer; it runs on the copy only.

**Workload runs and predictions**
- Results are "same result on this data" (multiset match on one snapshot), warm runs only.
- **A new index can make a query much slower when the database has no statistics.** Measured on `samples/shop.db` (SQLite 3.45.3, query `select c.id, count(*) n from customers c join orders o on o.customer_id=c.id where c.country='US' group by c.id`, 491 result rows): a copy with no `sqlite_stat1` ran in about 10 ms (plan: `SCAN o`, `SEARCH c USING INTEGER PRIMARY KEY`). After `CREATE INDEX ... ON customers(country)` with no ANALYZE the plan became `SEARCH c USING COVERING INDEX qv_customers_country (country=?)` then `SCAN o`: the planner starts from the 491 US customers and scans all 50,000 `orders` rows for each, about 790 ms by hand and 822 ms and 1612 ms in two Compare runs (about 85 times slower both times). After `ANALYZE` the plan went back to `SCAN o` with a bloom filter and ran in about 5 ms. This is SQLite's plan choice, not a measurement artefact or a runner bug; What-If run/compare do not run ANALYZE after a change, so they show what the change does on a database in that state. Run ANALYZE in the real database before relying on an index's effect.
- **Scale:** rows are replicated, so value distributions and key uniqueness are not preserved; timings are labelled synthetic and are a guide, not a forecast. Capped at 2,000,000 rows or 500 MB per copy. `plan_flip` with `analyze` off is weak evidence (SQLite plans from stored statistics, not table size). No test covers a mid-insert timeout or the page-count cap during replication.
- **Predictions are static** (plan text plus SQL text). Rule R1 (scan to search) was checked against this host's SQLite 3.45.3 plan text only; other SQLite versions word plans differently. Rule R3 (the star claim) is "not testable" unless the workload reports columns before and after; the evidence for it is the column lists only. R4 is hedged on purpose. The scorecard shows whether a claim held on the one measured workload, not that it will hold elsewhere.
- **Busy path:** a second heavy request returns HTTP 429. The unit test only held the semaphore. The real path was exercised once through the API with two concurrent scale requests (one 200, one 429; `examples/whatif-shop/measure.py`).
- **One measured oddity, not explained:** in the shop.db Compare, an index on `customers(country)` changed the plan and the query got much slower (about 19 ms to 1612 ms). The tool reported it as measured; the cause was not investigated.
- **Flaky test not reproduced.** An earlier session saw one unidentified failure on a `-x` run. Four clean sequential full runs here all passed (532 each). Failures appeared only when two pytest runs overlapped on the same machine by mistake (among them `test_run_scorecard_save_list_get_report_delete`, `test_compare_shares_one_budget` and `test_scale.py::test_refusals`); that points to shared state between concurrent runs, not proven.
- **No frontend tests.** The What-If and Arena UIs are checked by hand in a browser; CI runs backend pytest and `npm run build`.
- **DuckDB in the What-If tab** was checked once in headless Chrome at 1280 and 375 px (`docs/screenshots/f3-duckdb-whatif-*.png`): the capability message shows, Predict is enabled once the change is filled in, and Run on a copy, Run scale and Run compare are disabled. The Predict result itself was not exercised in the browser on DuckDB; the 1280 px shot covers the top of the page only.
- Benchmarks are warm-run only; no cold-cache numbers anywhere.

## DuckDB benchmark and arena (D5)
- Benchmark (`POST /benchmark`) and the Arena run on a disposable copy, through the DuckDB sandbox and timeout. One discarded warm-up, then N timed warm runs; median/min/max, stdev and spread/median are reported with the thread count. DuckDB is multi-threaded, so run-to-run variance is expected; a speedup is claimed only under the same noise gates as SQLite.
- The DuckDB Arena is rewrite-only: index candidates and `index_ddl` are refused ("not supported on duckdb"), never simulated. Results are "same on this data", never a claim that the queries always agree. Plan diffs are not produced on DuckDB (the plan is available via `/plan`).
- Measured numbers: `tests/fixtures/duckdb/d5_measured.json` (one machine, one run; reproduce with `d5_measure.py`).

## DuckDB limits (Phase 4)
- Optional dependency (`backend/requirements-duckdb.txt`, DuckDB 2.0.1). Without it the DuckDB engine is not offered and SQLite is unaffected.
- Measured on one machine, once (16-CPU Windows box, 2 DuckDB threads). The numbers in the README are a record of one run, not a benchmark suite. Warm runs only; no cold-cache numbers.
- Benchmark results are not saved to history, and the DuckDB Arena has no plan diff.
- Sandbox: read-only single SELECT/WITH, external access and extension loading off, 512 MB memory, 2 threads, 1 GB temp cap, timeout by `interrupt`, row and byte caps (nested values counted). The introspection denylist (`duckdb_*`, `pragma_*`, `current_setting`, `getenv`, `getvariable`) is a text scan, so a string literal containing one of those names is also rejected.
- Parquet and CSV import has a row cap; a small compressed file can still expand to a lot of rows within that cap.
- Diagnostics thresholds (10k rows for a "large" scan or sort, 10x for an estimate gap) are the author's choices, not tuned. "Filtered scan reads many rows" fires on scan size, not selectivity: it also fired where the filter kept 90% of rows.
- Memory (512 MB), thread (2) and temp (1 GB) caps are per DuckDB instance. A DuckDB Arena run holds the base plus one disposable copy, so about twice the per-instance cap; a test pins that it opens exactly one copy.
- An uploaded `.duckdb` is parsed by DuckDB itself, so DuckDB's own file-parsing surface is in scope. Views over `read_text` and similar in an uploaded file fail at query time because external access is off (tested).
- The DuckDB denylist is checked on the SQL text and again on the bound plan (`EXPLAIN`), so views, macros, `pg_settings` and `query('..'||'..')` that reach `duckdb_*` functions are refused. Not covered by that check: pragma-style table functions that are not `duckdb_*`/`pragma_*` (e.g. `checkpoint`, `write_log`); not shown to leak anything, not exhaustively listed.
- DuckDB result cells are bounded inside DuckDB before Python converts them: a list over 1M elements, or text/blob/struct over 8 MB, is refused ("result cell too large"). Duplicate output column names skip this check; a list of huge strings counts as one element each. Bind-time constant folding is under the same timeout.
- `/plan?analyze=true` on DuckDB takes the same one-at-a-time slot as experiments, refuses a database over 500 MB, and copies the `.wal`. A server killed mid-request can still leave an `exp-*.db` file (no sweep).
- Parquet import runs with only the uploaded file readable, extensions off and a 1 GB temp cap; Parquet and CSV imports are refused if the stored DuckDB file exceeds 500 MB. The Parquet row cap still applies.
- `_con()` handles in `/query`, `/plan`, `/schema`, `/rewrites` are not closed explicitly; on Windows this can block deleting a database until GC. Open.
- A copy of a database with un-checkpointed WAL includes the `.wal` file, so it matches what the base shows.
- Index experiments and index candidates are refused on DuckDB.
- Open DuckDB items: duplicate output column names skip the huge-cell check; a list of huge strings counts as one cell; a server killed mid-request can leave `exp-*.db` files; the 500 MB import cap is checked after the import, not before; `_con()` handles are not closed explicitly; pragma-style table functions are not exhaustively checked against the denylist; there is no test for a very large CSV.
