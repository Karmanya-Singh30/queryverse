# Limits

What QUERYVERSE does not guarantee, each stated with what was and was not tested.

- **Equivalence is empirical.** "Equivalent" means both versions returned the same result *multiset* on this data (row order ignored, duplicates counted). It is never a proof of semantic equivalence and says nothing about other data. When a result is truncated by the row cap, equivalence is not claimed.
- **Benchmarks are warm-run only.** Runs happen in one process with a warm page cache, on copies of your database. Not a cold-cache or production measurement. A ratio is reported only when the before/after min..max ranges do not overlap, neither side is noisy, and the median ratio is at least 1.10. Otherwise the verdict is `noisy` or `inconclusive`. The ratio is a ratio of medians, not a confidence interval. See "Measured on this machine" in the README for real runs, including noisy ones.
- **Plans are text only.** The bundled SQLite is 3.45.3. It exposes `EXPLAIN QUERY PLAN` text; no per-operator row counts or costs (no scanstatus), so nothing in the UI is a cost estimate.
- **Thresholds are untuned.** The minimum of 5 runs per side for a verdict, the noisy cutoff (spread/median above 0.5) and the minimum effect (1.10) were chosen by judgement, not calibrated against other machines or workloads. Tests check the gating logic, not that these values are right.
- **Alternation is BAAB, not strict ABAB.** Pairs alternate order (before,after / after,before / ...) so the order observed is B A A B B A A B. This cancels first-vs-second bias but is not the strict ABAB sequence.
- **Temp dirs are swept only at startup, and only when old.** Experiments run on copies in `qv-exp-*` directories under the system temp dir and are removed in a `finally`. A crash can leave one behind; `qv-exp-*` dirs older than 1 hour are removed when the server starts. A hard kill followed by no restart leaves them. Tested: the sweep removes an old dir and keeps a new one and unrelated dirs. Not tested: a real crash.
- **History size.** Each experiment record is capped at 1 MB (larger records are not saved, and the experiment response says so) and at most 200 records are kept per database, so worst case is about 200 MB per database. Not tested at that volume.
- **Deleting a database on Windows.** Deletion removes the database folder including its history. Open handles block deletion on Windows, so handles are closed before it. Tested on Windows only; Linux CI runs the same tests but that platform's behavior with open handles is different.
- **Upload cap.** Uploads are limited to 200 MB (HTTP 413 above it). The over-cap path is tested by lowering the cap to 1 KB; a real 200 MB upload was not tested. Experiments also refuse databases over 500 MB, and an index build may add at most 256 MB to the copy.
- **Not a sandbox.** Single user, local, no authentication; bind to localhost. A query that spends a very long time inside one SQLite call cannot be interrupted before it returns.

## Optimisation Arena limits

- **Equivalence is empirical only.** "Same result on this data" compares result rows on one snapshot of one database. A rewrite can still differ on other data; the tool never proves equivalence and never uses that word for a candidate. Results over the row cap are `not_comparable`, so a wrong rewrite can pass unnoticed when both results are truncated (see the example above).
- **Nondeterministic functions.** Queries using time or random functions are flagged (`original_nondeterministic`); two runs of such a query can differ for reasons unrelated to the rewrite. The comparison does not control for this beyond the flag.
- **`NOT IN` is not null-safe.** `NOT IN` to `NOT EXISTS` is offered with a high-risk note: they differ whenever the subquery column holds NULL. If your data has no NULLs today, the comparison says "same on this data" and will be wrong once one appears.
- **Keyset pagination is flagged non-equivalent.** `OFFSET` to keyset changes which rows a page returns when keys are not unique or rows are inserted; it is suggested with a high-risk note, not as a drop-in rewrite.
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

Read it as: on this data, this index helped and the rewrites did not. "Same on this data" is a comparison of result rows on this snapshot, not a proof that the queries are equivalent. The wrong rewrite was not caught as "different" because both results were truncated at the row cap, so equality was not checked; raise `max_rows` to compare large results.

Bounds: one wall-clock budget (120 s) covers copies, index build, size scan, explain and benchmarks; a result held in memory is capped at 32 MB per query and 128 MB per arena run (a capped result is reported as truncated, hence not comparable).

## DuckDB benchmark and arena (D5)
- Benchmark (`POST /benchmark`) and the Arena run on a disposable copy, through the DuckDB sandbox and timeout. One discarded warm-up, then N timed warm runs; median/min/max, stdev and spread/median are reported with the thread count. DuckDB is multi-threaded, so run-to-run variance is expected; a speedup is claimed only under the same noise gates as SQLite.
- The DuckDB Arena is rewrite-only: index candidates and `index_ddl` are refused ("not supported on duckdb"), never simulated. Results are "same on this data", never "equivalent". Plan diffs are not produced on DuckDB (the plan is available via `/plan`).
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

