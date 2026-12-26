"""Exercise ZIP layout and deploy decisions without using any real site data."""

import hashlib
import os
import subprocess
import sys
import tempfile
import zipfile
from pathlib import Path
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT / n) for n in ("tools", "deploy", "lab")] + [str(ROOT)]
import config  # noqa: E402
import package  # noqa: E402
import setup  # noqa: E402


class DeploymentPackage(TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.home = Path(tmp.name).resolve()
        self.profile = self.home / "server.conf"
        self.profile.write_text("# private-note\nPUBLIC_HOST=192.0.2.7\n")
        self.config = config.server(self.profile)
        self.state = dict(role="server", network=self.config | {"ADMIN_DEVICES": ["old-admin"]})

    def test_server_zip_and_client_payload_allowlists(self):
        package.server_zip(self.home, self.profile)
        path = self.home / package.SERVER_NAME
        self.assertEqual(
            path.with_suffix(".zip.sha256").read_text().split()[0],
            hashlib.sha256(path.read_bytes()).hexdigest(),
        )
        with zipfile.ZipFile(path) as z:
            names = z.namelist()
            self.assertEqual({k.split("/")[1] for k in names}, {"install.sh", "server.conf", "app"})
            self.assertEqual(z.read("EasyTier-Server/server.conf"), b"PUBLIC_HOST=192.0.2.7\n")
            self.assertIn("EasyTier-Server/app/deploy/admin_packages.py", names)
            self.assertEqual(
                [k for k in names if k.endswith((".conf", ".json", ".crt", ".pem", ".key"))],
                ["EasyTier-Server/server.conf"],
            )
            self.assertNotIn(b"\r", z.read("EasyTier-Server/install.sh"))
            for name in ("index.html", "style.css", "desk.js"):
                self.assertNotIn(b"\r", z.read("EasyTier-Server/app/deploy/desk/" + name))
        package.client_base(self.home / "test.zip")
        with zipfile.ZipFile(self.home / "test.zip") as z:
            self.assertEqual(
                {k.split("/")[1] for k in z.namelist()},
                {"install.cmd", "install.ps1", "install.sh", "payload"},
            )
            self.assertIn("easytier-control/payload/deploy/setup.py", z.namelist())
            self.assertNotIn("easytier-control/payload/deploy/admin_packages.py", z.namelist())
            self.assertTrue(z.read("easytier-control/install.ps1").startswith(b"\xef\xbb\xbf"))

    def test_mismatched_site_or_explicit_change_not_overwritten(self):
        args = SimpleNamespace(action="server", offline=False)
        for extra in ("ADMIN_DEVICES=different", "MGMT_PORT=30001"):
            self.profile.write_text("PUBLIC_HOST=192.0.2.7\n" + extra + "\n")
            with self.assertRaises(config.Problem):
                setup.deploy_existing(args, self.state, self.profile, config.server(self.profile))
        self.assertEqual(args.action, "server")

    def test_omitted_defaults_keep_original_settings_for_upgrade(self):
        args = SimpleNamespace(action="server", offline=True)
        with patch.object(setup, "HOME", self.home), patch.object(setup, "manage") as upgrade:
            setup.deploy_existing(args, self.state, self.profile, self.config)
        upgrade.assert_called_once_with(args)
        self.assertEqual(args.action, "update")
        self.assertTrue(args.offline)
        self.assertEqual(self.state["network"]["ADMIN_DEVICES"], ["old-admin"])

    def test_sanitized_config_rejects_unknown_secrets(self):
        self.profile.write_text("PUBLIC_HOST=192.0.2.7\nPASSWORD=ignored\n")
        with self.assertRaises(config.Problem):
            package.server_zip(self.home, self.profile)
        self.assertFalse((self.home / package.SERVER_NAME).exists())

    def test_compact_launcher_forwards_top_level_conf(self):
        if os.name != "posix":
            self.skipTest("Bash launcher")
        # A stub loader captures arguments only. Never execute the real service installer.
        wrapper = self.home / "install.sh"
        wrapper.write_bytes((ROOT / "tools/server-install.sh").read_bytes())
        (self.home / "app").mkdir()
        (self.home / "app/install.sh").write_text('printf "%s\\n" "$@"\n')
        for flags, expected in [
            ([], ["deploy", "--config", str(self.profile)]),
            (["--check"], ["deploy", "--config", str(self.profile), "--check"]),
            (["menu"], ["menu", "--config", str(self.profile)]),
            (["status"], ["status"]),
            (["queue", "--json"], ["queue", "--json"]),
        ]:
            output = subprocess.check_output(["bash", str(wrapper), *flags], text=True)
            self.assertEqual(output.splitlines(), expected)
