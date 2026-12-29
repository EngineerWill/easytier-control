"""Cross-platform device management and server preflight, using no live network."""

import contextlib
import copy
import json
import ipaddress
import os
import sys
import tempfile
import threading
import time
import unittest
import uuid
from pathlib import Path
from unittest.mock import Mock, patch

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT / f) for f in ("deploy", "lab")]
import config  # noqa: E402
import controller  # noqa: E402
import management as m  # noqa: E402
import platform_ops as host  # noqa: E402


def network():
    return config.routing(dict(config.SERVER_DEFAULTS, PUBLIC_HOST="198.18.0.1"))


def device_report(device):
    return {
        "schema": 1,
        "device": device,
        "version": "v1.1.0",
        "core": "v2.7.2",
        "running": True,
        "ip": "10.240.62.2",
        "peers": 1,
        "cidr": "10.240.62.0/24",
        "ack": None,
        "probe": None,
    }


class DeviceTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name).resolve()
        self.uid = str(uuid.uuid4())
        self.cmd = {
            "id": uuid.uuid4().hex,
            "action": "restart",
            "device": self.uid,
            "expires": int(time.time()) + 40,
        }
        self.app = Mock(home=root, data=root / "data", bin=root / "bin", cfg=network())
        self.app.state = dict(role="client", device=self.uid, network=self.app.cfg)
        config.save(root / "version.json", {"version": "v2.7.2", "control": "v1.1.0"})
        config.save(root / "data/settings.json", self.app.state)
        self.tool = Mock(
            return_value=[
                {"cost": "Local", "cidr": "10.240.62.2/24"},
                {"cost": "p2p", "ipv4": "10.240.62.1"},
                {"cost": "p2p"},
            ]
        )
        self.app.live.return_value = True
        self.client = m.Device(self.app, self.tool)

    def test_restart_once_across_process_reload_and_lost_receipt(self):
        self.client.execute(self.cmd)
        m.Device(self.app, self.tool).execute(self.cmd)
        self.app.restart_business.assert_called_once_with()
        self.app.reconnect_config.assert_not_called()
        self.assertEqual(self.client.report()["ack"], {"id": self.cmd["id"], "state": "done"})

    def test_only_two_fixed_current_device_actions_are_accepted(self):
        for change in [
            {"device": str(uuid.uuid4())},
            {"action": "stop"},
            {"action": "upgrade"},
            {"id": "a"},
            {"expires": int(time.time()) - 1},
            {"expires": 10**11},
            {"extra": "test"},
        ]:
            self.client.execute(self.cmd | change)
        self.app.restart_business.assert_not_called()
        self.app.reconnect_config.assert_not_called()
        self.assertFalse(self.client.receipt.exists())
        self.client.execute(self.cmd | {"action": "resync"})
        self.app.reconnect_config.assert_called_once_with()

    def test_local_preflight_discloses_only_verdict_and_caches_by_probe_id(self):
        marker = uuid.uuid4().hex
        reply = {
            "schema": 1,
            "cidr": self.app.cfg["BUSINESS_CIDR"],
            "probe": {"id": marker, "cidr": "10.8.0.0/24"},
        }
        with patch.object(
            host, "ipv4_routes", return_value=[ipaddress.ip_network("10.8.0.57/32")]
        ) as scan:
            self.client.apply(reply)
            self.client.apply(reply)
            scan.assert_called_once()
        report = self.client.report()
        self.assertEqual(report["probe"], {"id": marker, "state": "conflict"})
        self.assertNotIn("10.8.", json.dumps(report))
        self.assertEqual(report["peers"], 1)

    def test_older_server_and_invalid_or_conflicting_subnet_do_not_replace_record(self):
        state = self.app.data / "settings.json"
        old = state.read_bytes()
        self.client.apply(None)
        self.assertFalse(self.client.enabled)
        with self.assertRaises(config.Problem):
            self.client.apply({"schema": 1, "cidr": "10.240.61.0/24"})
        with patch.object(host, "business_route_check", return_value="unknown"):
            self.client.apply({"schema": 1, "cidr": "10.8.0.0/24", "command": self.cmd})
        self.assertTrue(self.client.blocked)
        self.app.restart_business.assert_not_called()
        self.assertEqual(state.read_bytes(), old)
        with patch.object(host, "business_route_check", return_value="clear"):
            self.client.apply({"schema": 1, "cidr": "10.8.0.0/24"})
        self.assertFalse(self.client.blocked)
        self.assertEqual(config.read(state)["network"]["BUSINESS_CIDR"], "10.8.0.0/24")


class FleetTests(unittest.TestCase):
    def setUp(self):
        self.now = 100
        self.f = m.Fleet(lambda: self.now)
        self.uid = str(uuid.uuid4())
        self.other = str(uuid.uuid4())
        self.cidr = "10.240.62.0/24"
        self.raw = device_report(self.uid)

    def test_target_is_bound_to_verified_device_and_reports_are_whitelisted(self):
        with self.assertRaises(ValueError):
            self.f.update(self.other, self.raw, self.cidr)
        self.f.update(self.uid, self.raw | {"secret": "not-for-admin"}, self.cidr)
        self.assertNotIn("not-for-admin", str(self.f.state(self.uid)))
        self.f.request(self.uid, "restart")
        other = self.f.update(self.other, device_report(self.other), self.cidr)
        self.assertNotIn("command", other)
        cmd = self.f.update(self.uid, self.raw, self.cidr)["command"]
        self.assertEqual(cmd["device"], self.uid)
        with self.assertRaises(config.Problem):
            self.f.request(self.uid, "resync")
        ack = self.raw | {"ack": {"id": cmd["id"], "state": "done"}}
        self.assertNotIn("command", self.f.update(self.uid, ack, self.cidr))
        self.assertEqual(self.f.state(self.uid)["command"]["state"], "done")

    def test_offline_and_expired_operations_are_not_replayed(self):
        with self.assertRaises(config.Problem):
            self.f.request(self.uid, "restart")
        self.f.update(self.uid, self.raw, self.cidr)
        self.f.request(self.uid, "restart")
        self.now += 70
        self.assertFalse(self.f.state(self.uid)["fresh"])
        self.assertNotIn("command", self.f.update(self.uid, self.raw, self.cidr))
        self.assertEqual(self.f.state(self.uid)["command"]["state"], "expired")
        with self.assertRaises(config.Problem):
            self.f.request(self.uid, "not-allowed")

    def test_no_stale_or_missing_result_can_pass_route_check(self):
        self.assertEqual(self.f.preflight([self.uid], "10.20.0.0/24", 0), {self.uid: "timeout"})
        self.assertIsNone(self.f.probe)
        self.assertEqual(self.f.results, {})


class ControllerTests(unittest.TestCase):
    def setUp(self):
        stack = contextlib.ExitStack()
        self.addCleanup(stack.close)
        home = Path(stack.enter_context(tempfile.TemporaryDirectory())).resolve()
        self.site = network()
        self.ctrl_key = "original-relay-key-keep-private"
        self.identity = str(uuid.uuid4())
        self.data = home / "data"
        self.apps = Mock(lock=threading.RLock())
        self.apps.intake_paused.return_value = False
        self.apps.records.return_value = []
        self.runtime = Mock(
            home=home, data=self.data, cfg=self.site, apps=self.apps, bin=home / "bin"
        )
        self.runtime.keys = dict(mgmt_name="test", biz_name="lab", biz_key=self.ctrl_key)
        self.runtime.live.return_value = True
        self.runtime.restart_business.side_effect = lambda key: self.runtime.keys.update(
            biz_key=key
        )
        self.c = controller.Controller(self.runtime, Mock(return_value=[]))
        config.save(self.data / "business.json", dict(network_id=self.identity))
        config.save(self.data / "settings.json", dict(role="server", network=self.site))
        config.save(self.data / "secrets.json", self.runtime.keys | {"admin": "private"})
        self.network = dict(
            network_id=self.identity,
            display_name="业务网",
            network_name="lab",
            network_secret=self.ctrl_key,
            networking_method="Manual",
            secure_mode=True,
            virtual_cidr=self.site["BUSINESS_CIDR"],
            peer_urls=["tcp://198.18.0.1:12110", "udp://198.18.0.1:12110"],
        )
        self.members = []
        self.web = Mock()
        self.web.api.side_effect = self.api
        self.writes = []
        stack.enter_context(
            patch.object(
                controller.authority, "grant_lock", side_effect=lambda _: contextlib.nullcontext()
            )
        )
        stack.enter_context(patch.object(host, "business_route_check", return_value="clear"))
        stack.enter_context(patch.object(controller.authority, "Web", return_value=self.web))
        self.packages = stack.enter_context(patch.object(controller.admin_packages, "sync"))

    def api(self, method, path, body=None):
        root = "networks/" + self.identity
        if path == root + "/members":
            self.assertEqual(method, "GET")
            return {"members": copy.deepcopy(self.members)}
        self.assertEqual(path, root)
        if method == "PATCH":
            self.assertTrue(self.c.pending.is_file())
            self.writes.append(method)
            self.network.update(body["settings"])
            if "network_secret" in body:
                self.network["network_secret"] = body["network_secret"]
        return copy.deepcopy(self.network)

    def action(self, action, **kw):
        self.c.action(self.web, dict(revision=self.c.revision, action=action, confirm=action, **kw))

    def test_stale_revision_invalid_target_and_fixed_addresses_stop_before_web_write(self):
        with self.assertRaises(config.Problem):
            self.c.action(
                self.web, {"revision": "stale", "action": "rotate-key", "confirm": "rotate-key"}
            )
        for invalid in ("127.0.0.0/24", "10.240.61.0/24", "10.0.0.3/24", "10.1.1.0/30"):
            with self.assertRaises(config.Problem):
                self.action("subnet", cidr=invalid)
        self.members = [dict(device_id="member", virtual_ipv4="10.240.62.4")]
        with self.assertRaisesRegex(config.Problem, "固定"):
            self.action("subnet", cidr="10.88.0.0/24")
        self.members = [dict(device_id="member", online=True)]
        with self.assertRaisesRegex(config.Problem, "回报"):
            self.action("subnet", cidr="10.88.0.0/24")
        self.assertEqual(self.writes, [])

    def test_local_drift_and_missing_authorization_never_change_the_network(self):
        config.save(
            self.data / "secrets.json", self.runtime.keys | {"biz_key": "newer-local-setting"}
        )
        with self.assertRaisesRegex(config.Problem, "运行参数"):
            self.action("rotate-key")
        with self.assertRaisesRegex(config.Problem, "确认"):
            self.c.action(self.web, {"action": "rotate-key", "revision": self.c.revision})
        self.assertFalse(self.writes)

    @unittest.skipUnless(os.name == "posix", "production backups use POSIX protection")
    def test_backup_tampering_disables_rollback_but_does_not_hide_active_status(self):
        self.action("rotate-key")
        before = self.c.view(self.web)
        self.assertTrue(before["rollback"])
        self.assertTrue(before["previous"]["key_changed"])
        backup = self.c._backup(config.read(self.c.history)["id"])
        config.save(backup, config.read(backup) | {"network_secret": "different-value"})
        self.assertFalse(self.c.view(self.web)["rollback"])
        with self.assertRaisesRegex(config.Problem, "校验"):
            self.action("rollback")
        self.assertEqual(len(self.writes), 1)

    def test_native_cannot_silently_change_identity_security_or_peers(self):
        fields = {k: self.network[k] for k in controller.FIELDS}
        for change in (
            {"network_name": "other"},
            {"secure_mode": False},
            {"peer_urls": []},
            {"networking_method": "Standalone"},
        ):
            with self.assertRaises(config.Problem):
                self.c.change(self.web, "native", {"settings": fields | change})
        self.assertEqual(self.writes, [])

    @unittest.skipUnless(os.name == "posix", "production backups use POSIX protection")
    def test_key_failure_reverts_web_and_local_and_keeps_members(self):
        def restart(key):
            self.runtime.keys["biz_key"] = key
            if key != self.ctrl_key:
                raise RuntimeError("cannot start")

        self.runtime.restart_business.side_effect = restart
        with self.assertRaisesRegex(config.Problem, "已恢复"):
            self.action("rotate-key")
        self.assertEqual(self.writes, ["PATCH", "PATCH"])
        self.assertFalse(self.c.pending.exists())
        self.assertEqual(config.read(self.data / "secrets.json")["biz_key"], self.ctrl_key)
        self.assertEqual(self.network["network_secret"], self.ctrl_key)
        self.assertEqual(self.runtime.keys["biz_key"], self.ctrl_key)

    @unittest.skipUnless(os.name == "posix", "production backups use POSIX protection")
    def test_lost_patch_reply_is_confirmed_without_replay_and_backup_is_private(self):
        def lost(method, path, body=None):
            result = self.api(method, path, body)
            if method == "PATCH":
                raise TimeoutError()
            return result

        self.web.api.side_effect = lost
        self.action("rotate-key")
        self.assertEqual(len(self.writes), 1)
        self.assertNotEqual(self.network["network_secret"], self.ctrl_key)
        self.assertEqual(self.network["network_secret"], self.runtime.keys["biz_key"])
        self.assertNotIn(self.ctrl_key, json.dumps(self.c.view(self.web)))
        self.assertNotIn(self.network["network_secret"], json.dumps(self.c.view(self.web)))
        (backup,) = (self.runtime.home / "backups").glob("managed-*.json")
        self.assertEqual(backup.stat().st_mode & 0o777, 0o600)
        self.action("rollback")
        self.assertEqual(self.network["network_secret"], self.ctrl_key)
        self.assertEqual(config.read(self.data / "secrets.json")["admin"], "private")

    @unittest.skipUnless(os.name == "posix", "production backups use POSIX protection")
    def test_package_failure_rolls_back_before_resume(self):
        self.packages.side_effect = [OSError("disk full"), []]
        with self.assertRaisesRegex(config.Problem, "已恢复"):
            self.action("subnet", cidr="10.18.2.0/24")
        self.assertEqual(
            config.read(self.data / "settings.json")["network"]["BUSINESS_CIDR"], "10.240.62.0/24"
        )
        self.assertEqual(self.network["virtual_cidr"], "10.240.62.0/24")
        self.assertFalse(self.c.pending.exists())

    @unittest.skipUnless(os.name == "posix", "production backups use POSIX protection")
    def test_incomplete_rollback_pauses_future_changes_and_resume_retries_local_files(self):
        self.packages.side_effect = OSError("disk failure")
        with self.assertRaisesRegex(config.Problem, "保留"):
            self.action("subnet", cidr="10.18.2.0/24")
        self.assertTrue(self.c.pending.exists())
        with self.assertRaises(config.Problem):
            self.action("rotate-key")
        self.packages.side_effect = None
        self.c.recover()
        self.assertFalse(self.c.pending.exists())

    @unittest.skipUnless(os.name == "posix", "production backups use POSIX protection")
    def test_crash_after_web_save_recovers_without_another_patch(self):
        with patch.object(self.c, "_local", side_effect=KeyboardInterrupt):
            with self.assertRaises(KeyboardInterrupt):
                self.action("rotate-key")
        self.assertTrue(self.c.pending.exists())
        self.c.recover()
        self.assertFalse(self.c.pending.exists())
        self.assertEqual(self.writes, ["PATCH"])
        self.assertEqual(self.runtime.keys["biz_key"], self.network["network_secret"])
        self.assertNotEqual(self.ctrl_key, self.network["network_secret"])
