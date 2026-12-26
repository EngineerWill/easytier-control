"""Read-only device inventory for server operators. No configuration or keys in output."""

import http.client
import ipaddress
import subprocess
import uuid
from pathlib import Path

from agent import credentials, tool
from authority import Web
from config import LOOPBACK, Problem, device_name, read
from renewal import Retry

_ERRORS = (
    Problem,
    Retry,
    OSError,
    subprocess.SubprocessError,
    http.client.HTTPException,
    ValueError,
    KeyError,
    TypeError,
    AttributeError,
    OverflowError,
)


def _ipv4(value):
    if not isinstance(value, str):
        return None
    try:
        addr = ipaddress.IPv4Interface(value).ip
    except ValueError:
        return None
    return None if addr.is_unspecified else str(addr)


def _machine_id(row):
    # The embedded Web API may represent a UUID by four big-endian words.
    value = (row.get("info") or {}).get("machine_id")
    if isinstance(value, dict):
        raw = b"".join(value.get(f"part{i}", 0).to_bytes(4, "big") for i in range(1, 5))
        return str(uuid.UUID(bytes=raw))
    return str(uuid.UUID(value)) if value else None


def _rows(values):
    if not isinstance(values, list) or not all(isinstance(v, dict) for v in values):
        raise ValueError("unexpected response")
    return values


def _web_status(data, warnings):
    machines = members = None
    try:
        web = Web(data)
        web.login()
    except _ERRORS:
        warnings.append("控制台登录失败，登记及授权状态未知。若已改密，请执行 sync-admin。")
        return machines, members
    try:
        rows = _rows(web.api("GET", "machines")["machines"])
        machines = {_machine_id(row) for row in rows}
    except _ERRORS:
        warnings.append("无法读取控制台设备登记列表。")
    try:
        network_id = uuid.UUID(read(data / "business.json")["network_id"])
        rows = _rows(web.api("GET", f"networks/{network_id}/members")["members"])
        members = {
            str(uuid.UUID(row["device_id"])): (
                _ipv4(row.get("virtual_ipv4")) or _ipv4(row.get("allocated_ipv4"))
            )
            for row in rows
        }
    except _ERRORS:
        warnings.append("无法读取业务网成员和分配地址。")
    return machines, members


def snapshot(home: Path):
    """Query each source once. Missing sources mean unknown, never automatic denial."""
    data = home / "data"
    warnings = []
    machines, members = _web_status(data, warnings)
    try:
        groups = _rows(credentials(home / "bin", "peers")["credentials"])
        connected = {
            (group["credential_id"], _ipv4(peer.get("ipv4")) or _ipv4(peer.get("cidr")))
            for group in groups
            for peer in _rows(group.get("peers", []))
        }
    except _ERRORS:
        connected = None
        warnings.append("管理网节点查询失败，管理在线状态未知。")
    try:
        rows = _rows(tool(home / "bin", LOOPBACK["BIZ"], "peer"))
        addresses = {_ipv4(row.get("ipv4")) or _ipv4(row.get("cidr")) for row in rows}
    except _ERRORS:
        addresses = None
        warnings.append("业务网节点查询失败，业务在线状态未知。")

    devices = []
    known = set()
    for path in sorted((data / "devices").glob("*/identity.json")):
        try:
            identity = read(path)
            auth = read(path.parent / "authority.json")
            name = device_name(identity["name"])
            uid = str(uuid.UUID(identity["id"]))
            ip = _ipv4(identity["ip"])
            if not ip or name != path.parent.name or not isinstance(auth["enabled"], bool):
                raise ValueError("incomplete identity")
            grants = (auth["active"], auth.get("pending"), auth.get("retiring"))
            online = None
            if connected is not None:
                online = any((grant, ip) in connected for grant in grants if grant)
            business_ip = members.get(uid) if members is not None else None
            devices.append(
                dict(
                    name=name,
                    admin=identity["admin"] is True,
                    ip=ip,
                    enabled=auth["enabled"],
                    online=online,
                    registered=None if machines is None else uid in machines,
                    member=None if members is None else uid in members,
                    business_ip=business_ip,
                    business_online=(
                        None if addresses is None or not business_ip else business_ip in addresses
                    ),
                )
            )
            known.add(uid)
        except _ERRORS:
            warnings.append("跳过了一条无法读取或不完整的本地设备记录。")
    unmatched = [
        dict(id=uid, business_ip=ip)
        for uid, ip in sorted((members or {}).items())
        if uid not in known
    ]
    return dict(devices=devices, unmatched=unmatched, warnings=warnings)
