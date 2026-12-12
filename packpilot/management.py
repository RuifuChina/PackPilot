"""Warehouse identities, permissions and packing records. UTC times are milliseconds."""

from __future__ import annotations

from contextlib import contextmanager
from dataclasses import dataclass
import hashlib
import hmac
import json
import secrets
import sqlite3
import time
import uuid
from pathlib import Path


ROLES = {
    "admin": {"admin", "work", "order", "history", "fix", "hold", "shared"},
    "worker": {"work"},
    "service": {"order", "fix"},
    "supervisor": {"work", "order", "history", "fix", "hold", "shared"},
}

SCHEMA = """
CREATE TABLE warehouses (id TEXT PRIMARY KEY, name TEXT NOT NULL);
INSERT INTO warehouses VALUES ('local','本仓');
CREATE TABLE stations (
    id TEXT PRIMARY KEY, warehouse_id TEXT NOT NULL DEFAULT 'local' REFERENCES warehouses(id),
    name TEXT NOT NULL, stopped TEXT NOT NULL, unknown TEXT NOT NULL, during TEXT NOT NULL
);
CREATE TABLE settings (id INTEGER PRIMARY KEY CHECK(id=1), link_hold INTEGER NOT NULL);
INSERT INTO settings VALUES (1,0);
CREATE TABLE users (
    username TEXT PRIMARY KEY, role TEXT NOT NULL, salt BLOB NOT NULL, digest BLOB NOT NULL,
    all_stations INTEGER NOT NULL
);
CREATE TABLE user_stations (
    username TEXT REFERENCES users(username), station_id TEXT REFERENCES stations(id),
    PRIMARY KEY (username,station_id)
);
CREATE TABLE sessions (
    token_hash BLOB PRIMARY KEY, username TEXT NOT NULL REFERENCES users(username),
    expires_ms INTEGER NOT NULL
);
CREATE INDEX sessions_expiry ON sessions(expires_ms);
CREATE TABLE nodes (
    id TEXT PRIMARY KEY, token_hash BLOB NOT NULL UNIQUE, source_id TEXT NOT NULL,
    seen_ms INTEGER
);
CREATE TABLE jobs (
    id TEXT PRIMARY KEY, order_no TEXT NOT NULL, station_id TEXT NOT NULL REFERENCES stations(id),
    start_ms INTEGER NOT NULL, end_ms INTEGER, status TEXT NOT NULL,
    start_state TEXT NOT NULL, started_by TEXT NOT NULL REFERENCES users(username)
);
CREATE INDEX job_order ON jobs(order_no,station_id,start_ms);
CREATE UNIQUE INDEX one_current ON jobs(station_id) WHERE end_ms IS NULL;
CREATE TABLE job_events (
    seq INTEGER PRIMARY KEY, job_id TEXT NOT NULL REFERENCES jobs(id),
    at_ms INTEGER NOT NULL, kind TEXT NOT NULL, detail TEXT NOT NULL
);
CREATE INDEX events_job ON job_events(job_id,seq);
CREATE TABLE scans (
    event_id TEXT PRIMARY KEY, station_id TEXT NOT NULL REFERENCES stations(id),
    username TEXT NOT NULL REFERENCES users(username), order_no TEXT NOT NULL,
    occurred_ms INTEGER NOT NULL, received_ms INTEGER NOT NULL, response TEXT NOT NULL
);
CREATE TABLE findings (
    id TEXT PRIMARY KEY, job_id TEXT NOT NULL REFERENCES jobs(id), actor TEXT NOT NULL,
    at_ms INTEGER NOT NULL, note TEXT NOT NULL, snapshot TEXT NOT NULL
);
CREATE INDEX findings_job ON findings(job_id,at_ms);
CREATE TABLE holds (
    job_id TEXT NOT NULL REFERENCES jobs(id), segment_id TEXT NOT NULL,
    actor TEXT NOT NULL, at_ms INTEGER NOT NULL, PRIMARY KEY(job_id,segment_id)
);
CREATE INDEX holds_segment ON holds(segment_id);
CREATE TABLE audit (
    seq INTEGER PRIMARY KEY, at_ms INTEGER NOT NULL, actor TEXT NOT NULL,
    action TEXT NOT NULL, object_id TEXT NOT NULL, detail TEXT NOT NULL
);
"""


def now_ms():
    return time.time_ns() // 1_000_000


class Problem(Exception):
    def __init__(self, status, message):
        super().__init__(message)
        self.status = status


def secret_hash(value):
    return hashlib.sha256(value.encode()).digest()


def password_hash(value, salt):
    return hashlib.scrypt(
        value.encode(), salt=salt, n=2**15, r=8, p=1, maxmem=64 * 1024 * 1024
    )


@dataclass(frozen=True)
class Principal:
    username: str
    permissions: frozenset[str]
    stations: frozenset[str] | None

    def allowed(self, action, station=None):
        return action in self.permissions and (
            station is None or self.stations is None or station in self.stations
        )

    def require(self, action, station=None):
        if not self.allowed(action, station):
            raise Problem(403, "当前账号没有该操作或该工位的权限")


class Management:
    def __init__(self, root):
        root = Path(root)
        root.mkdir(parents=True, exist_ok=True, mode=0o700)
        self.path = root / "management.sqlite3"
        with self.connection() as db:
            db.execute("PRAGMA journal_mode=WAL")
            db.execute("BEGIN IMMEDIATE")
            version = db.execute("PRAGMA user_version").fetchone()[0]
            if not version:
                for stmt in SCHEMA.split(";"):
                    if stmt.strip():
                        db.execute(stmt)
                db.execute("PRAGMA user_version=1")
                version = 1
            if version == 1:
                db.execute("""CREATE TABLE job_legs (
                    job_id TEXT NOT NULL REFERENCES jobs(id),
                    station_id TEXT NOT NULL REFERENCES stations(id),
                    start_ms INTEGER NOT NULL, end_ms INTEGER,
                    PRIMARY KEY(job_id,start_ms))""")
                db.execute(
                    "INSERT INTO job_legs SELECT id,station_id,start_ms,end_ms FROM jobs"
                )
                db.execute(
                    "CREATE INDEX legs_station_time ON job_legs(station_id,start_ms,end_ms)"
                )
                db.execute("PRAGMA user_version=2")
                version = 2
            if version == 2:
                db.execute("""CREATE TABLE permission_rules (
                    username TEXT NOT NULL REFERENCES users(username), action TEXT NOT NULL,
                    enabled INTEGER NOT NULL CHECK(enabled IN (0,1)), PRIMARY KEY(username,action))""")
                db.execute("PRAGMA user_version=3")
                version = 3
            if version == 3:
                db.execute(
                    "CREATE INDEX legs_station_end ON job_legs(station_id,end_ms,start_ms)"
                )
                db.execute("PRAGMA user_version=4")
                version = 4
            if version != 4:
                raise RuntimeError(f"不支持的管理库版本 {version}")
        self.path.chmod(0o600)

    @contextmanager
    def connection(self, write=False):
        db = sqlite3.connect(self.path, timeout=15, isolation_level=None)
        db.row_factory = sqlite3.Row
        try:
            db.execute("PRAGMA foreign_keys=ON")
            db.execute("PRAGMA synchronous=FULL")
            if write:
                db.execute("BEGIN IMMEDIATE")
            yield db
            db.commit()
        finally:
            db.close()

    def create_user(
        self, username, password, role, stations=None, grants=(), denies=()
    ):
        if (
            role not in ROLES
            or not username
            or len(username) > 100
            or len(password) < 12
            or len(password) > 512
        ):
            raise ValueError("账号、角色或密码无效（密码需 12–512 个字符）")
        if role == "admin" and stations is not None:
            raise ValueError("本仓管理账号需要仓库范围")
        custom = set(grants) | set(denies)
        if not custom <= ROLES["admin"] - {"admin"} or set(grants) & set(denies):
            raise ValueError("附加或移除的权限无效")
        salt = secrets.token_bytes(16)
        digest = password_hash(password, salt)
        with self.connection(True) as db:
            db.execute(
                "INSERT INTO users VALUES (?,?,?,?,?)",
                (username, role, salt, digest, stations is None),
            )
            if stations:
                db.executemany(
                    "INSERT INTO user_stations VALUES (?,?)",
                    [(username, sid) for sid in set(stations)],
                )
            db.executemany(
                "INSERT INTO permission_rules VALUES (?,?,?)",
                [(username, action, action in grants) for action in custom],
            )
            self.audit(db, "local-cli", "user.create", username, role)

    def login(self, username, password):
        if (
            not isinstance(username, str)
            or not isinstance(password, str)
            or len(password) > 512
        ):
            raise Problem(401, "账号或密码不正确")
        with self.connection() as db:
            user = db.execute(
                "SELECT * FROM users WHERE username=?", (username,)
            ).fetchone()
        candidate = password_hash(password, user["salt"] if user else bytes(16))
        if not user or not hmac.compare_digest(user["digest"], candidate):
            raise Problem(401, "账号或密码不正确")
        token = secrets.token_urlsafe(32)
        with self.connection(True) as db:
            db.execute("DELETE FROM sessions WHERE expires_ms <= ?", (now_ms(),))
            db.execute(
                "INSERT INTO sessions VALUES (?,?,?)",
                (secret_hash(token), username, now_ms() + 12 * 3600 * 1000),
            )
            self.audit(db, username, "login", username)
        return token

    def principal(self, token):
        with self.connection() as db:
            row = db.execute(
                """SELECT u.* FROM sessions s JOIN users u USING(username)
                WHERE s.token_hash=? AND s.expires_ms>?""",
                (secret_hash(token), now_ms()),
            ).fetchone()
            if not row:
                raise Problem(401, "请登录")
            scope = (
                None
                if row["all_stations"]
                else frozenset(
                    r[0]
                    for r in db.execute(
                        "SELECT station_id FROM user_stations WHERE username=?",
                        (row["username"],),
                    )
                )
            )
            permissions = set(ROLES[row["role"]])
            for rule in db.execute(
                "SELECT action,enabled FROM permission_rules WHERE username=?",
                (row["username"],),
            ):
                if rule["enabled"]:
                    permissions.add(rule["action"])
                else:
                    permissions.discard(rule["action"])
            return Principal(row["username"], frozenset(permissions), scope)

    def logout(self, token):
        with self.connection(True) as db:
            db.execute("DELETE FROM sessions WHERE token_hash=?", (secret_hash(token),))

    def issue_node(self, node_id, source_id):
        token = secrets.token_urlsafe(32)
        with self.connection(True) as db:
            db.execute(
                """INSERT INTO nodes VALUES (?,?,?,NULL) ON CONFLICT(id) DO UPDATE
                SET token_hash=excluded.token_hash,source_id=excluded.source_id,seen_ms=NULL""",
                (node_id, secret_hash(token), source_id),
            )
            self.audit(db, "local-cli", "node.issue", node_id, source_id)
        return token

    def heartbeat(self, token):
        with self.connection(True) as db:
            node = db.execute(
                "SELECT id,source_id FROM nodes WHERE token_hash=?",
                (secret_hash(token),),
            ).fetchone()
            if not node:
                raise Problem(401, "节点身份无效")
            seen = now_ms()
            db.execute("UPDATE nodes SET seen_ms=? WHERE id=?", (seen, node["id"]))
            return {**dict(node), "seen_ms": seen}

    @staticmethod
    def audit(db, actor, action, object_id, detail=""):
        db.execute(
            "INSERT INTO audit(at_ms,actor,action,object_id,detail) VALUES (?,?,?,?,?)",
            (now_ms(), actor, action, object_id, detail),
        )

    @staticmethod
    def job_event(db, job_id, kind, detail, at_ms):
        db.execute(
            "INSERT INTO job_events(job_id,at_ms,kind,detail) VALUES (?,?,?,?)",
            (job_id, at_ms, kind, detail),
        )

    @staticmethod
    def current(db, sid):
        row = db.execute(
            "SELECT * FROM jobs WHERE station_id=? AND end_ms IS NULL", (sid,)
        ).fetchone()
        return dict(row) if row else None

    def scan(self, sid, user, event, order, occurred, offline, coverage):
        user.require("work", sid)
        with self.connection(True) as db:
            previous = db.execute(
                "SELECT * FROM scans WHERE event_id=?", (event,)
            ).fetchone()
            if previous:
                if (
                    previous["station_id"],
                    previous["username"],
                    previous["order_no"],
                ) != (sid, user.username, order):
                    raise Problem(409, "该事件编号已关联其他操作")
                return json.loads(previous["response"])
            station = db.execute("SELECT * FROM stations WHERE id=?", (sid,)).fetchone()
            if not station:
                raise Problem(404, "找不到工位")
            at = now_ms()
            occurred = at if occurred is None else occurred
            current = self.current(db, sid)
            result = {"accepted": False, "pending": False, "job": current}
            if offline or abs(at - occurred) > 30000:
                result.update(
                    pending=True, message="原始扫码已登记，离线时的受理情况待核实"
                )
            elif (
                coverage != "recording"
                and station["stopped" if coverage == "offline" else "unknown"]
                == "pause"
            ):
                result["message"] = (
                    "全部来源已停录，暂缓新单"
                    if coverage == "offline"
                    else "录像待核实，暂缓新单"
                )
            elif current and current["status"] == "paused":
                result["message"] = "当前作业已暂停，请先续作或结束"
            elif current and current["order_no"] == order:
                result.update(accepted=True, message="当前已是此单")
            else:
                if current:
                    at = self.end(db, current, at)
                jid = uuid.uuid4().hex
                db.execute(
                    "INSERT INTO jobs VALUES (?,?,?,?,NULL,'active',?,?)",
                    (jid, order, sid, at, coverage, user.username),
                )
                db.execute("INSERT INTO job_legs VALUES (?,?,?,NULL)", (jid, sid, at))
                self.job_event(db, jid, "started", coverage, at)
                result.update(
                    accepted=True,
                    job=self.current(db, sid),
                    message={
                        "recording": "已接单",
                        "unknown": "已接单，录像待核实",
                        "offline": "已接单，当前无录像保障",
                    }[coverage],
                )
            db.execute(
                "INSERT INTO scans VALUES (?,?,?,?,?,?,?)",
                (
                    event,
                    sid,
                    user.username,
                    order,
                    occurred,
                    at,
                    json.dumps(result, ensure_ascii=False),
                ),
            )
            return result

    def end(self, db, job, at):
        last = db.execute(
            "SELECT MAX(start_ms) FROM job_legs WHERE job_id=?", (job["id"],)
        ).fetchone()[0]
        at = max(at, last + 1)
        db.execute(
            "UPDATE jobs SET end_ms=?,status='finished' WHERE id=?", (at, job["id"])
        )
        db.execute(
            "UPDATE job_legs SET end_ms=? WHERE job_id=? AND end_ms IS NULL",
            (at, job["id"]),
        )
        self.job_event(db, job["id"], "finished", "", at)
        return at

    def transfer(self, user, jid, destination, coverage):
        user.require("work", destination)
        with self.connection(True) as db:
            job = db.execute("SELECT * FROM jobs WHERE id=?", (jid,)).fetchone()
            if not job or not user.allowed("work", job["station_id"]):
                raise Problem(404, "找不到可操作的作业")
            if not db.execute(
                "SELECT 1 FROM stations WHERE id=?", (destination,)
            ).fetchone():
                raise Problem(404, "目标工位不存在")
            if (
                job["status"] != "paused"
                or coverage != "recording"
                or self.current(db, destination)
            ):
                raise Problem(409, "仅可将暂停作业转到空闲且确认在录的工位")
            leg = db.execute(
                "SELECT start_ms FROM job_legs WHERE job_id=? AND end_ms IS NULL",
                (jid,),
            ).fetchone()
            at = max(now_ms(), leg[0] + 1)
            db.execute(
                "UPDATE job_legs SET end_ms=? WHERE job_id=? AND end_ms IS NULL",
                (at, jid),
            )
            db.execute(
                "INSERT INTO job_legs VALUES (?,?,?,NULL)", (jid, destination, at)
            )
            db.execute(
                "UPDATE jobs SET station_id=?,status='active' WHERE id=?",
                (destination, jid),
            )
            self.job_event(
                db, jid, "transferred", job["station_id"] + " → " + destination, at
            )
            self.job_event(db, jid, "resumed", coverage, at)
            self.audit(db, user.username, "job.transfer", jid, destination)
            return {
                "message": "已转工位，沿用原作业续作",
                "job": self.current(db, destination),
            }

    def reconcile(self, sid, coverage):
        """Persist confirmed loss and the selected in-progress action once per transition."""
        with self.connection(True) as db:
            job = self.current(db, sid)
            if not job or job["status"] == "paused":
                return
            last = db.execute(
                """SELECT detail FROM job_events WHERE job_id=?
                AND kind IN ('started','coverage','paused','resumed') ORDER BY seq DESC LIMIT 1""",
                (job["id"],),
            ).fetchone()
            if last and last[0] == coverage:
                return
            during = db.execute(
                "SELECT during FROM stations WHERE id=?", (sid,)
            ).fetchone()[0]
            kind = "coverage"
            if coverage == "offline" and during == "pause":
                db.execute("UPDATE jobs SET status='paused' WHERE id=?", (job["id"],))
                kind = "paused"
            self.job_event(db, job["id"], kind, coverage, now_ms())
