"""Workspace: imported DBs live as base.db copies; originals are only ever opened mode=ro."""
import json, os, re, shutil, uuid
from pathlib import Path
from .engine import DEFAULT, get_engine


def open_ro(path, engine=None):
    return get_engine(engine).open_ro(path)


class Workspace:
    def __init__(self, root):
        self.root = Path(root).resolve()
        self.root.mkdir(parents=True, exist_ok=True)

    def _new(self) -> tuple[str, Path]:
        id_ = uuid.uuid4().hex[:8]
        d = self.root / id_
        d.mkdir()
        return id_, d

    def set_meta(self, d: Path, engine: str = DEFAULT) -> None:
        get_engine(engine)  # unknown engine fails before anything is recorded
        (d / "meta.json").write_text(json.dumps({"engine": engine}))

    def engine_name(self, id_: str) -> str:
        """Engine stored with the db; workspaces made before engines existed have no meta and read as sqlite."""
        try:
            return json.loads((self.base_path(id_).parent / "meta.json").read_text()).get("engine") or DEFAULT
        except (OSError, ValueError, AttributeError):
            return DEFAULT

    def add_sqlite(self, src) -> str:
        """Copy via the backup API from a read-only handle, so src is never opened for write."""
        eng = get_engine("sqlite")
        id_, d = self._new()
        s = eng.open_ro(src)
        try:
            s.execute("select count(*) from sqlite_master")  # fails early if not a database
            eng.copy(s, d / "base.db")
            self.set_meta(d, "sqlite")
        except Exception:
            shutil.rmtree(d, ignore_errors=True)
            raise
        finally:
            s.close()
        return id_

    def add_duckdb(self, src) -> str:
        """Header check, then a read-only sandboxed open; stored as base.db, the upload itself is never written."""
        eng = get_engine("duckdb")
        with open(src, "rb") as f:
            if f.read(12)[8:12] != b"DUCK":
                raise ValueError("not a DuckDB database file")
        id_, d = self._new()
        s = None
        try:
            s = eng.open_ro(src)
            s.execute("select count(*) from duckdb_tables()")
            eng.copy(s, d / "base.db")
            self.set_meta(d, "duckdb")
        except Exception:
            shutil.rmtree(d, ignore_errors=True)
            raise
        finally:
            if s: s.close()
        return id_

    def base_path(self, id_: str) -> Path:
        if not isinstance(id_, str) or not re.fullmatch(r"[0-9a-f]{8}", id_):  # ids are uuid4().hex[:8]; no path syntax ever reaches the filesystem
            raise KeyError(id_)
        p = (self.root / id_ / "base.db")
        if p.resolve().parent.parent != self.root or not p.exists():
            raise KeyError(id_)
        return p

    def open_base(self, id_: str):
        return open_ro(self.base_path(id_), self.engine_name(id_))

    def experiment_copy(self, id_: str) -> tuple[str, Path]:
        """Disposable writable copy for index/rewrite experiments."""
        base = self.base_path(id_)
        eid = uuid.uuid4().hex[:8]
        dst = base.parent / f"exp-{eid}.db"
        shutil.copyfile(base, dst)
        if os.path.exists(str(base) + ".wal"):  # un-checkpointed writes live only in the WAL
            shutil.copyfile(str(base) + ".wal", str(dst) + ".wal")
        return eid, dst

    def delete(self, id_: str) -> None:
        shutil.rmtree(self.base_path(id_).parent)  # base_path validates id; history/ lives inside this dir

    def list(self) -> list[str]:
        return sorted(p.parent.name for p in self.root.glob("*/base.db"))
