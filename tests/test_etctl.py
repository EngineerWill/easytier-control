"""Exercise the server CLI with a temporary home and fake service interfaces."""

# ruff: noqa: E402
import copy
import hashlib
import io
import json
import os
import stat
import sys
import tempfile
from contextlib import ExitStack, nullcontext, redirect_stderr, redirect_stdout
from pathlib import Path
from types import SimpleNamespace
from unittest import TestCase, skipUnless
from unittest.mock import Mock, call, patch

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT / "deploy"), str(ROOT / "lab")]
import config
import etctl


class AdminCommandTests(TestCase):
    def setUp(self):
        stack = ExitStack()
        self.addCleanup(stack.close)
        self.home = Path(stack.enter_context(tempfile.TemporaryDirectory())).resolve()
        self.settings = self.home / "data/settings.json"
        config.save(self.settings, dict(role="server", network={}))
        # Do not change os.name, PATH, umask, uid or lock state in the test process.
        self.os = SimpleNamespace(**vars(os))
        self.os.name = "posix"
        self.os.geteuid = Mock(return_value=0)
        self.os.environ = {}
        self.os.umask = Mock()
        stack.enter_context(patch.object(etctl, "os", self.os))
        self.host = stack.enter_context(patch.object(etctl, "host", spec=True, HOME=self.home))
        self.host.owned_service.return_value = True
        self.host.running.return_value = True
        self.host.mutex.side_effect = nullcontext
        self.request = stack.enter_context(patch.object(etctl.local_admin, "request"))
        self.devices = stack.enter_context(patch.object(etctl.inventory, "snapshot"))
        self.row = dict(
            name="office-aaaabbbb",
            id="a" * 32,
            label="办公室 PC",
            platform="Windows",
            code="A1B2C3D4",
            state="pending",
            created=1700000000,
            updated=1700000000,
            expires=1700000900,
        )
        self.history = dict(
            self.row, name="office-ccccdddd", id="b" * 32, code="11223344", state="active"
        )
        self.queue = dict(rows=[self.row, self.history], paused=False)
        self.request.return_value = self.queue

    def cli(self, *args, tty=False, answer=None):
        out, err = io.StringIO(), io.StringIO()
        with (
            redirect_stdout(out),
            redirect_stderr(err),
            patch.object(sys, "stdin", Mock(isatty=Mock(return_value=tty))),
            patch("builtins.input", return_value=answer) as prompt,
        ):
            etctl.main(list(args))
            self.assertEqual(prompt.call_count, int(answer is not None))
        return out.getvalue(), err.getvalue()

    def test_packages_checks_both_roles_without_rotating(self):
        self.request.return_value = {"path": "EasyTier-Join.zip", "sha256": "ab" * 32}
        admin = self.home / "data/exports/desk/EasyTier-Admin-desk.zip"
        with (
            patch.object(etctl.authority, "grant_lock", return_value=nullcontext()),
            patch("admin_packages.sync", return_value=[admin]) as build,
        ):
            output, _ = self.cli("packages")
        self.request.assert_called_once_with(self.home, "packages")
        build.assert_called_once_with(self.home)
        self.assertIn(str(admin), output)
        self.assertIn("EasyTier-Join.zip", output)

    def test_queue_pending_only_search_all_and_json(self):
        self.request.side_effect = lambda *a: copy.deepcopy(self.queue)
        out, _ = self.cli("queue")
        self.assertIn(self.row["name"], out)
        self.assertNotIn(self.history["name"], out)
        for term in ("a1b2 c3d4", "办公室pc", "WINDOWS"):
            with self.subTest(term=term):
                out, err = self.cli("queue", "--search", term, "--json")
                self.assertEqual(json.loads(out)["rows"], [self.row])
                self.assertEqual(err, "")
        out, _ = self.cli("queue", "--all", "--search", "1122 3344", "--json")
        self.assertEqual(json.loads(out)["rows"], [self.history])
        out, _ = self.cli("queue", "--all")
        self.assertIn("已完成入网", out)
        self.assertNotIn("已授权业务网", out)
        self.assertIn("sudo etctl devices", out)
        self.queue["paused"] = True
        out, _ = self.cli("queue", "--search", "absent")
        self.assertIn("暂停", out)
        self.assertIn("没有匹配", out)
        self.devices.assert_not_called()

    def test_device_address_filter_unknown_states_and_json(self):
        device = dict(
            name="office",
            ip="10.240.61.2",
            admin=True,
            enabled=True,
            online=None,
            registered=True,
            member=True,
            business_ip="10.240.62.6",
            business_online=False,
        )
        other = dict(device, name="laptop", ip="10.240.61.3", business_ip=None)
        orphan = dict(id="ab1c5858-3643-46b2-978f-96424667151c", business_ip="10.240.62.7")
        self.devices.side_effect = lambda home: dict(
            devices=[device, other], unmatched=[orphan], warnings=["管理网暂时不可用"]
        )
        for term in ("OFFICE", "10.240.61.2", "10.240.62.6"):
            with self.subTest(term=term):
                out, err = self.cli("devices", "--json", "--search", term)
                self.assertEqual(err, "")
                self.assertEqual(json.loads(out)["devices"], [device])
                self.assertEqual(json.loads(out)["unmatched"], [])
                self.assertEqual(json.loads(out)["warnings"], ["管理网暂时不可用"])
        out, _ = self.cli("devices", "--json", "--search", "AB1C5858")
        self.assertEqual(json.loads(out)["devices"], [])
        self.assertEqual(json.loads(out)["unmatched"], [orphan])
        out, err = self.cli("devices", "--search", "10.240.62.6")
        self.assertIn("未知", out)
        self.assertIn("中继未见", out)
        self.assertNotIn("laptop", out)
        self.assertIn("管理网暂时不可用", err)
        self.request.assert_not_called()

    def test_accept_and_reject_use_full_identifier_and_the_verified_code(self):
        for verb, action in (("accept", "approve"), ("reject", "reject")):
            with self.subTest(verb=verb):
                self.request.reset_mock()
                self.cli(verb, self.row["name"], "--code", "a1b2 c3d4")
                self.assertEqual(
                    self.request.call_args_list,
                    [
                        call(self.home, "snapshot"),
                        call(self.home, action, id=self.row["id"], code=self.row["code"]),
                    ],
                )
        self.cli("reject", self.row["name"], tty=True, answer=self.row["code"])
        self.request.assert_called_with(
            self.home, "reject", id=self.row["id"], code=self.row["code"]
        )

    def test_missing_wrong_or_ambiguous_decision_never_mutates(self):
        for args in (
            ("accept", "office", "--code", self.row["code"]),
            ("reject", self.row["label"], "--code", self.row["code"]),
            ("accept", self.row["name"]),
            ("reject", self.row["name"], "--code", "DEADBEEF"),
            ("accept", self.history["name"], "--code", self.history["code"]),
        ):
            with self.subTest(args=args), self.assertRaises(config.Problem):
                self.cli(*args)
        self.queue["rows"].append(dict(self.row, id="c" * 32))
        with self.assertRaises(config.Problem):
            self.cli("accept", self.row["name"], "--code", self.row["code"])
        self.assertEqual(self.request.call_args_list, [call(self.home, "snapshot")] * 6)

    def test_decision_lost_to_another_operator_is_not_retried(self):
        self.request.side_effect = [self.queue, config.Problem("申请已处理")]
        with self.assertRaisesRegex(config.Problem, "已处理"):
            self.cli("accept", self.row["name"], "--code", self.row["code"])
        self.assertEqual(self.request.call_count, 2)

    def test_rotation_requires_tty_and_exact_confirmation(self):
        for tty, answer in ((False, "ROTATE"), (True, "rotate"), (True, "")):
            with self.subTest(tty=tty, answer=answer), self.assertRaises(config.Problem):
                self.cli("rotate-join", tty=tty, answer=answer)
        self.request.assert_not_called()
        self.cli("rotate-join", tty=True, answer="ROTATE")
        self.request.assert_called_once_with(self.home, "rotate", confirm="rotate")

    def test_wrong_role_permissions_and_stopped_service(self):
        self.os.geteuid.return_value = 1000
        with self.assertRaisesRegex(config.Problem, "sudo"):
            self.cli("queue")
        self.host.assert_home.assert_not_called()
        self.os.geteuid.return_value = 0
        self.host.running.return_value = False
        with self.assertRaisesRegex(config.Problem, "start"):
            self.cli("queue")
        self.host.running.return_value = True
        config.save(self.settings, dict(role="client", network={}))
        with self.assertRaisesRegex(config.Problem, "服务器"):
            self.cli("devices")
        self.request.assert_not_called()
        self.devices.assert_not_called()

    def test_package_metadata_and_invalid_export_destinations(self):
        original = self.home / "site.zip"
        original.write_bytes(b"original")
        digest = hashlib.sha256(original.read_bytes()).hexdigest()
        self.request.return_value = dict(path=str(original), sha256=digest)
        out, _ = self.cli("join-package")
        self.assertIn(str(original), out)
        self.assertIn(digest, out)
        self.request.assert_called_once_with(self.home, "export")
        for path in ("relative.zip", self.home / "package.txt", original):
            with self.subTest(path=path), self.assertRaises(config.Problem):
                self.cli("join-package", "--output", str(path))
        self.assertEqual(original.read_bytes(), b"original")

    @skipUnless(os.name == "posix", "server file permissions require POSIX")
    def test_package_permissions_rotation_race_and_symlink(self):
        source = self.home / "current.zip"
        source.write_bytes(b"join-package")
        dest = self.home / "export.zip"
        digest = hashlib.sha256(source.read_bytes()).hexdigest()
        self.request.return_value = dict(path=str(source), sha256=digest)
        out, _ = self.cli("join-package", "--output", str(dest))
        self.assertIn(str(dest), out)
        self.assertEqual(dest.read_bytes(), source.read_bytes())
        self.assertEqual(stat.S_IMODE(dest.stat().st_mode), 0o600)
        link = self.home / "symlink.zip"
        link.symlink_to(dest)
        with self.assertRaises(config.Problem):
            self.cli("join-package", "--output", str(link))
        self.assertTrue(link.is_symlink())
        source.write_bytes(b"changed since verification")
        before = set(self.home.iterdir())
        with self.assertRaises(config.Problem):
            self.cli("join-package", "--output", str(self.home / "stale.zip"))
        self.assertEqual(set(self.home.iterdir()), before)
        self.assertEqual(dest.read_bytes(), b"join-package")

    def test_export_cannot_replace_a_file_created_after_the_digest_check(self):
        source = self.home / "current.zip"
        source.write_bytes(b"join-package")
        dest = self.home / "export.zip"
        digest = hashlib.sha256(source.read_bytes()).hexdigest()
        self.request.return_value = dict(path=str(source), sha256=digest)
        before = set(self.home.iterdir())

        def race(tmp, path):
            self.assertFalse(dest.exists())
            dest.write_bytes(b"unrelated")
            os.link(tmp, path)

        self.os.link = race
        with self.assertRaises(config.Problem):
            self.cli("join-package", "--output", str(dest))
        self.assertEqual(dest.read_bytes(), b"unrelated")
        self.assertEqual(set(self.home.iterdir()), before | {dest})
