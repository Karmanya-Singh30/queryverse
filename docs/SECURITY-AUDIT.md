# Security audit (2026-12-18)

Audited commit `d1d6ffe`; all `file:line` references below point at that commit. Threat model: single user, local app, no authentication by design. The attackers considered are a web page the user visits while the app runs, and a database or CSV file the user was given and imports.

## Method

- Code reading of `backend/queryverse/`, `frontend/src/` and `start.py`, with a separate security-review pass.
- Probe scripts against the app in-process (FastAPI `TestClient`). Confirmed findings that were fixed have a regression test in `tests/test_security.py`.
- `npm audit` (frontend) and `pip-audit` on the frozen `.venv` package list (run from a throwaway virtualenv, nothing installed globally): no known vulnerabilities on the audit date.
- Search of the git history for key-shaped strings and committed database files: none found.

## Fixed

| Severity | Finding | Where | Fix |
|---|---|---|---|
| High | No `Host` check: a DNS-rebinding page could read and drive the API from the user's browser. Confirmed server side (foreign `Host` accepted); no real-browser exploit was run. | `app.py:11` | `TrustedHostMiddleware`, only `127.0.0.1` / `localhost`. |
| Medium | Cross-site `POST` accepted: a web page could upload a file into the workspace (multipart needs no CORS preflight). | `app.py:126` | State-changing requests with a non-local `Origin` (including `null`) get 403. Requests without `Origin` (curl, scripts) still work. |
| Medium | The 200 MB cap was checked only after the whole body had been spooled to disk. | `app.py:126-135` | Oversized `Content-Length` gets 413 before parsing. Chunked bodies: see open items. |
| Medium | The query timeout does not interrupt one long `LIKE`/`GLOB` call (8.5 s measured with a 1 s timeout). | `engine.py:77` | `LIKE`/`GLOB` patterns limited to 100 characters. This bounds the cost, it does not remove it: a 100-character pattern on a 10 MB value still takes seconds. Longer legitimate patterns are now rejected. |
| Medium | A crafted file (full-text table over an endless recursive view) hung `/schema` for ever. | `ingest.py:135` | Row counts share a 5 s deadline; a count that cannot finish is shown as `?`. The UI also handles the `null` count DuckDB already returned. |

## Open

| Severity | Item | Where | Why left |
|---|---|---|---|
| Medium | The result byte cap does not bound a single row: a 1.8 KB query, `select zeroblob(9999999), zeroblob(9999999), ...` with 100 such columns, peaked at about 2 GB of server memory (measured once). A view with 30 such columns in an uploaded file does the same on a smaller scale. SQLite's value limit is 10 MB, but a row may hold many such values. | `execsql.py:62-68`, `engine.py:47` | Needs a column or per-row budget that does not break legitimate wide tables. |
| Low | DuckDB: `query('select current_sett' \|\| 'ing(...)')` gets past the deny list and reveals the temp directory path on the host. No file read or write followed from it. | `engine_duckdb.py:12`, `:60-70` | Information leak only; a proper fix is parser-level, not a bigger regex. |
| Low | A chunked upload has no `Content-Length`, so it is still spooled to disk before the cap applies. Browsers do not send file uploads this way. | `app.py:126-135` | Needs a streaming size guard. |
| Low | Some row counts have no time limit: CSV import check, DuckDB schema, scale lab. | `ingest.py:104`, `ingest.py:125`, `scale.py:167`, `scale.py:199` | Not reproduced as a hang. |

## Probed and held

- **SQLite sandbox:** `ATTACH`, `VACUUM INTO`, `PRAGMA`, writes, stacked statements, comment tricks and `load_extension` are refused. What-If change statements could not reach the original or a file outside the workspace copy, and injection through index, check, table and type fields was refused.
- **Hostile triggers:** a trigger in an uploaded database ran only inside the What-If copy; the base file hash did not change.
- **DuckDB sandbox:** `read_csv`, `glob`, URLs, `COPY`, `ATTACH`, `SET`, `INSTALL`, `getenv` and multiple statements are refused. `COPY`/`ATTACH` have regression tests; the rest were probed by hand. A Parquet decompression bomb stops at DuckDB's memory limit.
- **Upload path:** a traversal filename is harmless (the client name is only used for its extension and label), no archives are extracted, and failed imports leave no temp files.
- **HTTP:** no CORS headers; JSON endpoints reject `text/plain` and form bodies (422); path traversal against the `frontend/dist` mount returns 404; unknown `/api/*` paths and bad ids return 404.
- **Output:** the offline report is an attachment with `Content-Security-Policy: default-src 'none'`, and user SQL and names are escaped. The React UI uses no `dangerouslySetInnerHTML`, `innerHTML` or `eval`.
- **`start.py`:** binds `127.0.0.1`, runs fixed argument lists without a shell; `QV_PORT` comes from the user's own environment.

## Not tested

- DNS rebinding and CSRF in a real browser (only the server's handling of the headers).
- Concurrency and resource exhaustion under parallel requests; DuckDB timeouts.
- Fuzzing of the SQLite, DuckDB and Parquet file parsers, and hostile CSV content beyond bad bytes.
- The second half of `report.py` was not reviewed line by line.
- A real 200 MB upload.
- Linux and macOS (the audit ran on Windows; CI runs the tests on Linux).
- Other local users or processes on the same machine: they can use the API, by design.
