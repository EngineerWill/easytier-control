"""Read-only device inventory tests. All API calls are mocked."""

# ruff: noqa: E402
import json
import sys
import tempfile
import uuid
from contextlib import ExitStack
from pathlib import Path
from unittest import TestCase
from unittest.mock import call, patch

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT / "deploy"), str(ROOT / "lab")]
import config
import inventory
from renewal import Retry


class InventoryTests(TestCase):
    def setUp(self):
        stack = ExitStack()
        self.addCleanup(stack.close)
        self.home = Path(stack.enter_context(tempfile.TemporaryDirectory()))
        self.data = self.home / "data"
        self.network = str(uuid.uuid4())
        config.save(self.data / "business.json", {"network_id": self.network})
        self.uid = self.enroll("admin", "10.240.61.2", True)
        self.user = self.enroll("laptop", "10.240.61.3", False)
        self.web = stack.enter_context(patch.object(inventory, "Web")).return_value
        self.peers = stack.enter_context(patch.object(inventory, "credentials"))
        self.biz = stack.enter_context(patch.object(inventory, "tool"))
        self.peers.return_value = {
            "credentials": [
                {"credential_id": "key-admin", "peers": [{"ipv4": "10.240.61.2/24"}]},
                {"credential_id": "unknown", "peers": [{"ipv4": "10.240.61.3"}]},
            ]
        }
        self.biz.return_value = [{"ipv4": "0.0.0.0"}, {"cidr": "10.240.62.4/24"}]
        raw = uuid.UUID(self.uid).bytes
        parts = {f"part{i + 1}": int.from_bytes(raw[4 * i : 4 * i + 4], "big") for i in range(4)}
        self.machines = {"machines": [{"info": {"machine_id": parts}}]}
        self.member = {"device_id": self.uid, "allocated_ipv4": "10.240.62.4", "online": False}
        self.other = {"device_id": str(uuid.uuid4()), "virtual_ipv4": "10.240.62.10"}
        self.members = {"members": [self.member, self.other]}
        self.web.api.side_effect = [self.machines, self.members]

    def enroll(self, name, ip, admin):
        folder = self.data / "devices" / name
        folder.mkdir(parents=True)
        uid = str(uuid.uuid4())
        config.save(folder / "identity.json", dict(name=name, id=uid, ip=ip, admin=admin))
        config.save(folder / "authority.json", dict(enabled=True, active="key-" + name))
        return uid

    def test_matches_by_id_and_grant_and_reports_unknown_members(self):
        result = inventory.snapshot(self.home)
        self.web.login.assert_called_once_with()
        self.assertEqual(
            self.web.api.call_args_list,
            [call("GET", "machines"), call("GET", f"networks/{self.network}/members")],
        )
        self.peers.assert_called_once_with(self.home / "bin", "peers")
        self.biz.assert_called_once_with(self.home / "bin", config.LOOPBACK["BIZ"], "peer")
        self.assertEqual(result["warnings"], [])
        admin, user = result["devices"]
        self.assertEqual(
            admin,
            dict(
                name="admin",
                admin=True,
                ip="10.240.61.2",
                enabled=True,
                online=True,
                registered=True,
                member=True,
                business_ip="10.240.62.4",
                business_online=True,
            ),
        )
        self.assertFalse(user["online"])
        self.assertFalse(user["registered"])
        self.assertFalse(user["member"])
        self.assertIsNone(user["business_ip"])
        self.assertIsNone(user["business_online"])
        self.assertEqual(
            result["unmatched"],
            [dict(id=self.other["device_id"], business_ip="10.240.62.10")],
        )
        self.assertNotIn("key-", json.dumps(result))

    def test_rotating_grant_and_disabled_identity(self):
        config.save(
            self.data / "devices/admin/authority.json",
            dict(enabled=True, active="old-key", pending="key-admin"),
        )
        config.save(
            self.data / "devices/laptop/authority.json",
            dict(enabled=False, active="key-laptop"),
        )
        self.peers.return_value["credentials"].append(
            dict(credential_id="key-laptop", peers=[{"ipv4": "10.240.61.2"}])
        )
        admin, user = inventory.snapshot(self.home)["devices"]
        self.assertTrue(admin["online"])
        self.assertFalse(user["enabled"])
        self.assertFalse(user["online"])

    def test_manual_address_and_registration_are_not_proof_of_connectivity(self):
        self.machines["machines"].append({"info": {"machine_id": self.user}})
        self.member.update(virtual_ipv4="10.240.62.8/24", online=True)
        self.members["members"].append({"device_id": self.user, "allocated_ipv4": "0.0.0.0"})
        admin, user = inventory.snapshot(self.home)["devices"]
        self.assertEqual(admin["business_ip"], "10.240.62.8")
        self.assertFalse(admin["business_online"])
        self.assertTrue(user["member"])
        self.assertTrue(user["registered"])
        self.assertIsNone(user["business_ip"])
        self.assertIsNone(user["business_online"])

    def test_unavailable_sources_do_not_claim_devices_are_offline_or_revoked(self):
        self.web.login.side_effect = config.Problem("private-api-detail")
        self.peers.side_effect = Retry("private-cli-detail")
        self.biz.side_effect = FileNotFoundError("private-path")
        result = inventory.snapshot(self.home)
        self.assertNotIn("private-", json.dumps(result))
        self.assertEqual(len(result["warnings"]), 3)
        for row in result["devices"]:
            for key in ("online", "member", "registered", "business_ip", "business_online"):
                self.assertIsNone(row[key])
            self.assertTrue(row["enabled"])

    def test_partial_api_failure_and_corrupt_local_record(self):
        self.web.api.side_effect = [{"machines": "invalid"}, self.members]
        config.write(self.data / "devices/laptop/authority.json", "bad json")
        result = inventory.snapshot(self.home)
        self.assertEqual(len(result["warnings"]), 2)
        (admin,) = result["devices"]
        self.assertIsNone(admin["registered"])
        self.assertTrue(admin["member"])
        self.assertTrue(admin["online"])
