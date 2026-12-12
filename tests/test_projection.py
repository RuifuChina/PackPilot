import sqlite3
import tempfile
import unittest
from contextlib import closing
from pathlib import Path

from packpilot.catalog import Catalog, _SCHEMA
from packpilot.management import Management
from packpilot.projection import Projection


class ProjectionTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.mgmt = Management(self.root)
        self.catalog = Catalog(self.root)
        self.catalog.put_source("cam", "Near", "demo://cam")
        self.catalog.put_source("aux", "Wide", "demo://aux")
        self.projection = Projection(self.root)
        self.media = self.root / "sample.mp4"
        self.media.write_bytes(b"fixture")
        with self.mgmt.connection(True) as db:
            db.execute("INSERT INTO users VALUES ('packer','operator',X'00',X'00',1)")
            db.executemany(
                """INSERT INTO stations(id,name,stopped,unknown,during)
                VALUES(?,?,'pause','allow','pause')""",
                [(s, s) for s in ("a", "b")],
            )

    def job(self, jid, legs):
        end = legs[-1][2]
        with self.mgmt.connection(True) as db:
            db.execute(
                """INSERT INTO jobs VALUES(?,?,?,?,?,?,?,?)""",
                (
                    jid,
                    "BOX",
                    legs[-1][0],
                    legs[0][1],
                    end,
                    "active" if end is None else "finished",
                    "recording",
                    "packer",
                ),
            )
            db.executemany(
                "INSERT INTO job_legs VALUES(?,?,?,?)", [(jid, *leg) for leg in legs]
            )

    def sync(self, limit=1):
        for _ in range(100):
            if self.projection.sync(self.catalog, limit=limit):
                return
        self.fail("projection did not converge")

    def rows(self, jid):
        return self.projection.rows_for_job(jid, self.catalog)

    def test_transfer_late_recording_binding_correction_and_live_archive(self):
        self.job("j", [("a", 100, 200), ("b", 200, 300)])
        self.catalog.bind("a", "cam", 0)
        self.catalog.bind("b", "aux", 0, role="auxiliary")
        self.assertIsNone(self.rows("j"))
        self.sync()
        self.assertEqual(self.rows("j"), [])
        clip = self.catalog.add_segment("cam", 80, 360, self.media)
        self.catalog.add_segment("aux", 150, 350, self.media)
        self.assertIsNone(self.rows("j"))
        self.projection = Projection(self.root)
        self.sync()
        self.assertEqual(
            self.rows("j"),
            [
                dict(**self.catalog.history("a", 100, 200)[0], station_id="a"),
                dict(**self.catalog.history("b", 200, 300)[0], station_id="b"),
            ],
        )
        self.catalog.archive(clip)
        self.assertEqual(self.rows("j")[0]["tier"], "archive")
        self.assertTrue(self.catalog.resolve(clip).is_file())
        self.catalog.unbind("a", "cam", 150)
        self.assertIsNone(self.rows("j"))
        self.sync()
        self.assertEqual(self.rows("j")[0]["to_ms"], 150)
        self.catalog.bind("a", "cam", 170, 190, role="auxiliary")
        self.assertIsNone(self.rows("j"))
        self.sync()
        self.assertEqual(
            [(r["from_ms"], r["to_ms"]) for r in self.rows("j")],
            [(100, 150), (170, 190), (200, 300)],
        )
        original = self.rows("j")
        self.projection.database.unlink()
        self.projection = Projection(self.root)
        self.assertIsNone(self.rows("j"))
        self.projection.rebuild(self.catalog)
        self.assertEqual(self.rows("j"), original)

    def test_bounded_catchup_shared_change_and_unrelated_active_jobs(self):
        self.catalog.bind("a", "cam", 0)
        for idx in range(7):
            self.job(str(idx), [("a", 100 + idx * 100, 190 + idx * 100)])
        self.job("outside", [("b", 100, 400)])
        self.job("active", [("a", 1000, None)])
        self.sync()
        self.catalog.add_segment("cam", 0, 900, self.media)
        self.assertEqual(self.rows("outside"), [])
        self.assertIsNone(self.rows("active"))
        self.assertFalse(self.projection.sync(self.catalog, limit=2))
        ready = [n for n in range(7) if self.rows(str(n)) is not None]
        self.assertEqual(len(ready), 2)
        self.projection = Projection(self.root)
        self.sync(limit=2)
        for idx in range(7):
            self.assertEqual(self.rows(str(idx))[0]["from_ms"], 100 + idx * 100)

    def test_old_catalog_upgrades_and_pending_byte_copies_are_not_coverage(self):
        oldroot = self.root / "old"
        oldroot.mkdir()
        with closing(sqlite3.connect(oldroot / "media.sqlite3")) as db, db:
            for statement in _SCHEMA:
                db.execute(statement)
            db.execute("PRAGMA user_version=1")
        old = Catalog(oldroot)
        with closing(sqlite3.connect(old.database)) as db:
            self.assertEqual(db.execute("PRAGMA user_version").fetchone()[0], 2)
        self.catalog.bind("a", "cam", 0)
        self.job("j", [("a", 20, 40)])
        self.sync()
        from unittest.mock import patch

        with patch.object(
            self.catalog, "_install_copies", side_effect=OSError("disk full")
        ):
            with self.assertRaises(OSError):
                self.catalog.add_segment("cam", 0, 50, self.media)
        self.assertEqual(self.rows("j"), [])
        self.catalog.add_segment("cam", 0, 50, self.media)
        self.assertIsNone(self.rows("j"))
        self.sync()
        self.assertEqual(self.rows("j")[0]["to_ms"], 40)

    def test_finish_after_initial_scan_catches_up_from_management_event(self):
        self.job("j", [("a", 100, None)])
        self.catalog.bind("a", "cam", 0)
        self.catalog.add_segment("cam", 0, 300, self.media)
        self.sync()
        self.assertIsNone(self.rows("j"))
        with self.mgmt.connection(True) as db:
            self.mgmt.end(db, self.mgmt.current(db, "a"), 190)
        self.sync()
        self.assertEqual(
            [(r["from_ms"], r["to_ms"]) for r in self.rows("j")], [(100, 190)]
        )

    def test_damaged_projection_recovers_by_switching_generations(self):
        self.job("j", [("a", 100, 200)])
        self.catalog.bind("a", "cam", 0)
        self.catalog.add_segment("cam", 0, 300, self.media)
        self.sync()
        before = self.rows("j")
        broken = self.projection.database
        damaged = b"interrupted external disk restore"
        broken.write_bytes(damaged)
        self.assertIsNone(self.rows("j"))
        restarted = Projection(self.root)
        self.assertFalse(restarted.sync(self.catalog))
        self.assertIsNone(restarted.rows_for_job("j", self.catalog))
        restarted.rebuild(self.catalog)
        self.assertNotEqual(self.projection.database, broken)
        self.assertEqual(broken.read_bytes(), damaged)
        self.assertEqual(self.rows("j"), before)
        self.assertEqual(Projection(self.root).rows_for_job("j", self.catalog), before)

    def test_repair_leaves_prior_generation_and_its_active_reader_in_place(self):
        self.job("j", [("a", 100, 200)])
        self.sync()
        old = self.projection.database
        with closing(sqlite3.connect(old)) as reader:
            reader.execute("BEGIN")
            self.assertEqual(
                reader.execute("SELECT count(*) FROM indexed_jobs").fetchone()[0], 1
            )
            wal = Path(str(old) + "-wal")
            self.assertTrue(wal.exists())
            inode = wal.stat().st_ino
            (self.root / "projection.current").write_text(
                "broken marker", encoding="ascii"
            )
            self.assertIsNone(self.rows("j"))
            self.projection.rebuild(self.catalog)
            self.assertTrue(old.is_file())
            self.assertEqual(wal.stat().st_ino, inode)
            self.assertEqual(
                reader.execute("SELECT job_id FROM indexed_jobs").fetchone()[0], "j"
            )
            self.assertEqual(self.rows("j"), [])
