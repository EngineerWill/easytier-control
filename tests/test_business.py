"""Exercise the server diagnostic and repair with a private test home and a fake Web API."""

# ruff: noqa: E402
import copy
import io
import json
import os
import stat
import sys
import tempfile
import unittest
import uuid
from contextlib import ExitStack, nullcontext, redirect_stdout
from pathlib import Path
from unittest.mock import Mock, patch

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT / f) for f in ("deploy", "lab")] + [str(ROOT)]
import business
import config
import setup


class BusinessChecks(unittest.TestCase):
    def setUp(self):
        stack = ExitStack()
        self.addCleanup(stack.close)
        self.home = Path(stack.enter_context(tempfile.TemporaryDirectory())).resolve()
        data = self.home / "data"
        self.path = "networks/" + str(uuid.uuid4())
        self.key = "original-private-relay-key"
        self.previous = "different-private-web-key"
        self.network = {
            "network_id": self.path.split("/")[1],
            "display_name": "ordinary site",
            "network_name": "private-network-name",
            "network_secret": self.previous,
            "networking_method": "Manual",
            "public_server_url": None,
            "peer_urls": ["udp://site.example:23999", "tcp://site.example:23999"],
            "virtual_cidr": "10.88.20.0/24",
            "secure_mode": True,
            "member_count": 2,
        }
        cfg = dict(PUBLIC_HOST="site.example", BUSINESS_PORT=23999, BUSINESS_CIDR="10.88.20.0/24")
        self.site = dict(role="server", network=cfg)
        config.save(data / "settings.json", self.site)
        config.save(data / "business.json", {"network_id": self.network["network_id"]})
        self.factory = stack.enter_context(patch.object(business.authority, "Web"))
        self.web = self.factory.return_value
        self.web.secrets = {"biz_name": self.network["network_name"], "biz_key": self.key}
        self.web.api.side_effect = self.api
        self.writes = []
        self.after_write = None
        self.host = stack.enter_context(patch.object(business, "host", spec=True))
        self.host.owned_service.return_value = self.host.running.return_value = True
        self.host.mutex.side_effect = nullcontext
        self.lock = stack.enter_context(
            patch.object(business.authority, "grant_lock", side_effect=lambda _: nullcontext())
        )
        self.out = stack.enter_context(redirect_stdout(io.StringIO()))
        self.interactive = stack.enter_context(
            patch.object(business.sys.stdin, "isatty", return_value=True)
        )
        self.prompt = stack.enter_context(patch("builtins.input", return_value="REPAIR"))

    def api(self, method, path, body=None):
        self.assertEqual(path, self.path)
        if method == "GET":
            return copy.deepcopy(self.network)
        self.assertEqual(method, "PATCH")
        self.assertEqual(len(self.backups()), 1)
        self.assertEqual(config.read(self.backups()[0]), self.network)
        self.writes.append(body)
        self.network.update(body["settings"], network_secret=body["network_secret"])
        if self.after_write:
            self.after_write()
        return copy.deepcopy(self.network)

    def backups(self):
        return list((self.home / "backups").glob("web-before-*.json"))

    def assert_redacted(self, text):
        for value in (self.key, self.previous, "private-network-name", "site.example", self.path):
            self.assertNotIn(value, text)

    def test_doctor_detects_only_key_drift_without_writing(self):
        self.assertFalse(business.run(self.home, as_json=True))
        report = json.loads(self.out.getvalue())
        self.assertFalse(report["ok"])
        self.assertTrue(report["can_repair"])
        self.assertFalse(report["checks"]["business_key"])
        self.assertEqual(sum(report["checks"].values()), len(report["checks"]) - 1)
        self.assert_redacted(self.out.getvalue())
        self.assert_redacted(repr(business.inspect(self.home)[1]))
        self.assertEqual(self.backups(), [])
        self.assertEqual(self.writes, [])
        self.prompt.assert_not_called()

    def test_healthy_site_is_a_no_op_even_in_repair_mode(self):
        self.network["network_secret"] = self.key
        self.assertTrue(business.run(self.home, repair=True))
        self.prompt.assert_not_called()
        self.assertEqual(self.writes, [])
        self.assertEqual(self.backups(), [])

    def test_unrelated_configuration_changes_block_repair(self):
        for change in (
            {"network_name": "other"},
            {"secure_mode": False},
            {"secure_mode": 1},
            {"networking_method": "Standalone"},
            {"virtual_cidr": "10.126.126.0/24"},
            {"peer_urls": []},
            {"peer_urls": self.network["peer_urls"][:1]},
            {"peer_urls": self.network["peer_urls"] + ["tcp://other.example:12110"]},
        ):
            with self.subTest(change=change), patch.dict(self.network, change):
                self.assertFalse(business.run(self.home, repair=True))
        self.assertEqual(self.writes, [])
        self.prompt.assert_not_called()
        self.assertEqual(self.backups(), [])

    def test_invalid_network_and_web_errors_do_not_disclose_private_data(self):
        for changes in (
            {"network_id": str(uuid.uuid4())},
            {"network_secret": None},
            {"peer_urls": None},
        ):
            with patch.dict(self.network, changes), self.assertRaises(config.Problem):
                business.run(self.home, repair=True)
        self.web.login.side_effect = config.Problem(self.previous)
        self.assertFalse(business.run(self.home, as_json=True))
        self.assertIn("sync-admin", json.loads(self.out.getvalue())["error"])
        self.assert_redacted(self.out.getvalue())
        self.assertFalse(self.writes)

    def test_status_check_is_read_only_and_nonfatal(self):
        business.status(self.home)
        self.assertIn("repair-biz-key", self.out.getvalue())
        self.web.api.side_effect = TimeoutError(self.key)
        business.status(self.home)
        self.assertIn("无法核对", self.out.getvalue())
        self.assert_redacted(self.out.getvalue())
        self.prompt.assert_not_called()

    def test_client_and_stopped_server_never_access_web(self):
        self.host.running.return_value = False
        with self.assertRaises(config.Problem):
            business.run(self.home, repair=True)
        self.host.running.return_value = True
        config.save(self.home / "data/settings.json", self.site | {"role": "client"})
        with self.assertRaisesRegex(config.Problem, "服务器"):
            business.run(self.home, repair=True)
        self.factory.assert_not_called()

    def test_confirmation_must_be_explicit_and_interactive(self):
        self.interactive.return_value = False
        with self.assertRaisesRegex(config.Problem, "交互"):
            business.run(self.home, repair=True)
        self.interactive.return_value = True
        self.prompt.side_effect = ["", "repair", "REPAIR ", EOFError(), KeyboardInterrupt()]
        for _ in range(5):
            self.assertFalse(business.run(self.home, repair=True))
        self.lock.assert_not_called()
        self.assertFalse(self.writes)
        self.assertFalse(self.backups())

    def test_after_confirmation_changes_or_shutdown_stop_the_operation(self):
        def drift(prompt):
            self.network["display_name"] = "new display name"
            return "REPAIR"

        self.prompt.side_effect = drift
        with self.assertRaisesRegex(config.Problem, "确认期间"):
            business.run(self.home, repair=True)
        self.host.running.side_effect = [True, False]
        with self.assertRaisesRegex(config.Problem, "控制服务"):
            business.run(self.home, repair=True)
        self.assertFalse(self.writes)
        self.assertFalse(self.backups())

    def test_incomplete_backup_never_changes_network(self):
        with (
            patch.object(business, "save", side_effect=PermissionError(self.previous)),
            self.assertRaisesRegex(config.Problem, "备份") as error,
        ):
            business.run(self.home, repair=True)
        self.assert_redacted(str(error.exception))
        self.assertFalse(self.writes)

    def test_cli_rejects_shortcuts_before_accessing_the_system(self):
        for args in (
            ["repair-biz-key", "--yes"],
            ["repair-biz-key", "--json"],
            ["doctor", "--offline"],
            ["doctor", "extra"],
        ):
            with (
                patch.object(sys, "argv", ["setup.py", *args]),
                patch.object(os, "umask"),
                patch.object(setup, "requirements", side_effect=AssertionError("system access")),
                self.assertRaises(config.Problem),
            ):
                setup.main()

    @unittest.skipUnless(os.name == "posix", "server uses POSIX private file permissions")
    def test_repair_preserves_metadata_and_is_idempotent(self):
        original = copy.deepcopy(self.network)
        self.assertTrue(business.run(self.home, repair=True))
        self.assertEqual(self.network, original | {"network_secret": self.key})
        self.assertEqual(config.read(self.backups()[0]), original)
        self.assertEqual(stat.S_IMODE(self.backups()[0].stat().st_mode), 0o600)
        self.assertTrue(business.run(self.home, repair=True))
        self.assertEqual(len(self.writes), 1)
        self.assertEqual(len(self.backups()), 1)
        self.assert_redacted(self.out.getvalue())

    @unittest.skipUnless(os.name == "posix", "server uses POSIX private file permissions")
    def test_lost_response_is_verified_without_replaying_the_patch(self):
        self.after_write = Mock(side_effect=TimeoutError(self.key))
        self.assertTrue(business.run(self.home, repair=True))
        self.assertEqual(len(self.writes), 1)
        self.assert_redacted(self.out.getvalue())

    @unittest.skipUnless(os.name == "posix", "server uses POSIX private file permissions")
    def test_failed_verification_is_not_reported_as_success(self):
        self.after_write = lambda: self.network.update(member_count=4)
        with self.assertRaisesRegex(config.Problem, "未能确认"):
            business.run(self.home, repair=True)
        self.assertEqual(len(self.writes), 1)
        self.assertEqual(len(self.backups()), 1)
        self.assert_redacted(self.out.getvalue())

    @unittest.skipUnless(os.name == "posix", "server uses POSIX private file permissions")
    def test_web_changed_while_saving_backup(self):
        def save_and_change(path, value):
            config.save(path, value)
            self.network["virtual_cidr"] = "10.77.0.0/24"

        with (
            patch.object(business, "save", side_effect=save_and_change),
            self.assertRaisesRegex(config.Problem, "备份期间"),
        ):
            business.run(self.home, repair=True)
        self.assertFalse(self.writes)

    @unittest.skipUnless(os.name == "posix", "server symlink")
    def test_redirected_backup_directory_is_never_used(self):
        other = self.home / "elsewhere"
        other.mkdir()
        (self.home / "backups").symlink_to(other)
        with self.assertRaisesRegex(config.Problem, "备份"):
            business.run(self.home, repair=True)
        self.assertEqual(list(other.iterdir()), [])
        self.assertFalse(self.writes)
