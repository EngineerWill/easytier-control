"""Exercise ZIP layout and deploy decisions without using any real site data."""

import hashlib
import io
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
            self.assertIn("EasyTier-Server/app/deploy/business.py", names)
            self.assertIn("EasyTier-Server/app/deploy/controller.py", names)
            self.assertIn("EasyTier-Server/app/deploy/management.py", names)
            self.assertIn("EasyTier-Server/app/lab/managed.py", names)
            self.assertIn("EasyTier-Server/app/lab/updates.py", names)
            self.assertIn("EasyTier-Server/app/deploy/update_hub.py", names)
            for platform in ("linux", "windows"):
                with zipfile.ZipFile(
                    io.BytesIO(z.read(f"EasyTier-Server/app/updates/{platform}.zip"))
                ) as small:
                    for item in small.namelist():
                        self.assertEqual(small.read(item), z.read(item))
                    self.assertNotIn("EasyTier-Server/app/deploy/update_hub.py", small.namelist())
                    self.assertIn("EasyTier-Server/app/deploy/site_updates.py", small.namelist())
                    self.assertFalse(
                        any(
                            n.endswith((".exe", ".zip", ".key", ".crt", ".json", ".conf"))
                            for n in small.namelist()
                        )
                    )
            self.assertFalse(any("demo" in s.lower() or "preview" in s.lower() for s in names))
            self.assertEqual(
                [k for k in names if k.endswith((".conf", ".json", ".crt", ".pem", ".key"))],
                ["EasyTier-Server/server.conf"],
            )
            self.assertNotIn(b"\r", z.read("EasyTier-Server/install.sh"))
            for name in (
                "index.html",
                "style.css",
                "desk.js",
                "network.html",
                "network.css",
                "network.js",
                "updates.html",
                "updates.css",
                "updates.js",
            ):
                self.assertNotIn(b"\r", z.read("EasyTier-Server/app/deploy/desk/" + name))
        package.client_base(self.home / "test.zip")
        with zipfile.ZipFile(self.home / "test.zip") as z:
            self.assertEqual(
                {k.split("/")[1] for k in z.namelist()},
                {"install.cmd", "install.ps1", "install.sh", "payload"},
            )
            self.assertIn("easytier-control/payload/deploy/setup.py", z.namelist())
            self.assertNotIn("easytier-control/payload/deploy/admin_packages.py", z.namelist())
            self.assertNotIn("easytier-control/payload/deploy/business.py", z.namelist())
            self.assertIn("easytier-control/payload/deploy/management.py", z.namelist())
            self.assertNotIn("easytier-control/payload/deploy/controller.py", z.namelist())
            self.assertNotIn("easytier-control/payload/deploy/update_hub.py", z.namelist())
            self.assertIn("easytier-control/payload/deploy/site_updates.py", z.namelist())
            self.assertIn("easytier-control/payload/deploy/verify_update.ps1", z.namelist())
            self.assertFalse(any("/desk/" in name for name in z.namelist()))
            self.assertTrue(z.read("easytier-control/install.ps1").startswith(b"\xef\xbb\xbf"))

    def test_mismatched_site_or_explicit_change_not_overwritten(self):
        args = SimpleNamespace(action="server", offline=False)
        for extra in ("ADMIN_DEVICES=different", "MGMT_PORT=30001"):
            self.profile.write_text("PUBLIC_HOST=192.0.2.7\n" + extra + "\n")
            with self.assertRaises(config.Problem):
                setup.deploy_existing(args, self.state, self.profile, config.server(self.profile))
        self.assertEqual(args.action, "server")

    def test_small_setup_has_only_an_existing_client_maintenance_entry(self):
        path = self.home / "EasyTier-Update-Setup.zip"
        digest = package.update_link(path)
        self.assertEqual(digest, hashlib.sha256(path.read_bytes()).hexdigest())
        self.assertLess(path.stat().st_size, 512 * 1024)
        with zipfile.ZipFile(path) as z:
            self.assertIsNone(z.testzip())
            names = z.namelist()
            self.assertFalse(
                any(
                    name.endswith((".zip", ".exe", ".json", ".key", ".conf", ".crt", ".pem"))
                    for name in names
                )
            )
            self.assertIn("EasyTier-Update-Setup/app/UPDATE-LINK", names)
            self.assertIn("EasyTier-Update-Setup/app/deploy/verify_update.ps1", names)
            self.assertIn(b"register-cli", z.read("EasyTier-Update-Setup/Enable-Updates.cmd"))
            self.assertIn(b"register-cli", z.read("EasyTier-Update-Setup/enable-updates.sh"))
            z.extractall(self.home)
        repo = self.home / "EasyTier-Update-Setup/app"
        with (
            patch.object(setup, "REPO", repo),
            patch.object(sys, "argv", ["setup.py", "update"]),
            patch.object(setup, "requirements") as req,
            self.assertRaisesRegex(config.Problem, "已有客户端"),
        ):
            setup.main()
        req.assert_not_called()

    def test_omitted_defaults_keep_original_settings_for_upgrade(self):
        args = SimpleNamespace(action="server", offline=True)
        with patch.object(setup, "HOME", self.home), patch.object(setup, "manage") as upgrade:
            setup.deploy_existing(args, self.state, self.profile, self.config)
        upgrade.assert_called_once_with(args)
        self.assertEqual(args.action, "update")
        self.assertTrue(args.offline)
        self.assertEqual(self.state["network"]["ADMIN_DEVICES"], ["old-admin"])

    def test_existing_site_explains_why_template_cannot_change_business_subnet(self):
        self.profile.write_text("PUBLIC_HOST=192.0.2.7\nBUSINESS_CIDR=10.88.20.0/24\n")
        conf = config.server(self.profile)
        self.assertEqual(conf["MGMT_CIDR"], self.config["MGMT_CIDR"])
        self.assertEqual(conf["BUSINESS_CIDR"], "10.88.20.0/24")
        with self.assertRaisesRegex(config.Problem, "BUSINESS_CIDR.*网段.*update"):
            setup.check_server_profile(self.profile, conf, self.state["network"])
        self.assertEqual(self.state["network"]["BUSINESS_CIDR"], "10.240.62.0/24")

    def test_no_abbreviated_uninstall_confirmation_or_ignored_options(self):
        with (
            patch.object(sys, "argv", ["setup.py", "uninstall", "--y"]),
            patch.object(sys, "stderr", io.StringIO()),
            self.assertRaises(SystemExit) as result,
        ):
            setup.main()
        self.assertEqual(result.exception.code, 2)
        for args in (["status", "--yes"], ["update", "--config", "ignore"], ["stop", "--ip", "x"]):
            with (
                self.subTest(args=args),
                patch.object(sys, "argv", ["setup.py", *args]),
                patch.object(setup, "requirements", side_effect=AssertionError("would deploy")),
                patch.object(os, "umask"),
                self.assertRaises(config.Problem),
            ):
                setup.main()

    def test_diagnosis_and_shutdown_available_without_tun(self):
        with (
            patch.object(setup, "WIN", False),
            patch.object(setup.platform, "machine", return_value="x86_64"),
            patch.object(Path, "is_dir", return_value=True),
            patch.object(Path, "is_char_device", return_value=False),
            patch.object(setup.shutil, "which", side_effect=lambda name: name),
        ):
            for action in ("status", "stop", "uninstall", "register-cli", "check-update"):
                setup.requirements(action)
            for action in ("server", "client", "start", "restart", "update", "rollback"):
                with self.subTest(action=action), self.assertRaisesRegex(config.Problem, "TUN"):
                    setup.requirements(action)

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
        invalid = subprocess.run(["bash", wrapper, "menu", "--check"], capture_output=True)
        self.assertEqual(invalid.returncode, 2)
        self.assertIn(b"--check", invalid.stderr)

    def test_ubuntu_preflight_recognizes_both_client_packages_and_server(self):
        if os.name != "posix":
            self.skipTest("Bash launcher")
        for profile in ("join.json", "client.conf", "server.conf"):
            with self.subTest(profile=profile):
                server = profile == "server.conf"
                root = self.home / ("site " + profile)
                app = (root if server else root / "payload") / "deploy"
                app.mkdir(parents=True)
                if server:
                    (app / "etctl.py").touch()
                (root / profile).touch()
                (root / "install.sh").write_bytes((ROOT / "install.sh").read_bytes())
                (app / "setup.py").write_text("import sys\nprint(*sys.argv[1:])\n")
                out = subprocess.check_output(
                    ["bash", root / "install.sh", "--check", "--offline"], text=True
                )
                action = "deploy" if server else "client"
                self.assertEqual(out.strip(), action + " --check --offline")
