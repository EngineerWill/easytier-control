"""One HTTP/1.1 request per mTLS connection. The public EasyTier listener never serves HTTP."""

# ruff: noqa: E402
import asyncio
import hashlib
import json
import re
import sys
import uuid
from pathlib import Path
from urllib.parse import unquote

from authority import Web
from config import DESK_PORT, H11_SHA256, LOOPBACK, Problem, read

APP = Path(__file__).resolve().parent
H11 = APP / "h11.whl"
if not H11.exists():
    H11 = APP.parent / "vendor" / "h11" / "h11-0.16.0-py3-none-any.whl"
if hashlib.sha256(H11.read_bytes()).hexdigest() != H11_SHA256:
    raise Problem("审批页依赖校验失败。")
sys.path.insert(0, str(H11))
import h11

ASSETS = {
    "/": ("index.html", "text/html; charset=utf-8"),
    "/style.css": ("style.css", "text/css; charset=utf-8"),
    "/desk.js": ("desk.js", "application/javascript; charset=utf-8"),
    "/network": ("network.html", "text/html; charset=utf-8"),
    "/network.css": ("network.css", "text/css; charset=utf-8"),
    "/network.js": ("network.js", "application/javascript; charset=utf-8"),
    "/updates": ("updates.html", "text/html; charset=utf-8"),
    "/updates.css": ("updates.css", "text/css; charset=utf-8"),
    "/updates.js": ("updates.js", "application/javascript; charset=utf-8"),
}


async def receive(conn, reader, limit=2048):
    req = None
    body = bytearray()
    while True:
        event = conn.next_event()
        if event is h11.NEED_DATA:
            chunk = await reader.read(4096)
            if not chunk:
                raise ValueError("incomplete request")
            conn.receive_data(chunk)
        elif isinstance(event, h11.Request):
            req = event
        elif isinstance(event, h11.Data):
            body.extend(event.data)
            if len(body) > limit:
                raise ValueError("oversized")
        elif isinstance(event, h11.EndOfMessage) and req:
            return req, body
        else:
            raise ValueError("malformed request")


def logged_in(apps, cookie):
    if not cookie:
        return False
    try:
        web = Web(apps.data)
        web.cookie = cookie.decode("ascii")
        # Only a session entitled to manage this specific network may use the desk.
        network = read(apps.data / "business.json")["network_id"]
        response = web.api("GET", f"networks/{network}/members")
        return isinstance(response, dict) and isinstance(response.get("members"), list)
    except (Problem, ValueError):
        return False


def session(apps, headers):
    web = Web(apps.data)
    web.cookie = headers[b"cookie"].decode("ascii")
    return web


def managed_target(apps, target):
    path = unquote(target.decode("ascii").split("?")[0]).rstrip("/")
    match = re.fullmatch("/api/v1/networks/([^/]+)", path)
    if not match:
        return False
    return uuid.UUID(match[1]) == uuid.UUID(read(apps.data / "business.json")["network_id"])


async def native_forward(req, body, writer):
    """One parsed request per connection. Keep the upstream fixed to the local Web API."""
    client = h11.Connection(h11.CLIENT)
    skip = {
        b"connection",
        b"transfer-encoding",
        b"content-length",
        b"upgrade",
        b"expect",
        b"keep-alive",
        b"proxy-connection",
        b"te",
        b"trailer",
    }
    headers = [(k, v) for k, v in req.headers if k not in skip]
    headers.extend([(b"connection", b"close"), (b"content-length", str(len(body)).encode())])
    packet = client.send(h11.Request(method=req.method, target=req.target, headers=headers))
    packet += client.send(h11.Data(data=bytes(body))) + client.send(h11.EndOfMessage())
    upstream, sink = await asyncio.wait_for(
        asyncio.open_connection("127.0.0.1", LOOPBACK["WEB"]), 5
    )
    try:
        sink.write(packet)
        await asyncio.wait_for(sink.drain(), 15)
        while chunk := await asyncio.wait_for(upstream.read(65536), 60):
            writer.write(chunk)
            await asyncio.wait_for(writer.drain(), 20)
    finally:
        sink.close()


async def native(apps, reader, writer, admin):
    """Route the managed network's settings through the same checks as the operations page."""
    conn = h11.Connection(h11.SERVER, max_incomplete_event_size=32768)
    try:
        req, body = await asyncio.wait_for(receive(conn, reader, 4 * 1024 * 1024), 20)
        host = f"{apps.network['MGMT_IP']}:{apps.network['HTTPS_PORT']}"
        headers = dict(req.headers)
        if headers.get(b"host") != host.encode() or not req.target.startswith(b"/"):
            raise ValueError
        if req.method not in (b"PATCH", b"DELETE") or not managed_target(apps, req.target):
            await native_forward(req, body, writer)
            return
        if req.method == b"DELETE":
            raise Problem("本站业务网正在使用，不能直接删除。")
        if (
            headers.get(b"origin") != ("https://" + host).encode()
            or headers.get(b"content-type", b"").split(b";")[0] != b"application/json"
        ):
            status, result = 403, {"message": "请通过本站管理网页提交。"}
        elif not await asyncio.to_thread(logged_in, apps, headers.get(b"cookie")):
            status, result = 401, {"message": "请重新登录管理网页。"}
        else:
            changes = json.loads(body)
            if not isinstance(changes, dict) or not isinstance(changes.get("settings"), dict):
                raise ValueError
            result = await asyncio.to_thread(
                apps.control.change, session(apps, headers), "native", changes
            )
            status = 200
    except Problem as exc:
        status, result = 409, {"message": str(exc)}
    except (h11.ProtocolError, ValueError, TypeError, KeyError):
        status, result = 400, {"message": "网络设置格式无效。"}
    except Exception:
        status, result = 503, {"message": "暂时不能确认变更结果，请刷新并核对本站业务配置。"}
    await respond(conn, writer, status, result)


async def dispatch(apps, req, body, admin):
    host = f"{apps.network['MGMT_IP']}:{DESK_PORT}"
    headers = dict(req.headers)
    if headers.get(b"host") != host.encode():
        return 400, {}
    path = req.target.decode("ascii")
    if path in ASSETS and req.method == b"GET":
        name, mime = ASSETS[path]
        doc = (
            (APP / "desk" / name)
            .read_bytes()
            .replace(b"__NATIVE_PORT__", str(apps.network["HTTPS_PORT"]).encode())
        )
        return 200, (mime, doc)
    if not await asyncio.to_thread(logged_in, apps, headers.get(b"cookie")):
        return 401, {"message": "请先登录同一管理地址上的 EasyTier 控制台。"}
    if req.method == b"GET" and path == "/api/requests":
        return 200, await asyncio.to_thread(apps.snapshot)
    if req.method == b"GET" and path == "/api/control":
        return 200, await asyncio.to_thread(apps.control.view, session(apps, headers))
    if req.method == b"GET" and path == "/api/updates":
        return 200, await asyncio.to_thread(apps.updates.snapshot, apps.control)
    if req.method == b"GET" and path == "/updates/setup.zip":
        return 200, ("application/zip", await asyncio.to_thread(apps.updates.link_download))
    if req.method == b"GET" and path == "/download":
        try:
            return 200, await asyncio.to_thread(apps.download)
        except OSError:
            return 503, {}
    if req.method != b"POST" or path not in (
        "/api/decision",
        "/api/rotate",
        "/api/control",
        "/api/updates",
    ):
        return 404, {}
    if (
        headers.get(b"origin") != ("https://" + host).encode()
        or headers.get(b"x-et-control") != b"desk"
        or headers.get(b"content-type", b"").split(b";")[0] != b"application/json"
    ):
        return 403, {}
    msg = json.loads(body)
    if not isinstance(msg, dict):
        return 400, {}
    if path == "/api/updates":
        await asyncio.to_thread(apps.updates.change, msg)
    elif path == "/api/control":
        await asyncio.to_thread(apps.control.action, session(apps, headers), msg)
    elif path == "/api/decision":
        await asyncio.to_thread(
            apps.checked_decision, msg.get("id"), msg.get("code"), msg.get("action"), admin
        )
    else:
        if msg.get("confirm") != "rotate":
            return 400, {}
        await asyncio.to_thread(apps.init_package, True)
    return 200, {"ok": True}


async def handle(apps, reader, writer, admin):
    conn = h11.Connection(h11.SERVER, max_incomplete_event_size=16384)
    try:
        req, body = await asyncio.wait_for(receive(conn, reader), 8)
        status, result = await dispatch(apps, req, body, admin)
    except Problem as e:
        status, result = 409, {"message": str(e)}
    except (h11.ProtocolError, asyncio.TimeoutError, UnicodeError, ValueError, KeyError):
        status, result = 400, {}
    except Exception:
        status, result = 503, {"message": "服务暂时不可用，稍后刷新。"}
    await respond(conn, writer, status, result)


async def respond(conn, writer, status, result):
    headers = [
        ("Cache-Control", "no-store"),
        ("X-Content-Type-Options", "nosniff"),
        ("Referrer-Policy", "no-referrer"),
        ("Connection", "close"),
        (
            "Content-Security-Policy",
            "default-src 'self'; script-src 'self'; style-src 'self'; object-src 'none'; frame-ancestors 'none'; base-uri 'none'; form-action 'none'",
        ),
    ]
    file = None
    try:
        if isinstance(result, tuple):
            mime, raw = result
            if mime == "application/zip":
                headers.append(
                    ("Content-Disposition", 'attachment; filename="EasyTier-Update-Setup.zip"')
                )
        elif isinstance(result, dict):
            mime = "application/json; charset=utf-8"
            raw = json.dumps(result, ensure_ascii=False).encode()
        else:
            file = result
            mime = "application/zip"
            headers.append(("Content-Disposition", 'attachment; filename="EasyTier-Join.zip"'))
        if file:
            file.seek(0, 2)
            length = file.tell()
            file.seek(0)
        else:
            length = len(raw)
        headers.extend([("Content-Type", mime), ("Content-Length", str(length))])
        writer.write(conn.send(h11.Response(status_code=status, headers=headers)))
        if file:
            while chunk := file.read(131072):
                writer.write(conn.send(h11.Data(data=chunk)))
                await asyncio.wait_for(writer.drain(), 15)
        else:
            writer.write(conn.send(h11.Data(data=raw)))
        writer.write(conn.send(h11.EndOfMessage()))
        await asyncio.wait_for(writer.drain(), 10)
    except (h11.ProtocolError, asyncio.TimeoutError, OSError):
        pass
    finally:
        if file:
            file.close()
