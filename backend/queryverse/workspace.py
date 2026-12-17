"""Workspace: imported DBs live as base.db copies; originals are only ever opened mode=ro."""
import re, shutil, sqlite3, uuid
from pathlib import Path


def open_ro(path) -> sqlite3.Connection:
    con = sqlite3.connect(Path(path).resolve().as_uri() + "?mode=ro", uri=True)
    con.setlimit(sqlite3.SQLITE_LIMIT_LENGTH, 10_000_000)  # zeroblob/printf/replace blowups error out instead of eating RAM
    con.setconfig(sqlite3.SQLITE_DBCONFIG_DEFENSIVE, True)
    con.execute("pragma trusted_schema=off")  # views/triggers in an untrusted file can't call unsafe functions
    return con


class Workspace:
    def __init__(self, root):
        self.root = Path(root).resolve()
        self.root.mkdir(parents=True, exist_ok=True)

    def _new(self) -> tuple[str, Path]:
        id_ = uuid.uuid4().hex[:8]
        d = self.root / id_
        d.mkdir()
        return id_, d

    def add_sqlite(self, src) -> str:
        """Copy via the backup API from a read-only handle, so src is never opened for write."""
        id_, d = self._new()
        s = open_ro(src)
        try:
            s.execute("select count(*) from sqlite_master")  # fails early if not a database
            dst = sqlite3.connect(d / "base.db")
            try:
                s.backup(dst)
            finally:
                dst.close()
        except Exception:
            shutil.rmtree(d, ignore_errors=True)
            raise
        finally:
            s.close()
        return id_

    def base_path(self, id_: str) -> Path:
        if not isinstance(id_, str) or not re.fullmatch(r"[0-9a-f]{8}", id_):  # ids are uuid4().hex[:8]; no path syntax ever reaches the filesystem
            raise KeyError(id_)
        p = (self.root / id_ / "base.db")
        if p.resolve().parent.parent != self.root or not p.exists():
            raise KeyError(id_)
        return p

    def open_base(self, id_: str) -> sqlite3.Connection:
        return open_ro(self.base_path(id_))

    def experiment_copy(self, id_: str) -> tuple[str, Path]:
        """Disposable writable copy for index/rewrite experiments."""
        base = self.base_path(id_)
        eid = uuid.uuid4().hex[:8]
        dst = base.parent / f"exp-{eid}.db"
        shutil.copyfile(base, dst)
        return eid, dst

    def delete(self, id_: str) -> None:
        shutil.rmtree(self.base_path(id_).parent)  # base_path validates id; history/ lives inside this dir

    def list(self) -> list[str]:
        return sorted(p.parent.name for p in self.root.glob("*/base.db"))
