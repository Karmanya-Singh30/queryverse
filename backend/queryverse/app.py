import gc, os, tempfile, threading, time
from typing import Annotated
from urllib.parse import urlsplit
from fastapi import FastAPI, Form, HTTPException, UploadFile
from pydantic import BaseModel, Field, StrictBool, StrictInt
from fastapi.responses import JSONResponse, Response
from starlette.middleware.trustedhost import TrustedHostMiddleware
from . import arena, candidates, diagnose, execsql, experiment, history, ingest, plan, plan_duckdb, predict, report, rewrites, scale, workload
from .engine import get_engine
from .workspace import Workspace

MAX_UPLOAD = 200 << 20
app = FastAPI(title="QUERYVERSE")
LOCAL_HOSTS = ["127.0.0.1", "localhost"]


@app.middleware("http")
async def local_writes_only(request, call_next):
    """No auth, so a web page the user visits must not be able to drive the API (a multipart POST needs no CORS preflight)."""
    if request.method not in ("GET", "HEAD", "OPTIONS"):
        origin = request.headers.get("origin")  # absent for curl and scripts; browsers always send it cross-site
        if origin is not None and urlsplit(origin).hostname not in LOCAL_HOSTS:
            return JSONResponse({"detail": "cross-site request refused"}, 403)
        # shortcut: a chunked body has no length and is only capped after spooling; count bytes in ASGI if that ever matters
        n = request.headers.get("content-length", "")
        if n.isdigit() and int(n) > MAX_UPLOAD + (1 << 20):  # before the multipart parser spools it to %TEMP%
            return JSONResponse({"detail": f"upload exceeds {MAX_UPLOAD >> 20} MB"}, 413)
    return await call_next(request)


app.add_middleware(TrustedHostMiddleware, allowed_hosts=LOCAL_HOSTS)  # DNS rebinding: a foreign name pointed at 127.0.0.1
ws = Workspace(os.environ.get("QV_WORKSPACE", "workspace"))
experiment.sweep_stale()  # dirs of a crashed earlier run; an in-flight experiment is younger than 1h


class Q(BaseModel):
    sql: str
    timeout: float = 5.0  # NaN/inf rejected in execsql.check_limits
    max_rows: int = 1000


class Exp(Q):
    max_rows: int = 10000  # equivalence is only checkable when nothing is truncated
    sql: str = Field(max_length=experiment.MAX_SQL)
    runs: StrictInt | None = None  # opt-in benchmark; bounds checked in bench.check_runs
    ddl: str = Field(max_length=experiment.MAX_DDL)  # one CREATE INDEX, from /candidates or user-supplied; validated in experiment.validate_ddl


class Arena(Q):
    max_rows: int = 10000
    sql: str = Field(max_length=experiment.MAX_SQL)
    candidates: list[str | dict] = Field(max_length=arena.MAX_CANDIDATES)
    index_ddl: str | None = Field(None, max_length=experiment.MAX_DDL)
    runs: StrictInt | None = None
    float_tol: float = arena.FLOAT_TOL


Sql = Annotated[str, Field(max_length=experiment.MAX_SQL)]
Queries = Annotated[list[Sql], Field(min_length=1, max_length=workload.MAX_QUERIES)]
Change = dict | Annotated[str, Field(max_length=experiment.MAX_DDL)]  # W1 spec, or (run/compare only) one CREATE INDEX string


class WPredict(BaseModel):
    queries: Queries
    change: dict


class _Lim(BaseModel):
    timeout: float = 5.0
    max_rows: int = 10000


class WRun(_Lim):
    queries: Queries
    change: Change
    runs: StrictInt | None = None


class WCompare(_Lim):
    queries: Queries
    runs: StrictInt | None = None
    changes: list[Change] = Field(min_length=2, max_length=4)


class WScale(_Lim):
    sql: str = Field(max_length=experiment.MAX_SQL)
    table: str = Field(max_length=200)
    factors: list[StrictInt] = Field([1, 2, 5, 10], max_length=10)
    change: dict | None = None
    analyze: StrictBool = False
    runs: StrictInt | None = None


class Bench(Q):
    max_rows: int = 10000
    sql: str = Field(max_length=experiment.MAX_SQL)
    runs: StrictInt = 5


def _con(id_):
    try:
        return ws.open_base(id_)
    except KeyError:
        raise HTTPException(404, "unknown database")
    except ValueError as e:  # meta.json names an engine this build does not have
        raise HTTPException(400, str(e))


def _eng(id_, cap=None) -> str:
    """Engine name of this db (never defaulted here); `cap` gates SQLite-only endpoints with a 400."""
    try:
        name = ws.engine_name(id_)
        if cap:
            get_engine(name).require(cap)
        return name
    except KeyError:
        raise HTTPException(404, "unknown database")
    except (ValueError, execsql.Rejected) as e:
        raise HTTPException(400, str(e))


@app.get("/api/dbs")
def dbs():
    return ws.list()


@app.get("/api/engines")
def engines():
    """Engines this build can use (duckdb only when its package imports) with their capabilities."""
    out = {}
    for n in ("sqlite", "duckdb"):
        try:
            out[n] = get_engine(n).capabilities
        except Exception:
            pass
    return out


@app.get("/api/dbs/{id_}/info")
def db_info(id_: str):
    n = _eng(id_)
    return {"engine": n, "capabilities": get_engine(n).capabilities}


@app.post("/api/dbs")
async def upload(file: UploadFile, engine: str = Form("sqlite")):  # uploaded copy is a temp file, deleted after import
    name = (file.filename or "").lower()
    with tempfile.TemporaryDirectory() as t:
        p = os.path.join(t, "upload")
        n = 0
        with open(p, "wb") as f:
            while chunk := await file.read(1 << 20):
                n += len(chunk)
                if n > MAX_UPLOAD:
                    raise HTTPException(413, f"upload exceeds {MAX_UPLOAD >> 20} MB")
                f.write(chunk)
        try:
            if engine not in ("sqlite", "duckdb"):
                raise HTTPException(400, f"unknown engine: {engine!r}")
            if name.endswith(".duckdb"):
                return {"id": ws.add_duckdb(p)}
            if name.endswith(".parquet"):
                return {"id": ingest.add_parquet(ws, p, "data")}
            return {"id": ingest.add_csv(ws, p, "data", engine) if name.endswith(".csv") else ws.add_sqlite(p)}
        except HTTPException:
            raise
        except Exception as e:
            raise HTTPException(400, f"import failed: {e}")


@app.get("/api/dbs/{id_}/schema")
def get_schema(id_: str):
    _eng(id_, "schema")
    return ingest.schema(_con(id_), _eng(id_))


@app.post("/api/dbs/{id_}/query")
def query(id_: str, q: Q):
    try:
        return execsql.run(_con(id_), q.sql, q.timeout, q.max_rows, engine=_eng(id_))
    except execsql.Rejected as e:
        raise HTTPException(400, str(e))


def _duck_tree(id_, q, analyze):
    """Plain EXPLAIN on the read-only base; ANALYZE (which executes) only on a disposable copy."""
    if analyze:  # copies the whole db and executes the query: same one-at-a-time slot as experiments and the arena
        _heavy_slot()
        try:
            return plan_duckdb.explain_analyze_copy(ws, id_, q.sql, q.timeout)
        finally:
            _HEAVY.release()
    return plan_duckdb.explain(_con(id_), q.sql, q.timeout)


@app.post("/api/dbs/{id_}/plan")
def get_plan(id_: str, q: Q, analyze: bool = False):
    try:
        if _eng(id_) == "duckdb":
            return _duck_tree(id_, q, analyze)
        return plan.explain(_con(id_), q.sql, timeout=q.timeout, engine=_eng(id_))
    except execsql.Rejected as e:
        raise HTTPException(400, str(e))


@app.post("/api/dbs/{id_}/diagnose")
def get_diagnose(id_: str, q: Q, analyze: bool = False):
    try:
        if _eng(id_) == "duckdb":
            return plan_duckdb.diagnose(None, q.sql, tree=_duck_tree(id_, q, analyze))
        _eng(id_, "indexes")
        return diagnose.diagnose(_con(id_), q.sql, timeout=q.timeout)
    except execsql.Rejected as e:
        raise HTTPException(400, str(e))


@app.get("/api/dbs/{id_}/indexes")
def get_indexes(id_: str):
    _eng(id_, "indexes")
    return diagnose.indexes(_con(id_))


@app.post("/api/dbs/{id_}/candidates")
def get_candidates(id_: str, q: Q):
    try:
        _eng(id_, "candidates")
        return candidates.candidates(_con(id_), q.sql, timeout=q.timeout)
    except execsql.Rejected as e:
        raise HTTPException(400, str(e))


def _hist(id_, fn, *a, sub=None, **kw):
    try:
        d = ws.base_path(id_).parent  # 404 on unknown db
    except KeyError:
        raise HTTPException(404, "unknown database")
    try:
        return fn(d / sub if sub else d, *a, **kw)
    except history.BadId as e:
        raise HTTPException(400, str(e))


_HEAVY = threading.BoundedSemaphore(1)  # one experiment or arena at a time per server: each copies the db and can run for minutes


def _heavy_slot():
    if not _HEAVY.acquire(blocking=False):
        raise HTTPException(429, "another experiment or arena run is in progress; try again when it finishes")


def _save(id_, sub, sql, out):
    try:
        return history.save(ws.base_path(id_).parent / sub if sub else ws.base_path(id_).parent, id_, sql, out)
    except KeyError:  # the db was deleted while the run was going: still return the result
        return {"saved": False, "save_error": "the database was deleted during the run"}


@app.post("/api/dbs/{id_}/experiment")
def run_experiment(id_: str, e: Exp):
    _heavy_slot()
    con = None
    try:
        en = _eng(id_, "index_experiments")
        con = _con(id_)
        out = experiment.experiment(con, e.sql, e.ddl, e.timeout, e.max_rows, e.runs, engine=en)
    except execsql.Rejected as ex:
        raise HTTPException(400, str(ex))
    finally:
        if con is not None:
            con.close()  # an open handle would block deleting the db on Windows
        _HEAVY.release()
    s = _save(id_, None, e.sql, out)
    return {**out, **{("saved" if k == "saved" else "experiment_id" if k == "id" else "save_error"): v for k, v in s.items()}}


@app.get("/api/dbs/{id_}/experiments")
def list_experiments(id_: str, limit: str = "50", offset: str = "0"):
    # raw strings: only plain digits pass, so NaN/inf/negative/2.5/true all become 400
    n = [int(v) if v.isascii() and v.isdigit() and len(v) <= 9 else None for v in (limit, offset)]
    return _hist(id_, history.list_, *n)


@app.get("/api/dbs/{id_}/experiments/{exp_id}")
def get_experiment(id_: str, exp_id: str):
    rec = _hist(id_, history.get, exp_id)
    if rec is None:
        raise HTTPException(404, "unknown experiment")
    return rec


@app.delete("/api/dbs/{id_}/experiments/{exp_id}")
def delete_experiment(id_: str, exp_id: str):
    if not _hist(id_, history.delete, exp_id):
        raise HTTPException(404, "unknown experiment")
    return {"deleted": exp_id}


@app.post("/api/dbs/{id_}/rewrites")
def get_rewrites(id_: str, q: Q):
    try:
        en = _eng(id_, "rewrites")
        return rewrites.generate(q.sql, _con(id_), q.timeout, en)
    except execsql.Rejected as e:
        raise HTTPException(400, str(e))


@app.post("/api/dbs/{id_}/benchmark")
def run_benchmark(id_: str, b: Bench):
    _heavy_slot()
    con = None
    try:
        en = _eng(id_)
        con = _con(id_)
        return {"engine": en, **experiment.benchmark(con, b.sql, b.timeout, b.max_rows, b.runs, engine=en)}
    except execsql.Rejected as ex:
        raise HTTPException(400, str(ex))
    finally:
        if con is not None:
            con.close()
        _HEAVY.release()


@app.post("/api/dbs/{id_}/arena")
def run_arena(id_: str, a: Arena):
    _heavy_slot()
    con = None
    try:
        en = _eng(id_, "rewrites")  # index candidates on an engine without index_experiments are refused inside arena()
        con = _con(id_)
        out = arena.arena(con, a.sql, a.candidates, a.index_ddl, a.timeout, a.max_rows, a.runs, a.float_tol, engine=en)
    except execsql.Rejected as ex:
        raise HTTPException(400, str(ex))
    finally:
        if con is not None:
            con.close()
        _HEAVY.release()
    s = _save(id_, "arena", a.sql, out)  # arena/history/, removed with the db
    return {**out, **{("saved" if k == "saved" else "arena_id" if k == "id" else "save_error"): v for k, v in s.items()}}


def _arena_summary(r):
    cs = r.get("candidates") or []
    return {"id": r.get("id"), "ts": r.get("ts"), "engine": r.get("engine") or "sqlite", "sql": r.get("sql"), "candidates": len(cs),
            "same_on_this_data": sum(c["comparison"]["verdict"] == "same_on_this_data" for c in cs), "same_within_float_tolerance": sum(c["comparison"]["verdict"] == "same_within_float_tolerance" for c in cs), "winner": (r.get("winner") or {}).get("label"),
            "runs": (r.get("limits") or {}).get("runs")}


@app.get("/api/dbs/{id_}/arena")
def list_arena(id_: str, limit: str = "50", offset: str = "0"):
    n = [int(v) if v.isascii() and v.isdigit() and len(v) <= 9 else None for v in (limit, offset)]
    return _hist(id_, history.list_, *n, sub="arena", summary=_arena_summary)


def _arena_rec(id_, run_id):
    rec = _hist(id_, history.get, run_id, sub="arena")
    if rec is None:
        raise HTTPException(404, "unknown arena run")
    return rec


@app.get("/api/dbs/{id_}/arena/{run_id}")
def get_arena(id_: str, run_id: str):
    return _arena_rec(id_, run_id)


@app.get("/api/dbs/{id_}/arena/{run_id}/report")
def arena_report(id_: str, run_id: str, format: str = "html"):
    if format not in ("html", "json"):
        raise HTTPException(400, "format must be html or json")
    rec = _arena_rec(id_, run_id)
    body, mt = (report.html(rec), "text/html") if format == "html" else (report.json_(rec), "application/json")
    return Response(body, media_type=mt, headers={"Content-Disposition": f'attachment; filename="queryverse-arena-{run_id}.{format}"',
                                                  "Content-Security-Policy": "default-src 'none'; style-src 'unsafe-inline'"})


@app.delete("/api/dbs/{id_}/arena/{run_id}")
def delete_arena(id_: str, run_id: str):
    if not _hist(id_, history.delete, run_id, sub="arena"):
        raise HTTPException(404, "unknown arena run")
    return {"deleted": run_id}


PLAN_FLIP_NOTE = ("plan_flip with analyze=false is weak evidence: SQLite chooses plans from stored statistics, not from table size, "
                  "so a plan that stays put without ANALYZE says little about a real table of that size.")
COMPARE_WORDING = ("'same result on this data' is a multiset match on this data only; it says nothing about other data. Totals are the "
                   "sum of per-query warm medians over the queries counted; no ranking beyond those measured medians is claimed.")


@app.post("/api/dbs/{id_}/whatif/predict")
def whatif_predict(id_: str, w: WPredict):  # read-only: nothing is copied or run, so no heavy slot and nothing is saved
    con = None
    try:
        en = _eng(id_, "whatif_predict")
        con = _con(id_)
        return predict.predict(con, w.queries, w.change, en)
    except execsql.Rejected as ex:
        raise HTTPException(400, str(ex))
    finally:
        if con is not None:
            con.close()


def _whatif_heavy(id_, cap, sql, fn):
    _heavy_slot()
    con = None
    try:
        en = _eng(id_, cap)
        con = _con(id_)
        out = fn(con, en)
    except execsql.Rejected as ex:
        raise HTTPException(400, str(ex))
    finally:
        if con is not None:
            con.close()
        _HEAVY.release()
    s = _save(id_, "whatif", sql, out)  # whatif/history/, removed with the db
    return {**out, **{("saved" if k == "saved" else "whatif_id" if k == "id" else "save_error"): v for k, v in s.items()}}


@app.post("/api/dbs/{id_}/whatif/run")
def whatif_run(id_: str, w: WRun):
    def go(con, en):
        pred = predict.predict(con, w.queries, w.change, en) if isinstance(w.change, dict) else None  # before any copy: plans of the current db
        wl = workload.run_workload(con, w.queries, w.change, w.timeout, w.max_rows, w.runs, engine=en)
        return {"kind": "run", "prediction": pred, "measured": wl, "scorecard": predict.predict_outcome(pred, wl) if pred else None,
                "scorecard_note": None if pred else "no prediction rules for a CREATE INDEX string change; send a change spec object to get a scorecard"}
    return _whatif_heavy(id_, "index_experiments" if isinstance(w.change, str) else "whatif_schema", w.queries[0], go)


@app.post("/api/dbs/{id_}/whatif/scale")
def whatif_scale(id_: str, w: WScale):
    def go(con, en):
        out = scale.run_scale(con, w.sql, w.table, w.factors, w.change, w.analyze, w.timeout, w.max_rows, w.runs, engine=en)
        return {"kind": "scale", **out, **({} if w.analyze else {"plan_flip_note": PLAN_FLIP_NOTE})}
    return _whatif_heavy(id_, "whatif_scale", w.sql, go)


@app.post("/api/dbs/{id_}/whatif/compare")
def whatif_compare(id_: str, w: WCompare):
    def go(con, en):
        deadline = time.monotonic() + arena.TOTAL_BUDGET_S  # one budget across ALL changes, not one each
        res = [workload.run_workload(con, w.queries, c, w.timeout, w.max_rows, w.runs, engine=en, deadline=deadline) for c in w.changes]
        cell = lambda q: {"state": q["state"], "result": q["result"], "plan_changed": (q["plan_diff"] or {}).get("changed"),
                          **{k: (q["bench"] or {}).get(k, {}).get("median_ms") for k in ("before", "after")}}
        return {"kind": "compare", "wording": COMPARE_WORDING, "aggregation": workload.AGGREGATION, "engine": en,
                "changes": [{"change": r["change"], "total": r["total"], "counts": r["counts"]} for r in res],
                "matrix": [{"sql": sql, "cells": [cell(r["queries"][i]) for r in res]} for i, sql in enumerate(w.queries)]}
    return _whatif_heavy(id_, "whatif_schema" if all(isinstance(c, dict) for c in w.changes) else "index_experiments", w.queries[0], go)


def _whatif_summary(r):
    cs = r.get("changes") or [(r.get("measured") or r).get("change")]
    return {"id": r.get("id"), "ts": r.get("ts"), "kind": r.get("kind"), "engine": r.get("engine") or (r.get("measured") or {}).get("engine") or "sqlite",
            "queries": len(r.get("matrix") or (r.get("measured") or {}).get("queries") or [r.get("sql")]),
            "changes": [(c or {}).get("kind") or (c or {}).get("change", {}).get("kind") for c in cs]}


@app.get("/api/dbs/{id_}/whatif")
def list_whatif(id_: str, limit: str = "50", offset: str = "0"):
    n = [int(v) if v.isascii() and v.isdigit() and len(v) <= 9 else None for v in (limit, offset)]
    return _hist(id_, history.list_, *n, sub="whatif", summary=_whatif_summary)


def _whatif_rec(id_, run_id):
    rec = _hist(id_, history.get, run_id, sub="whatif")
    if rec is None:
        raise HTTPException(404, "unknown what-if run")
    return rec


@app.get("/api/dbs/{id_}/whatif/{run_id}")
def get_whatif(id_: str, run_id: str):
    return _whatif_rec(id_, run_id)


@app.get("/api/dbs/{id_}/whatif/{run_id}/report")
def whatif_report(id_: str, run_id: str, format: str = "html"):
    if format not in ("html", "json"):
        raise HTTPException(400, "format must be html or json")
    rec = _whatif_rec(id_, run_id)
    body, mt = (report.whatif_html(rec), "text/html") if format == "html" else (report.json_(rec), "application/json")
    return Response(body, media_type=mt, headers={"Content-Disposition": f'attachment; filename="queryverse-whatif-{run_id}.{format}"',
                                                  "Content-Security-Policy": "default-src 'none'; style-src 'unsafe-inline'"})


@app.delete("/api/dbs/{id_}/whatif/{run_id}")
def delete_whatif(id_: str, run_id: str):
    if not _hist(id_, history.delete, run_id, sub="whatif"):
        raise HTTPException(404, "unknown what-if run")
    return {"deleted": run_id}


@app.delete("/api/dbs/{id_}")
def delete_db(id_: str):  # removes base.db and its history with it
    try:
        gc.collect()  # other endpoints leave handles for GC; Windows can't delete an open file
        ws.delete(id_)
    except KeyError:
        raise HTTPException(404, "unknown database")
    except OSError as e:
        raise HTTPException(409, f"database is in use: {e.strerror}")
    return {"deleted": id_}


# One-command local use: serve the built UI (frontend/dist) from the same port, after all /api routes.
_DIST = os.path.join(os.path.dirname(__file__), "..", "..", "frontend", "dist")
if os.path.isfile(os.path.join(_DIST, "index.html")):
    from fastapi.staticfiles import StaticFiles

    @app.api_route("/api/{rest:path}", methods=["GET", "POST", "PUT", "PATCH", "DELETE"], include_in_schema=False)
    def _no_such_api(rest: str):
        raise HTTPException(404, "not found")
    app.mount("/", StaticFiles(directory=_DIST, html=True), name="ui")
