"""Exercise the Linux management socket in a disposable home, with no live credentials."""

# ruff: noqa: E402
import asyncio
import hashlib
import os
import socket
import stat
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT / "deploy"), str(ROOT / "lab")]
import admission
import config
import local_admin


@unittest.skipUnless(sys.platform.startswith("linux"), "Linux peer credentials required")
class AdminSocketTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        work = tempfile.TemporaryDirectory(prefix="et-socket-")
        self.addCleanup(work.cleanup)
        self.home = Path(work.name)
        self.path = self.home / local_admin.SOCKET_NAME
        (self.home / "data").mkdir()
        self.apps = admission.Applications(
            self.home,
            self.home / "data",
            {"PUBLIC_HOST": "198.18.0.1"},
            Mock(),
            clock=lambda: 1000,
        )
        self.digest = hashlib.sha256(b"package").hexdigest()
        config.save(self.apps.shared, {"expires": 2000, "sha256": self.digest})
        self.fields = dict(id="1" * 32, code="AA123456")
        self.record = self.apps.path(self.fields["id"])
        config.save(
            self.record,
            dict(
                **self.fields,
                state="pending",
                name="office-12345678",
                label="办公室",
                platform="Linux",
                src="10.240.61.210",
                created=999,
                updated=999,
                expires=1600,
                digest="do-not-print",
            ),
        )

    async def call(self, action, **params):
        return await asyncio.to_thread(local_admin.request, self.home, action, **params)

    async def test_shared_snapshot_and_verified_decisions(self):
        with patch.object(admission, "Web") as web:
            async with local_admin.listen(self.apps):
                self.assertEqual(stat.S_IMODE(self.path.stat().st_mode), 0o600)
                result = await self.call("snapshot")
                self.assertEqual(result, self.apps.snapshot())
                self.assertNotIn("do-not-print", str(result))
                web.return_value.login.side_effect = config.Problem("dummy-secret")
                with self.assertRaisesRegex(config.Problem, "sync-admin"):
                    await self.call("approve", **self.fields)
                self.assertEqual(config.read(self.record)["state"], "pending")
                web.return_value.login.side_effect = None
                with self.assertRaises(config.Problem):
                    await self.call("approve", id=self.fields["id"], code="AABBCC00")
                self.assertEqual(await self.call("approve", **self.fields), {})
                self.assertEqual(self.apps.snapshot()["rows"][0]["state"], "approved")
                with self.assertRaises(config.Problem):
                    await self.call("reject", **self.fields)
                self.assertEqual(config.read(self.record)["state"], "approved")
        self.assertFalse(self.path.exists())

    async def test_invalid_and_stale_inputs(self):
        async with local_admin.listen(self.apps):
            for cmd, fields in (
                ("snapshot", {"extra": False}),
                ("rotate", {}),
                ("rotate", {"confirm": "yes"}),
                ("reject", {"id": "../invalid", "code": "AB123456"}),
                ("approve", {**self.fields, "admin": "true"}),
                ("unknown", {}),
            ):
                with self.subTest(cmd=cmd), self.assertRaises(config.Problem):
                    await self.call(cmd, **fields)
            self.assertEqual(self.apps.snapshot()["rows"][0]["state"], "pending")
            with patch.object(self.apps, "init_package") as rotate:
                self.assertEqual(await self.call("rotate", confirm="rotate"), {})
                rotate.assert_called_once_with(force=True)
            self.assertEqual(await self.call("reject", **self.fields), {})
            self.assertEqual(self.apps.snapshot()["rows"][0]["state"], "rejected")

    async def test_concurrent_decisions_cannot_overwrite_each_other(self):
        async with local_admin.listen(self.apps):
            with patch.object(admission, "Web"):
                results = await asyncio.gather(
                    self.call("approve", **self.fields),
                    asyncio.to_thread(
                        self.apps.checked_decision,
                        self.fields["id"],
                        self.fields["code"],
                        "reject",
                        "web",
                    ),
                    return_exceptions=True,
                )
            self.assertEqual(sum(isinstance(r, config.Problem) for r in results), 1)
            expected = "approved" if results[0] == {} else "rejected"
            self.assertEqual(self.apps.snapshot()["rows"][0]["state"], expected)

    async def test_export_verifies_published_zip_and_hides_internal_failures(self):
        async with local_admin.listen(self.apps):
            config.write(self.apps.archive, b"package")
            with patch.object(self.apps, "init_package") as repair:
                self.assertEqual((await self.call("packages"))["sha256"], self.digest)
                repair.assert_called_once_with()
                with self.assertRaises(config.Problem):
                    await self.call("packages", force="true")
                repair.assert_called_once_with()
            self.assertEqual(
                await self.call("export"),
                dict(path=str(self.apps.archive), sha256=self.digest),
            )
            config.write(self.apps.archive, b"wrong")
            with self.assertRaisesRegex(config.Problem, "校验失败"):
                await self.call("export")
            self.apps.paused = True
            with self.assertRaisesRegex(config.Problem, "恢复"):
                await self.call("export")
            with patch.object(self.apps, "snapshot", side_effect=RuntimeError("dummy-secret")):
                with self.assertRaises(config.Problem) as exc:
                    await self.call("snapshot")
                self.assertNotIn("dummy-secret", str(exc.exception))

    async def test_owner_check_and_safe_socket_recovery(self):
        left, right = socket.socketpair()
        with left, right, patch.object(os, "geteuid", return_value=os.geteuid() + 1):
            with self.assertRaises(config.Problem):
                local_admin._check_uid(left)
        with self.assertRaisesRegex(config.Problem, "update"):
            await self.call("snapshot")
        with socket.socket(socket.AF_UNIX) as stale:
            stale.bind(str(self.path))
        async with local_admin.listen(self.apps):
            with self.assertRaises(config.Problem):
                async with local_admin.listen(self.apps):
                    self.fail("second socket must not replace live socket")
            self.assertEqual(await self.call("snapshot"), self.apps.snapshot())
        self.path.write_text("other file")
        with self.assertRaises(config.Problem):
            async with local_admin.listen(self.apps):
                self.fail("must not replace regular file")
        self.assertEqual(self.path.read_text(), "other file")
