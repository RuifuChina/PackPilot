"""Regression tests for binding history, durable media IDs and archive recovery."""

import hashlib
import sqlite3
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from packpilot.catalog import Catalog


class CatalogTests(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.catalog = Catalog(self.root)
        self.catalog.put_source(
            "front", "打包主镜头", "demo://front", camera_id="camera-9"
        )
        self.incoming = self.root / "incoming.mp4"
        self.content = b"synthetic storage fixture: " * 701
        self.incoming.write_bytes(self.content)

    def store(self, start=100, end=200):
        return self.catalog.add_segment("front", start, end, self.incoming)

    def test_binding_history_has_half_open_boundaries_and_preserves_gaps(self):
        self.catalog.put_source("side", "安防通道", "demo://side")
        self.catalog.bind("station-1", "front", 0)
        self.catalog.unbind("station-1", "front", 120)
        self.catalog.unbind("station-1", "front", 120)
        self.catalog.bind(
            "station-1", "front", 0
        )  # Replay original bind after its closure.
        self.catalog.bind("station-1", "side", 105, 190, role="auxiliary")
        self.catalog.bind("station-1", "front", 160)
        self.catalog.bind("station-2", "front", 120, 160)
        clip = self.store()
        side = self.catalog.add_segment("side", 112, 180, self.incoming)
        found = self.catalog.history("station-1", 110, 170)
        self.assertEqual(
            [(r["id"], r["from_ms"], r["to_ms"]) for r in found],
            [(clip, 110, 120), (side, 112, 170), (clip, 160, 170)],
        )
        self.assertEqual(found[0]["camera_id"], "camera-9")
        self.assertEqual(found[1]["role"], "auxiliary")
        self.assertEqual((found[0]["start_ms"], found[0]["end_ms"]), (100, 200))
        self.assertEqual(
            [r["id"] for r in self.catalog.history("station-2", 120, 160)], [clip]
        )
        self.assertEqual(self.catalog.history("station-2", 160, 200), [])
        self.assertEqual(self.catalog.history("station-3", 100, 200), [])
        with self.assertRaises(ValueError):
            self.catalog.bind("station-1", "front", 20, 110)
        with self.assertRaises(ValueError):
            self.catalog.history("station-1", 200, 200)

    def test_replayed_source_configuration_and_health(self):
        self.catalog.set_health("front", "recording", "sample saved")
        self.catalog.put_source("front", "Front", "demo://front")
        (front,) = self.catalog.sources()
        self.assertEqual(front["state"], "recording")
        self.assertTrue(front["enabled"])
        self.assertGreater(front["updated_ms"], 0)
        self.assertEqual(front["camera_id"], "camera-9")
        with self.assertRaises(ValueError):
            self.catalog.put_source(
                "front", "Wrong", "demo://front", camera_id="camera-10"
            )
        self.catalog.put_source("front", "Front", "demo://front", enabled=False)
        (front,) = self.catalog.sources()
        self.assertFalse(front["enabled"])
        self.assertEqual(front["state"], "unknown")
        with self.assertRaises(KeyError):
            self.catalog.set_health("unknown-source", "recording")

    def test_shared_camera_scope_uses_historical_bindings_across_connection_types(self):
        self.catalog.put_source(
            "via-nvr", "录像机通道", "demo://backup", camera_id="camera-9"
        )
        self.catalog.bind("station-1", "front", 100)
        self.catalog.bind("station-2", "via-nvr", 110, 160)
        self.catalog.bind("station-3", "via-nvr", 120)
        self.catalog.unbind("station-3", "via-nvr", 120)
        self.catalog.put_source("via-nvr", "停用的来源", "demo://backup", enabled=False)
        self.assertEqual(self.catalog.camera_stations("front", 100, 110), {"station-1"})
        self.assertEqual(
            self.catalog.camera_stations("front", 110, 160), {"station-1", "station-2"}
        )
        self.assertEqual(
            self.catalog.camera_stations("via-nvr", 160, 190), {"station-1"}
        )

    def test_archive_reopen_and_index_rebuild_resolve_original_bytes(self):
        self.catalog.bind("station", "front", 50)
        first = self.store()
        second = self.store(200, 300)
        old = self.catalog.resolve(first)
        self.assertEqual(old.parent.name, "hot")
        archived = self.catalog.archive(first)
        self.assertEqual(archived["sha256"], hashlib.sha256(self.content).hexdigest())
        self.assertEqual(archived["tier"], "archive")
        self.assertFalse(old.exists())
        self.assertTrue(self.incoming.exists())
        self.incoming.unlink()
        reopened = Catalog(self.root)
        reopened.rebuild_indexes()
        self.assertEqual(reopened.archive(first)["id"], first)
        self.assertEqual(reopened.resolve(first).parent.name, "archive")
        with reopened.open_segment(first) as stream:
            self.assertEqual(stream.read(), self.content)
        for order in [(105, 130), (130, 190)]:
            (hit,) = reopened.history("station", *order)
            self.assertEqual((hit["id"], hit["from_ms"], hit["to_ms"]), (first, *order))
        (missing_scan,) = reopened.history("station", 225, 250)
        self.assertEqual(missing_scan["id"], second)

    def test_import_retry_detects_different_input_for_same_source_interval(self):
        first = self.store()
        self.assertEqual(self.store(), first)
        self.incoming.write_bytes(b"different")
        with self.assertRaises(ValueError):
            self.store()
        with self.catalog.open_segment(first) as stream:
            self.assertEqual(stream.read(), self.content)

    def test_bad_file_copy_never_switches_to_archive(self):
        clip = self.store()

        def bad_copy(incoming, outgoing, length):
            outgoing.write(b"partial contents")

        with patch("packpilot.catalog.shutil.copyfileobj", side_effect=bad_copy):
            with self.assertRaises(OSError):
                self.catalog.archive(clip)
        self.assertEqual(self.catalog.segment(clip)["tier"], "hot")
        self.assertEqual(self.catalog.resolve(clip).read_bytes(), self.content)
        self.assertEqual(list((self.root / "archive").iterdir()), [])
        self.assertEqual(self.catalog.archive(clip)["tier"], "archive")

    def test_verified_reads_fall_back_to_replica_and_report_total_loss(self):
        clip = self.store()
        hot = self.catalog.resolve(clip)
        hot.write_bytes(b"invalid")
        replica = self.catalog.resolve(clip)
        self.assertEqual(replica.parent.name, "replica")
        self.assertEqual(replica.read_bytes(), self.content)
        replica.unlink()
        with self.assertRaises(OSError):
            self.catalog.resolve(clip)

    def test_restart_after_metadata_switch_finishes_old_location_cleanup(self):
        clip = self.store()
        old = self.catalog.resolve(clip)
        with patch.object(
            self.catalog, "_clean_hot", side_effect=RuntimeError("process stopped")
        ):
            with self.assertRaises(RuntimeError):
                self.catalog.archive(clip)
        self.assertEqual(self.catalog.segment(clip)["tier"], "archive")
        self.assertTrue(old.exists())
        reopened = Catalog(self.root)
        self.assertFalse(old.exists())
        self.assertEqual(reopened.resolve(clip).read_bytes(), self.content)
        self.assertEqual(reopened.segment(clip)["cleanup_pending"], 0)

    def test_interrupted_import_is_invisible_until_reconciled(self):
        self.catalog.bind("station", "front", 0)
        install = self.catalog._install_copies

        def stop_after_copy(*args):
            install(*args)
            raise RuntimeError("process stopped")

        with patch.object(self.catalog, "_install_copies", side_effect=stop_after_copy):
            with self.assertRaises(RuntimeError):
                self.store()
        self.assertEqual(self.catalog.history("station", 0, 300), [])
        self.incoming.unlink()
        reopened = Catalog(self.root)
        (found,) = reopened.history("station", 0, 300)
        self.assertEqual(reopened.resolve(found["id"]).read_bytes(), self.content)

    def test_concurrent_import_and_archive_retries_converge(self):
        self.catalog.bind("station", "front", 0)
        with ThreadPoolExecutor(6) as pool:
            ids = list(pool.map(lambda _: self.store(), range(12)))
            self.assertEqual(len(set(ids)), 1)
            results = list(pool.map(self.catalog.archive, ids))
            self.assertTrue(all(r["tier"] == "archive" for r in results))
        (found,) = Catalog(self.root).history("station", 0, 450)
        self.assertEqual((found["id"], found["tier"]), (ids[0], "archive"))
        self.assertEqual(list((self.root / "hot").iterdir()), [])
        self.assertEqual(len(list((self.root / "archive").iterdir())), 1)
        self.assertEqual(len(list((self.root / "replica").iterdir())), 1)

    def test_newer_database_version_is_not_modified(self):
        with closing(sqlite3.connect(self.catalog.database)) as db:
            db.execute("PRAGMA user_version=42")
        with self.assertRaisesRegex(ValueError, "unsupported"):
            Catalog(self.root)
        with closing(sqlite3.connect(self.catalog.database)) as db:
            self.assertEqual(db.execute("PRAGMA user_version").fetchone()[0], 42)


if __name__ == "__main__":
    unittest.main()
