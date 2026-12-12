"""Exercise shared physical camera visibility from configuration through playback."""

import secrets
import unittest
from contextlib import contextmanager
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from packpilot import demo_media
from packpilot.api import Application, PREFIX
from packpilot.management import now_ms
from tests.test_api import Client


class SharedCameraAccessTests(unittest.TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.app = Application(self.root)
        self.password = secrets.token_urlsafe(24)
        self.admin = self.account("admin", "admin")
        self.base = now_ms() - 60_000
        self.order_path = "/jobs?order_no=BOX-481"
        for station in ("desk-a", "desk-b"):
            self.admin.ok(
                "PUT", "/stations/" + station, {"name": station, "unknown": "allow"}
            )
        with self.at(0):
            for station, source, camera, uri in (
                ("desk-a", "direct", "ceiling", "rtsp://camera.invalid/stream"),
                ("desk-b", "nvr", "ceiling", "rtsp://recorder.invalid/channel4"),
                ("desk-a", "private", "tabletop", "demo://tabletop"),
            ):
                self.admin.ok(
                    "POST",
                    "/sources",
                    {
                        "station_id": station,
                        "id": source,
                        "camera_id": camera,
                        "name": source,
                        "uri": uri,
                    },
                )

        self.ids = {}
        for source in ("direct", "nvr", "private"):
            path = self.root / (source + ".gif")
            frames = [
                demo_media.timed_frame(100, demo_media.frame(self.base + i * 1000))
                for i in range(3)
            ]
            path.write_bytes(demo_media.header(source) + b"".join(frames) + b";")
            self.ids[source] = self.app.catalog.add_segment(
                source, self.base, self.base + 3000, path
            )
        with self.at(1000):
            self.job = self.admin.ok(
                "POST",
                "/stations/desk-a/scan",
                {
                    "event_id": "single-scan",
                    "order_no": "BOX-481",
                },
            )["job"]["id"]
        with self.at(2000):
            self.admin.ok("POST", "/stations/desk-a/finish", {"job_id": self.job})
            self.admin.ok("PUT", "/stations/desk-b/bindings/nvr", {"bound": False})

    def account(self, name, role, stations=None):
        self.app.mgmt.create_user(name, self.password, role, stations)
        client = Client(self.app)
        client.ok("POST", "/login", {"username": name, "password": self.password})
        return client

    @contextmanager
    def at(self, offset):
        with (
            patch("packpilot.api.now_ms", return_value=self.base + offset),
            patch("packpilot.management.now_ms", return_value=self.base + offset),
        ):
            yield

    def job_segments(self, client):
        return {
            s["source_id"]: s
            for s in client.ok("GET", f"/jobs/{self.job}/segments")["segments"]
        }

    def test_scope_and_shared_grant_both_required_after_archive_and_restart(self):
        self.admin.ok("POST", f"/segments/{self.ids['direct']}/archive")
        self.app = Application(self.root)
        self.admin.app = self.app
        narrow = self.account("single-desk-supervisor", "supervisor", ["desk-a"])
        ordinary = self.account("two-desk-service", "service", ["desk-a", "desk-b"])
        full = self.account("two-desk-supervisor", "supervisor", ["desk-a", "desk-b"])
        allowed = self.job_segments(full)
        self.assertEqual(allowed["direct"]["tier"], "archive")
        self.assertEqual(allowed["direct"]["visibility"], "allowed")
        status, image = full.request("GET", allowed["direct"]["media_url"])
        self.assertEqual(status, 200)
        self.assertTrue(image.startswith(b"GIF89a"))
        for role, client in (
            ("two-desk-service", ordinary),
            ("single-desk-supervisor", narrow),
        ):
            with self.subTest(account=role):
                self.assertEqual(
                    client.ok("GET", self.order_path)["jobs"][0]["id"], self.job
                )
                own = self.job_segments(client)
                self.assertEqual(set(own), {"direct", "private"})
                self.assertEqual(own["direct"]["visibility"], "restricted")
                self.assertIsNone(own["direct"]["media_url"])
                self.assertEqual(
                    client.request("GET", allowed["direct"]["media_url"])[0], 403
                )
                self.assertEqual(
                    client.request("GET", own["private"]["media_url"])[0], 200
                )

        hold = narrow.ok("POST", f"/jobs/{self.job}/hold")
        self.assertEqual(hold["held_segment_ids"], [self.ids["private"]])
        query = f"?start_ms={self.base + 1000}&end_ms={self.base + 2000}"
        at_b = full.ok("GET", "/stations/desk-b/segments" + query)["segments"][0]
        self.assertEqual(at_b["camera_id"], "ceiling")
        self.assertEqual(at_b["source_id"], "nvr")
        self.assertEqual(narrow.request("GET", at_b["media_url"])[0], 403)
        self.assertEqual(
            narrow.request("GET", PREFIX + "/stations/desk-b/segments" + query)[0], 403
        )
        self.assertEqual(ordinary.request("GET", at_b["media_url"])[0], 403)

        # A supervisor can legitimately preserve the shared reference. Reading
        # that immutable finding later must never carry the supervisor's rights.
        full.ok("POST", f"/jobs/{self.job}/fix", {"note": "主管核对两个来源"})
        all_holds = full.ok("POST", f"/jobs/{self.job}/hold")
        self.assertIn(self.ids["direct"], all_holds["held_segment_ids"])
        lower_view = ordinary.ok("GET", f"/jobs/{self.job}/segments")
        snapshot = lower_view["finding"]["snapshot"]["segments"]
        self.assertFalse(
            any(
                row.get("media_url")
                for row in snapshot
                if row["id"] == self.ids["direct"]
            )
        )
        self.assertEqual(
            ordinary.request("GET", allowed["direct"]["media_url"])[0], 403
        )

    def test_shared_binding_stops_exactly_at_its_historical_boundary(self):
        narrow = self.account("single-desk-supervisor", "supervisor", ["desk-a"])
        for start, end, visibility in (
            (1000, 2000, "restricted"),
            (2000, 3000, "allowed"),
        ):
            path = (
                f"/stations/desk-a/segments?start_ms={self.base + start}"
                f"&end_ms={self.base + end}"
            )
            rows = {s["source_id"]: s for s in narrow.ok("GET", path)["segments"]}
            self.assertEqual(rows["direct"]["visibility"], visibility)
            if visibility == "allowed":
                self.assertEqual(
                    narrow.request("GET", rows["direct"]["media_url"])[0], 200
                )
            else:
                self.assertIsNone(rows["direct"]["media_url"])
