#!/usr/bin/python3 -IB
"""SSH admin entry point. Installed with the Ubuntu server, never shipped to joiners."""

# ruff: noqa: E402
import argparse
import hashlib
import json
import os
import sys
import tempfile
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
if HERE.name == "deploy":
    sys.path.insert(1, str(HERE.parent / "lab"))

import authority
import inventory
import local_admin
import platform_ops as host
from config import Problem, read

STATES = {
    "pending": "待审批",
    "approved": "已批准，等待领取",
    "offered": "等待确认领取",
    "received": "同步业务网中",
    # Request history is not updated if an operator later withdraws access.
    "active": "已完成入网",
    "rejected": "已拒绝",
    "expired": "已过期",
    "review": "需人工检查",
}


def stamp(seconds):
    return time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(seconds))


def match(row, term):
    fields = ("name", "label", "code", "platform", "src", "ip", "business_ip", "id")
    key = term.casefold().replace(" ", "")
    return any(key in (row.get(k) or "").casefold().replace(" ", "") for k in fields)


def status(value, yes="在线", no="离线"):
    return "未知" if value is None else yes if value else no


def copy_package(info, destination):
    # The service can atomically replace the file while the operator chooses a path.
    # Check the actual bytes transferred, refuse overwrites, and never leave a partial ZIP.
    src = Path(info["path"])
    dest = Path(destination)
    if not dest.is_absolute() or dest.suffix.lower() != ".zip":
        raise Problem("请输入新 ZIP 文件的绝对路径。")
    with src.open("rb") as incoming, tempfile.NamedTemporaryFile(dir=dest.parent) as output:
        digest = hashlib.sha256()
        for block in iter(lambda: incoming.read(1024 * 1024), b""):
            digest.update(block)
            output.write(block)
        if digest.hexdigest() != info["sha256"] or not os.path.samestat(
            os.fstat(incoming.fileno()), src.stat()
        ):
            raise Problem("通用包已变化，请刷新重试。")
        output.flush()
        try:
            os.link(output.name, dest)
        except FileExistsError:
            raise Problem("目标文件已存在，不覆盖。") from None
    return dict(info, path=str(dest))


class Console:
    """The terminal never holds the installation lock while waiting for user input."""

    def __init__(self):
        if os.name != "posix" or os.geteuid() != 0:
            raise Problem("请在 Ubuntu 服务器上使用 sudo 运行。")
        host.assert_home()
        self.home = host.HOME
        if not host.owned_service() or not (self.home / "data/settings.json").is_file():
            raise Problem("未安装 EasyTier Control 服务。")
        state = read(self.home / "data/settings.json")
        if state["role"] != "server":
            raise Problem("终端管理台仅支持服务器角色。")
        self.network = state["network"]
        if not host.running():
            raise Problem("服务未运行。请先执行 sudo etctl start。")

    def queue(self):
        return local_admin.request(self.home, "snapshot")

    def devices(self):
        with host.mutex():
            return inventory.snapshot(self.home)

    def decide(self, row, approve, code):
        if row["state"] != "pending":
            raise Problem("申请已处理或已过期，请刷新。")
        if code.upper().replace(" ", "") != row["code"]:
            raise Problem("核对码不匹配，未处理申请。")
        with host.mutex():
            local_admin.request(
                self.home, "approve" if approve else "reject", id=row["id"], code=row["code"]
            )
        return "已批准，等待设备领取并同步。" if approve else "已拒绝申请。"

    def rotate(self, confirmation):
        if confirmation != "ROTATE":
            raise Problem("未输入 ROTATE，未更换凭据。")
        with host.mutex():
            local_admin.request(self.home, "rotate", confirm="rotate")
        return "已更换接入凭据，请重新分发新包。"

    def package(self, destination=None):
        with host.mutex():
            info = local_admin.request(self.home, "export")
            return copy_package(info, destination) if destination else info

    def packages(self):
        import admin_packages

        with host.mutex():
            member = local_admin.request(self.home, "packages")
            with authority.grant_lock(self.home / "data"):
                admins = admin_packages.sync(self.home)
            return member, admins

    def device(self, action, name, **kwargs):
        with host.mutex():
            if not host.running():
                raise Problem("服务未运行。")
            return authority.manage_device(self.home, action, name, **kwargs)


def report(args, console):
    data = console.queue() if args.action == "queue" else console.devices()
    if args.action == "queue":
        rows = data["rows"] = [
            row
            for row in data["rows"]
            if (args.all or row["state"] == "pending") and match(row, args.search)
        ]
    else:
        rows = data["devices"] = [r for r in data["devices"] if match(r, args.search)]
        data["unmatched"] = [r for r in data["unmatched"] if match(r, args.search)]
    if args.json:
        print(json.dumps(data, ensure_ascii=False, indent=2))
        return
    if args.action == "queue":
        if data["paused"]:
            print("接入凭据正在恢复，审批暂停。")
        print(("全部记录" if args.all else "待审批") + f"  {len(rows)} 条")
        if args.all:
            print("这里只显示申请进度。当前权限和业务 IP 请用 sudo etctl devices 查看。")
        for r in rows:
            print(f"{r['name']}  {r['label']}  {r['platform']}  {r['code']}  {STATES[r['state']]}")
            print(f"  申请 {stamp(r['created'])}  更新 {stamp(r['updated'])}", end="")
            print(f"  到期 {stamp(r['expires'])}" if r["state"] == "pending" else "")
        if not rows:
            print("没有匹配的申请。专属配置设备请用 sudo etctl devices 查看。")
    else:
        print(f"已签发设备  {len(rows)} 台")
        for r in rows:
            role = "管理员" if r["admin"] else "普通设备"
            grant = "已启用" if r["enabled"] else "已停用"
            print(f"{r['name']}  {role}  管理凭据 {grant}  管理 {r['ip']} {status(r['online'])}")
            print(
                "  控制台",
                status(r["registered"], "已登记", "未登记"),
                "  业务网",
                status(r["member"], "已授权", "未授权"),
                r["business_ip"] or "—",
                status(r["business_online"], "中继可见", "中继未见") if r["member"] else "",
            )
        for item in data["unmatched"]:
            print("未匹配本地身份的业务成员", item["id"], item["business_ip"] or "—")
        for warning in data["warnings"]:
            print("提示", warning, file=sys.stderr)


def main(argv=None):
    os.umask(0o077)
    os.environ["PATH"] = "/usr/sbin:/usr/bin:/sbin:/bin"
    parser = argparse.ArgumentParser(
        prog="sudo etctl", description="EasyTier Control 服务器管理（tui 进入终端管理台）"
    )
    commands = parser.add_subparsers(dest="action")
    commands.add_parser("tui", help="交互管理台")
    commands.add_parser("packages", help="校验并修复管理员专属包和普通成员包")
    updates = commands.add_parser("updates", help="本站更新中心，查看、同步、试用和发布")
    updates.add_argument(
        "operation",
        nargs="?",
        choices=(
            "list",
            "refresh",
            "import",
            "trial",
            "publish",
            "end-trial",
            "withdraw",
            "sync-on",
            "sync-off",
        ),
    )
    updates.add_argument("target", nargs="?", help="候选版本编号或本地通用 ZIP")
    updates.add_argument("--sha256", help="导入包时独立核对的 SHA-256")
    for key, title in (("queue", "申请队列"), ("devices", "管理设备与业务成员")):
        cmd = commands.add_parser(key, help=title)
        cmd.add_argument("--search", default="", help="设备标识、显示名、核对码或 IP")
        cmd.add_argument("--json", action="store_true", help="以 JSON 输出")
        if key == "queue":
            cmd.add_argument("--all", action="store_true", help="包含已处理的申请")
    for key, title in (("accept", "批准申请"), ("reject", "拒绝申请")):
        cmd = commands.add_parser(key, help=title)
        cmd.add_argument("name", help="queue 列出的完整设备标识")
        cmd.add_argument("--code", help="申请人提供的 8 位核对码，不填则交互输入")
    cmd = commands.add_parser("join-package", help="校验通用安装包并显示路径与摘要")
    cmd.add_argument("--output", help="另存到一个新的绝对路径，权限 0600")
    commands.add_parser("rotate-join", help="更换通用接入凭据，需交互确认")
    args = parser.parse_args(argv)
    console = Console()
    if args.action == "updates":
        import update_hub

        update_hub.console(console.home, args)
    elif args.action in (None, "tui"):
        import terminal

        terminal.run(console)
    elif args.action in ("queue", "devices"):
        report(args, console)
    elif args.action in ("accept", "reject"):
        rows = [r for r in console.queue()["rows"] if r["name"] == args.name]
        if len(rows) != 1:
            raise Problem("找不到唯一申请，请用 queue 核对完整设备标识。")
        code = args.code
        if code is None:
            if not sys.stdin.isatty():
                raise Problem("需要 --code 指定核对码。")
            code = input(f"请向申请人核对 {args.name} 的 8 位核对码并输入 ")
        print(console.decide(rows[0], args.action == "accept", code))
    elif args.action == "packages":
        member, admins = console.packages()
        print("普通成员共用包（须审批）", member["path"])
        print("SHA-256", member["sha256"])
        for path in admins:
            print("管理员专属包（仅限本人）", path)
        if not admins:
            print("无可用管理员专属包。请检查原始专属配置、有效期和授权。")
    elif args.action == "join-package":
        info = console.package(args.output)
        print(info["sha256"], " ", info["path"])
    elif args.action == "rotate-join":
        if not sys.stdin.isatty():
            raise Problem("更换凭据需要交互终端。")
        print(console.rotate(input("旧包及待领取申请将失效，确认更换请输入 ROTATE ")))


if __name__ == "__main__":
    sys.modules["etctl"] = sys.modules[__name__]
    try:
        main()
    except (KeyboardInterrupt, EOFError):
        sys.exit("操作中断，请刷新核对状态。")
    except Problem as exc:
        sys.exit(str(exc))
    except Exception as exc:
        sys.exit(f"操作失败（{type(exc).__name__}），请检查服务状态及文件权限。")
