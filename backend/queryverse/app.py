import os, tempfile
from fastapi import FastAPI, HTTPException, UploadFile
from pydantic import BaseModel, Field, StrictInt
from . import candidates, diagnose, execsql, experiment, ingest, plan
from .workspace import Workspace

MAX_UPLOAD = 200 << 20
app = FastAPI(title="QUERYVERSE")
ws = Workspace(os.environ.get("QV_WORKSPACE", "workspace"))


class Q(BaseModel):
    sql: str
    timeout: float = 5.0  # NaN/inf rejected in execsql.check_limits
    max_rows: int = 1000


class Exp(Q):
    max_rows: int = 10000  # equivalence is only checkable when nothing is truncated
    sql: str = Field(max_length=experiment.MAX_SQL)
    runs: StrictInt | None = None  # opt-in benchmark; bounds checked in bench.check_runs
    ddl: str = Field(max_length=experiment.MAX_DDL)  # one CREATE INDEX, from /candidates or user-supplied; validated in experiment.validate_ddl


def _con(id_):
    try:
        return ws.open_base(id_)
    except KeyError:
        raise HTTPException(404, "unknown database")


@app.get("/api/dbs")
def dbs():
    return ws.list()


@app.post("/api/dbs")
async def upload(file: UploadFile):  # uploaded copy is a temp file, deleted after import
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
            return {"id": ingest.add_csv(ws, p, "data") if name.endswith(".csv") else ws.add_sqlite(p)}
        except Exception as e:
            raise HTTPException(400, f"import failed: {e}")


@app.get("/api/dbs/{id_}/schema")
def get_schema(id_: str):
    return ingest.schema(_con(id_))


@app.post("/api/dbs/{id_}/query")
def query(id_: str, q: Q):
    try:
        return execsql.run(_con(id_), q.sql, q.timeout, q.max_rows)
    except execsql.Rejected as e:
        raise HTTPException(400, str(e))


@app.post("/api/dbs/{id_}/plan")
def get_plan(id_: str, q: Q):
    try:
        return plan.explain(_con(id_), q.sql, timeout=q.timeout)
    except execsql.Rejected as e:
        raise HTTPException(400, str(e))


@app.post("/api/dbs/{id_}/diagnose")
def get_diagnose(id_: str, q: Q):
    try:
        return diagnose.diagnose(_con(id_), q.sql, timeout=q.timeout)
    except execsql.Rejected as e:
        raise HTTPException(400, str(e))


@app.get("/api/dbs/{id_}/indexes")
def get_indexes(id_: str):
    return diagnose.indexes(_con(id_))


@app.post("/api/dbs/{id_}/candidates")
def get_candidates(id_: str, q: Q):
    try:
        return candidates.candidates(_con(id_), q.sql, timeout=q.timeout)
    except execsql.Rejected as e:
        raise HTTPException(400, str(e))


@app.post("/api/dbs/{id_}/experiment")
def run_experiment(id_: str, e: Exp):
    try:
        return experiment.experiment(_con(id_), e.sql, e.ddl, e.timeout, e.max_rows, e.runs)
    except execsql.Rejected as ex:
        raise HTTPException(400, str(ex))
