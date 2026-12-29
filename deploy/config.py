"""Strict, non-executing prefill files shared by the installer and both runtime roles."""

import base64
import hashlib
import ipaddress
import json
import os
import re
import tempfile
import time
import uuid
from pathlib import Path

SERVER_FIELDS = set(
    "PUBLIC_HOST ADMIN_DEVICES DEVICES MGMT_CIDR BUSINESS_CIDR MGMT_PORT BUSINESS_PORT HTTPS_PORT CONFIG_PORT RENEW_PORT CLIENT_PORT OFFLINE".split()
)
SERVER_DEFAULTS = {
    "ADMIN_DEVICES": "admin-pc",
    "DEVICES": "",
    "MGMT_CIDR": "10.240.61.0/24",
    "BUSINESS_CIDR": "10.240.62.0/24",
    "MGMT_PORT": "12120",
    "BUSINESS_PORT": "12110",
    "HTTPS_PORT": "12443",
    "CONFIG_PORT": "22120",
    "RENEW_PORT": "19443",
    "CLIENT_PORT": "12151",
    "OFFLINE": "false",
}
CLIENT_FIELDS = set("SERVER_HOST DEVICE_NAME OFFLINE ENROLLMENT_B64".split())
LOOPBACK = {"WEB": 12111, "RAW": 22121, "MGMT": 16788, "BIZ": 16789, "TUNNEL": 16790}
JOIN_PORT = 19444
DESK_PORT = 12445
SHARED_DAYS = 30
PENDING_SECONDS = 15 * 60
PORT_KEYS = tuple("MGMT_PORT BUSINESS_PORT HTTPS_PORT CONFIG_PORT RENEW_PORT CLIENT_PORT".split())
VERSION = "et-control-1"
H11_SHA256 = "63cf8bbe7522de3bf65932fda1d9c2772064ffb3dae62d55932da54b31cb6c86"


class Problem(Exception):
    """Messages in this exception must never include private input values."""


def replace_state(tmp, path):
    """Keep the current file intact while a short-lived Windows file handle closes."""
    for attempt in range(6):
        try:
            os.replace(tmp, path)
            return
        except OSError as exc:
            if getattr(exc, "winerror", None) not in (5, 32, 33) or attempt == 5:
                raise
            time.sleep(0.04 * 2**attempt)


def write(path, content, mode=0o600):
    path = Path(path)
    if path.is_symlink():
        raise Problem("拒绝覆盖符号链接")
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as f:
        tmp = Path(f.name)
        try:
            f.write(content.encode("utf-8") if isinstance(content, str) else content)
            f.flush()
            os.fsync(f.fileno())
        except BaseException:
            f.close()
            tmp.unlink(missing_ok=True)
            raise
    try:
        if os.name != "nt":
            tmp.chmod(mode)
        replace_state(tmp, path)
    finally:
        tmp.unlink(missing_ok=True)


def save(path, value):
    write(path, json.dumps(value, sort_keys=True, ensure_ascii=False, indent=2) + "\n")


def read(path):
    return json.loads(Path(path).read_text(encoding="utf-8"))


def prefill(path, fields, *, defaults=None):
    path = Path(path)
    if not path.is_file():
        raise Problem("缺少预填文件 " + path.name)
    if path.stat().st_size > 256 * 1024:
        raise Problem("预填文件太大")
    result = {}
    try:
        lines = path.read_text(encoding="utf-8-sig").splitlines()
    except UnicodeDecodeError:
        raise Problem("请将配置文件保存为 UTF-8。") from None
    for no, line in enumerate(lines, 1):
        if not line.strip() or line.lstrip().startswith("#"):
            continue
        k, sep, v = line.partition("=")
        if not sep or k not in fields or k in result:
            raise Problem(f"配置第 {no} 行字段未知、重复或格式错误。")
        result[k] = v.strip()
    if defaults:
        result = defaults | result
    if fields - result.keys():
        raise Problem("缺少字段 " + ", ".join(sorted(fields - result.keys())))
    if result["OFFLINE"] not in ("true", "false"):
        raise Problem("OFFLINE 必须是 true 或 false")
    result["OFFLINE"] = result["OFFLINE"] == "true"
    return result


def device_name(n):
    if (
        not isinstance(n, str)
        or not re.fullmatch("[a-z][a-z0-9-]{0,31}", n)
        or re.fullmatch("con|prn|aux|nul|com[0-9]|lpt[0-9]", n)
    ):
        raise Problem("设备名须用小写字母开头，最多 32 个小写字母、数字或短横线。")
    return n


def check_host(host):
    try:
        ip = ipaddress.IPv4Address(host)
        if ip.is_multicast or ip.is_unspecified or ip.is_loopback or int(ip) == 4294967295:
            raise Problem("服务器地址无效")
    except ValueError:
        if (
            not host
            or len(host) > 253
            or host.lower() in ("localhost", "example.com")
            or host.lower().endswith((".invalid", ".example"))
            or not re.search("[a-zA-Z]", host)
            or any(
                not re.fullmatch(r"[a-zA-Z0-9](?:[a-zA-Z0-9-]{0,61}[a-zA-Z0-9])?", p)
                for p in host.split(".")
            )
        ):
            raise Problem("需要实际服务器 IPv4 或域名，不含协议和端口。") from None
    return host


def routing(v):
    check_host(v["PUBLIC_HOST"])
    nets = []
    for field in ("MGMT_CIDR", "BUSINESS_CIDR"):
        try:
            net = ipaddress.IPv4Network(v[field])
        except (TypeError, ValueError):
            raise Problem(f"{field} 请填写 IPv4 网段起始地址和前缀，例如 10.88.20.0/24。") from None
        nets.append(net)
        v[field] = str(net)
    private = [ipaddress.ip_network(x) for x in ("10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16")]
    if any(
        not any(n.subnet_of(p) for p in private) or n.prefixlen not in range(16, 30) for n in nets
    ) or nets[0].overlaps(nets[1]):
        raise Problem("管理网和业务网须为互不重叠的私网 /16 至 /29。")
    try:
        if any(ipaddress.IPv4Address(v["PUBLIC_HOST"]) in net for net in nets):
            raise Problem("服务器地址与虚拟网段重叠")
    except ValueError:
        pass
    for k in PORT_KEYS:
        if not re.fullmatch("[1-9][0-9]{3,4}", str(v[k])) or not 1024 <= int(v[k]) <= 65535:
            raise Problem(k + " 应在 1024 到 65535 之间")
        v[k] = int(v[k])
    ports = [v[k] for k in PORT_KEYS]
    if len(set(ports)) != len(ports) or set(ports) & (
        set(LOOPBACK.values()) | {11010, JOIN_PORT, DESK_PORT}
    ):
        raise Problem("存在端口冲突，11010 和项目内部端口保留。")
    v["MGMT_IP"] = str(nets[0][1])
    v["PREFIX"] = nets[0].prefixlen
    return v


def pool(network):
    # Keep the high quarter of the management subnet for short-lived, unapproved clients.
    mgmt = ipaddress.IPv4Network(network["MGMT_CIDR"])
    start = mgmt.num_addresses * 3 // 4
    return mgmt, start


def server(path):
    d = prefill(path, SERVER_FIELDS, defaults=SERVER_DEFAULTS)
    if not d["PUBLIC_HOST"]:
        raise Problem("请先在 server.conf 填写 PUBLIC_HOST，使用服务器公网 IPv4 或域名。")
    routing(d)
    for k in ("ADMIN_DEVICES", "DEVICES"):
        d[k] = [device_name(x.strip()) for x in d[k].split(",")] if d[k] else []
    names = d["ADMIN_DEVICES"] + d["DEVICES"]
    if not d["ADMIN_DEVICES"]:
        raise Problem("至少需要一台管理员设备")
    if len(names) != len(set(names)):
        raise Problem("设备名有重复")
    if len(names) > min(
        pool(d)[1] - 2,
        ipaddress.ip_network(d["BUSINESS_CIDR"]).num_addresses - 2,
    ):
        raise Problem("设备数量超过地址池")
    return d


def encode(bundle):
    return base64.b64encode(json.dumps(bundle, separators=(",", ":")).encode()).decode()


def client(path):
    d = prefill(path, CLIENT_FIELDS)
    return decode_enrollment(d)


def decode_enrollment(d):
    device_name(d["DEVICE_NAME"])
    check_host(d["SERVER_HOST"])
    try:
        obj = json.loads(base64.b64decode(d["ENROLLMENT_B64"], validate=True))
        v = routing(obj["network"])
        if (
            v["PUBLIC_HOST"] != d["SERVER_HOST"]
            or obj["name"] != d["DEVICE_NAME"]
            or obj["format"] != VERSION
        ):
            raise Problem("设备文件与服务器签发的信息不匹配")
        net = ipaddress.IPv4Network(v["MGMT_CIDR"])
        ip = ipaddress.IPv4Address(obj["ip"])
        if ip not in net or ip in (net[0], net[1], net[-1]):
            raise Problem("设备管理地址无效")
        if str(uuid.UUID(obj["device"])) != obj["device"]:
            raise Problem("设备 ID 无效")
        lease = obj["grant"]
        if (
            type(lease["expiry_unix"]) is not int
            or len(base64.b64decode(lease["credential_secret"], validate=True)) != 32
        ):
            raise Problem("设备凭据无效")
        if not re.fullmatch("ctl-[0-9a-f]{32}", lease["credential_id"]):
            raise Problem("凭据标识无效")
        if not re.fullmatch("etctl-[0-9a-f]{16}", v["mgmt_name"]):
            raise Problem("管理网络名称无效")
        for field in ("client.crt", "client.key", "ca.crt"):
            if not obj["tls"][field].startswith("-----BEGIN "):
                raise Problem("设备证书缺失")
        if not isinstance(obj["admin"], bool):
            raise Problem("设备角色无效")
        if obj["admin"]:
            base64.b64decode(obj["browser"]["pfx"], validate=True)
            if not re.fullmatch("[a-zA-Z0-9_-]{16,96}", obj["browser"]["password"]):
                raise Problem("浏览器证书信息无效")
        return obj, d["OFFLINE"]
    except (ValueError, KeyError, TypeError, AttributeError, IndexError):
        raise Problem("设备文件格式错误，请使用服务端为本设备签发的完整 client.conf。") from None


def fingerprint(pem):
    import ssl

    return hashlib.sha256(ssl.PEM_cert_to_DER_cert(pem)).hexdigest()
