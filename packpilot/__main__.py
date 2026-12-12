"""Run with python -m packpilot --help."""

import argparse
import getpass
import ipaddress
import os
from pathlib import Path
import signal
from socketserver import ThreadingMixIn
import sqlite3
import sys
import threading
from wsgiref.simple_server import make_server, WSGIServer, WSGIRequestHandler

from .api import Application, identifier
from .catalog import Catalog
from .management import Management, ROLES, now_ms


def password():
    value = os.environ.get("PACKPILOT_PASSWORD")
    if value is not None:
        return value
    if sys.stdin.isatty():
        return getpass.getpass("设置账号密码（至少 12 字符）: ")
    raise ValueError("非交互初始化请从进程环境提供 PACKPILOT_PASSWORD")


def initialize(root, demo):
    mgmt = Management(root)
    catalog = Catalog(root)
    (root / "inputs").mkdir(exist_ok=True)
    with mgmt.connection() as db:
        exists = db.execute("SELECT 1 FROM users WHERE username='admin'").fetchone()
    if not exists:
        mgmt.create_user("admin", password(), "admin")
    demo_marker = root / ".demo-initialized"
    if demo and not demo_marker.exists():
        with mgmt.connection(True) as db:
            db.execute("""INSERT OR IGNORE INTO stations(id,name,stopped,unknown,during)
                VALUES('station-3','3 号工位','allow','allow','allow')""")
        for source, name, role in [
            ("main", "打包主镜头", "primary"),
            ("aux", "辅助镜头", "auxiliary"),
        ]:
            if not any(s["id"] == source for s in catalog.sources()):
                catalog.put_source(source, name, "demo://" + source)
            at = now_ms()
            if not any(
                b["source_id"] == source
                for b in catalog.bindings("station-3", at, at + 1)
            ):
                catalog.bind("station-3", source, at, role=role)
        demo_marker.touch(mode=0o600)
    print("仓库已初始化:", root)
    if demo:
        print("示例仓库已初始化，工位与录像源可在管理后台配置。")


class ThreadedServer(ThreadingMixIn, WSGIServer):
    daemon_threads = True


class LocalRequestHandler(WSGIRequestHandler):
    # API paths may contain business identifiers; do not log query strings.
    def log_request(self, code="-", size="-"):
        self.log_message("%s %s %s", self.command, self.path.split("?", 1)[0], code)


def serve(root, host, port):
    if host != "localhost" and not ipaddress.ip_address(host).is_loopback:
        raise ValueError("内建 HTTP 服务限本机地址；跨机器部署须配置 HTTPS 反向代理")
    app = Application(root)
    stop = threading.Event()
    with make_server(
        host, port, app, server_class=ThreadedServer, handler_class=LocalRequestHandler
    ) as server:
        worker = threading.Thread(target=app.monitor, args=(stop,), daemon=True)
        worker.start()
        print(f"PackPilot http://{host}:{server.server_port}/", flush=True)
        try:
            server.serve_forever()
        finally:
            stop.set()
            worker.join(3)


def main():
    parser = argparse.ArgumentParser(
        prog="python -m packpilot", description="PackPilot 本地仓库底座"
    )
    parser.add_argument(
        "--root", type=Path, default=Path(".packpilot"), help="本地仓库数据目录"
    )
    sub = parser.add_subparsers(dest="command", required=True)
    init = sub.add_parser("init", help="初始化管理员和仓库")
    init.add_argument(
        "--demo", action="store_true", help="建立示例工位和两路动态测试源"
    )
    sub.add_parser("rebuild-index", help="从作业、历史绑定和片段目录重建按单索引")
    api = sub.add_parser("serve", help="启动管理 API 与网页")
    api.add_argument("--port", type=int, default=8780)
    api.add_argument("--bind", default="127.0.0.1")
    record = sub.add_parser("record", help="独立启动录像服务")
    record.add_argument("--segment-seconds", type=float, default=4)
    record.add_argument(
        "--window", action="append", help="仓库本地作业时间 HH:MM-HH:MM，可重复"
    )
    account = sub.add_parser("add-user", help="添加本仓用户和授权工位")
    account.add_argument("username")
    account.add_argument("--role", choices=ROLES, required=True)
    actions = sorted(ROLES["admin"] - {"admin"})
    account.add_argument("--grant", action="append", choices=actions, default=[])
    account.add_argument("--deny", action="append", choices=actions, default=[])
    scope = account.add_mutually_exclusive_group(required=True)
    scope.add_argument("--station", action="append")
    scope.add_argument("--all-stations", action="store_true")
    node = sub.add_parser("node-token", help="为指定来源签发或轮换节点心跳令牌")
    node.add_argument("node_id")
    node.add_argument("--source", required=True)
    args = parser.parse_args()
    root = args.root.expanduser().resolve()
    if (
        args.command != "init"
        and not (root / "management.sqlite3").is_file()
        and args.command != "record"
    ):
        parser.error("请先在此目录运行 init")
    try:
        if args.command == "init":
            initialize(root, args.demo)
        elif args.command == "rebuild-index":
            from .projection import Projection

            Management(root)
            catalog = Catalog(root)
            Projection(root).rebuild(catalog)
            print("已从作业和录像目录重建联合查询索引。")
        elif args.command == "serve":
            serve(root, args.bind, args.port)
        elif args.command == "record":
            from .recorder import run_recorder

            stop = threading.Event()
            for sig in (signal.SIGINT, signal.SIGTERM):
                signal.signal(sig, lambda *_: stop.set())
            run_recorder(
                root, args.segment_seconds, stop_event=stop, windows=args.window
            )
        elif args.command == "add-user":
            Management(root).create_user(
                args.username,
                password(),
                args.role,
                None if args.all_stations else args.station,
                args.grant,
                args.deny,
            )
            print("账号已创建:", args.username)
        elif args.command == "node-token":
            if not any(s["id"] == args.source for s in Catalog(root).sources()):
                raise ValueError("来源不存在")
            print(Management(root).issue_node(identifier(args.node_id), args.source))
    except KeyboardInterrupt:
        return
    except (ValueError, sqlite3.Error, OSError) as exc:
        parser.exit(1, f"PackPilot: {exc}\n")


if __name__ == "__main__":
    main()
