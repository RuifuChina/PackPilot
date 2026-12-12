"""Black-box WSGI regression cases for PackPilot's actual HTTP entry point."""

import io
import json
from pathlib import Path
import secrets
import sqlite3
import subprocess
import sys
import threading
from concurrent.futures import ThreadPoolExecutor
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch
from urllib.parse import urlencode, urlsplit
from wsgiref.util import setup_testing_defaults

from packpilot.api import Application, PREFIX
from packpilot import demo_media
from packpilot.management import now_ms


class Client:
    def __init__(self, app):
        self.app = app
        self.cookie = ""

    def request(self, method, url, body=None, **extra):
        path = urlsplit(url)
        data = json.dumps(body or {}).encode() if method != "GET" else b""
        env = {}
        setup_testing_defaults(env)
        env.update(
            {
                "PATH_INFO": path.path,
                "QUERY_STRING": path.query,
                "REQUEST_METHOD": method,
                "CONTENT_TYPE": "application/json",
                "CONTENT_LENGTH": str(len(data)),
                "wsgi.input": io.BytesIO(data),
                "HTTP_COOKIE": self.cookie,
                **extra,
            }
        )
        response = {}

        def start(status, headers):
            response.update(status=int(status.split()[0]), headers=dict(headers))

        raw = b"".join(self.app(env, start))
        headers = response["headers"]
        if "Set-Cookie" in headers:
            self.cookie = headers["Set-Cookie"].split(";")[0]
        payload = (
            json.loads(raw)
            if headers["Content-Type"].startswith("application/json")
            else raw
        )
        return response["status"], payload

    def ok(self, method, path, body=None):
        status, payload = self.request(method, PREFIX + path, body)
        if status != 200:
            raise AssertionError((method, path, status, payload))
        return payload


class ApiTests(unittest.TestCase):
    def setUp(self):
        self.directory = TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.root = Path(self.directory.name)
        self.app = Application(self.root)
        self.password = secrets.token_urlsafe(20)
        self.app.mgmt.create_user("admin", self.password, "admin")
        self.admin = self.login("admin")
        for sid in ("s1", "s2"):
            self.admin.ok(
                "PUT",
                f"/stations/{sid}",
                {
                    "name": sid,
                    "unknown": "allow",
                    "during": "pause",
                    "stopped": "pause",
                },
            )
        self.app.mgmt.create_user("service", self.password, "service", ["s1"])
        self.service = self.login("service")

    def login(self, username):
        client = Client(self.app)
        client.ok("POST", "/login", {"username": username, "password": self.password})
        return client

    def test_node_user_and_session_scopes(self):
        token = self.app.mgmt.issue_node("edge", "cam")
        anon = Client(self.app)
        self.assertEqual(anon.request("GET", PREFIX + "/stations")[0], 401)
        self.assertEqual(
            anon.request(
                "POST", PREFIX + "/node/heartbeat", HTTP_AUTHORIZATION="Bearer " + token
            )[0],
            200,
        )
        self.assertEqual(
            anon.request(
                "GET", PREFIX + "/sources", HTTP_AUTHORIZATION="Bearer " + token
            )[0],
            401,
        )
        self.assertEqual(self.service.request("GET", PREFIX + "/sources")[0], 403)
        self.assertEqual(
            self.service.request(
                "GET", PREFIX + "/stations/s1/segments?start_ms=1&end_ms=2"
            )[0],
            403,
        )
        self.assertEqual(
            [s["id"] for s in self.service.ok("GET", "/stations")["stations"]], ["s1"]
        )
        self.assertEqual(
            self.admin.request(
                "PUT",
                PREFIX + "/settings",
                {"link_hold": True},
                HTTP_ORIGIN="http://other.invalid",
            )[0],
            403,
        )
        self.service.ok("POST", "/logout")
        self.assertEqual(self.service.request("GET", PREFIX + "/me")[0], 401)

    def test_rules_dedup_and_offline_review(self):
        self.admin.ok(
            "POST",
            "/sources",
            {"station_id": "s1", "id": "cam", "uri": "demo://cam", "name": "Main"},
        )
        self.app.catalog.set_health("cam", "offline")
        evt = {"event_id": "event-1", "order_no": "BOX-A"}
        refused = self.admin.ok("POST", "/stations/s1/scan", evt)
        self.assertFalse(refused["accepted"])
        self.assertFalse(self.service.ok("GET", "/jobs?order_no=BOX-A")["jobs"])
        self.app.catalog.set_health("cam", "unknown")
        self.assertEqual(refused, self.admin.ok("POST", "/stations/s1/scan", evt))
        evt["event_id"] = "event-2"
        new = self.admin.ok("POST", "/stations/s1/scan", evt)
        self.assertTrue(new["accepted"])
        self.assertEqual(new["job"]["start_state"], "unknown")
        self.assertEqual(
            new, self.admin.ok("POST", "/stations/s1/scan", {**evt, "offline": True})
        )
        self.app.catalog.set_health("cam", "offline")
        self.app.mgmt.reconcile("s1", self.app.source_states("s1")[1])
        self.assertEqual(
            self.admin.ok("GET", "/stations")["stations"][0]["current"]["status"],
            "paused",
        )
        target = {"job_id": new["job"]["id"]}
        self.assertEqual(
            self.admin.request("POST", PREFIX + "/stations/s1/resume", target)[0], 409
        )
        self.app.catalog.set_health("cam", "recording")
        resume = self.admin.ok("POST", "/stations/s1/resume", target)
        self.assertEqual(resume["job"]["id"], new["job"]["id"])
        self.admin.ok("POST", "/stations/s1/finish", target)
        pending = self.admin.ok(
            "POST",
            "/stations/s1/scan",
            {
                "event_id": "offline",
                "order_no": "old",
                "occurred_ms": 12345,
                "offline": True,
            },
        )
        self.assertTrue(pending["pending"])
        with self.app.mgmt.connection() as db:
            self.assertEqual(
                db.execute(
                    "SELECT occurred_ms FROM scans WHERE event_id='offline'"
                ).fetchone()[0],
                12345,
            )
        self.assertFalse(self.service.ok("GET", "/jobs?order_no=old")["jobs"])

    def test_shared_clip_after_archive_restart_and_permissions(self):
        base = now_ms() - 60000
        cat = self.app.catalog
        cat.put_source("cam", "Main", "demo://cam")
        cat.bind("s1", "cam", base)
        cat.set_health("cam", "recording")
        file = self.root / "sample.gif"
        frames = [demo_media.frame(base + 1000 * i) for i in range(4)]
        file.write_bytes(
            demo_media.header("cam")
            + b"".join(demo_media.timed_frame(100, frm) for frm in frames)
            + b";"
        )
        segment_id = cat.add_segment("cam", base, base + 4000, file)
        hot = cat.resolve(segment_id)

        def endpoint_at(offset, path, body):
            with (
                patch("packpilot.management.now_ms", return_value=base + offset),
                patch("packpilot.api.now_ms", return_value=base + offset),
            ):
                return self.admin.ok("POST", path, body)

        job = endpoint_at(
            1000, "/stations/s1/scan", {"event_id": "1", "order_no": "BOX-1"}
        )["job"]
        endpoint_at(3000, "/stations/s1/finish", {"job_id": job["id"]})
        before = self.service.ok("GET", f"/jobs/{job['id']}/segments")
        self.assertEqual(len(before["segments"]), 1)
        ref = before["segments"][0]
        self.assertEqual((ref["from_ms"], ref["to_ms"]), (base + 1000, base + 3000))
        self.admin.ok("POST", f"/segments/{segment_id}/archive")
        self.assertFalse(hot.exists())
        self.app = Application(self.root)
        self.service.app = self.app
        self.admin.app = self.app
        self.assertEqual(
            self.service.ok("GET", "/jobs?order_no=BOX-1")["jobs"][0]["id"], job["id"]
        )
        after = self.service.ok("GET", f"/jobs/{job['id']}/segments")
        self.assertEqual(after["segments"][0]["id"], segment_id)
        self.assertEqual(after["segments"][0]["tier"], "archive")
        status, cropped = self.service.request("GET", ref["media_url"])
        self.assertEqual(status, 200)
        self.assertIn(frames[1], cropped)
        self.assertIn(frames[2], cropped)
        self.assertNotIn(frames[0], cropped)
        self.assertNotIn(frames[3], cropped)
        widened = (
            PREFIX
            + f"/media/{segment_id}?"
            + urlencode({"job_id": job["id"], "start_ms": base, "end_ms": base + 4000})
        )
        self.assertEqual(self.service.request("GET", widened)[0], 403)
        full = self.admin.ok(
            "GET", f"/stations/s1/segments?start_ms={base}&end_ms={base + 4000}"
        )["segments"][0]
        self.assertEqual(
            self.admin.request("GET", full["media_url"])[1], file.read_bytes()
        )
        self.assertEqual(self.service.request("GET", full["media_url"])[0], 403)
        self.admin.ok("PUT", "/settings", {"link_hold": True})
        outcome = self.service.ok("POST", f"/jobs/{job['id']}/fix", {"note": "checked"})
        self.assertTrue(outcome["fixed"])
        self.assertFalse(outcome["held"])
        self.assertTrue(self.admin.ok("POST", f"/jobs/{job['id']}/hold")["held"])
        self.assertEqual(
            self.admin.request("POST", PREFIX + f"/segments/{segment_id}/archive")[0],
            409,
        )
        with self.app.mgmt.connection() as db:
            self.assertGreater(
                db.execute("SELECT count(*) FROM audit").fetchone()[0], 3
            )

    def test_source_credentials_are_not_returned_and_binding_is_closed(self):
        self.admin.ok(
            "POST",
            "/sources",
            {
                "station_id": "s1",
                "id": "r",
                "name": "RTSP",
                "uri": "rtsp://demo:private@example.invalid/1",
            },
        )
        self.assertNotIn("private", str(self.admin.ok("GET", "/sources")))
        self.assertEqual(
            self.admin.request(
                "POST",
                PREFIX + "/sources",
                {
                    "station_id": "s1",
                    "id": "bad",
                    "name": "BAD",
                    "uri": "file:../outside",
                },
            )[0],
            400,
        )
        self.admin.ok("PUT", "/stations/s1/bindings/r", {"bound": False})
        self.assertFalse(self.admin.ok("GET", "/stations")["stations"][0]["sources"])

    def test_transfer_preserves_job_identity_and_limits_access_to_both_stations(self):
        for station, camera in [("s1", "c1"), ("s2", "c2")]:
            self.admin.ok(
                "POST",
                "/sources",
                {
                    "station_id": station,
                    "id": camera,
                    "name": camera,
                    "uri": "demo://" + camera,
                },
            )
            self.app.catalog.set_health(camera, "recording")
        job = self.admin.ok(
            "POST", "/stations/s1/scan", {"event_id": "xfer", "order_no": "P-2"}
        )["job"]
        path = "/jobs/" + job["id"] + "/transfer"
        self.assertEqual(
            self.admin.request("POST", PREFIX + path, {"station_id": "s2"})[0], 409
        )
        self.app.catalog.set_health("c1", "offline")
        self.app.mgmt.reconcile("s1", "offline")
        moved = self.admin.ok("POST", path, {"station_id": "s2"})["job"]
        self.assertEqual(moved["id"], job["id"])
        self.admin.ok("POST", "/stations/s2/finish", {"job_id": job["id"]})
        view = self.admin.ok("GET", "/jobs/" + job["id"] + "/segments")
        legs = view["job"]["legs"]
        self.assertEqual([leg["station_id"] for leg in legs], ["s1", "s2"])
        self.assertEqual(legs[0]["end_ms"], legs[1]["start_ms"])
        self.assertFalse(self.service.ok("GET", "/jobs?order_no=P-2")["jobs"])
        self.assertEqual(
            self.service.request("GET", PREFIX + "/jobs/" + job["id"] + "/segments")[0],
            404,
        )

    def test_bad_projection_does_not_stop_work_and_recovers_through_cli(self):
        self.app.projection.database.write_bytes(b"damaged index for the test")
        self.app = Application(self.root)
        self.admin.app = self.app
        admin = self.admin
        job = admin.ok(
            "POST", "/stations/s1/scan", {"event_id": "repair", "order_no": "repair"}
        )["job"]
        admin.ok("POST", "/stations/s1/finish", {"job_id": job["id"]})
        detail = f"/jobs/{job['id']}/segments"
        self.assertEqual(admin.ok("GET", detail)["index_state"], "recovering")
        self.assertEqual(
            admin.ok("GET", "/stations/s1/segments?start_ms=10&end_ms=20")["segments"],
            [],
        )
        subprocess.run(
            [
                sys.executable,
                "-m",
                "packpilot",
                "--root",
                str(self.root),
                "rebuild-index",
            ],
            check=True,
            capture_output=True,
            timeout=10,
        )
        self.assertEqual(admin.ok("GET", detail)["index_state"], "ready")

    def test_media_metadata_outage_uses_the_station_unknown_rule(self):
        self.admin.ok("PUT", "/stations/s2", {"name": "s2", "unknown": "pause"})
        with patch.object(
            self.app.catalog, "bindings", side_effect=sqlite3.DatabaseError("offline")
        ):
            for sid, accepted in (("s1", True), ("s2", False)):
                outcome = self.admin.ok(
                    "POST", f"/stations/{sid}/scan", {"event_id": sid, "order_no": sid}
                )
                self.assertIs(outcome["accepted"], accepted)
            self.assertEqual(
                self.admin.ok("GET", "/stations")["stations"][0]["coverage"], "unknown"
            )

    def test_old_finish_button_cannot_end_next_job(self):
        def scan(number):
            return self.admin.ok(
                "POST", "/stations/s1/scan", {"event_id": number, "order_no": number}
            )["job"]

        first = scan("first")
        second = scan("second")
        for action in ("resume", "finish"):
            status, _ = self.admin.request(
                "POST", PREFIX + "/stations/s1/" + action, {"job_id": first["id"]}
            )
            self.assertEqual(status, 409)
        self.assertEqual(
            self.admin.ok("GET", "/stations")["stations"][0]["current"]["id"],
            second["id"],
        )

    def test_index_catchup_never_reports_no_recording_or_saves_empty_finding(self):
        job = self.admin.ok(
            "POST", "/stations/s1/scan", {"event_id": "wait", "order_no": "wait"}
        )["job"]
        self.admin.ok("POST", "/stations/s1/finish", {"job_id": job["id"]})
        with patch.object(self.app.projection, "sync", return_value=False):
            detail = self.service.ok("GET", f"/jobs/{job['id']}/segments")
            self.assertEqual(detail["index_state"], "recovering")
            self.assertEqual(
                self.service.request("POST", PREFIX + f"/jobs/{job['id']}/fix", {})[0],
                409,
            )
        self.assertEqual(
            self.service.ok("GET", f"/jobs/{job['id']}/segments")["index_state"],
            "ready",
        )

    def test_slow_archive_allows_unrelated_station_scans(self):
        file = self.root / "clip.gif"
        file.write_bytes(
            demo_media.header("clip")
            + demo_media.timed_frame(10, demo_media.frame(100))
            + b";"
        )
        self.app.catalog.put_source("slow", "Slow", "demo://slow")
        seg = self.app.catalog.add_segment("slow", 100, 200, file)
        archive = self.app.catalog.archive
        copying = threading.Event()
        finish_copy = threading.Event()

        def slow_archive(segment_id):
            copying.set()
            if not finish_copy.wait(8):
                raise TimeoutError("archive fixture timed out")
            return archive(segment_id)

        with (
            patch.object(self.app.catalog, "archive", side_effect=slow_archive),
            ThreadPoolExecutor(2) as pool,
        ):
            operation = pool.submit(
                self.admin.ok, "POST", f"/segments/{seg}/archive", {}
            )
            try:
                self.assertTrue(copying.wait(3))
                other = pool.submit(
                    self.admin.ok,
                    "POST",
                    "/stations/s2/scan",
                    {"event_id": "other", "order_no": "other"},
                )
                self.assertTrue(other.result(timeout=3)["accepted"])
            finally:
                finish_copy.set()
            self.assertEqual(operation.result(timeout=4)["tier"], "archive")


if __name__ == "__main__":
    unittest.main()
