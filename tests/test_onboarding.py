"""Private intake tests. No network, system services, local deployment data or real keys."""

# ruff: noqa: E402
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
            authority.enroll(self.root, self.cli, "user", admin=True, automatic=True)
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
            self.assertEqual({"automatic": True}, issue.call_args.kwargs)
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
