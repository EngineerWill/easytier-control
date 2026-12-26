"""One request per local Linux socket. All mutations run in the live supervisor."""

import asyncio
import contextlib
import errno
import json
import os
import re
import socket
import stat
import struct
from pathlib import Path

from config import Problem

SOCKET_NAME = "admin.sock"
MAX_REQUEST = 2048
MAX_RESPONSE = 16 * 1024 * 1024


def _check_uid(sock):
    # The deployed supervisor runs as root. Isolated tests can use the test owner's uid.
    cred = sock.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, struct.calcsize("iII"))
    _, uid, _ = struct.unpack("iII", cred)
    if uid != os.geteuid():
        raise Problem("本机管理连接身份不匹配。")


def _dispatch(apps, msg):
    if not isinstance(msg, dict) or not all(isinstance(v, str) for v in msg.values()):
        raise Problem("管理请求格式错误。")
    action = msg.get("action")
    if action == "snapshot" and len(msg) == 1:
        return apps.snapshot()
    if action == "export" and len(msg) == 1:
        return apps.verified_package()
    if action == "packages" and len(msg) == 1:
        # Reuse a valid grant and keep current approvals. Only rotate on expiry/revocation.
        apps.init_package()
        return apps.verified_package()
    if (
        action in ("approve", "reject")
        and set(msg) == {"action", "id", "code"}
        and re.fullmatch("[a-f0-9]{32}", msg["id"])
        and re.fullmatch("[A-F0-9]{8}", msg["code"])
    ):
        apps.checked_decision(msg["id"], msg["code"], action, "local")
        return {}
    if msg == {"action": "rotate", "confirm": "rotate"}:
        apps.init_package(force=True)
        return {}
    raise Problem("请核对管理操作、申请编号、核对码及确认信息。")


def _encode(obj):
    return json.dumps(obj, ensure_ascii=False, separators=(",", ":")).encode() + b"\n"


async def _handle(apps, reader, writer):
    try:
        _check_uid(writer.get_extra_info("socket"))
        try:
            raw = await asyncio.wait_for(reader.readline(), timeout=5)
            if not raw.endswith(b"\n"):
                return
            result = await asyncio.to_thread(_dispatch, apps, json.loads(raw))
            reply = _encode({"result": result})
            if len(reply) > MAX_RESPONSE:
                raise Problem("申请记录过多，请在审批页查看。")
        except Problem as exc:
            reply = _encode({"error": str(exc)})
        except Exception:
            reply = _encode({"error": "本机管理请求失败，请检查服务状态并刷新。"})
        writer.write(reply)
        await asyncio.wait_for(writer.drain(), timeout=10)
    except (Problem, OSError, asyncio.TimeoutError):
        pass
    finally:
        writer.close()


def _bind(sock, path):
    try:
        sock.bind(str(path))
    except OSError as exc:
        if exc.errno != errno.EADDRINUSE:
            raise
        # Do not unlink a live service, a symlink or an unrelated file on restart.
        node = path.lstat()
        if not stat.S_ISSOCK(node.st_mode) or node.st_uid != os.geteuid():
            raise Problem("本机管理接口路径已被占用。") from None
        with socket.socket(socket.AF_UNIX) as probe:
            probe.settimeout(1)
            try:
                probe.connect(str(path))
            except ConnectionRefusedError:
                if not os.path.samestat(node, path.lstat()):
                    raise Problem("本机管理接口已变更。") from None
                path.unlink()
                sock.bind(str(path))
            else:
                raise Problem("本机管理接口已在运行。")


@contextlib.asynccontextmanager
async def listen(apps):
    path = apps.home / SOCKET_NAME
    with socket.socket(socket.AF_UNIX) as sock:
        await asyncio.to_thread(_bind, sock, path)
        node = path.lstat()
        try:
            path.chmod(0o600)
            async with await asyncio.start_unix_server(
                lambda r, w: _handle(apps, r, w), sock=sock, limit=MAX_REQUEST
            ):
                yield
        finally:
            with contextlib.suppress(OSError):
                if os.path.samestat(node, path.lstat()):
                    path.unlink()


def request(home, action, **params):
    """Call the installed supervisor. Never retry an ambiguous mutation automatically."""
    try:
        with socket.socket(socket.AF_UNIX) as sock:
            sock.settimeout(5)
            sock.connect(str(Path(home) / SOCKET_NAME))
            _check_uid(sock)
            sock.settimeout(90)
            sock.sendall(_encode({"action": action, **params}))
            with sock.makefile("rb") as src:
                raw = src.readline(MAX_RESPONSE + 1)
            if len(raw) > MAX_RESPONSE or not raw.endswith(b"\n"):
                raise Problem("本机管理响应不完整，请刷新确认操作结果。")
            reply = json.loads(raw)
    except (FileNotFoundError, ConnectionRefusedError):
        raise Problem(
            "本机管理接口不可用，请确认服务已启动。旧版服务器需先执行 sudo bash install.sh update。"
        ) from None
    except (OSError, TypeError, ValueError):
        raise Problem("本机管理通信失败，请刷新确认操作结果。") from None
    if isinstance(reply, dict):
        if isinstance(reply.get("error"), str):
            raise Problem(reply["error"])
        if isinstance(reply.get("result"), dict):
            return reply["result"]
    raise Problem("本机管理接口响应无效。")
