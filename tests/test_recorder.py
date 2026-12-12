import io
import hashlib
import os
from pathlib import Path
import socket
import subprocess
import tempfile
import threading
import time
import unittest
from datetime import datetime
from unittest import mock

from packpilot import demo_media
from packpilot.catalog import Catalog
from packpilot.recorder import (
    MediaError,
    _SourceWorker,
    _on_shift,
    _windows,
    clip_media,
    ffmpeg_binary,
    run_recorder,
)


def eventually(check, timeout=8):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        result = check()
        if result:
            return result
        time.sleep(0.04)
    raise AssertionError("recorder did not reach expected state")


class RecorderTest(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.catalog = Catalog(self.root)

    def source(self, source_id, uri, enabled=True):
        self.catalog.put_source(source_id, source_id, uri, enabled)
        self.catalog.bind("desk", source_id, 0)

    def recording(self):
        stop = threading.Event()
        thread = threading.Thread(
            target=run_recorder,
            args=(self.root, 0.3),
            kwargs={"stop_event": stop, "poll_interval": 0.03},
        )
        thread.start()

        def shutdown():
            stop.set()
            thread.join(8)
            self.assertFalse(thread.is_alive())

        self.addCleanup(shutdown)
        return shutdown

    def rows(self, source=None):
        return [
            r
            for r in self.catalog.history("desk", 0, 2**62)
            if source is None or r["source_id"] == source
        ]

    def test_two_sources_outage_and_restart(self):
        self.source("main", "demo://main")
        self.source("aux", "demo://aux")
        stop = self.recording()
        first = eventually(lambda: self.rows("main"))
        eventually(lambda: self.rows("aux"))
        self.source("main", "file:absent.mp4")
        eventually(
            lambda: any(
                x["id"] == "main" and x["state"] == "offline"
                for x in self.catalog.sources()
            )
        )
        last_primary_end = self.rows("main")[-1]["end_ms"]
        eventually(
            lambda: any(r["start_ms"] >= last_primary_end for r in self.rows("aux"))
        )
        self.source("main", "demo://main")
        after = eventually(
            lambda: [r for r in self.rows("main") if r["start_ms"] > last_primary_end]
        )
        self.assertGreater(after[0]["start_ms"], last_primary_end)
        stop()
        self.recording()
        eventually(
            lambda: any(r["start_ms"] >= after[-1]["end_ms"] for r in self.rows("main"))
        )
        self.assertEqual(
            Catalog(self.root).resolve(first[0]["id"]).read_bytes()[:6], b"GIF89a"
        )

    def test_incomplete_stage_and_idempotent_restart(self):
        self.source("main", "demo://main")
        stage = self.root / "spool" / hashlib.sha256(b"main").hexdigest()
        stage.mkdir(parents=True)
        pending = stage / "1000_1200.gif"
        pending.write_bytes(
            demo_media.header("main")
            + demo_media.timed_frame(20, demo_media.frame(1000))
            + b";"
        )
        original = self.catalog.add_segment("main", 1000, 1200, pending)
        stale = stage / "crash.part"
        stale.write_bytes(b"incomplete")
        self.recording()
        eventually(lambda: not pending.exists() and not stale.exists())
        rows = self.catalog.history("desk", 1000, 1200)
        self.assertEqual([r["id"] for r in rows], [original])

    def test_publication_backlog_does_not_stop_new_local_media(self):
        self.source("one", "demo://one")
        stage = self.root / "spool" / hashlib.sha256(b"one").hexdigest()
        with mock.patch.object(
            Catalog, "add_segment", side_effect=OSError("replica offline")
        ):
            stop = self.recording()
            eventually(lambda: len(list(stage.glob("*.gif"))) >= 2)
            stop()
            self.assertFalse(self.rows())
        self.recording()
        eventually(lambda: len(self.rows()) >= 2)

    def test_disabled_source_still_replays_its_closed_segments_on_restart(self):
        self.source("old", "demo://old", enabled=False)
        stage = self.root / "spool" / hashlib.sha256(b"old").hexdigest()
        stage.mkdir(parents=True)
        closed = stage / "1000_1200.gif"
        closed.write_bytes(
            demo_media.header("old")
            + demo_media.timed_frame(20, demo_media.frame(1000))
            + b";"
        )
        self.recording()
        eventually(lambda: not closed.exists())
        self.assertEqual(
            [(r["start_ms"], r["end_ms"]) for r in self.rows("old")], [(1000, 1200)]
        )

    def test_authorized_gif_has_only_its_frames(self):
        images = [demo_media.frame(t) for t in (1000, 1200, 1400)]
        head = demo_media.header("camera")
        original = (
            head
            + b"".join(demo_media.timed_frame(20, image) for image in images)
            + b";"
        )
        mime, clipped = clip_media(io.BytesIO(original), 1000, 1600, 1100, 1390)
        self.assertEqual(mime, "image/gif")
        self.assertEqual(clipped, head + demo_media.timed_frame(19, images[1]) + b";")
        for a, b in ((999, 1300), (1250, 1250), (1201, 1300), (1400, 1700)):
            with self.assertRaises(ValueError):
                clip_media(io.BytesIO(original), 1000, 1600, a, b)

    def test_local_file_boundaries_and_shift(self):
        (self.root / "inputs").mkdir()
        outside = self.root / "other.mp4"
        outside.touch()
        (self.root / "inputs" / "link.mp4").symlink_to(outside)
        for uri in ("file:../other.mp4", "file:link.mp4", "file:///tmp/test.mp4"):
            worker = _SourceWorker(
                self.root, self.catalog, {"id": "c", "uri": uri}, 0.3
            )
            with self.assertRaises(MediaError):
                worker._input_options()
        for times, actual in (
            ("00:01", True),
            ("05:59", True),
            ("06:00", False),
            ("22:00", True),
        ):
            with mock.patch("packpilot.recorder.datetime") as dt:
                dt.now.return_value = datetime.fromisoformat("2025-01-01T" + times)
                self.assertIs(_on_shift(_windows(["22:00-06:00"])), actual)

    def test_ffmpeg_fixture_records_decodable_mp4_and_clips(self):
        try:
            binary = ffmpeg_binary()
        except MediaError as exc:
            self.skipTest(str(exc))
        inputs = self.root / "inputs"
        inputs.mkdir()
        subprocess.run(
            [
                binary,
                "-v",
                "error",
                "-f",
                "lavfi",
                "-i",
                "testsrc2=size=64x48:rate=20",
                "-t",
                "1",
                "-c:v",
                "libx264",
                "-threads",
                "1",
                str(inputs / "fixture.mp4"),
            ],
            check=True,
            timeout=12,
        )
        self.source("real-file", "file:fixture.mp4")
        self.recording()
        row = eventually(lambda: self.rows("real-file"))[0]
        published = eventually(
            lambda: (rows if len(rows := self.rows("real-file")) >= 3 else None)
        )
        self.assertLessEqual(published[-1]["end_ms"], time.time_ns() // 1_000_000)
        start, end = row["start_ms"], row["end_ms"]
        self.assertGreaterEqual(end - start, 200)
        with self.catalog.open_segment(row["id"]) as handle:
            mime, clip = clip_media(handle, start, end, start + 40, end - 70)
        self.assertEqual(mime, "video/mp4")

        def count_frames(data):
            command = [
                binary,
                "-v",
                "error",
                "-i",
                "pipe:0",
                "-f",
                "framemd5",
                "pipe:1",
            ]
            output = subprocess.run(
                command, input=data, capture_output=True, check=True, timeout=10
            ).stdout
            return len([ln for ln in output.splitlines() if ln.startswith(b"0,")])

        self.assertGreater(count_frames(clip), 0)
        self.assertLess(
            count_frames(clip),
            count_frames(self.catalog.resolve(row["id"]).read_bytes()),
        )
        with mock.patch.dict(
            os.environ, {"PACKPILOT_FFMPEG": "nonexistent-ffmpeg-here"}
        ):
            with self.assertRaises(MediaError):
                clip_media(
                    self.catalog.resolve(row["id"]), start, end, start + 1, end - 1
                )

    @unittest.skipUnless(
        os.environ.get("PACKPILOT_MEDIAMTX"),
        "set PACKPILOT_MEDIAMTX to run RTSP loopback test",
    )
    def test_rtsp_loopback_disconnect_and_reconnect(self):
        binary = ffmpeg_binary()
        with socket.socket() as probe:
            probe.bind(("127.0.0.1", 0))
            port = probe.getsockname()[1]
        config = self.root / "mediamtx.yml"
        config.write_text(
            f"rtspAddress: 127.0.0.1:{port}\nrtspTransports: [tcp]\nrtmp: no\n"
            "hls: no\nwebrtc: no\nsrt: no\npaths:\n  lab:\n",
            encoding="utf-8",
        )

        def start(command):
            proc = subprocess.Popen(
                command,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )

            def stop():
                if proc.poll() is None:
                    proc.terminate()
                proc.wait(timeout=5)

            self.addCleanup(stop)
            return proc

        start([os.environ["PACKPILOT_MEDIAMTX"], str(config)])

        def server_ready():
            try:
                with socket.create_connection(("127.0.0.1", port), 0.1):
                    return True
            except OSError:
                return False

        eventually(server_ready)
        url = f"rtsp://127.0.0.1:{port}/lab"
        sender = [
            binary,
            "-hide_banner",
            "-loglevel",
            "error",
            "-re",
            "-f",
            "lavfi",
            "-i",
            "testsrc2=size=96x64:rate=12",
            "-an",
            "-c:v",
            "libx264",
            "-threads",
            "1",
            "-g",
            "6",
            "-preset",
            "ultrafast",
            "-tune",
            "zerolatency",
            "-f",
            "rtsp",
            "-rtsp_transport",
            "tcp",
            url,
        ]
        publishing = start(sender)
        self.source("network", url)
        self.source("backup", "demo://backup")
        self.recording()
        initial = eventually(lambda: self.rows("network"), 20)[0]
        mime, movie = clip_media(
            self.catalog.resolve(initial["id"]),
            initial["start_ms"],
            initial["end_ms"],
            initial["start_ms"],
            initial["end_ms"],
        )
        self.assertEqual(mime, "video/mp4")
        subprocess.run(
            [binary, "-v", "error", "-i", "pipe:0", "-f", "null", "-"],
            input=movie,
            capture_output=True,
            check=True,
            timeout=8,
        )
        publishing.terminate()
        publishing.wait(timeout=5)
        eventually(
            lambda: any(
                r["id"] == "network" and r["state"] == "offline"
                for r in self.catalog.sources()
            ),
            15,
        )
        old_end = self.rows("network")[-1]["end_ms"]
        eventually(
            lambda: any(r["start_ms"] > old_end for r in self.rows("backup")), 12
        )
        start(sender)
        eventually(
            lambda: any(r["start_ms"] > old_end for r in self.rows("network")), 20
        )


if __name__ == "__main__":
    unittest.main()
