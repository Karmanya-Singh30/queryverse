"""Experiment history: one JSON file per completed experiment in <db dir>/history/.
File name = <time_ns, 19 digits>_<uuid4 hex>.json, so name order is time order. Ids are server-generated and
re-validated as 32 hex chars before touching the filesystem. Saving is best-effort; it never raises."""
import json, os, re, time, uuid
from pathlib import Path

MAX_RECORDS, MAX_RECORD_BYTES, MAX_PAGE = 200, 1 << 20, 200
_ID = re.compile(r"[0-9a-f]{32}")
SUMMARY = ("id", "ts", "engine", "sql", "index", "rows_before", "rows_after", "multiset_equal", "rankable", "truncated", "size", "bench_verdict")


class BadId(ValueError):
    pass


def check_id(exp_id) -> str:
    if not isinstance(exp_id, str) or not _ID.fullmatch(exp_id):
        raise BadId("malformed experiment id")
    return exp_id


def check_page(limit, offset):
    for v, lo, hi in ((limit, 1, MAX_PAGE), (offset, 0, 10**9)):
        if isinstance(v, bool) or not isinstance(v, int) or not lo <= v <= hi:
            raise BadId(f"limit must be 1..{MAX_PAGE} and offset >= 0 (integers)")
    return limit, offset


def _dir(db_dir: Path) -> Path:
    return Path(db_dir) / "history"


def _files(db_dir: Path) -> list[Path]:
    return sorted(_dir(db_dir).glob("*.json"), key=lambda p: p.name) if _dir(db_dir).is_dir() else []


def _find(db_dir: Path, exp_id: str) -> Path | None:
    check_id(exp_id)
    return next((p for p in _files(db_dir) if p.stem.endswith("_" + exp_id)), None)  # exact match on a validated id, no path built from input


def save(db_dir: Path, db_id: str, sql: str, result: dict) -> dict:
    """Returns {'saved': True, 'id': ...} or {'saved': False, 'reason': ...}."""
    tmp = None
    try:
        exp_id = uuid.uuid4().hex
        rec = {"id": exp_id, "ts": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()), "db_id": db_id, "sql": sql, **result}
        data = json.dumps(rec, allow_nan=False).encode()  # NaN/inf would not round-trip as JSON
        if len(data) > MAX_RECORD_BYTES:
            return {"saved": False, "reason": f"record exceeds {MAX_RECORD_BYTES} bytes"}
        d = _dir(db_dir)
        d.mkdir(parents=True, exist_ok=True)
        final = d / f"{time.time_ns():019d}_{exp_id}.json"
        tmp = d / f"{exp_id}.tmp"  # not *.json, so listings never see a partial file
        with open(tmp, "wb") as f:
            f.write(data)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, final)
        tmp = None
        for old in _files(db_dir)[:-MAX_RECORDS]:
            old.unlink(missing_ok=True)
        return {"saved": True, "id": exp_id}
    except Exception as e:  # best-effort: storage trouble must not fail a successful experiment
        if tmp is not None:
            try:
                tmp.unlink(missing_ok=True)
            except OSError:
                pass
        return {"saved": False, "reason": f"{type(e).__name__}: {e}"[:200]}


def _summary(rec: dict) -> dict:
    b = rec.get("bench")
    return {**{k: rec.get(k) for k in SUMMARY if k != "bench_verdict"},
            "bench_verdict": b.get("verdict") if isinstance(b, dict) else None}


def list_(db_dir: Path, limit=50, offset=0, summary=None) -> dict:
    limit, offset = check_page(limit, offset)
    files = _files(db_dir)[::-1]  # newest first
    out = []
    for p in files[offset:offset + limit]:
        try:
            out.append((summary or _summary)(json.loads(p.read_text())))
        except (OSError, ValueError):
            continue  # unreadable record: skip rather than fail the listing
    return {"total": len(files), "limit": limit, "offset": offset, "items": out}


def get(db_dir: Path, exp_id: str) -> dict | None:
    p = _find(db_dir, exp_id)
    return json.loads(p.read_text()) if p else None


def delete(db_dir: Path, exp_id: str) -> bool:
    p = _find(db_dir, exp_id)
    if not p:
        return False
    p.unlink(missing_ok=True)
    return True
