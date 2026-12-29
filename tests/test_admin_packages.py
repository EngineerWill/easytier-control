"""Private package tests use a temporary server and synthetic grants only."""

# ruff: noqa: E402
import base64
import hashlib
import os
import shutil
import stat
import sys
import tempfile
import time
import uuid
import zipfile
from pathlib import Path
from unittest import TestCase, skipUnless
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT / "deploy"), str(ROOT / "lab")]
import admin_packages as packages
import authority
import config


class AdminPackages(TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.home = Path(temp.name).resolve()
        self.data = self.home / "data"
        self.base = self.home / "app" / "join-base.zip"
        self.base.parent.mkdir()
        self.files = ["easytier-control/install." + suffix for suffix in ("cmd", "ps1", "sh")]
        with zipfile.ZipFile(self.base, "w") as z:
            for f in self.files:
                z.writestr(f, b"installer")
        self.folder = self.data / "exports" / "admin-pc"
        self.dest = self.folder / "EasyTier-Admin-admin-pc.zip"
        self.checksum = self.dest.with_suffix(".zip.sha256")
        self.auth = self.data / "devices" / "admin-pc" / "authority.json"
        self.network = dict(
            PUBLIC_HOST="198.18.0.1",
            OFFLINE=True,
            MGMT_CIDR="10.240.61.0/24",
            BUSINESS_CIDR="10.240.62.0/24",
            **dict(zip(config.PORT_KEYS, range(31000, 31006), strict=True)),
        )

    @staticmethod
    def issue(*args):
        return dict(
            credential_id=args[args.index("--credential-id") + 1],
            expiry_unix=int(time.time()) + 86400,
            credential_secret=base64.b64encode(os.urandom(32)).decode(),
        )

    def seed(self, name="admin-pc", admin=True, expired=False):
        uid = str(uuid.uuid4())
        grant = self.issue("--credential-id", "ctl-" + uuid.uuid4().hex)
        if expired:
            grant["expiry_unix"] = 1
        pem = "-----BEGIN CERTIFICATE-----\nZmFrZQ==\n-----END CERTIFICATE-----\n"
        config.write(self.data / "pki" / "ca.crt", pem)
        obj = dict(
            format=config.VERSION,
            device=uid,
            name=name,
            admin=admin,
            ip="10.240.61.2",
            network=self.network | {"mgmt_name": "etctl-" + "1" * 16},
            grant=grant,
            tls={"client.crt": pem, "client.key": "-----BEGIN KEY-----", "ca.crt": pem},
            browser={"pfx": "ZmFrZQ==", "password": "x" * 20},
        )
        folder = self.data / "devices" / name
        config.save(
            folder / "identity.json",
            dict(name=name, admin=admin, ip=obj["ip"], id=uid, browser="abc"),
        )
        config.save(
            folder / "authority.json",
            dict(
                identity=config.fingerprint(pem),
                group="admins",
                address=obj["ip"],
                enabled=True,
                active=grant["credential_id"],
            ),
        )
        conf = self.data / "exports" / name / "client.conf"
        config.write(
            conf,
            f"SERVER_HOST=198.18.0.1\nDEVICE_NAME={name}\nOFFLINE=true\nENROLLMENT_B64={config.encode(obj)}\n",
        )
        return conf

    @patch.object(packages, "_verify_certs")
    def test_isolated_profiles_reuse_upgrade_repair_and_status(self, verify):
        conf = self.seed()
        other = self.seed("spare")
        self.seed("member", False)
        self.seed("old", expired=True)
        before = self.base.read_bytes()
        targets = packages.sync(self.home)
        self.assertEqual(targets, [self.dest, other.parent / "EasyTier-Admin-spare.zip"])
        self.assertEqual(self.base.read_bytes(), before)
        for path, profile in zip(targets, (conf, other), strict=True):
            with zipfile.ZipFile(path) as z:
                self.assertEqual(z.namelist(), [*self.files, packages.CLIENT])
                self.assertEqual(z.read(packages.CLIENT), profile.read_bytes())
            digest = hashlib.sha256(path.read_bytes()).hexdigest()
            self.assertEqual(
                path.with_suffix(".zip.sha256").read_text(), f"{digest}  {path.name}\n"
            )
            if os.name == "posix":
                self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o600)
        original = self.dest.stat().st_mtime_ns
        packages.sync(self.home)
        self.assertEqual(verify.call_count, 2)
        self.assertEqual(self.dest.stat().st_mtime_ns, original)
        with patch.object(packages, "_digest", side_effect=AssertionError("status hashed a ZIP")):
            self.assertEqual(packages.available(self.home), targets)
        with zipfile.ZipFile(self.base, "a") as z:
            z.writestr("easytier-control/new.py", "new")
        packages.sync(self.home)
        self.assertEqual(verify.call_count, 4)
        with zipfile.ZipFile(self.dest, "a") as z:
            z.writestr("unwanted", "bad")
        packages.sync(self.home)
        with zipfile.ZipFile(self.dest) as z:
            self.assertNotIn("unwanted", z.namelist())
            self.assertIn("easytier-control/new.py", z.namelist())

    @patch.object(packages, "_verify_certs")
    def test_expired_bootstrap_is_removed_without_touching_profile(self, verify):
        conf = self.seed()
        packages.sync(self.home)
        with patch.object(packages.time, "time", return_value=time.time() + 86401):
            self.assertEqual(packages.sync(self.home), [])
        self.assertFalse(self.dest.exists())
        self.assertFalse(self.checksum.exists())
        self.assertTrue(conf.is_file())

    @patch.object(packages, "_verify_certs")
    def test_retire_only_known_packages_after_rotation_or_revocation(self, verify):
        for change in ({"enabled": False}, {"active": "rotate-new"}):
            conf = self.seed()
            packages.sync(self.home)
            config.save(self.auth, config.read(self.auth) | change)
            self.assertEqual(packages.available(self.home), [])
            self.assertTrue(self.dest.exists())
            self.assertEqual(packages.sync(self.home), [])
            self.assertFalse(self.dest.exists())
            self.assertFalse(self.checksum.exists())
            self.assertTrue(conf.is_file())
        self.dest.write_bytes(b"not ours")
        with self.assertRaises(config.Problem):
            packages.sync(self.home)
        self.assertEqual(self.dest.read_bytes(), b"not ours")

    def test_refuse_wrong_identity_and_mixed_join_base(self):
        self.seed()
        config.save(self.auth, config.read(self.auth) | {"identity": "another"})
        with self.assertRaises(config.Problem):
            packages.sync(self.home)
        self.seed()
        with zipfile.ZipFile(self.base, "a") as z:
            z.writestr("easytier-control/join.json", "bad")
        with self.assertRaisesRegex(config.Problem, "基础包"):
            packages.sync(self.home)
        self.assertFalse(self.dest.exists())

    @patch.object(packages, "_verify_certs")
    def test_write_failure_keeps_prior_archive(self, verify):
        self.seed()
        packages.sync(self.home)
        before = self.dest.read_bytes()
        with zipfile.ZipFile(self.base, "a") as z:
            z.writestr("new", "new")
        with patch.object(packages.os, "replace", side_effect=OSError("sensitive detail")):
            with self.assertRaises(config.Problem) as exc:
                packages.sync(self.home)
        self.assertNotIn("sensitive detail", str(exc.exception))
        self.assertEqual(self.dest.read_bytes(), before)
        self.assertFalse(list(self.folder.glob(".admin-*")))

    @skipUnless(os.name == "posix", "server symlinks")
    def test_reject_symlinks(self):
        conf = self.seed()
        for path in (self.dest, self.checksum, conf, self.auth, self.base):
            other = path.with_name("other")
            if path.exists():
                path.rename(other)
            path.symlink_to(other)
            with self.assertRaises(config.Problem):
                packages.sync(self.home)
            path.unlink()
            if other.exists():
                other.rename(path)

    @skipUnless(shutil.which("openssl"), "server OpenSSL")
    def test_real_browser_bundle_and_wrong_password(self):
        authority.init_server(self.data, config.routing(self.network))
        conf = authority.enroll(self.data, self.issue, "admin-pc", True)
        self.assertEqual(packages.sync(self.home), [self.dest])
        ident = self.auth.with_name("identity.json")
        original = config.read(ident)
        config.save(ident, original | {"browser": "f" * 64})
        self.assertEqual(packages.available(self.home), [])
        with self.assertRaisesRegex(config.Problem, "浏览器证书"):
            packages.sync(self.home)
        config.save(ident, original)
        bundle, _ = config.client(conf)
        bundle["browser"]["password"] = "wrong-password-12345"
        config.write(
            conf,
            conf.read_text(encoding="utf-8").split("ENROLLMENT_B64=")[0]
            + "ENROLLMENT_B64="
            + config.encode(bundle)
            + "\n",
        )
        with self.assertRaises(config.Problem) as exc:
            packages.sync(self.home)
        self.assertNotIn("wrong-password", str(exc.exception))
        self.assertEqual(packages.available(self.home), [])
