"""Private intake tests. No network, system services, local deployment data or real keys."""

# ruff: noqa: E402
import base64
import contextlib
import json
import sys
import tempfile
import time
import uuid
from pathlib import Path
from unittest import TestCase
from unittest.mock import Mock, patch

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT / "deploy"), str(ROOT / "lab"), str(ROOT)]
import admission
import authority
import config
import join
from renewal import Retry

import release


class IntakeTests(TestCase):
    def setUp(self):
        work = tempfile.TemporaryDirectory(prefix="et-reg-test-")
        self.addCleanup(work.cleanup)
        self.root = Path(work.name)
        self.now = 10_000
        self.src = "10.240.61.222"
        self.cli = Mock(
            return_value={"credentials": [{"credential_id": "test", "peers": [{"ipv4": self.src}]}]}
        )
        self.apps = admission.Applications(
            self.root,
            self.root,
            {"MGMT_CIDR": "10.240.61.0/24", "PUBLIC_HOST": "198.18.0.1"},
            self.cli,
            clock=lambda: self.now,
        )
        config.save(
            self.apps.shared, dict(grant_id="test", expires=self.now + 4000, sha256="0" * 64)
        )
        self.req = dict(
            id=uuid.uuid4().hex,
            token="a" * 64,
            label="开发部-PC 01",
            platform="Linux",
            action="apply",
        )
        self.grant_lock = patch.object(
            admission, "grant_lock", lambda data: contextlib.nullcontext()
        )
        self.grant_lock.start()
        self.addCleanup(self.grant_lock.stop)

    def apply(self, **kw):
        return self.apps.request(self.src, self.req | kw)

    def decide(self, action="approve"):
        row = self.apply()
        self.apps.decide(self.req["id"], row["code"], action, "operator")
        return row["name"]

    def prepare_issuer(self):
        network = config.routing(
            config.SERVER_DEFAULTS | {"PUBLIC_HOST": "198.18.0.1", "OFFLINE": True}
        )
        config.save(self.root / "settings.json", {"network": network})
        config.save(self.root / "secrets.json", {"mgmt_name": "etctl-" + "a" * 16})
        (self.root / "devices").mkdir()
        config.write(self.root / "pki" / "ca.crt", "test certificate")
        self.issued = set()
        self.refuse_cleanup = False

        def cli(command, *args):
            if command == "generate":
                key = args[args.index("--credential-id") + 1]
                self.issued.add(key)
                return dict(
                    credential_id=key,
                    expiry_unix=self.now + 3600,
                    credential_secret=base64.b64encode(b"g" * 32).decode(),
                )
            if command == "list":
                return {
                    "credentials": [
                        {"credential_id": key, "expiry_unix": 4_000_000_000} for key in self.issued
                    ]
                }
            if command == "peers":
                return self.cli.return_value
            if command == "revoke":
                if not self.refuse_cleanup:
                    self.issued.discard(args[0])
                return {"success": True}
            raise AssertionError(command)

        def make_pki(folder, name, usage):
            config.write(folder / (name + ".key"), "temporary key")
            config.write(
                folder / (name + ".crt"),
                "-----BEGIN CERTIFICATE-----\nZmFrZQ==\n-----END CERTIFICATE-----\n",
            )

        self.cli.side_effect = cli
        fake_pki = patch.object(authority, "make_pki", make_pki)
        fake_pki.start()
        self.addCleanup(fake_pki.stop)

    def test_no_admin_or_unknown_input(self):
        for updates in (
            {"admin": "true"},
            {"label": "<img>"},
            {"token": "a"},
            {"platform": "Other"},
            {"action": "approve"},
            {"id": "../bad"},
            {"label": "  "},
        ):
            with self.subTest(updates=updates), self.assertRaises(config.Problem):
                self.apply(**updates)
        with self.assertRaises(config.Problem):
            authority.enroll(self.root, self.cli, "user", admin=True, request_id=self.req["id"])
        self.assertEqual([], list(self.apps.records()))

    def test_only_current_intake_and_reserved_pool(self):
        for addr in ("10.240.61.2", "10.240.61.255", "10.241.61.220", "10.240.61.223"):
            self.assertEqual("retry", self.apps.request(addr, self.req)["state"])
        self.cli.return_value = {
            "credentials": [{"credential_id": "wrong", "peers": [{"ipv4": self.src}]}]
        }
        self.assertEqual("retry", self.apply()["state"])
        self.now += 4010
        self.assertFalse(self.apps.from_bootstrap(self.src))
        self.assertEqual([], list(self.apps.records()))

    def test_receipt_is_private_and_idempotent(self):
        initial = self.apply()
        self.assertEqual(initial, self.apply())
        self.assertEqual(initial, self.apply(action="poll"))
        self.assertNotIn(
            self.req["token"], self.apps.path(self.req["id"]).read_text(encoding="utf8")
        )
        for altered in ({"token": "b" * 64}, {"label": "different"}, {"platform": "Windows"}):
            with self.assertRaises(config.Problem):
                self.apply(**altered)
        other = self.apply(id=uuid.uuid4().hex)
        self.assertNotEqual(initial["name"], other["name"])
        self.assertNotEqual(initial["code"], other["code"])
        with self.assertRaises(config.Problem):
            self.apps.decide(self.req["id"], "invalid", "approve", "operator")
        self.assertEqual("pending", self.apply()["state"])

    def test_delivery_retry_and_erasure(self):
        self.decide()
        with self.assertRaises(config.Problem):
            self.apps.decide(self.req["id"], "ignored", "reject", "operator")
        with patch.object(
            admission, "enroll", return_value={"secret": "dummy-private-key"}
        ) as issue:
            first = self.apply(action="poll")
            self.assertEqual(first, self.apply(action="poll"))
            self.assertEqual("offered", first["state"])
            self.assertEqual(1, issue.call_count)
            self.assertEqual({"request_id": self.req["id"]}, issue.call_args.kwargs)
            public = json.dumps(self.apps.snapshot())
            for value in ["digest", "token", "dummy-private-key", "bundle", "operator"]:
                self.assertNotIn(value, public)
            self.assertEqual("received", self.apply(action="ack")["state"])
            self.assertNotIn("bundle", config.read(self.apps.path(self.req["id"])))
            self.assertEqual({"state": "received"}, self.apply(action="poll"))

    def test_rejected_is_final(self):
        self.decide("reject")
        with patch.object(admission, "enroll") as issue:
            for action in ("poll", "apply", "ack"):
                self.assertEqual({"state": "rejected"}, self.apply(action=action))
            issue.assert_not_called()

    def test_failed_delivery_save_can_retry_the_same_approved_application(self):
        self.prepare_issuer()
        name = self.decide()
        path = self.apps.path(self.req["id"])

        def interrupt(target, row):
            if target == path and row.get("state") == "offered":
                raise OSError("simulated full disk")
            config.save(target, row)

        with patch.object(admission, "save", interrupt), self.assertRaises(OSError):
            self.apply(action="poll")
        self.assertEqual(config.read(path)["state"], "approved")
        self.assertFalse((self.root / "devices" / name).exists())
        self.assertFalse(self.issued)
        offer = self.apply(action="poll")
        self.assertEqual(offer["state"], "offered")
        self.assertEqual(offer, self.apply(action="poll"))
        self.assertEqual(self.issued, {offer["bundle"]["grant"]["credential_id"]})

    def test_failed_manual_export_does_not_reserve_name_or_ip(self):
        self.prepare_issuer()
        with patch.object(authority, "write", side_effect=OSError()), self.assertRaises(OSError):
            authority.enroll(self.root, self.cli, "office")
        self.assertFalse(self.issued)
        self.assertFalse((self.root / "devices/office").exists())
        export = authority.enroll(self.root, self.cli, "office")
        self.assertTrue(export.is_file())
        self.assertEqual(
            config.read(self.root / "devices/office/identity.json")["ip"], "10.240.61.2"
        )
        with self.assertRaises(config.Problem):
            authority.enroll(self.root, self.cli, "office")
        self.assertEqual(len(self.issued), 1)

    def test_interrupted_before_publication_retries_only_the_uncommitted_grant(self):
        self.prepare_issuer()
        other = authority.enroll(self.root, self.cli, "another")
        existing = self.issued.copy()
        name = self.decide()
        # Simulate process exit after creating the device, just before writing its offer.
        draft = authority.enroll(self.root, self.cli, name, request_id=self.req["id"])
        journal = self.root / authority.ISSUE_JOURNAL
        self.assertNotIn(draft["grant"]["credential_secret"], journal.read_text())
        self.refuse_cleanup = True
        with self.assertRaises(Retry):
            self.apps.reconcile()
        self.assertTrue(journal.exists())
        self.assertEqual(len(self.issued), 2)
        self.refuse_cleanup = False
        self.apps.reconcile()
        self.assertFalse(journal.exists())
        self.assertEqual(self.issued, existing)
        self.assertTrue(other.is_file())
        self.assertEqual(self.apply(action="poll")["state"], "offered")
        self.assertEqual(len(self.issued), 2)

    def test_interrupted_after_publication_keeps_the_delivered_identity(self):
        self.prepare_issuer()
        self.decide()
        path = self.apps.path(self.req["id"])

        def lost_reply(target, row):
            config.save(target, row)
            if target == path and row.get("state") == "offered":
                raise OSError("simulated lost reply after publication")

        with patch.object(admission, "save", lost_reply), self.assertRaises(OSError):
            self.apply(action="poll")
        saved = config.read(path)["bundle"]
        self.assertEqual(self.apply(action="poll")["bundle"], saved)
        self.assertEqual(self.issued, {saved["grant"]["credential_id"]})
        self.assertEqual(self.apply(action="ack")["state"], "received")
        self.assertNotIn("bundle", config.read(path))
        self.assertFalse((self.root / authority.ISSUE_JOURNAL).exists())

    def test_inconsistent_delivery_never_removes_the_candidate_or_other_keys(self):
        self.prepare_issuer()
        name = self.decide()
        draft = authority.enroll(self.root, self.cli, name, request_id=self.req["id"])
        path = self.apps.path(self.req["id"])
        receipt = config.read(path) | {"state": "offered"}
        staged = self.root / "pki" / f"node-{draft['device']}.key"
        unrelated = self.root / "pki" / f"node-{uuid.uuid4()}.key"
        for key in (staged, unrelated):
            config.write(key, "temporary key")
        config.save(path, receipt | {"bundle": draft | {"device": str(uuid.uuid4())}})
        with self.assertRaisesRegex(config.Problem, "不一致"):
            self.apps.reconcile()
        self.assertTrue(staged.exists())
        self.assertTrue(unrelated.exists())
        config.save(path, receipt | {"bundle": draft})
        self.apps.reconcile()
        self.assertFalse(staged.exists())
        self.assertTrue(unrelated.exists())
        self.assertEqual(self.apply(action="poll")["bundle"], draft)
        self.assertEqual(self.issued, {draft["grant"]["credential_id"]})

    def test_expired_unclaimed_grant_retries_until_the_core_confirms_removal(self):
        self.prepare_issuer()
        name = self.decide()
        self.apply(action="poll")
        self.now += config.PENDING_SECONDS
        self.refuse_cleanup = True
        self.apps.reconcile()
        self.assertFalse(config.read(self.root / "devices" / name / "authority.json")["enabled"])
        self.assertEqual(len(self.issued), 1)
        self.refuse_cleanup = False
        self.now += 6
        self.apps.reconcile()
        self.assertFalse(self.issued)
        row = config.read(self.apps.path(self.req["id"]))
        self.assertEqual(row["state"], "expired")
        self.assertNotIn("bundle", row)

    def test_expiry_and_history_gc(self):
        result = self.apply()
        self.now = result["expires"]
        self.assertEqual("expired", self.apply()["state"])
        with self.assertRaises(config.Problem):
            self.apps.decide(self.req["id"], result["code"], "approve", "operator")
        self.apps.reconcile()
        self.now += 7 * 86400 + 1
        self.apps.reconcile()
        self.assertEqual([], self.apps.snapshot()["rows"])

    def test_per_source_pending_cap(self):
        for _ in range(3):
            self.assertEqual("pending", self.apply(id=uuid.uuid4().hex)["state"])
        self.assertEqual("busy", self.apply()["state"])

    def test_approved_but_invite_changed(self):
        self.decide()
        self.cli.return_value = {"credentials": []}
        with patch.object(admission, "enroll") as issue:
            self.assertEqual("retry", self.apply(action="poll")["state"])
            issue.assert_not_called()

    def test_switch_package_preserves_accepted_credentials(self):
        info = dict(ca="ca", network="network", grant="temporary")
        first = join.application(info, self.root, "first")
        self.assertEqual(first, join.application(info, self.root, "ignored"))
        second = join.application(dict(info, grant="rotated"), self.root, "second")
        self.assertNotEqual(first["request"]["token"], second["request"]["token"])
        second["bundle"] = {"name": "signed", "grant": {"expiry_unix": int(time.time()) + 60}}
        config.save(self.root / "pending.json", second)
        self.assertEqual(second, join.application(info, self.root))
        with self.assertRaises(join.RegistrationError):
            join.application(dict(info, ca="other"), self.root)

    def test_expired_application_does_not_block_retry_or_another_site(self):
        info = dict(ca="ca", network="old", grant="intake")
        first = join.application(info, self.root)
        first["created"] = int(time.time()) - config.PENDING_SECONDS - 1
        config.save(self.root / "pending.json", first)
        second = join.application(dict(info, network="new"), self.root)
        self.assertNotEqual(first["issuer"], second["issuer"])
        second["bundle"] = {"grant": {"expiry_unix": int(time.time()) - 1}}
        config.save(self.root / "pending.json", second)
        third = join.application(dict(info, network="new"), self.root)
        self.assertNotEqual(second["request"]["id"], third["request"]["id"])
        self.assertNotIn("bundle", third)

    def test_valid_claim_bypasses_expired_intake_without_opening_another_connection(self):
        info = dict(ca="ca", network="site", grant="expired", expires=int(time.time()) - 1)
        state = join.application(info, self.root)
        state["bundle"] = {"name": "signed", "grant": {"expiry_unix": int(time.time()) + 3600}}
        config.save(self.root / "pending.json", state)
        with (
            patch.object(join, "temporary_link") as link,
            patch.object(join, "validate_delivery", return_value=state["bundle"]) as validate,
        ):
            self.assertEqual(join.acquire(info, self.root, self.root), state["bundle"])
            validate.assert_called_once_with(info, state["bundle"])
            link.assert_not_called()

    def test_rejection_does_not_restart_on_fallback(self):
        candidate = Mock(tag="v9.0.0")
        operation = Mock(side_effect=join.RegistrationError("rejected"))
        with (
            patch.object(release, "latest", return_value=candidate),
            patch.object(release, "download"),
            patch.object(release, "check_archive"),
            patch.object(release, "baseline") as fallback,
        ):
            with self.assertRaises(join.RegistrationError):
                release.select_and_run("linux", operation, stop_on=(join.RegistrationError,))
            operation.assert_called_once()
            fallback.assert_not_called()
