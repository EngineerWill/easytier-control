"""Read-only checks for an already installed Windows client."""

import ipaddress
import json
import os
import re
import socket
import subprocess
from pathlib import Path

import platform_ops as host
from agent import tool
from config import LOOPBACK, Problem, read
from renewal import Retry

# route.exe loses the interface index and route origin. Keep both, and query listener
# ownership in the same process. No configuration values are passed to PowerShell.
SNAPSHOT = r"""
$ErrorActionPreference = 'Stop'
[Console]::OutputEncoding = [Text.Encoding]::UTF8
[ordered]@{
    cores = @(Get-CimInstance Win32_Process -Filter "Name='easytier-core.exe'" |
        Select-Object ProcessId, ParentProcessId, ExecutablePath)
    tcp = @(Get-NetTCPConnection -State Listen | Select-Object LocalAddress, LocalPort, OwningProcess)
    udp = @(Get-NetUDPEndpoint | Select-Object LocalAddress, LocalPort, OwningProcess)
    wintun = @(Get-NetAdapter -IncludeHidden | Where-Object ComponentID -eq 'Wintun' |
        Select-Object -ExpandProperty ifIndex)
    ips = @(Get-NetIPAddress -AddressFamily IPv4 |
        Select-Object InterfaceIndex, InterfaceAlias, IPAddress, PrefixLength)
    routes = @(Get-NetRoute -AddressFamily IPv4 |
        Select-Object InterfaceIndex, DestinationPrefix, NextHop, @{N='Origin';E={$_.Protocol.ToString()}})
} | ConvertTo-Json -Depth 3 -Compress
"""


def snapshot():
    exe = Path(os.environ["SystemRoot"]) / "System32/WindowsPowerShell/v1.0/powershell.exe"
    try:
        result = subprocess.run(
            [str(exe), "-NoProfile", "-NonInteractive", "-Command", SNAPSHOT],
            capture_output=True,
            check=True,
            timeout=30,
        )
        return json.loads(result.stdout)
    except (OSError, subprocess.SubprocessError, ValueError):
        raise Problem("无法核对本机网卡、路由和端口归属，请使用管理员 PowerShell 重试。") from None


def listener(data, kind, port, owners, address):
    rows = data["tcp" if kind == socket.SOCK_STREAM else "udp"]
    wildcard = address == "0.0.0.0"
    matches = [
        row
        for row in rows
        if row["LocalPort"] == port
        and (wildcard or row["LocalAddress"] in (address, "0.0.0.0", "::"))
    ]
    if any(row["OwningProcess"] not in owners for row in matches):
        raise Problem(f"端口 {port} 已被其他进程占用。")
    # Windows may report the core's dual-stack client socket as a single :: endpoint.
    bound = {address, "::"} if wildcard else {address}
    return next((r["OwningProcess"] for r in matches if r["LocalAddress"] in bound), None)


def local_routes(data, key, state):
    try:
        info = tool(host.HOME / "bin", LOOPBACK[key], "node", "info")
        ip = ipaddress.IPv4Interface(info["ipv4_addr"])
    except (OSError, Retry, subprocess.TimeoutExpired, KeyError, TypeError, ValueError):
        # An unapproved business node may have no IPv4 address or RPC instance yet.
        return set()
    mgmt = key == "MGMT"
    expected = state["network"]["MGMT_CIDR" if mgmt else "BUSINESS_CIDR"]
    if str(ip.network) != expected or (mgmt and str(ip.ip) != state["ip"]):
        return set()
    matches = [a for a in data["ips"] if a["IPAddress"] == str(ip.ip)]
    if len(matches) != 1:
        return set()
    iface = matches[0]
    index = iface["InterfaceIndex"]
    if (
        index not in data["wintun"]
        or iface["PrefixLength"] != ip.network.prefixlen
        or not re.fullmatch("etctl0" if mgmt else r"et_[0-9]+", iface["InterfaceAlias"])
    ):
        return set()
    # Only the connected prefix, the interface itself and its broadcast are automatic.
    return {(index, dst) for dst in (expected, f"{ip.ip}/32", f"{ip.network.broadcast_address}/32")}


def check(settings):
    host.assert_home()
    try:
        state = read(host.HOME / "data" / "settings.json")
    except (OSError, ValueError):
        raise Problem("无法读取已安装客户端配置，请检查权限和服务状态。") from None
    net = settings["network"]
    if state["role"] != "client" or state["network"] != net:
        raise Problem("预检配置与本机已加入的站点或网段不一致。")
    if "device" in settings and (state["device"], state["ip"]) != (
        settings["device"],
        settings["ip"],
    ):
        raise Problem("本机已绑定其他设备，不能使用此专属配置。")
    pid = host.running_pid()
    if not pid:
        host.route_conflicts(net)
        host.ports("client", net)
        return

    data = snapshot()
    cores = {
        row["ProcessId"]
        for row in data["cores"]
        if row["ParentProcessId"] == pid
        and row["ExecutablePath"]
        and Path(row["ExecutablePath"]) == host.HOME / "bin/easytier-core.exe"
    }
    owned = set()
    local = set()
    for key in ("TUNNEL", "MGMT", "BIZ"):
        port = LOOPBACK[key]
        owners = {pid} if key == "TUNNEL" else cores
        owner = listener(data, socket.SOCK_STREAM, port, owners, "127.0.0.1")
        if not owner:
            continue
        owned.add((port, socket.SOCK_STREAM))
        if key != "TUNNEL":
            local.update(local_routes(data, key, state))
        if key == "BIZ":
            for kind in (socket.SOCK_STREAM, socket.SOCK_DGRAM):
                if listener(data, kind, net["CLIENT_PORT"], {owner}, "0.0.0.0"):
                    owned.add((net["CLIENT_PORT"], kind))
    routes = [
        ipaddress.IPv4Network(r["DestinationPrefix"], strict=False)
        for r in data["routes"]
        if not (
            r["Origin"] == "Local"
            and r["NextHop"] == "0.0.0.0"
            and (r["InterfaceIndex"], r["DestinationPrefix"]) in local
        )
    ]
    if host.running_pid() != pid:
        raise Problem("预检期间服务发生变化，请重试。")
    host.check_routes(net, routes)
    host.ports("client", net, owned=owned)
