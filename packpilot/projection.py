"""Disposable job-to-recording references, rebuilt from the two authoritative databases."""

from contextlib import closing, contextmanager
from pathlib import Path
import os
import re
import sqlite3
import tempfile
import uuid


# A late segment only affects stations bound to its source during that segment.
# Binding closures carry the removed interval even after the old match disappears.
_AFFECTED = """
    EXISTS (
        SELECT 1 FROM media.index_changes c
        JOIN management.job_legs l ON l.job_id=idx.job_id
        WHERE c.seq > idx.projected_seq AND c.seq > :consumed AND c.seq <= :high
          AND c.start_ms < l.end_ms AND (c.end_ms IS NULL OR c.end_ms > l.start_ms)
          AND (c.station_id=l.station_id OR
               (c.station_id IS NULL AND EXISTS (
                   SELECT 1 FROM media.bindings b
                   WHERE b.station_id=l.station_id AND b.source_id=c.source_id
                     AND max(l.start_ms,b.start_ms,c.start_ms) <
                         min(l.end_ms,coalesce(b.end_ms,l.end_ms),c.end_ms)
               )))
    )
"""

_AFFECTED_JOBS = """
    WITH changes AS (
        SELECT seq,station_id,start_ms,end_ms FROM media.index_changes
        WHERE seq>:consumed AND seq<=:high AND station_id IS NOT NULL
        UNION ALL
        SELECT c.seq,b.station_id,max(b.start_ms,c.start_ms) AS begin,
               min(coalesce(b.end_ms,c.end_ms),c.end_ms) AS finish
        FROM media.index_changes c JOIN media.bindings b ON c.source_id=b.source_id
        WHERE c.seq>:consumed AND c.seq<=:high AND c.station_id IS NULL
          AND b.start_ms<c.end_ms AND (b.end_ms IS NULL OR b.end_ms>c.start_ms)
          AND begin < finish
    )
    SELECT DISTINCT l.job_id FROM changes c
    JOIN management.job_legs l ON l.station_id=c.station_id AND l.end_ms>c.start_ms
                              AND (c.end_ms IS NULL OR l.start_ms<c.end_ms)
    JOIN main.indexed_jobs idx ON idx.job_id=l.job_id AND idx.projected_seq<c.seq
    WHERE l.job_id>:after ORDER BY l.job_id LIMIT :n
"""

_REFS = """
    INSERT INTO main.refs(job_id,station_id,segment_id,role,from_ms,to_ms)
    SELECT l.job_id,l.station_id,g.id,b.role,
           max(g.start_ms,b.start_ms,l.start_ms) AS begin,
           min(g.end_ms,coalesce(b.end_ms,l.end_ms),l.end_ms) AS finish
    FROM management.job_legs l
    JOIN media.bindings b ON b.station_id=l.station_id AND b.start_ms < l.end_ms
                          AND (b.end_ms IS NULL OR b.end_ms > l.start_ms)
    JOIN media.segments g ON g.source_id=b.source_id AND g.start_ms < l.end_ms
                          AND g.end_ms > l.start_ms AND g.tier!='pending'
    WHERE l.job_id=? AND begin < finish
"""


class _InvalidPointer(ValueError):
    pass


def _corrupt(error):
    return getattr(error, "sqlite_errorcode", 0) & 0xFF in (
        sqlite3.SQLITE_CORRUPT,
        sqlite3.SQLITE_NOTADB,
    )


def _damaged(path):
    if not path.is_file():
        return True
    try:
        with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True)) as db:
            tables = {
                r[0]
                for r in db.execute("SELECT name FROM sqlite_schema WHERE type='table'")
            }
            if not {"refs", "index_state", "indexed_jobs"}.issubset(tables):
                return True
            if not db.execute("SELECT 1 FROM index_state WHERE id=1").fetchone():
                return True
            return db.execute("PRAGMA quick_check(1)").fetchone()[0] != "ok"
    except sqlite3.DatabaseError as exc:
        if _corrupt(exc):
            return True
        raise


class Projection:
    def __init__(self, root):
        self.root = Path(root).resolve()
        self.root.mkdir(exist_ok=True, parents=True)
        self._failed = None
        try:
            path = self.database
        except _InvalidPointer:
            return
        try:
            self._initialize(path)
        except sqlite3.DatabaseError as exc:
            if not _corrupt(exc):
                raise
            self._failed = path

    @property
    def database(self):
        try:
            name = (
                (self.root / "projection.current").read_text(encoding="ascii").strip()
            )
        except FileNotFoundError:
            return self.root / "projection.sqlite3"
        except UnicodeError as exc:
            raise _InvalidPointer("projection generation marker is invalid") from exc
        if not re.fullmatch(r"projection-[0-9a-f]{32}\.sqlite3", name):
            raise _InvalidPointer("projection generation marker is invalid")
        return self.root / name

    @staticmethod
    def _initialize(path):
        with closing(sqlite3.connect(path, timeout=15, isolation_level=None)) as db, db:
            db.execute("PRAGMA journal_mode=WAL")
            db.execute("BEGIN IMMEDIATE")
            version = db.execute("PRAGMA user_version").fetchone()[0]
            if version == 0:
                db.execute("""CREATE TABLE index_state (
                    id INTEGER PRIMARY KEY CHECK(id=1), consumed INTEGER NOT NULL,
                    batch_end INTEGER NOT NULL, after_job TEXT NOT NULL)""")
                db.execute("INSERT INTO index_state VALUES (1,0,0,'')")
                db.execute("""CREATE TABLE indexed_jobs (
                    job_id TEXT PRIMARY KEY, projected_seq INTEGER NOT NULL)""")
                db.execute("""CREATE TABLE refs (
                    job_id TEXT NOT NULL, station_id TEXT NOT NULL, segment_id TEXT NOT NULL,
                    role TEXT NOT NULL, from_ms INTEGER NOT NULL, to_ms INTEGER NOT NULL,
                    PRIMARY KEY(job_id,station_id,segment_id,from_ms,to_ms))""")
                version = 1
            if version == 1:
                db.execute(
                    "ALTER TABLE index_state ADD COLUMN last_job_rowid INTEGER NOT NULL DEFAULT 0"
                )
                db.execute(
                    "ALTER TABLE index_state ADD COLUMN last_event INTEGER NOT NULL DEFAULT 0"
                )
                db.execute("PRAGMA user_version=2")
                version = 2
            if version != 2:
                raise ValueError(f"unsupported projection database version: {version}")

    @contextmanager
    def _snapshot(self, catalog, path, *, write=False):
        if self.root != catalog.root:
            raise ValueError(
                "projection and catalogue must belong to the same data directory"
            )
        with (
            closing(
                sqlite3.connect(
                    path.as_uri() + "?mode=rw",
                    timeout=15,
                    isolation_level=None,
                    uri=True,
                )
            ) as db,
            db,
        ):
            db.row_factory = sqlite3.Row
            for name, path in (
                ("management", self.root / "management.sqlite3"),
                ("media", catalog.database),
            ):
                db.execute(
                    f"ATTACH DATABASE ? AS {name}", (path.as_uri() + "?mode=ro",)
                )
            db.execute("BEGIN")
            if write:
                # Reserve the projection writer before either authoritative snapshot is opened.
                # BEGIN IMMEDIATE would also try to lock the read-only attached databases.
                db.execute("UPDATE main.index_state SET consumed=consumed WHERE id=1")
            yield db

    def _access(self, catalog, action, arg, *, write, unavailable):
        try:
            path = self.database
        except _InvalidPointer:
            return unavailable
        if self._failed == path:
            return unavailable
        try:
            with self._snapshot(catalog, path, write=write) as db:
                return action(db, arg)
        except sqlite3.DatabaseError as exc:
            # A failure in an attached authority must not be misdiagnosed as
            # projection corruption. Only isolate the independently verified file.
            if path.exists():
                code = getattr(exc, "sqlite_errorcode", 0) & 0xFF
                if not (_corrupt(exc) or code == sqlite3.SQLITE_ERROR) or not _damaged(
                    path
                ):
                    raise
            self._failed = path
            return unavailable

    @staticmethod
    def _index_job(db, job_id, high):
        db.execute("DELETE FROM main.refs WHERE job_id=?", (job_id,))
        db.execute(_REFS, (job_id,))
        db.execute(
            """INSERT INTO main.indexed_jobs VALUES(?,?)
                      ON CONFLICT(job_id) DO UPDATE SET projected_seq=excluded.projected_seq""",
            (job_id, high),
        )

    def sync(self, catalog, limit=64):
        """Catch up a bounded number of changes and jobs. True means this snapshot is current."""
        if type(limit) is not int or not 1 <= limit <= 1000:
            raise ValueError("projection batch size must be between 1 and 1000")
        return self._access(catalog, self._sync, limit, write=True, unavailable=False)

    def _sync(self, db, limit):
        high = db.execute(
            "SELECT coalesce(max(seq),0) FROM media.index_changes"
        ).fetchone()[0]
        consumed, batch_end, after, last_rowid, last_event = db.execute(
            "SELECT consumed,batch_end,after_job,last_job_rowid,last_event FROM index_state WHERE id=1"
        ).fetchone()
        if not batch_end:
            batch_end = db.execute(
                """SELECT coalesce(max(seq),0) FROM (
                SELECT seq FROM media.index_changes WHERE seq>? ORDER BY seq LIMIT ?)""",
                (consumed, limit),
            ).fetchone()[0]
        if batch_end:
            jobs = db.execute(
                _AFFECTED_JOBS,
                {
                    "consumed": consumed,
                    "high": batch_end,
                    "after": after,
                    "n": limit + 1,
                },
            ).fetchall()
            for row in jobs[:limit]:
                self._index_job(db, row[0], high)
            if len(jobs) > limit:
                db.execute(
                    "UPDATE index_state SET batch_end=?,after_job=? WHERE id=1",
                    (batch_end, jobs[limit - 1][0]),
                )
            else:
                consumed = batch_end
                db.execute(
                    "UPDATE index_state SET consumed=?,batch_end=0,after_job='' WHERE id=1",
                    (consumed,),
                )

        # A one-pass rowid scan handles old jobs without events. Finish events
        # also capture a job that was active when that pass first saw its row.
        fresh = db.execute(
            """SELECT rowid,id,end_ms FROM management.jobs WHERE rowid>?
                              ORDER BY rowid LIMIT ?""",
            (last_rowid, limit + 1),
        ).fetchall()
        events = db.execute(
            """SELECT seq,job_id,kind FROM management.job_events WHERE seq>?
                               ORDER BY seq LIMIT ?""",
            (last_event, limit + 1),
        ).fetchall()
        ids = {r["id"] for r in fresh[:limit] if r["end_ms"] is not None}
        ids.update(r["job_id"] for r in events[:limit] if r["kind"] == "finished")
        for jid in ids:
            if not db.execute(
                "SELECT 1 FROM indexed_jobs WHERE job_id=?", (jid,)
            ).fetchone():
                self._index_job(db, jid, high)
        db.execute(
            "UPDATE index_state SET last_job_rowid=?,last_event=? WHERE id=1",
            (
                fresh[min(limit, len(fresh)) - 1][0] if fresh else last_rowid,
                events[min(limit, len(events)) - 1][0] if events else last_event,
            ),
        )
        return consumed == high and max(len(fresh), len(events)) <= limit

    def rebuild(self, catalog):
        """Replace all references atomically using one read snapshot of each authority."""
        # All repair writers coordinate here. Ordinary readers and writers finish
        # on their original inode; no active SQLite database or WAL is moved.
        with closing(
            sqlite3.connect(self.root / "projection-repair.lock", timeout=30)
        ) as gate:
            gate.execute("BEGIN IMMEDIATE")
            try:
                path = self.database
            except _InvalidPointer:
                path = None
            if path is not None and not _damaged(path):
                self._rebuild(catalog, path)
                self._failed = None
                return
            path = self.root / f"projection-{uuid.uuid4().hex}.sqlite3"
            self._initialize(path)
            self._rebuild(catalog, path)
            with tempfile.NamedTemporaryFile(
                dir=self.root, prefix=".projection-", delete=False
            ) as marker:
                marker.write((path.name + "\n").encode("ascii"))
                marker.flush()
                os.fsync(marker.fileno())
            try:
                os.replace(marker.name, self.root / "projection.current")
            finally:
                Path(marker.name).unlink(missing_ok=True)
            if os.name == "posix":
                directory = os.open(self.root, os.O_RDONLY | os.O_DIRECTORY)
                try:
                    os.fsync(directory)
                finally:
                    os.close(directory)
            self._failed = None

    def _rebuild(self, catalog, path):
        with self._snapshot(catalog, path, write=True) as db:
            high = db.execute(
                "SELECT coalesce(max(seq),0) FROM media.index_changes"
            ).fetchone()[0]
            db.execute("DELETE FROM refs")
            db.execute("DELETE FROM indexed_jobs")
            for row in db.execute(
                "SELECT id FROM management.jobs WHERE end_ms IS NOT NULL"
            ):
                self._index_job(db, row[0], high)
            db.execute(
                """UPDATE index_state SET consumed=?,batch_end=0,after_job='',
                          last_job_rowid=(SELECT coalesce(max(rowid),0) FROM management.jobs),
                          last_event=(SELECT coalesce(max(seq),0) FROM management.job_events) WHERE id=1""",
                (high,),
            )

    def rows_for_job(self, job_id, catalog):
        """Return neutral references; None means pending or active. Authorize every media read."""
        return self._access(catalog, self._rows, job_id, write=False, unavailable=None)

    @staticmethod
    def _rows(db, job_id):
        high = db.execute(
            "SELECT coalesce(max(seq),0) FROM media.index_changes"
        ).fetchone()[0]
        consumed = db.execute("SELECT consumed FROM index_state WHERE id=1").fetchone()[
            0
        ]
        indexed = db.execute(
            f"""SELECT idx.job_id FROM indexed_jobs idx
            JOIN management.jobs j ON j.id=idx.job_id AND j.end_ms IS NOT NULL
            WHERE idx.job_id=:jid AND (idx.projected_seq>=:high OR NOT {_AFFECTED})""",
            {"jid": job_id, "consumed": consumed, "high": high},
        ).fetchone()
        if indexed is None:
            return None
        return [
            dict(row)
            for row in db.execute(
                """
            SELECT r.station_id,g.id,g.source_id,s.camera_id,r.role,g.start_ms,g.end_ms,g.size,
                   g.sha256,g.suffix,g.tier,r.from_ms,r.to_ms
            FROM main.refs r JOIN media.segments g ON g.id=r.segment_id AND g.tier!='pending'
            JOIN media.sources s ON s.id=g.source_id WHERE r.job_id=?
            ORDER BY r.from_ms,g.source_id,g.id""",
                (job_id,),
            )
        ]
