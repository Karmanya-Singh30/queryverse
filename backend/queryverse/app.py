import os, tempfile
from fastapi import FastAPI, HTTPException, UploadFile
from pydantic import BaseModel
from . import execsql, ingest, plan
from .workspace import Workspace

app = FastAPI(title="QUERYVERSE")
ws = Workspace(os.environ.get("QV_WORKSPACE", "workspace"))


class Q(BaseModel):
    sql: str
    timeout: float = 5.0
    max_rows: int = 1000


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
        with open(p, "wb") as f:
            f.write(await file.read())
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
        return execsql.run(_con(id_), q.sql, min(q.timeout, 30), min(q.max_rows, 10000))
    except execsql.Rejected as e:
        raise HTTPException(400, str(e))


@app.post("/api/dbs/{id_}/plan")
def get_plan(id_: str, q: Q):
    try:
        return plan.explain(_con(id_), q.sql)
    except execsql.Rejected as e:
        raise HTTPException(400, str(e))
