"""Same-origin local management API. Recording can continue with this process stopped."""

from __future__ import annotations

from collections import deque
from contextlib import contextmanager
from http import HTTPStatus
from http.cookies import CookieError, SimpleCookie
import json
import logging
from pathlib import Path
import re
import sqlite3
import threading
import time
from urllib.parse import parse_qs, urlencode, urlsplit
import uuid

from .catalog import Catalog
from .management import Management, Problem, now_ms
from .projection import Projection


PREFIX = "/api/v1"
STATIC = Path(__file__).with_name("static")
ID = re.compile(r"[A-Za-z0-9_-]{1,80}\Z")
MIME = {
    ".gif": "image/gif",
    ".mp4": "video/mp4",
    ".webm": "video/webm",
    ".mkv": "video/x-matroska",
    ".ts": "video/mp2t",
    ".avi": "video/x-msvideo",
}
DAY = 86400000


def field(body, name, maximum=200):
    value = body.get(name)
    if not isinstance(value, str) or not value.strip() or len(value) > maximum:
        raise Problem(400, f"{name} 需要有效文本")
    return value.strip()


def identifier(value):
    if not isinstance(value, str) or not ID.fullmatch(value):
        raise Problem(400, "标识仅接受字母、数字、下划线和短横线")
    return value


def boolean(body, name, default):
    value = body.get(name, default)
    if type(value) is not bool:
        raise Problem(400, f"{name} 需要布尔值")
    return value


def int_arg(qs, key):
    try:
        value = int(qs[key][0])
        if not 0 <= value < 2**62:
            raise ValueError
        return value
    except (KeyError, ValueError, IndexError):
        raise Problem(400, f"无效的 {key}") from None


def query_range(qs):
    start, end = int_arg(qs, "start_ms"), int_arg(qs, "end_ms")
    if not 0 < end - start <= 31 * DAY:
        raise Problem(400, "时间范围应大于零且在 31 天以内")
    return start, end


def json_bytes(value):
    return json.dumps(value, ensure_ascii=False, separators=(",", ":")).encode()


def validate_uri(root, uri):
    if uri.startswith("demo://") and ID.fullmatch(uri[7:]):
        return
    if uri.startswith("file:"):
        from .recorder import local_sample

        try:
            local_sample(root, uri)
        except ValueError as exc:
            raise Problem(400, str(exc)) from exc
        return
    parsed = urlsplit(uri)
    if (
        parsed.scheme not in {"rtsp", "rtsps"}
        or not parsed.hostname
        or any(c.isspace() for c in uri)
    ):
        raise Problem(400, "来源须为 demo://名称、file:相对路径或 RTSP 地址")


class Application:
    def __init__(self, root, health_timeout=65):
        self.root = Path(root).resolve()
        self.mgmt = Management(self.root)
        self._catalog = None
        self.catalog_lock = threading.Lock()
        self.projection = Projection(self.root)
        self.health_timeout_ms = int(health_timeout * 1000)
        self.login_lock = threading.Lock()
        self.login_failures = {}

    @property
    def catalog(self):
        if self._catalog is None:
            with self.catalog_lock:
                if self._catalog is None:
                    self._catalog = Catalog(self.root)
        return self._catalog

    @contextmanager
    def evidence_operation(self):
        # Serialize hold and archive decisions across API processes. This separate
        # SQLite lock lets scanners continue writing to the management database.
        gate = sqlite3.connect(self.root / "maintenance.sqlite3", timeout=30)
        try:
            gate.execute("BEGIN IMMEDIATE")
            yield
        finally:
            gate.close()

    def source_states(self, sid):
        at = now_ms()
        try:
            ids = {r["source_id"] for r in self.catalog.bindings(sid, at, at + 1)}
            sources = self.catalog.sources()
        except (OSError, sqlite3.DatabaseError):
            # Apply the warehouse's explicit unknown-coverage rule during a
            # catalogue outage. An unavailable heartbeat cannot confirm a stop.
            return [], "unknown"
        result = []
        for source in sources:
            if source["id"] not in ids:
                continue
            state = self.effective_state(source, at)
            result.append({"id": source["id"], "name": source["name"], "state": state})
        if any(row["state"] == "recording" for row in result):
            coverage = "recording"
        elif result and all(row["state"] == "offline" for row in result):
            coverage = "offline"
        else:
            coverage = "unknown"
        return result, coverage

    def effective_state(self, source, at):
        if not source["enabled"]:
            return "offline"
        if (
            not source.get("updated_ms")
            or at - source["updated_ms"] > self.health_timeout_ms
        ):
            return "unknown"
        return source["state"]

    def monitor(self, stop):
        while not stop.wait(0.8):
            try:
                with self.mgmt.connection() as db:
                    ids = [
                        r[0]
                        for r in db.execute(
                            "SELECT station_id FROM jobs WHERE end_ms IS NULL"
                        )
                    ]
                for sid in ids:
                    self.mgmt.reconcile(sid, self.source_states(sid)[1])
                self.projection.sync(self.catalog)
            except (OSError, sqlite3.Error, ValueError):
                logging.exception("工位状态暂不可用")

    def station_list(self, user):
        with self.mgmt.connection() as db:
            stations = []
            for row in db.execute("SELECT * FROM stations ORDER BY id"):
                sid = row["id"]
                if user.stations is not None and sid not in user.stations:
                    continue
                sources, coverage = self.source_states(sid)
                current = (
                    self.mgmt.current(db, sid) if user.allowed("work", sid) else None
                )
                stations.append(
                    {
                        **dict(row),
                        "sources": sources,
                        "coverage": coverage,
                        "current": current,
                    }
                )
            link_hold = db.execute("SELECT link_hold FROM settings").fetchone()[0]
            return {"stations": stations, "link_hold": bool(link_hold)}

    def get_job(self, user, jid, action="order"):
        with self.mgmt.connection() as db:
            db.execute("BEGIN")
            return self.authorized_job(db, user, jid, action)

    def authorized_job(self, db, user, jid, action="order"):
        user.require(action)
        row = db.execute("SELECT * FROM jobs WHERE id=?", (jid,)).fetchone()
        if not row:
            raise Problem(404, "找不到可访问的作业")
        legs = self.legs(db, jid)
        if not legs or not all(user.allowed(action, leg["station_id"]) for leg in legs):
            raise Problem(404, "找不到可访问的作业")
        return {**dict(row), "legs": legs}

    @staticmethod
    def legs(db, jid):
        return [
            dict(r)
            for r in db.execute(
                "SELECT station_id,start_ms,end_ms FROM job_legs WHERE job_id=? ORDER BY start_ms",
                (jid,),
            )
        ]

    def job_window(self, user, job):
        at = now_ms()
        result = {
            "segments": [],
            "gaps": [],
            "index_state": "ready",
            "coverage_basis": "录像目录实际登记区间",
        }
        rows = None
        if job["end_ms"] is not None:
            rows = self.projection.rows_for_job(job["id"], self.catalog)
            if rows is None:
                self.projection.sync(self.catalog, limit=16)
                rows = self.projection.rows_for_job(job["id"], self.catalog)
            if rows is None:
                return {
                    **result,
                    "index_state": "recovering",
                    "message": "录像索引正在恢复，请稍后重试",
                }
        for leg in job["legs"]:
            sid, start, end = leg["station_id"], leg["start_ms"], leg["end_ms"] or at
            selected = (
                None
                if rows is None
                else [
                    r
                    for r in rows
                    if r["station_id"] == sid
                    and start <= r["from_ms"] < r["to_ms"] <= end
                ]
            )
            window = self.timeline(user, sid, start, end, job["id"], rows=selected)
            for key in ("segments", "gaps"):
                result[key].extend(
                    {**entry, "station_id": leg["station_id"]} for entry in window[key]
                )
        return result

    def may_view_source(self, user, source, start, end):
        stations = self.catalog.camera_stations(source, start, end)
        if len(stations) <= 1:
            return True
        return user.allowed("shared") and (
            user.stations is None or stations <= user.stations
        )

    def timeline(self, user, sid, start, end, job_id=None, *, rows=None):
        if rows is None:
            rows = self.catalog.history(sid, start, end) if start < end else []
        segments = []
        for item in rows:
            query = {"start_ms": item["from_ms"], "end_ms": item["to_ms"]}
            if job_id:
                query["job_id"] = job_id
            else:
                query["station_id"] = sid
            visible = self.may_view_source(
                user, item["source_id"], item["from_ms"], item["to_ms"]
            )
            segments.append(
                {
                    **{
                        k: item[k]
                        for k in (
                            "id",
                            "source_id",
                            "camera_id",
                            "role",
                            "from_ms",
                            "to_ms",
                            "tier",
                        )
                    },
                    "mime": MIME.get(
                        item["suffix"].lower(), "application/octet-stream"
                    ),
                    "visibility": "allowed" if visible else "restricted",
                    "media_url": f"{PREFIX}/media/{item['id']}?" + urlencode(query)
                    if visible
                    else None,
                }
            )
        gaps = []
        for binding in self.catalog.bindings(sid, start, end) if start < end else []:
            left = max(start, binding["start_ms"])
            right = min(
                end, binding["end_ms"] if binding["end_ms"] is not None else end
            )
            intervals = sorted(
                (r["from_ms"], r["to_ms"])
                for r in segments
                if r["source_id"] == binding["source_id"]
            )
            for low, high in intervals:
                if high <= left or low >= right:
                    continue
                if low > left:
                    gaps.append(
                        {
                            "source_id": binding["source_id"],
                            "from_ms": left,
                            "to_ms": low,
                        }
                    )
                left = max(left, high)
            if left < right:
                gaps.append(
                    {"source_id": binding["source_id"], "from_ms": left, "to_ms": right}
                )
        return {
            "segments": segments,
            "gaps": gaps,
            "coverage_basis": "录像目录实际登记区间",
        }

    def findings(self, db, jid):
        row = db.execute(
            "SELECT * FROM findings WHERE job_id=? ORDER BY at_ms DESC,rowid DESC LIMIT 1",
            (jid,),
        ).fetchone()
        held_ids = [
            r[0]
            for r in db.execute("SELECT segment_id FROM holds WHERE job_id=?", (jid,))
        ]
        finding = None
        if row:
            finding = dict(row)
            finding["snapshot"] = json.loads(finding["snapshot"])
        return {
            "fixed": bool(row),
            "held": bool(held_ids),
            "held_segment_ids": held_ids,
            "finding": finding,
        }

    def job_detail(self, user, jid):
        with self.mgmt.connection() as db:
            db.execute("BEGIN")
            job = self.authorized_job(db, user, jid)
            result = self.job_window(user, job)
            result.update(self.findings(db, jid))
            result["events"] = [
                dict(r)
                for r in db.execute(
                    "SELECT at_ms,kind,detail FROM job_events WHERE job_id=? ORDER BY seq",
                    (jid,),
                )
            ]
        result["job"] = job
        return result

    def evidence(self, user, jid, action, body):
        job = self.get_job(user, jid)
        sid = job["station_id"]
        user.require(action, sid)
        note = body.get("note", "")
        if not isinstance(note, str) or len(note) > 4000:
            raise Problem(400, "说明过长")
        with self.evidence_operation():
            window = self.job_window(user, job)
            if window.get("index_state") == "recovering":
                raise Problem(409, "录像索引正在恢复，请稍后重试")
            ids = {s["id"] for s in window["segments"] if s["visibility"] == "allowed"}
            for s in window["segments"]:
                s.pop("media_url")
            with self.mgmt.connection(True) as db:
                if self.authorized_job(db, user, jid) != job:
                    raise Problem(409, "作业已变化，请刷新后重新核实")
                return self.save_finding_or_hold(
                    db, user, jid, sid, action, note, window, ids
                )

    def save_finding_or_hold(self, db, user, jid, sid, action, note, window, ids):
        at = now_ms()
        linked = db.execute("SELECT link_hold FROM settings").fetchone()[0]
        if action == "fix":
            db.execute(
                "INSERT INTO findings VALUES (?,?,?,?,?,?)",
                (
                    uuid.uuid4().hex,
                    jid,
                    user.username,
                    at,
                    note,
                    json.dumps(window, ensure_ascii=False),
                ),
            )
            self.mgmt.audit(db, user.username, "finding.fix", jid)
        requested = action == "hold" or (action == "fix" and linked)
        message = "查证结果已固定" if action == "fix" else ""
        if requested:
            if not user.allowed("hold", sid):
                message += "；此账号没有保全权限"
            elif not ids:
                message += "；当前没有可保全的原片"
            else:
                db.executemany(
                    "INSERT OR IGNORE INTO holds VALUES (?,?,?,?)",
                    [(jid, seg, user.username, at) for seg in ids],
                )
                self.mgmt.audit(db, user.username, "evidence.hold", jid, str(len(ids)))
                message += "；本次引用的原片已保全"
        return {**self.findings(db, jid), "message": message.lstrip("；")}

    def media(self, user, seg_id, qs):
        start, end = query_range(qs)
        if "job_id" in qs:
            job = self.get_job(user, qs["job_id"][0])
            allowed_leg = next(
                (
                    leg
                    for leg in job["legs"]
                    if leg["start_ms"] <= start < end <= (leg["end_ms"] or now_ms())
                ),
                None,
            )
            if not allowed_leg:
                raise Problem(403, "请求超出作业可见时段")
            sid = allowed_leg["station_id"]
        else:
            sid = qs.get("station_id", [""])[0]
            user.require("history", sid)
        rows = self.catalog.history(sid, start, end)
        if not any(
            r["id"] == seg_id and r["from_ms"] == start and r["to_ms"] == end
            for r in rows
        ):
            raise Problem(404, "找不到该区间可访问的片段")
        seg = self.catalog.segment(seg_id)
        if not self.may_view_source(user, seg["source_id"], start, end):
            raise Problem(403, "共享视角需要额外授权及所覆盖工位的访问范围")
        with self.catalog.open_segment(seg_id) as stream:
            from .recorder import clip_media

            return clip_media(stream, seg["start_ms"], seg["end_ms"], start, end)

    def login(self, body, env, headers):
        key = env.get("REMOTE_ADDR", "local")
        with self.login_lock:
            now = time.monotonic()
            attempts = self.login_failures.setdefault(key, deque())
            while attempts and attempts[0] < now - 60:
                attempts.popleft()
            if len(attempts) >= 12:
                raise Problem(429, "尝试过于频繁，请稍后再试")
            attempts.append(now)
        token = self.mgmt.login(body.get("username"), body.get("password"))
        with self.login_lock:
            self.login_failures.pop(key, None)
        cookie = f"pp_session={token}; HttpOnly; SameSite=Strict; Path=/; Max-Age=43200"
        if env.get("wsgi.url_scheme") == "https":
            cookie += "; Secure"
        headers.append(("Set-Cookie", cookie))
        return {"username": body["username"]}

    def dispatch(self, method, path, qs, body, env, headers):
        if path == "/health" and method == "GET":
            return {"status": "ok", "service": "management"}
        if path == "/login" and method == "POST":
            return self.login(body, env, headers)
        if path == "/node/heartbeat" and method == "POST":
            auth = env.get("HTTP_AUTHORIZATION", "")
            if not auth.startswith("Bearer "):
                raise Problem(401, "需要节点身份")
            return self.mgmt.heartbeat(auth[7:])
        jar = SimpleCookie()
        try:
            jar.load(env.get("HTTP_COOKIE", ""))
        except CookieError:
            raise Problem(401, "请登录") from None
        token = jar["pp_session"].value if "pp_session" in jar else ""
        user = self.mgmt.principal(token)
        if path == "/me" and method == "GET":
            return {
                "username": user.username,
                "permissions": sorted(user.permissions),
                "stations": sorted(user.stations)
                if user.stations is not None
                else None,
            }
        if path == "/logout" and method == "POST":
            self.mgmt.logout(token)
            headers.append(
                (
                    "Set-Cookie",
                    "pp_session=; Path=/; HttpOnly; SameSite=Strict; Max-Age=0",
                )
            )
            return {"ok": True}
        if path == "/stations" and method == "GET":
            return self.station_list(user)
        if path == "/jobs" and method == "GET":
            user.require("order")
            order = qs.get("order_no", [""])[0]
            if not order or len(order) > 200:
                raise Problem(400, "请输入完整单号")
            with self.mgmt.connection() as db:
                db.execute("BEGIN")
                return {
                    "jobs": [
                        dict(r)
                        for r in db.execute(
                            "SELECT * FROM jobs WHERE order_no=? ORDER BY start_ms DESC",
                            (order,),
                        )
                        if all(
                            user.allowed("order", leg["station_id"])
                            for leg in self.legs(db, r["id"])
                        )
                    ]
                }
        if path == "/settings" and method == "PUT":
            user.require("admin")
            linked = boolean(body, "link_hold", False)
            with self.mgmt.connection(True) as db:
                db.execute("UPDATE settings SET link_hold=?", (linked,))
                self.mgmt.audit(db, user.username, "settings", "local", str(linked))
            return {"link_hold": linked}
        if path == "/audit" and method == "GET":
            user.require("admin")
            with self.mgmt.connection() as db:
                return {
                    "events": [
                        dict(r)
                        for r in db.execute(
                            "SELECT * FROM audit ORDER BY seq DESC LIMIT 200"
                        )
                    ]
                }
        if path == "/sources" and method == "GET":
            user.require("admin")
            return {
                "sources": [
                    {
                        **{
                            k: s[k]
                            for k in (
                                "id",
                                "camera_id",
                                "name",
                                "enabled",
                                "detail",
                                "updated_ms",
                            )
                        },
                        "state": self.effective_state(s, now_ms()),
                    }
                    for s in self.catalog.sources()
                ]
            }
        if path == "/sources" and method == "POST":
            user.require("admin")
            source = identifier(field(body, "id"))
            sid = identifier(field(body, "station_id"))
            uri = field(body, "uri", 2048)
            validate_uri(self.root, uri)
            name = field(body, "name")
            enabled = boolean(body, "enabled", True)
            camera_id = identifier(body["camera_id"]) if "camera_id" in body else None
            role = body.get("role", "primary")
            if role not in ("primary", "auxiliary"):
                raise Problem(400, "视角须为 primary 或 auxiliary")
            with self.mgmt.connection(True) as db:
                self.station_exists(db, sid)
                self.catalog.put_source(source, name, uri, enabled, camera_id=camera_id)
                if not self.bound(sid, source):
                    self.catalog.bind(sid, source, now_ms(), role=role)
                self.mgmt.audit(db, user.username, "source.configure", source, sid)
            return {"id": source}
        parts = path.strip("/").split("/")
        if len(parts) == 2 and parts[0] == "sources" and method == "PATCH":
            user.require("admin")
            source = identifier(parts[1])
            with self.mgmt.connection(True) as db:
                old = next(
                    (s for s in self.catalog.sources() if s["id"] == source), None
                )
                if old is None:
                    raise Problem(404, "找不到来源")
                self.catalog.put_source(
                    source,
                    old["name"],
                    old["uri"],
                    boolean(body, "enabled", True),
                    camera_id=old["camera_id"],
                )
                self.mgmt.audit(db, user.username, "source.enable", source)
            return {"id": source}
        if len(parts) >= 2 and parts[0] == "stations":
            return self.station_request(user, parts[1:], method, body, qs)
        if len(parts) == 3 and parts[0] == "jobs":
            jid, action = parts[1:]
            if method == "POST" and action == "transfer":
                destination = identifier(field(body, "station_id"))
                user.require("work", destination)
                return self.mgmt.transfer(
                    user, jid, destination, self.source_states(destination)[1]
                )
            if method == "GET" and action == "segments":
                return self.job_detail(user, jid)
            if method == "POST" and action in {"fix", "hold"}:
                return self.evidence(user, jid, action, body)
        if len(parts) == 2 and parts[0] == "media" and method == "GET":
            return self.media(user, parts[1], qs)
        if (
            len(parts) == 3
            and parts[0] == "segments"
            and parts[2] == "archive"
            and method == "POST"
        ):
            user.require("admin")
            with self.evidence_operation():
                operation = uuid.uuid4().hex
                with self.mgmt.connection(True) as db:
                    if db.execute(
                        "SELECT 1 FROM holds WHERE segment_id=?", (parts[1],)
                    ).fetchone():
                        raise Problem(409, "原片已保全")
                    self.mgmt.audit(
                        db,
                        user.username,
                        "segment.archive.request",
                        parts[1],
                        operation,
                    )
                seg = self.catalog.archive(parts[1])
                with self.mgmt.connection(True) as db:
                    self.mgmt.audit(
                        db, user.username, "segment.archive", parts[1], operation
                    )
                return {"id": seg["id"], "tier": seg["tier"]}
        raise Problem(404, "接口不存在")

    def bound(self, sid, source):
        at = now_ms()
        return any(
            r["source_id"] == source for r in self.catalog.bindings(sid, at, at + 1)
        )

    @staticmethod
    def station_exists(db, sid):
        if not db.execute("SELECT 1 FROM stations WHERE id=?", (sid,)).fetchone():
            raise Problem(404, "工位不存在")

    def station_request(self, user, parts, method, body, qs):
        sid = identifier(parts[0])
        action = parts[1:]
        if not action and method == "PUT":
            user.require("admin")
            rules = [body.get(k, "pause") for k in ("stopped", "unknown", "during")]
            if any(r not in ("pause", "allow") for r in rules):
                raise Problem(400, "无效的工位策略")
            with self.mgmt.connection(True) as db:
                db.execute(
                    """INSERT INTO stations(id,name,stopped,unknown,during) VALUES(?,?,?,?,?)
                    ON CONFLICT(id) DO UPDATE SET name=excluded.name,stopped=excluded.stopped,
                    unknown=excluded.unknown,during=excluded.during""",
                    (sid, field(body, "name"), *rules),
                )
                self.mgmt.audit(
                    db, user.username, "station.configure", sid, json.dumps(rules)
                )
            return {"id": sid}
        if (
            action
            and action[0] == "bindings"
            and (
                (len(action) == 1 and method == "POST")
                or (len(action) == 2 and method == "PUT")
            )
        ):
            user.require("admin")
            source = identifier(
                field(body, "source_id") if len(action) == 1 else action[1]
            )
            with self.mgmt.connection(True) as db:
                self.station_exists(db, sid)
                if boolean(body, "bound", True):
                    if not self.bound(sid, source):
                        self.catalog.bind(
                            sid, source, now_ms(), role=body.get("role", "primary")
                        )
                else:
                    self.catalog.unbind(sid, source, now_ms())
                self.mgmt.audit(db, user.username, "station.bind", sid, source)
            return {"id": sid, "source_id": source}
        if action == ["segments"] and method == "GET":
            user.require("history", sid)
            with self.mgmt.connection() as db:
                self.station_exists(db, sid)
            start, end = query_range(qs)
            return self.timeline(user, sid, start, end)
        if method == "POST" and action in (["scan"], ["finish"], ["resume"]):
            user.require("work", sid)
            _, coverage = self.source_states(sid)
            self.mgmt.reconcile(sid, coverage)
            if action == ["scan"]:
                occurred = body.get("occurred_ms")
                if occurred is not None and (
                    type(occurred) is not int or not 0 < occurred < 2**62
                ):
                    raise Problem(400, "扫码时间无效")
                return self.mgmt.scan(
                    sid,
                    user,
                    identifier(field(body, "event_id")),
                    field(body, "order_no"),
                    occurred,
                    boolean(body, "offline", False),
                    coverage,
                )
            with self.mgmt.connection(True) as db:
                current = self.mgmt.current(db, sid)
                if not current:
                    raise Problem(409, "当前没有作业")
                if current["id"] != identifier(field(body, "job_id")):
                    raise Problem(409, "工位上的作业已变化，请刷新后再操作")
                at = max(now_ms(), current["start_ms"] + 1)
                if action == ["finish"]:
                    self.mgmt.end(db, current, at)
                    return {"message": "作业已结束，工位继续录像", "job": None}
                if current["status"] != "paused" or coverage != "recording":
                    raise Problem(409, "需要已暂停的作业和可确认的录像来源")
                db.execute(
                    "UPDATE jobs SET status='active' WHERE id=?", (current["id"],)
                )
                self.mgmt.job_event(db, current["id"], "resumed", coverage, at)
                return {"message": "原作业已续作", "job": self.mgmt.current(db, sid)}
        raise Problem(404, "接口不存在")

    def __call__(self, env, start_response):
        headers = [
            ("X-Content-Type-Options", "nosniff"),
            ("Cache-Control", "no-store"),
            ("Referrer-Policy", "no-referrer"),
            ("X-Frame-Options", "DENY"),
            (
                "Content-Security-Policy",
                "default-src 'self'; img-src 'self' blob:; media-src 'self' blob:; object-src 'none'; frame-ancestors 'none'; base-uri 'none'",
            ),
        ]
        method = env.get("REQUEST_METHOD", "GET")
        path = env.get("PATH_INFO", "/")
        mime = "application/json; charset=utf-8"
        status = 200
        try:
            if path.startswith(PREFIX + "/"):
                raw = {}
                if method in {"POST", "PUT", "PATCH", "DELETE"}:
                    if (
                        env.get("CONTENT_TYPE", "").split(";")[0].strip()
                        != "application/json"
                    ):
                        raise Problem(415, "请求需使用 JSON")
                    origin = env.get("HTTP_ORIGIN")
                    if origin and (
                        urlsplit(origin).netloc != env.get("HTTP_HOST")
                        or urlsplit(origin).scheme != env.get("wsgi.url_scheme", "http")
                    ):
                        raise Problem(403, "来源不匹配")
                    size = int(env.get("CONTENT_LENGTH") or "0")
                    if not 0 <= size <= 65536:
                        raise Problem(413, "请求过大")
                    raw = json.loads(env["wsgi.input"].read(size) or b"{}")
                    if not isinstance(raw, dict):
                        raise Problem(400, "需要 JSON 对象")
                result = self.dispatch(
                    method,
                    path[len(PREFIX) :],
                    parse_qs(env.get("QUERY_STRING", ""), max_num_fields=16),
                    raw,
                    env,
                    headers,
                )
                if isinstance(result, tuple):
                    mime, payload = result
                else:
                    payload = json_bytes(result)
            elif method == "GET" and path in {
                "/",
                "/static/style.css",
                "/static/app.js",
            }:
                filename = "index.html" if path == "/" else path.rsplit("/", 1)[1]
                mime = {
                    "index.html": "text/html",
                    "app.js": "text/javascript",
                    "style.css": "text/css",
                }[filename] + "; charset=utf-8"
                payload = (STATIC / filename).read_bytes()
            else:
                raise Problem(404, "页面不存在")
        except Problem as e:
            status = e.status
            payload = json_bytes({"error": str(e)})
        except KeyError:
            status = 404
            payload = json_bytes({"error": "找不到可用记录"})
        except (ValueError, UnicodeError):
            status = 400
            payload = json_bytes({"error": "请求参数或数据格式无效"})
        except sqlite3.IntegrityError:
            status = 409
            payload = json_bytes({"error": "记录冲突或关联对象不存在"})
        except (OSError, RuntimeError, sqlite3.DatabaseError):
            status = 503
            payload = json_bytes({"error": "存储、媒体处理或数据服务暂不可用"})
            logging.warning("服务暂不可用 %s %s", method, path)
        except Exception:
            status = 500
            payload = json_bytes({"error": "处理请求时发生异常"})
            logging.exception("处理失败 %s %s", method, path)
        headers.extend([("Content-Type", mime), ("Content-Length", str(len(payload)))])
        start_response(f"{status} {HTTPStatus(status).phrase}", headers)
        return [payload]
