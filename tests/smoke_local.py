"""Start real CLI, HTTP and recorder processes in a fresh temporary warehouse."""

from contextlib import ExitStack
from http.cookiejar import CookieJar
import json
import os
from pathlib import Path
import secrets
import subprocess
import sys
from tempfile import TemporaryDirectory
import time
from urllib.request import build_opener, HTTPCookieProcessor, ProxyHandler, Request

from packpilot.catalog import Catalog


def until(check, seconds=12):
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        value = check()
        if value:
            return value
        time.sleep(0.1)
    raise TimeoutError("未在期限内观察到预期状态")


def main():
    with TemporaryDirectory(prefix="packpilot-check-") as temp, ExitStack() as stack:
        root = Path(temp)
        cli = [sys.executable, "-m", "packpilot", "--root", str(root)]
        password = secrets.token_urlsafe(24)
        subprocess.run(
            cli + ["init", "--demo"],
            env={**os.environ, "PACKPILOT_PASSWORD": password},
            check=True,
            stdout=subprocess.DEVNULL,
            timeout=10,
        )
        catalog = Catalog(root)

        def spawn(args):
            proc = subprocess.Popen(
                cli + args, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True
            )

            def close():
                if proc.poll() is None:
                    proc.terminate()
                try:
                    proc.communicate(timeout=6)
                except subprocess.TimeoutExpired:
                    proc.kill()
                    proc.communicate()

            stack.callback(close)
            return proc

        def launch_http():
            proc = spawn(["serve", "--port", "0"])
            line = proc.stdout.readline()
            if not line.startswith("PackPilot http://"):
                raise RuntimeError("HTTP 服务未启动: " + proc.stderr.read())
            return proc, line.strip().split(" ", 1)[1].rstrip("/")

        server, url = launch_http()
        http = build_opener(ProxyHandler({}), HTTPCookieProcessor(CookieJar()))

        def request(path, method="GET", body=None):
            content = json.dumps(body or {}).encode() if method != "GET" else None
            req = Request(
                url + path,
                data=content,
                method=method,
                headers={"Content-Type": "application/json"},
            )
            with http.open(req, timeout=5) as response:
                raw = response.read()
                return (
                    json.loads(raw)
                    if response.headers.get_content_type() == "application/json"
                    else raw
                )

        def route(path, method="GET", body=None):
            return request("/api/v1" + path, method, body)

        assert b"PackPilot" in request("/")
        route("/login", "POST", {"username": "admin", "password": password})
        capture = spawn(["record", "--segment-seconds", "0.5"])

        def rows():
            return catalog.history("station-3", 0, time.time_ns() // 1_000_000 + 1)

        until(lambda: len({r["source_id"] for r in rows()}) == 2)
        job = route(
            "/stations/station-3/scan",
            "POST",
            {"event_id": "smoke-one", "order_no": "PP-31"},
        )["job"]

        # Central management is gone while capture keeps writing both sources.
        server.terminate()
        server.wait(timeout=5)
        prior = {s: sum(r["source_id"] == s for r in rows()) for s in ("aux", "main")}
        until(
            lambda: all(
                sum(r["source_id"] == s for r in rows()) > prior[s] + 1 for s in prior
            )
        )
        server, url = launch_http()
        route("/stations/station-3/finish", "POST", {"job_id": job["id"]})

        # Independent source control. The primary continues while the auxiliary stops.
        route("/sources/aux", "PATCH", {"enabled": False})
        until(
            lambda: any(
                s["id"] == "aux" and s["state"] == "offline" for s in catalog.sources()
            )
        )
        stopped = rows()
        until(
            lambda: sum(r["source_id"] == "main" for r in rows())
            >= sum(r["source_id"] == "main" for r in stopped) + 2
        )
        assert sum(r["source_id"] == "aux" for r in rows()) == sum(
            r["source_id"] == "aux" for r in stopped
        )
        route("/sources/aux", "PATCH", {"enabled": True})
        until(
            lambda: sum(r["source_id"] == "aux" for r in rows())
            > sum(r["source_id"] == "aux" for r in stopped)
        )
        capture.terminate()
        capture.wait(timeout=8)
        capture = spawn(["record", "--segment-seconds", "0.5"])
        count = len(rows())
        until(lambda: len(rows()) >= count + 2)

        assert route("/jobs?order_no=PP-31")["jobs"][0]["id"] == job["id"]
        detail = route("/jobs/" + job["id"] + "/segments")
        # Use a full interior segment to avoid a millisecond-only boundary overlap.
        segment = next(
            s for s in detail["segments"] if s["to_ms"] - s["from_ms"] >= 490
        )
        media = request(segment["media_url"])
        assert media.startswith(b"GIF89a") and media.endswith(b";")
        hot = catalog.resolve(segment["id"])
        route("/segments/" + segment["id"] + "/archive", "POST")
        assert not hot.exists()
        server.terminate()
        server.wait(timeout=5)
        server, url = launch_http()
        archived = route("/jobs/" + job["id"] + "/segments")["segments"]
        assert any(
            s["id"] == segment["id"] and s["tier"] == "archive" for s in archived
        )
        assert request(segment["media_url"]) == media
        print(
            "PASS · real HTTP login, scan, dual recording across API outage, single-source stop/restart, "
            "recorder restart, archive hot removal and original authorized readback"
        )


if __name__ == "__main__":
    main()
