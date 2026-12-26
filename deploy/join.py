"""Request a device grant over the restricted EasyTier network. No calls to public Web APIs."""

import base64
import hashlib
import json
import os
import re
import secrets
import signal
import socket
import ssl
import subprocess
import tempfile
import time
import uuid
from contextlib import contextmanager
from pathlib import Path

from config import (
    JOIN_PORT,
    LOOPBACK,
    PENDING_SECONDS,
    Problem,
    decode_enrollment,
    encode,
    pool,
    read,
    routing,
    save,
)


class RegistrationError(Problem):
    """An operator or enrollment decision; trying another binary cannot change it."""


def site(path):
    path = Path(path)
    try:
        if not path.is_file() or path.stat().st_size > 32768:
            raise ValueError
        info = read(path)
        if info["format"] != "et-join-1" or type(info["offline"]) is not bool:
            raise ValueError
        if not re.fullmatch("etctl-[a-f0-9]{16}", info["network"]):
            raise ValueError
        if len(base64.b64decode(info["grant"], validate=True)) != 32:
            raise ValueError
        if type(info["expires"]) is not int:
            raise ValueError
        routing(info["settings"])
        tls(info)
        return info
    except (OSError, ValueError, TypeError, KeyError, AttributeError):
        raise RegistrationError(
            "通用安装包缺少有效的 join.json，请重新解压管理员提供的完整 ZIP。"
        ) from None


def tls(info):
    # Trust only this deployment's CA for the management address; do not alter the system store.
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    ctx.minimum_version = ssl.TLSVersion.TLSv1_2
    ctx.load_verify_locations(cadata=info["ca"])
    return ctx


def previous_application(info, home):
    path = home / "pending.json"
    if not path.is_file():
        return None
    old = read(path)
    delivered = old.get("bundle")
    expiry = delivered["grant"]["expiry_unix"] if delivered else old["created"] + PENDING_SECONDS
    if expiry <= time.time():
        return None
    issuer = hashlib.sha256((info["ca"] + info["network"]).encode()).hexdigest()
    if old["issuer"] != issuer:
        raise RegistrationError("已有另一站点的未完成申请，请先核对原安装包。")
    if delivered or old.get("intake") == hashlib.sha256(info["grant"].encode()).hexdigest():
        return old
    return None


def application(info, home, label=None):
    old = previous_application(info, home)
    if old:
        return old
    path = home / "pending.json"
    issuer = hashlib.sha256((info["ca"] + info["network"]).encode()).hexdigest()
    intake = hashlib.sha256(info["grant"].encode()).hexdigest()
    name = re.sub(r"[^\w.\- ]", "-", label or socket.gethostname()).strip()[:48] or "device"
    req = dict(
        id=uuid.uuid4().hex,
        token=secrets.token_hex(32),
        label=name,
        platform="Windows" if os.name == "nt" else "Linux",
    )
    record = dict(issuer=issuer, intake=intake, created=int(time.time()), request=req)
    save(path, record)
    return record


def exchange(info, req, action):
    address = info["settings"]["MGMT_IP"]
    with socket.create_connection((address, JOIN_PORT), timeout=4) as sock:
        with tls(info).wrap_socket(sock, server_hostname=address) as conn:
            conn.settimeout(22)
            conn.sendall(json.dumps(dict(req, action=action)).encode() + b"\n")
            with conn.makefile("rb") as stream:
                line = stream.readline(65536)
            if not line or not line.endswith(b"\n"):
                raise OSError("incomplete receipt")
            return json.loads(line)


@contextmanager
def temporary_link(info, bin_path, home, ip):
    win = os.name == "nt"
    if win:
        from winservice import keep_children_in_job

        # Ensure a closed console leaves no temporary management process behind.
        if not getattr(temporary_link, "job", None):
            temporary_link.job = keep_children_in_job()
    cfg = info["settings"]
    exe = bin_path / ("easytier-core.exe" if win else "easytier-core")
    with tempfile.TemporaryDirectory(dir=home, prefix="request-") as work:
        env = {k: v for k, v in os.environ.items() if not k.upper().startswith(("ET_", "RUST_LOG"))}
        env.update(ET_CREDENTIAL=info["grant"])
        args = [
            str(exe),
            "--console-log-level",
            "warn",
            "--state-dir",
            work,
            "--rpc-portal",
            f"127.0.0.1:{LOOPBACK['MGMT']}",
            "--instance-name",
            "et-application",
            "--hostname",
            "pending",
            "--network-name",
            info["network"],
            "--ipv4",
            f"{ip}/{cfg['PREFIX']}",
            "--dev-name",
            "etjoin0",
            "--secure-mode",
            "true",
            "--private-mode",
            "true",
            "--disable-relay-data",
            "true",
            "--disable-p2p",
            "true",
            "--disable-ipv6",
            "true",
            "--disable-upnp",
            "true",
            "--bind-device",
            "false",
            "--no-listener",
            "--stun-servers",
            "--stun-servers-v6",
            "--tcp-stun-servers",
            "--peers",
            f"tcp://{cfg['PUBLIC_HOST']}:{cfg['MGMT_PORT']}",
        ]
        proc = subprocess.Popen(
            args,
            env=env,
            cwd=work,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        try:
            yield proc
        finally:
            if proc.poll() is None:
                if win:
                    proc.terminate()
                else:
                    proc.send_signal(signal.SIGINT)
                try:
                    proc.wait(timeout=6)
                except subprocess.TimeoutExpired:
                    proc.kill()
                    proc.wait(timeout=4)
            time.sleep(0.6)


def validate_delivery(info, obj):
    settings = info["settings"]
    result, _ = decode_enrollment(
        dict(
            ENROLLMENT_B64=encode(obj),
            OFFLINE=info["offline"],
            SERVER_HOST=settings["PUBLIC_HOST"],
            DEVICE_NAME=obj["name"],
        )
    )
    if (
        result["admin"]
        or result["tls"]["ca.crt"] != info["ca"]
        or result["network"]["mgmt_name"] != info["network"]
    ):
        raise RegistrationError("自动接入仅接受本管理网的普通设备身份。")
    if any(result["network"].get(k) != v for k, v in settings.items()):
        raise RegistrationError("站点参数已变更，请获取最新通用包。")
    return result


def acquire(info, bin_path, home, label=None, notice=print):
    """Keep a protected receipt until local installation has committed successfully."""
    state = application(info, home, label)
    if state.get("bundle"):
        return validate_delivery(info, state["bundle"])
    if info["expires"] <= time.time():
        raise RegistrationError("通用接入凭据已到期，请向管理员领取新包。")
    req = state["request"]
    cfg = info["settings"]
    net, first = pool(cfg)
    deadline = min(info["expires"], state["created"] + PENDING_SECONDS)
    notice("申请设备 " + req["label"] + "，正在临时连接受限管理网…", flush=True)
    # Pick a different provisional address after collision or a lost route.
    candidates = secrets.SystemRandom().sample(
        range(first, net.num_addresses - 1), min(4, net.num_addresses - 1 - first)
    )
    shown = False
    report_after = 0
    for idx in candidates:
        if time.time() >= deadline:
            break
        with temporary_link(info, bin_path, home, str(net[idx])) as proc:
            failed_since = time.monotonic()
            while time.time() < deadline:
                if proc.poll() is not None:
                    raise Problem("临时管理进程已退出。请检查虚拟网卡、权限和端口。")
                try:
                    reply = exchange(info, req, "poll" if shown else "apply")
                except ssl.SSLCertVerificationError:
                    raise RegistrationError(
                        "证书验证失败，拒绝接入。请从管理员领取正确的安装包。"
                    ) from None
                except (OSError, ValueError):
                    reply = {"state": "retry"}
                status = reply["state"]
                if status in ("busy", "retry"):
                    if time.monotonic() - failed_since >= 22:
                        break
                    time.sleep(2 if status == "retry" else 5)
                    continue
                failed_since = time.monotonic()
                if status == "pending":
                    if not shown:
                        notice(f"设备名 {reply['name']}    核对码 {reply['code']}", flush=True)
                        notice(
                            "已提交，请管理员在管理网的设备审批页核对。等待期间请保留窗口。",
                            flush=True,
                        )
                        shown = True
                    if time.monotonic() >= report_after:
                        notice(
                            "等待审批，剩余约 "
                            + str(max(1, int(deadline - time.time()) // 60 + 1))
                            + " 分钟。",
                            flush=True,
                        )
                        report_after = time.monotonic() + 30
                    time.sleep(5)
                    continue
                if status == "offered":
                    grant = validate_delivery(info, reply["bundle"])
                    state["bundle"] = grant
                    save(home / "pending.json", state)
                    try:
                        exchange(info, req, "ack")
                    except (OSError, ValueError):
                        pass
                    notice("审批已通过，正在切换到本机独立凭据。", flush=True)
                    return grant
                if status in ("rejected", "expired"):
                    (home / "pending.json").unlink(missing_ok=True)
                    raise RegistrationError(
                        "管理员已拒绝本申请。"
                        if status == "rejected"
                        else "申请已过期，请重新运行安装包。"
                    )
                raise RegistrationError(
                    "该申请已处理。请核对本机已安装的身份，勿复用其他设备的数据。"
                )
        notice("等待临时连接，正在更换申请地址…", flush=True)
    if time.time() >= deadline:
        (home / "pending.json").unlink(missing_ok=True)
        raise RegistrationError("申请已超时，请重新运行。")
    raise RegistrationError(
        "未接通申请服务。请检查云端管理网 TCP 入口、接入包是否已换代及本机网络，稍后可重试。"
    )
