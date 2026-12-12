"""Local NVR media catalogue. All intervals are half-open UTC Unix milliseconds."""

from __future__ import annotations

import hashlib
import os
import re
import shutil
import sqlite3
import tempfile
import time
import uuid
from contextlib import closing, contextmanager
from pathlib import Path
from typing import BinaryIO


_SCHEMA = (
    """CREATE TABLE sources (
           id TEXT PRIMARY KEY, camera_id TEXT NOT NULL, name TEXT NOT NULL,
           uri TEXT NOT NULL, enabled INTEGER NOT NULL CHECK(enabled IN (0,1)),
           state TEXT NOT NULL DEFAULT 'unknown', detail TEXT NOT NULL DEFAULT '',
           updated_ms INTEGER NOT NULL DEFAULT 0)""",
    """CREATE TABLE bindings (
           station_id TEXT NOT NULL, source_id TEXT NOT NULL REFERENCES sources(id),
           start_ms INTEGER NOT NULL, end_ms INTEGER, role TEXT NOT NULL,
           PRIMARY KEY(station_id,source_id,start_ms),
           CHECK(end_ms IS NULL OR end_ms >= start_ms))""",
    """CREATE TABLE segments (
           id TEXT PRIMARY KEY, source_id TEXT NOT NULL REFERENCES sources(id),
           start_ms INTEGER NOT NULL, end_ms INTEGER NOT NULL CHECK(end_ms > start_ms),
           size INTEGER NOT NULL CHECK(size > 0), sha256 TEXT NOT NULL, suffix TEXT NOT NULL,
           tier TEXT NOT NULL CHECK(tier IN ('pending','hot','archive')),
           cleanup_pending INTEGER NOT NULL DEFAULT 0,
           UNIQUE(source_id,start_ms,end_ms))""",
    "CREATE INDEX binding_times ON bindings(station_id,start_ms,end_ms)",
    "CREATE INDEX pending_imports ON segments(id) WHERE tier='pending'",
    "CREATE INDEX pending_cleanup ON segments(id) WHERE cleanup_pending=1",
)


_SCHEMA_V2 = (
    "CREATE INDEX sources_camera ON sources(camera_id,id)",
    "CREATE INDEX bindings_source_time ON bindings(source_id,start_ms,end_ms)",
    """CREATE TABLE index_changes (
           seq INTEGER PRIMARY KEY AUTOINCREMENT, source_id TEXT NOT NULL, station_id TEXT,
           start_ms INTEGER NOT NULL, end_ms INTEGER)""",
    """CREATE TRIGGER segment_published AFTER UPDATE OF tier ON segments
       WHEN OLD.tier='pending' AND NEW.tier!='pending' BEGIN
           INSERT INTO index_changes(source_id,start_ms,end_ms)
           VALUES(NEW.source_id,NEW.start_ms,NEW.end_ms);
       END""",
    """CREATE TRIGGER visible_segment_inserted AFTER INSERT ON segments
       WHEN NEW.tier!='pending' BEGIN
           INSERT INTO index_changes(source_id,start_ms,end_ms)
           VALUES(NEW.source_id,NEW.start_ms,NEW.end_ms);
       END""",
    """CREATE TRIGGER binding_created AFTER INSERT ON bindings BEGIN
           INSERT INTO index_changes(source_id,station_id,start_ms,end_ms)
           VALUES(NEW.source_id,NEW.station_id,NEW.start_ms,NEW.end_ms);
       END""",
    """CREATE TRIGGER binding_closed AFTER UPDATE OF end_ms ON bindings
       WHEN OLD.end_ms IS NOT NEW.end_ms BEGIN
           INSERT INTO index_changes(source_id,station_id,start_ms,end_ms)
           VALUES(NEW.source_id,NEW.station_id,
                  CASE WHEN OLD.end_ms IS NULL THEN NEW.end_ms WHEN NEW.end_ms IS NULL THEN OLD.end_ms
                       ELSE min(OLD.end_ms,NEW.end_ms) END,
                  CASE WHEN OLD.end_ms IS NULL OR NEW.end_ms IS NULL THEN NULL
                       ELSE max(OLD.end_ms,NEW.end_ms) END);
       END""",
)


def _time_value(value: int) -> int:
    if type(value) is not int or not -(2**63) <= value < 2**63:
        raise ValueError("time must be an integer in UTC Unix milliseconds")
    return value


def _interval(start_ms: int, end_ms: int) -> None:
    if _time_value(start_ms) >= _time_value(end_ms):
        raise ValueError("end must be after start")


def _name(value: str, field: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"{field} cannot be empty")
    return value


def _checksum(stream: BinaryIO) -> str:
    return hashlib.file_digest(stream, "sha256").hexdigest()


def _sync_dir(directory: Path) -> None:
    # Windows does not expose directory handles through os.open.
    if os.name == "posix":
        fd = os.open(directory, os.O_RDONLY | os.O_DIRECTORY)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)


def _open_valid(path: Path, segment: dict) -> BinaryIO:
    stream = path.open("rb")
    try:
        if (
            os.fstat(stream.fileno()).st_size != segment["size"]
            or _checksum(stream) != segment["sha256"]
        ):
            raise OSError(f"media checksum mismatch: {path.name}")
        stream.seek(0)
        return stream
    except BaseException:
        stream.close()
        raise


def _copy_verified(source: Path, target: Path, segment: dict) -> None:
    try:
        with _open_valid(target, segment):
            return
    except OSError:
        # Keep an invalid existing destination untouched until a verified replacement exists.
        pass
    temp = tempfile.NamedTemporaryFile(dir=target.parent, suffix=".part", delete=False)
    staged = Path(temp.name)
    try:
        with temp, source.open("rb") as incoming:
            shutil.copyfileobj(incoming, temp, length=1024 * 1024)
            temp.flush()
            os.fsync(temp.fileno())
        with _open_valid(staged, segment):
            pass
        os.replace(staged, target)
        _sync_dir(target.parent)
    finally:
        staged.unlink(missing_ok=True)


class Catalog:
    """Independent source, timeline and storage metadata for one warehouse.

    Paths under hot/, replica/ and archive/ can reside on separately mounted
    storage. Distinct directories on one disk exercise the workflow but share
    that disk's failure domain.
    """

    def __init__(self, root: Path):
        self.root = Path(root).resolve()
        self.root.mkdir(parents=True, exist_ok=True)
        self.database = self.root / "media.sqlite3"
        for folder in ("hot", "replica", "archive"):
            (self.root / folder).mkdir(exist_ok=True)
        with self._db() as db:
            db.execute("PRAGMA journal_mode=WAL")
            db.execute("BEGIN IMMEDIATE")
            version = db.execute("PRAGMA user_version").fetchone()[0]
            if version == 0:
                for statement in _SCHEMA:
                    db.execute(statement)
                version = 1
            if version == 1:
                for statement in _SCHEMA_V2:
                    db.execute(statement)
                db.execute("PRAGMA user_version=2")
                version = 2
            if version != 2:
                raise ValueError(f"unsupported media catalogue version: {version}")
        self.reconcile()

    @contextmanager
    def _db(self, *, write: bool = False):
        with closing(
            sqlite3.connect(self.database, timeout=15, isolation_level=None)
        ) as db:
            db.row_factory = sqlite3.Row
            db.execute("PRAGMA foreign_keys=ON")
            with db:
                if write:
                    db.execute("BEGIN IMMEDIATE")
                yield db

    def put_source(
        self,
        source_id: str,
        name: str,
        uri: str,
        enabled: bool = True,
        camera_id: str | None = None,
    ) -> None:
        for field, value in (("source_id", source_id), ("name", name), ("uri", uri)):
            _name(value, field)
        if camera_id is not None:
            _name(camera_id, "camera_id")
        with self._db(write=True) as db:
            current = db.execute(
                "SELECT * FROM sources WHERE id=?", (source_id,)
            ).fetchone()
            if current is None:
                db.execute(
                    "INSERT INTO sources(id,camera_id,name,uri,enabled) VALUES(?,?,?,?,?)",
                    (source_id, camera_id or source_id, name, uri, int(enabled)),
                )
                return
            if camera_id is not None and current["camera_id"] != camera_id:
                raise ValueError(
                    "changing the physical camera requires a new source ID"
                )
            changed = current["uri"] != uri or current["enabled"] != int(enabled)
            db.execute(
                "UPDATE sources SET name=?,uri=?,enabled=? WHERE id=?",
                (name, uri, int(enabled), source_id),
            )
            if changed:
                db.execute(
                    "UPDATE sources SET state='unknown', detail='', updated_ms=0 WHERE id=?",
                    (source_id,),
                )

    def sources(self) -> list[dict]:
        with self._db() as db:
            return [
                dict(row) | {"enabled": bool(row["enabled"])}
                for row in db.execute("SELECT * FROM sources ORDER BY id")
            ]

    def set_health(self, source_id: str, state: str, detail: str = "") -> None:
        if state not in ("recording", "offline", "unknown"):
            raise ValueError("unrecognised source state")
        with self._db(write=True) as db:
            changed = db.execute(
                "UPDATE sources SET state=?,detail=?,updated_ms=? WHERE id=?",
                (state, detail, time.time_ns() // 1_000_000, source_id),
            ).rowcount
            if not changed:
                raise KeyError(source_id)

    def bind(
        self,
        station_id: str,
        source_id: str,
        start_ms: int,
        end_ms: int | None = None,
        *,
        role: str = "primary",
    ) -> None:
        _name(station_id, "station_id")
        _time_value(start_ms)
        if end_ms is not None:
            _interval(start_ms, end_ms)
        if role not in ("primary", "auxiliary"):
            raise ValueError("role must be primary or auxiliary")
        key = (station_id, source_id, start_ms)
        with self._db(write=True) as db:
            if not db.execute(
                "SELECT 1 FROM sources WHERE id=?", (source_id,)
            ).fetchone():
                raise KeyError(source_id)
            current = db.execute(
                "SELECT end_ms,role FROM bindings WHERE station_id=? AND source_id=? AND start_ms=?",
                key,
            ).fetchone()
            if current:
                if role != current["role"]:
                    raise ValueError("a historical binding's role is immutable")
                if end_ms is None or current["end_ms"] == end_ms:
                    return  # Retrying the original open binding cannot reopen a closed interval.
                if current["end_ms"] is not None:
                    raise ValueError("closed binding cannot be overwritten")
                db.execute(
                    "UPDATE bindings SET end_ms=? WHERE station_id=? AND source_id=? AND start_ms=?",
                    (end_ms, *key),
                )
                return
            overlap = db.execute(
                """SELECT 1 FROM bindings WHERE station_id=? AND source_id=?
                   AND (end_ms IS NULL OR (end_ms > ? AND end_ms > start_ms))
                   AND (? IS NULL OR start_ms < ?) LIMIT 1""",
                (*key, end_ms, end_ms),
            ).fetchone()
            if overlap:
                raise ValueError(
                    "binding overlaps an existing interval for this source and station"
                )
            db.execute(
                "INSERT INTO bindings(station_id,source_id,start_ms,end_ms,role) VALUES(?,?,?,?,?)",
                (*key, end_ms, role),
            )

    def unbind(self, station_id: str, source_id: str, at_ms: int) -> None:
        _time_value(at_ms)
        with self._db(write=True) as db:
            db.execute(
                """UPDATE bindings SET end_ms=? WHERE station_id=? AND source_id=?
                          AND start_ms <= ? AND (end_ms IS NULL OR end_ms > ?)""",
                (at_ms, station_id, source_id, at_ms, at_ms),
            )

    def bindings(self, station_id: str, start_ms: int, end_ms: int) -> list[dict]:
        _interval(start_ms, end_ms)
        with self._db() as db:
            return [
                dict(row)
                for row in db.execute(
                    """SELECT b.*,s.camera_id FROM bindings b JOIN sources s ON s.id=b.source_id
                   WHERE b.station_id=? AND b.start_ms < ?
                     AND (b.end_ms IS NULL OR (b.end_ms > ? AND b.end_ms > b.start_ms))
                   ORDER BY b.start_ms,b.source_id""",
                    (station_id, end_ms, start_ms),
                )
            ]

    def _location(self, segment: dict, tier: str) -> Path:
        return self.root / tier / (segment["id"] + segment["suffix"])

    def camera_stations(self, source_id: str, start_ms: int, end_ms: int) -> set[str]:
        """Stations sharing a physical camera's view during a requested interval."""
        _interval(start_ms, end_ms)
        with self._db() as db:
            rows = db.execute(
                """SELECT DISTINCT b.station_id FROM bindings b
                   JOIN sources s ON s.id=b.source_id
                   WHERE s.camera_id=(SELECT camera_id FROM sources WHERE id=?)
                     AND b.start_ms < ?
                     AND (b.end_ms IS NULL OR (b.end_ms > ? AND b.end_ms > b.start_ms))""",
                (source_id, end_ms, start_ms),
            )
            return {row[0] for row in rows}

    def _install_copies(self, segment: dict, source: Path, tier: str) -> None:
        target = self._location(segment, tier)
        replica = self._location(segment, "replica")
        if target.parent.samefile(replica.parent):
            raise OSError("primary and replica storage refer to the same directory")
        _copy_verified(source, target, segment)
        _copy_verified(target, replica, segment)
        if target.samefile(replica):
            raise OSError("primary and replica refer to the same physical file")

    def _publish(self, segment: dict, source: Path) -> None:
        self._install_copies(segment, source, "hot")
        with self._db(write=True) as db:
            db.execute(
                "UPDATE segments SET tier='hot' WHERE id=? AND tier='pending'",
                (segment["id"],),
            )
            archived = (
                db.execute(
                    "SELECT tier FROM segments WHERE id=?", (segment["id"],)
                ).fetchone()[0]
                == "archive"
            )
            if archived:
                db.execute(
                    "UPDATE segments SET cleanup_pending=1 WHERE id=?", (segment["id"],)
                )
        if archived:
            # Another caller finished and archived this import while our copy was in flight.
            self.archive(segment["id"])

    def add_segment(
        self, source_id: str, start_ms: int, end_ms: int, path: Path
    ) -> str:
        """Import an already closed file. Identical retries return the same ID."""
        _interval(start_ms, end_ms)
        original = Path(path)
        with original.open("rb") as stream:
            size = os.fstat(stream.fileno()).st_size
            if size == 0:
                raise ValueError("an empty file cannot be registered as a recording")
            digest = _checksum(stream)
        suffix = original.suffix.lower()
        if not re.fullmatch(r"\.[a-z0-9]{1,12}", suffix):
            suffix = ".bin"
        with self._db(write=True) as db:
            if not db.execute(
                "SELECT 1 FROM sources WHERE id=?", (source_id,)
            ).fetchone():
                raise KeyError(source_id)
            row = db.execute(
                "SELECT * FROM segments WHERE source_id=? AND start_ms=? AND end_ms=?",
                (source_id, start_ms, end_ms),
            ).fetchone()
            if row:
                segment = dict(row)
                if (segment["sha256"], segment["size"]) != (digest, size):
                    raise ValueError(
                        "the same source interval already has different contents"
                    )
            else:
                segment_id = uuid.uuid4().hex
                db.execute(
                    """INSERT INTO segments(id,source_id,start_ms,end_ms,size,sha256,suffix,tier)
                              VALUES(?,?,?,?,?,?,?,'pending')""",
                    (segment_id, source_id, start_ms, end_ms, size, digest, suffix),
                )
                segment = {
                    "id": segment_id,
                    "sha256": digest,
                    "size": size,
                    "suffix": suffix,
                }
        # Large copies never hold the catalogue write lock.
        if segment.get("tier") == "archive":
            self._install_copies(segment, original, "archive")
        else:
            self._publish(segment, original)
        return segment["id"]

    def segment(self, segment_id: str) -> dict:
        with self._db() as db:
            row = db.execute(
                """SELECT g.*,s.camera_id FROM segments g JOIN sources s ON s.id=g.source_id
                                WHERE g.id=? AND g.tier!='pending'""",
                (segment_id,),
            ).fetchone()
            if row is None:
                raise KeyError(segment_id)
            return dict(row)

    def history(self, station_id: str, start_ms: int, end_ms: int) -> list[dict]:
        """Only return coverage intersecting the requested station's binding at recording time."""
        _interval(start_ms, end_ms)
        with self._db() as db:
            return [
                dict(row)
                for row in db.execute(
                    """SELECT g.id,g.source_id,s.camera_id,b.role,g.start_ms,g.end_ms,g.size,g.sha256,
                          g.suffix,g.tier, max(g.start_ms,b.start_ms,:begin) AS from_ms,
                          min(g.end_ms,coalesce(b.end_ms,:end),:end) AS to_ms
                   FROM bindings b JOIN sources s ON s.id=b.source_id
                   JOIN segments g ON g.source_id=b.source_id
                   WHERE b.station_id=:station AND b.start_ms < :end
                     AND (b.end_ms IS NULL OR b.end_ms > :begin)
                     AND g.start_ms < :end AND g.end_ms > :begin AND g.tier!='pending'
                     AND from_ms < to_ms ORDER BY from_ms,g.source_id,g.id""",
                    {"station": station_id, "begin": start_ms, "end": end_ms},
                )
            ]

    def rebuild_indexes(self) -> None:
        """Rebuild SQLite's lookup indexes from stored segments and bindings."""
        with self._db(write=True) as db:
            db.execute("REINDEX")

    def open_segment(self, segment_id: str) -> BinaryIO:
        """Open a verified file handle. The caller owns the handle."""
        segment = self.segment(segment_id)
        tiers = [segment["tier"], "replica"]
        if segment["tier"] == "archive" and segment["cleanup_pending"]:
            tiers.append(
                "hot"
            )  # An interrupted archive may still have its verified original.
        for tier in tiers:
            try:
                return _open_valid(self._location(segment, tier), segment)
            except OSError as exc:
                last_error = exc
        raise OSError(f"no verified copy of segment {segment_id}") from last_error

    def resolve(self, segment_id: str) -> Path:
        with self.open_segment(segment_id) as stream:
            return Path(stream.name)

    def _clean_hot(self, segment: dict) -> None:
        hot = self._location(segment, "hot")
        archive = self._location(segment, "archive")
        if hot.parent.samefile(archive.parent):
            raise OSError("archive and hot storage refer to the same directory")
        if hot.exists():
            hot.unlink(missing_ok=True)
            _sync_dir(hot.parent)
        with self._db(write=True) as db:
            db.execute(
                "UPDATE segments SET cleanup_pending=0 WHERE id=? AND tier='archive'",
                (segment["id"],),
            )

    def archive(self, segment_id: str) -> dict:
        segment = self.segment(segment_id)
        if (self.root / "archive").samefile(self.root / "hot"):
            raise OSError("archive and hot storage refer to the same directory")
        source = self.resolve(segment_id)
        self._install_copies(segment, source, "archive")
        with self._db(write=True) as db:
            db.execute(
                "UPDATE segments SET tier='archive',cleanup_pending=1 WHERE id=?",
                (segment_id,),
            )
        # A crash after the switch leaves a usable archive and a recoverable cleanup intent.
        self._clean_hot(segment)
        return self.segment(segment_id)

    def reconcile(self) -> None:
        """Finish interrupted imports and archive cleanups from surviving verified copies."""
        with self._db() as db:
            pending = [
                dict(row)
                for row in db.execute("SELECT * FROM segments WHERE tier='pending'")
            ]
            cleanups = [
                dict(row)
                for row in db.execute("SELECT * FROM segments WHERE cleanup_pending=1")
            ]
        for segment in pending:
            for tier in ("hot", "replica"):
                candidate = self._location(segment, tier)
                try:
                    with _open_valid(candidate, segment):
                        pass
                    self._publish(segment, candidate)
                    break
                except OSError:
                    continue
        for segment in cleanups:
            try:
                # Revalidate both copies before discarding a remaining hot file.
                self.archive(segment["id"])
            except OSError:
                continue
