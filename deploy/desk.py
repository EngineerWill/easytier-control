"""One HTTP/1.1 request per mTLS connection. The public EasyTier listener never serves HTTP."""

# ruff: noqa: E402
import asyncio
import hashlib
import json
import sys
from pathlib import Path

from authority import Web
from config import DESK_PORT, Problem, read

APP = Path(__file__).resolve().parent
H11 = APP / "h11.whl"
if not H11.exists():
    H11 = APP.parent / "vendor" / "h11" / "h11-0.16.0-py3-none-any.whl"
if (
    hashlib.sha256(H11.read_bytes()).hexdigest()
    != "63cf8bbe7522de3bf65932fda1d9c2772064ffb3dae62d55932da54b31cb6c86"
):
    raise Problem("审批页依赖校验失败。")
sys.path.insert(0, str(H11))
import h11

ASSETS = {
    "/": ("index.html", "text/html; charset=utf-8"),
    "/style.css": ("style.css", "text/css; charset=utf-8"),
    "/desk.js": ("desk.js", "application/javascript; charset=utf-8"),
}


async def receive(conn, reader):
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
            if len(body) > 2048:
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
    if req.method == b"GET" and path == "/download":
        try:
            return 200, await asyncio.to_thread(apps.download)
        except OSError:
            return 503, {}
    if req.method != b"POST" or path not in ("/api/decision", "/api/rotate"):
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
    if path == "/api/decision":
        if msg.get("action") == "approve":
            # Detect a changed native Web password before issuing a permanent device grant.
            try:
                await asyncio.to_thread(Web(apps.data).login)
            except Problem:
                raise Problem(
                    "服务端无法登录控制台。如已更改 admin 密码，请在服务器运行 sudo bash install.sh sync-admin 后重试。"
                ) from None
        await asyncio.to_thread(
            apps.decide, msg.get("id"), msg.get("code"), msg.get("action"), admin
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
