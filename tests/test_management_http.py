"""Web management request boundaries, without binding any ports."""

import asyncio
import json
import sys
import unittest
import uuid
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT / d) for d in ("deploy", "lab")]
import desk  # noqa: E402
from config import LOOPBACK, Problem  # noqa: E402


class ManagementHTTP(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.uid = str(uuid.uuid4())
        self.path = "/api/v1/networks/" + self.uid
        self.apps = SimpleNamespace(
            network={"MGMT_IP": "10.4.0.1", "HTTPS_PORT": 12443}, control=Mock(), data=ROOT
        )
        self.apps.control.view.return_value = {"devices": []}
        self.apps.control.change.return_value = {"network_id": self.uid}
        self.web = Mock()
        for name, value in (
            ("logged_in", Mock(return_value=True)),
            ("session", Mock(return_value=self.web)),
            ("read", Mock(return_value={"network_id": self.uid})),
        ):
            ctx = patch.object(desk, name, value)
            ctx.start()
            self.addCleanup(ctx.stop)

    async def request(
        self, native=False, target="/api/control", method="POST", data=None, origin=True, csrf=True
    ):
        port = 12443 if native else 12445
        host = f"10.4.0.1:{port}"
        body = json.dumps({} if data is None else data).encode()
        headers = [
            f"{method} {target} HTTP/1.1",
            "Host: " + host,
            "Cookie: test-session",
            "Content-Type: application/json",
            f"Content-Length: {len(body)}",
        ]
        if origin:
            headers.append("Origin: https://" + host)
        if csrf:
            headers.append("X-ET-Control: desk")
        reader = asyncio.StreamReader()
        reader.feed_data(("\r\n".join(headers) + "\r\n\r\n").encode() + body)
        reader.feed_eof()
        writer = Mock()
        writer.drain = AsyncMock()
        await (desk.native if native else desk.handle)(
            self.apps, reader, writer, "admin-fingerprint"
        )
        raw = b"".join(call.args[0] for call in writer.write.call_args_list)
        return int(raw.split(b" ", 2)[1]), raw

    async def test_wrong_session_missing_origin_or_header_never_operates(self):
        for options in ({"origin": False}, {"csrf": False}):
            self.assertEqual((await self.request(**options))[0], 403)
        self.assertEqual((await self.request(True, self.path, "PATCH", {}, False))[0], 403)
        desk.logged_in.return_value = False
        self.assertEqual((await self.request(method="GET"))[0], 401)
        self.assertEqual((await self.request(True, self.path, "PATCH"))[0], 401)
        self.assertEqual((await self.request())[0], 401)
        self.apps.control.action.assert_not_called()
        self.apps.control.change.assert_not_called()
        self.apps.control.view.assert_not_called()

    async def test_native_editor_dispatches_only_current_network_settings(self):
        msg = {"settings": {"virtual_cidr": "10.5.0.0/24"}}
        with patch.object(desk, "native_forward", new_callable=AsyncMock) as upstream:
            self.assertEqual((await self.request(True, self.path + "?t=1", "PATCH", msg))[0], 200)
            self.apps.control.change.assert_called_once_with(self.web, "native", msg)
            self.assertEqual((await self.request(True, self.path, "DELETE"))[0], 409)
            upstream.assert_not_called()
        other = f"/api/v1/networks/{uuid.uuid4()}"
        self.assertFalse(desk.managed_target(self.apps, other.encode()))
        self.assertFalse(desk.managed_target(self.apps, (self.path + "/members").encode()))

    async def test_control_returns_only_whitelisted_report_and_success(self):
        self.apps.control.action.return_value = {"network_secret": "not-for-output"}
        status, body = await self.request(method="GET")
        self.assertEqual(status, 200)
        self.assertIn(b"no-store", body)
        self.assertEqual(json.loads(body.split(b"\r\n\r\n", 1)[1]), {"devices": []})
        command = {"action": "restart", "device": self.uid}
        status, body = await self.request(data=command)
        self.assertEqual(status, 200)
        self.assertNotIn(b"not-for-output", body)
        self.apps.control.action.assert_called_once_with(self.web, command)

    async def test_update_center_requires_the_site_session_origin_and_header(self):
        self.apps.updates = Mock()
        self.apps.updates.snapshot.return_value = {"choices": []}
        path = "/api/updates"
        with patch.object(desk, "logged_in", return_value=False):
            self.assertEqual((await self.request(target=path, method="GET"))[0], 401)
            self.assertEqual((await self.request(target=path))[0], 401)
            self.assertEqual(
                (await self.request(target="/updates/setup.zip", method="GET"))[0], 401
            )
        self.apps.updates.link_download.assert_not_called()
        self.apps.updates.link_download.return_value = b"test-link"
        status, raw = await self.request(target="/updates/setup.zip", method="GET")
        self.assertEqual(status, 200)
        self.assertIn(b'filename="EasyTier-Update-Setup.zip"', raw)
        self.assertTrue(raw.endswith(b"test-link"))
        self.assertEqual((await self.request(target=path, csrf=False))[0], 403)
        self.assertEqual((await self.request(target=path, origin=False))[0], 403)
        self.apps.updates.change.assert_not_called()
        self.apps.updates.snapshot.assert_not_called()
        self.assertEqual((await self.request(target=path, method="GET"))[0], 200)
        self.apps.updates.snapshot.assert_called_once_with(self.apps.control)
        request = {"action": "refresh"}
        self.assertEqual((await self.request(target=path, data=request))[0], 200)
        self.apps.updates.change.assert_called_once_with(request)

    async def test_errors_never_echo_unexpected_exception_data(self):
        self.apps.control.action.side_effect = RuntimeError("private example")
        status, raw = await self.request()
        self.assertEqual(status, 503)
        self.assertNotIn(b"private example", raw)
        self.apps.control.change.side_effect = Problem("route conflict")
        status, raw = await self.request(True, self.path, "PATCH", {"settings": {}})
        self.assertEqual(status, 409)
        self.assertIn(b"route conflict", raw)

    async def test_native_login_remains_confined_to_loopback_and_closes_after_one_request(self):
        incoming = asyncio.StreamReader()
        incoming.feed_data(
            b"HTTP/1.1 200 OK\r\nContent-Length: 2\r\nSet-Cookie: simulated\r\n\r\n{}"
        )
        incoming.feed_eof()
        sink = Mock()
        sink.drain = AsyncMock()
        with patch.object(
            desk.asyncio, "open_connection", AsyncMock(return_value=(incoming, sink))
        ) as upstream:
            status, raw = await self.request(True, "/api/v1/auth/login")
        self.assertEqual(status, 200)
        upstream.assert_called_once_with("127.0.0.1", LOOPBACK["WEB"])
        self.assertIn(b"connection: close", sink.write.call_args.args[0].lower())
        self.assertIn(b"Set-Cookie: simulated", raw)
        sink.close.assert_called_once()
