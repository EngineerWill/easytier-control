"""Prove interrupted shared enrollment changes recover without touching device grants."""

# ruff: noqa: E402
import base64
import contextlib
import hashlib
import json
import sys
import tempfile
import uuid
import zipfile
from pathlib import Path
from unittest import TestCase
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT / "deploy"), str(ROOT / "lab")]
import admission
import config
from renewal import Retry


class IntakeRecoveryTests(TestCase):
    def setUp(self):
        stack = contextlib.ExitStack()
        self.addCleanup(stack.close)
        stack.enter_context(
            patch.object(admission, "grant_lock", lambda data: contextlib.nullcontext())
        )
        self.root = Path(stack.enter_context(tempfile.TemporaryDirectory(prefix="et-rotate-test-")))
        self.data = self.root / "data"
        self.now = 1234
        self.grants = {"one-formal-device"}
        self.refuse = False
        self.interrupt = False
        self.src = "10.240.61.222"
        path = self.root / "example"
        config.write(
            path,
            (ROOT / "server.conf.example")
            .read_text(encoding="utf8")
            .replace("PUBLIC_HOST=\n", "PUBLIC_HOST=198.18.0.1\n"),
        )
        self.net = config.server(path)
        config.save(self.data / "secrets.json", {"mgmt_name": "etctl-" + "a" * 16})
        config.write(self.data / "pki" / "ca.crt", "example (not an actual cert)")
        (self.root / "app").mkdir()
        with zipfile.ZipFile(self.root / "app" / "join-base.zip", "w") as z:
            z.writestr("easytier-control/install.sh", "echo test")
        self.start()
        self.initial = config.read(self.app.shared)["grant_id"]
        self.request = dict(
            action="apply", token="2" * 64, id=uuid.uuid4().hex, label="node", platform="Linux"
        )
        self.assertEqual(self.app.request(self.src, self.request)["state"], "pending")

    def start(self):
        self.app = admission.Applications(
            self.root, self.data, self.net, self.cli, clock=lambda: self.now
        )
        self.app.init_package()

    def cli(self, op, *args):
        if op == "list":
            return {"credentials": [dict(credential_id=gid) for gid in self.grants]}
        if op == "peers":
            return {
                "credentials": [
                    dict(credential_id=gid, peers=[{"ipv4": self.src}])
                    for gid in self.grants
                    if gid.startswith("intake-")
                ]
            }
        if op == "generate":
            grant = args[args.index("--credential-id") + 1]
            self.assertEqual(args[args.index("--groups") + 1], "pending")
            self.assertEqual(args[args.index("--reusable") + 1], "true")
            self.grants.add(grant)
            if self.interrupt:
                raise Retry("unconfirmed generation")
            return dict(
                credential_id=grant,
                credential_secret=base64.b64encode(grant.encode()[-32:]).decode(),
                expiry_unix=self.now + 3600,
            )
        if op == "revoke":
            self.assertTrue(args[0].startswith("intake-"))
            if not self.refuse:
                self.grants.discard(args[0])
            # Simulate an optimistic reply even if the core has not removed it.
            return {"success": True}
        raise AssertionError(op)

    def check_repaired(self):
        value = config.read(self.app.shared)
        self.assertFalse(self.app.intake_paused())
        self.assertNotEqual(self.initial, value["grant_id"])
        self.assertEqual(self.grants, {"one-formal-device", value["grant_id"]})
        self.assertEqual(self.app.request(self.src, self.request)["state"], "expired")
        with self.app.download() as f:
            self.assertEqual(hashlib.sha256(f.read()).hexdigest(), value["sha256"])
            f.seek(0)
            with zipfile.ZipFile(f) as z:
                profile = json.loads(z.read("easytier-control/join.json"))
                self.assertEqual(profile["grant"], value["secret"])

    def test_repair_preserves_grants_and_pending_application(self):
        package = self.app.archive
        digest = package.with_suffix(".zip.sha256")
        original = package.read_bytes()
        expected = hashlib.sha256(original).hexdigest() + "  EasyTier-Join.zip\n"
        self.assertEqual(digest.read_text(), expected)
        digest.unlink()
        with patch.object(admission.shutil, "copyfile", side_effect=AssertionError("rebuilt")):
            self.app.init_package()
        self.assertEqual(digest.read_text(), expected)
        package.write_bytes(b"interrupted")
        self.app.init_package()
        self.assertEqual(package.read_bytes(), original)
        self.assertEqual(config.read(self.app.shared)["grant_id"], self.initial)
        self.assertEqual(self.app.request(self.src, self.request)["state"], "pending")

    def test_mixed_template_does_not_replace_member_archive(self):
        original = self.app.archive.read_bytes()
        with zipfile.ZipFile(self.root / "app/join-base.zip", "a") as archive:
            archive.writestr("easytier-control/client.conf", "must not be shared")
        with self.assertRaisesRegex(config.Problem, "模板"):
            self.app.init_package()
        self.assertEqual(original, self.app.archive.read_bytes())

    def test_never_write_to_redirected_download_directory(self):
        archive = self.root / "other/EasyTier-Join.zip"
        archive.parent.mkdir()
        archive.write_bytes(b"preserve")
        with patch.object(self.app, "archive", archive), self.assertRaises(config.Problem):
            self.app.init_package()
        self.assertEqual(archive.read_bytes(), b"preserve")

    def test_unconfirmed_old_grant_blocks_intake_until_reconciled(self):
        self.refuse = True
        with self.assertRaises(config.Problem):
            self.app.init_package(force=True)
        self.assertEqual(len(self.grants), 3)
        self.assertTrue(self.app.snapshot()["paused"])
        self.assertEqual(self.app.request(self.src, self.request)["state"], "busy")
        with self.assertRaises(config.Problem):
            self.app.download()
        self.refuse = False
        self.now += 12
        self.app.reconcile()
        self.check_repaired()

    def test_published_profile_is_resumed_after_restart(self):
        self.refuse = True
        with self.assertRaises(config.Problem):
            self.app.init_package(force=True)
        current = config.read(self.app.shared)["grant_id"]
        self.refuse = False
        self.start()
        self.assertEqual(current, config.read(self.app.shared)["grant_id"])
        self.check_repaired()

    def test_unpublished_grant_is_retired_before_retrying_rotation(self):
        self.interrupt = True
        with self.assertRaises(Retry):
            self.app.init_package(force=True)
        abandoned = config.read(self.app.change)["candidate"]
        self.assertIn(abandoned, self.grants)
        self.interrupt = False
        self.start()
        self.assertNotIn(abandoned, self.grants)
        self.check_repaired()

    def test_archive_is_rebuilt_if_publication_was_interrupted(self):
        original = admission.os.replace

        def replace(src, dest):
            if Path(dest) == self.app.archive:
                raise OSError("simulated interrupted archive replacement")
            original(src, dest)

        with patch.object(admission.os, "replace", side_effect=replace), self.assertRaises(OSError):
            self.app.init_package(force=True)
        self.assertTrue(self.app.intake_paused())
        self.start()
        self.check_repaired()

    def test_expired_package_cannot_be_downloaded(self):
        self.now += 3600
        with self.assertRaises(config.Problem):
            self.app.download()
        self.start()
        self.check_repaired()

    def test_browser_and_terminal_reject_the_same_damaged_archive(self):
        package = self.app.archive
        original = package.read_bytes()
        package.write_bytes(b"damaged")
        with self.assertRaisesRegex(config.Problem, "校验失败"):
            with self.app.download():
                self.fail("browser must not serve a damaged installer")
        with self.assertRaisesRegex(config.Problem, "校验失败"):
            self.app.verified_package()
        self.app.init_package()
        with self.app.download() as stream:
            self.assertEqual(stream.read(), original)
        self.assertEqual(config.read(self.app.shared)["grant_id"], self.initial)
