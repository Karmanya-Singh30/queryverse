import gc, os, tempfile, threading
from fastapi import FastAPI, Form, HTTPException, UploadFile
from pydantic import BaseModel, Field, StrictInt
from fastapi.responses import Response
from . import arena, candidates, diagnose, execsql, experiment, history, ingest, plan, plan_duckdb, report, rewrites
from .engine import get_engine
from .workspace import Workspace

MAX_UPLOAD = 200 << 20
app = FastAPI(title="QUERYVERSE")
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
