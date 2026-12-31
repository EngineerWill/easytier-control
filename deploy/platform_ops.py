"""Operate only the parallel test service and its own directory."""

import ipaddress
import os
import re
import socket
import subprocess as sp
import time
from pathlib import Path

from config import DESK_PORT, JOIN_PORT, LOOPBACK, VERSION, Problem, write

WIN = os.name == "nt"
SERVICE = "EasyTierControl" if WIN else "easytier-control.service"
HOME = (
    Path(os.environ["ProgramFiles"]) / "EasyTierControl" if WIN else Path("/opt/easytier-control")
)
UNIT = Path("/etc/systemd/system") / SERVICE
MARK = "# Managed by easytier-control v1"


def check(cmd, *args):
    return sp.run(
        [str(cmd), *map(str, args)], text=True, errors="replace", capture_output=True, timeout=75
    )


def system(*args):
    if WIN:
        return check(Path(os.environ["SystemRoot"]) / "System32" / "sc.exe", *args)
    return check("systemctl", *args)


def required(*args):
    result = system(*args)
    if result.returncode:
        raise Problem("操作 " + args[0] + " 失败，系统返回 " + str(result.returncode))


def command(home):
    return f'"{home / "python" / "python.exe"}" -I -B "{home / "app" / "agent.py"}" "{home}"'


def unit_text(home):
    return f"""{MARK}
[Unit]
Description=EasyTier Control parallel deployment
After=network-online.target nftables.service ufw.service
Wants=network-online.target
StartLimitIntervalSec=180
StartLimitBurst=6

[Service]
Type=simple
WorkingDirectory={home}
UMask=0077
ExecStartPre=/usr/bin/python3 -I -B {home}/app/firewall.py {home}
ExecStart=/usr/bin/python3 -I -B {home}/app/agent.py {home}
Restart=on-failure
RestartSec=6
TimeoutStopSec=60
KillMode=mixed
LimitCORE=0

[Install]
WantedBy=multi-user.target
"""


def assert_home():
    if HOME.is_symlink() or HOME.resolve() != HOME:
        raise Problem("安装路径含重定向，拒绝操作。")
    if HOME.exists():
        marker = HOME / ".owner"
        if not marker.is_file() or marker.is_symlink() or marker.read_text() != VERSION:
            raise Problem("安装目录已存在且不属于本项目。")
        for name in (
            "data",
            "app",
            "bin",
            "backups",
            "python",
            "downloads",
            "updates",
            "version.json",
        ):
            path = HOME / name
            if path.is_symlink() or path.resolve() != path:
                raise Problem("安装目录中存在重定向路径。")


def owned_service():
    if WIN:
        import winreg

        try:
            with winreg.OpenKey(
                winreg.HKEY_LOCAL_MACHINE, "SYSTEM\\CurrentControlSet\\Services\\" + SERVICE
            ) as key:
                image = winreg.QueryValueEx(key, "ImagePath")[0]
        except FileNotFoundError:
            return False
        if image.casefold() != command(HOME).casefold():
            raise Problem("存在其他同名服务，拒绝操作。")
    else:
        if UNIT.is_symlink():
            raise Problem("服务路径为符号链接。")
        if not UNIT.exists():
            r = system("show", "--property=LoadState", "--value", SERVICE)
            if r.stdout.strip() not in ("not-found", ""):
                raise Problem("检测到其他同名服务。")
            return False
        if UNIT.read_text() != unit_text(HOME):
            raise Problem("已有服务文件与项目规则不一致，不覆盖。")
    return True


def running_pid():
    if WIN:
        r = system("queryex", SERVICE)
        if r.returncode:
            return 0
        m = re.search(r"\bPID\s*:\s*(\d+)", r.stdout)
        if not m:
            raise Problem("无法读取 Windows 服务 PID。")
        return int(m.group(1))
    r = system("show", "--property=MainPID", "--value", SERVICE)
    if r.returncode:
        raise Problem("无法查询 systemd 服务进程")
    return int(r.stdout.strip() or "0")


def running():
    return running_pid() > 0


def register():
    if WIN:
        required(
            "create",
            SERVICE,
            "binPath=",
            command(HOME),
            "start=",
            "auto",
            "DisplayName=",
            "EasyTier Control (parallel)",
        )
        required(
            "failure",
            SERVICE,
            "reset=",
            "86400",
            "actions=",
            "restart/15000/restart/30000/restart/60000",
        )
        required("failureflag", SERVICE, "1")
    else:
        write(UNIT, unit_text(HOME), 0o644)
        required("daemon-reload")
        required("enable", SERVICE)


def stop():
    if not running() and WIN:
        return
    result = system("stop", SERVICE)
    if result.returncode and running():
        raise Problem("无法停止本项目服务。")
    end = time.monotonic() + 55
    while running():
        if time.monotonic() > end:
            raise Problem("停止服务超时。")
        time.sleep(0.5)


def unregister():
    if not owned_service():
        return
    stop()
    if WIN:
        required("delete", SERVICE)
    else:
        required("disable", SERVICE)
        UNIT.unlink()
        required("daemon-reload")


def ipv4_routes():
    """Return local IPv4 prefixes. They never leave the device during a preflight."""
    if WIN:
        r = check(Path(os.environ["SystemRoot"]) / "System32" / "route.exe", "PRINT", "-4")
        routes = []
        for line in r.stdout.splitlines():
            m = re.match(r"^\s*(\d+\.\d+\.\d+\.\d+)\s+(\d+\.\d+\.\d+\.\d+)\s+", line)
            if m:
                try:
                    routes.append(ipaddress.ip_network("/".join(m.groups()), strict=False))
                except ValueError:
                    pass
    else:
        import json

        r = check("ip", "-j", "-4", "route", "show", "table", "all")
        if r.returncode:
            raise Problem("无法查询已有路由。")
        routes = [
            ipaddress.ip_network(x["dst"], strict=False)
            for x in json.loads(r.stdout)
            if x.get("dst", "default") != "default" and x.get("type") != "broadcast"
        ]
    if r.returncode:
        raise Problem("无法查询本机路由。")
    return routes


def route_conflicts(network):
    routes = ipv4_routes()
    if not WIN and check("ip", "link", "show", "dev", "etctl0").returncode == 0:
        raise Problem("管理接口 etctl0 已存在，请先检查。")
    check_routes(network, routes)


def business_route_check(cidr):
    """An active etctl0 is expected here. Never alter host routes during a check."""
    try:
        target = ipaddress.IPv4Network(cidr)
        routes = ipv4_routes()
        if not routes:
            return "unknown"
        if any(old.prefixlen and target.overlaps(old) for old in routes):
            return "conflict"
        return "clear"
    except (Problem, OSError, ValueError, KeyError, TypeError, sp.SubprocessError):
        return "unknown"


def check_routes(network, routes):
    virtual = [ipaddress.ip_network(network[k]) for k in ("MGMT_CIDR", "BUSINESS_CIDR")]
    for n in virtual:
        for old in routes:
            if old.prefixlen and old.overlaps(n):
                raise Problem(f"拟用网段 {n} 与本机路由 {old} 重叠，先修改服务器模板再签发。")


def intake_ports():
    # The Linux server firewall reserves both transports on these ports.
    return [
        (port, kind, "")
        for port in (JOIN_PORT, DESK_PORT)
        for kind in (socket.SOCK_STREAM, socket.SOCK_DGRAM)
    ]


def ports(role, network, *, owned=()):
    server = role == "server"
    names = ["MGMT", "BIZ"] + (["WEB", "RAW"] if server else ["TUNNEL"])
    checks = [(LOOPBACK[k], socket.SOCK_STREAM, "127.0.0.1" if k != "RAW" else "") for k in names]
    if server:
        checks += intake_ports()
        checks += [
            (network[k], socket.SOCK_STREAM, "")
            for k in ("HTTPS_PORT", "CONFIG_PORT", "RENEW_PORT", "MGMT_PORT", "BUSINESS_PORT")
        ]
        checks += [
            (network[k], socket.SOCK_DGRAM, "")
            for k in ("HTTPS_PORT", "CONFIG_PORT", "RENEW_PORT", "BUSINESS_PORT")
        ]
        checks.append((LOOPBACK["RAW"], socket.SOCK_DGRAM, ""))
    else:
        checks += [
            (network["CLIENT_PORT"], kind, "") for kind in (socket.SOCK_STREAM, socket.SOCK_DGRAM)
        ]
    check_ports([item for item in checks if item[:2] not in owned])


def check_ports(checks):
    for port, kind, addr in checks:
        try:
            with socket.socket(socket.AF_INET, kind) as sock:
                if WIN:
                    sock.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
                sock.bind((addr, port))
        except OSError as e:
            protocol = "TCP" if kind == socket.SOCK_STREAM else "UDP"
            raise Problem(f"{protocol} 端口 {port} 已占用或系统禁止使用，不接管现有服务。") from e


def mutex(home=None):
    handle = open((home or HOME) / "operation.lock", "a+b")
    try:
        if WIN:
            import msvcrt

            handle.seek(0)
            msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
        else:
            import fcntl

            fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        handle.close()
        raise Problem("其他操作正在进行，请等其完成后再试。") from None
    return handle
