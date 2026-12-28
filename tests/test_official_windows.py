"""Standalone CLI checks without invoking SCM, UAC or installing anything."""

# ruff: noqa: E402
import contextlib
import io
import os
import subprocess
import sys
import tempfile
import unittest
import zipfile
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "vendor/easytier/windows"))
import standalone as app


class StandaloneTests(unittest.TestCase):
    def setUp(self):
        scratch = tempfile.TemporaryDirectory()
        self.addCleanup(scratch.cleanup)
        self.programs = Path(scratch.name).resolve()

    def test_modes_and_proxy(self):
        check = app.parse(["-c", "CLI", "--ipv4", "10.0.0.1", "-Check"])
        self.assertTrue(check.check)
        self.assertEqual(check.native, ["--ipv4", "10.0.0.1"])
        args = app.parse(
            [
                "-UGHP",
                "-C",
                "CLI",
                "-N",
                "LabNet",
                "--ipv4",
                "10.1.2.3",
                "--network-name",
                "Case Test",
            ]
        )
        self.assertEqual(app.options(args), ["--ipv4", "10.1.2.3", "--network-name", "Case Test"])
        self.assertEqual(args.service, "LabNet")
        self.assertTrue(args.githubproxy.startswith("https://"))
        args = app.parse(
            ["-ConfigType", "Remote", "-Server", "User1", "-UP", "-P", "http://127.0.0.1:9988"]
        )
        self.assertEqual(args.proxy, "http://127.0.0.1:9988")
        self.assertEqual(app.options(args), ["--config-server", "User1"])
        self.assertEqual(args.service, "EasyTierService")
        self.assertEqual(app.parse(["-Version", "2.7.2"]).version, "v2.7.2")
        self.assertTrue(app.parse(["-X", "-N", "Example"]).uninstall)
        self.assertTrue(app.parse(["-U"]).update)

    def test_rejects_overlapping_installations_and_bad_input(self):
        for raw in [
            ["-N", "EasyTierControl", "-X"],
            ["-C", "CLI", "--config-file=a.toml"],
            ["-C", "CLI", "--", "-c", "a.toml"],
            ["-X", "-U"],
            ["-UGHP", "-UP"],
            ["-GHP", "file:///foo"],
            ["-N", "bridge *", "-U"],
            ["-Offline", "-Version", "v3.0.0"],
        ]:
            with self.subTest(raw=raw), self.assertRaises(app.Problem):
                app.options(app.parse(raw))
        for name in ["EasyTierControl", "EasyTierControl/other", "EasyTierStandalone/service"]:
            with self.assertRaises(app.Problem):
                app.target(app.parse(["-InstallDir", str(self.programs / name)]), self.programs)

    def test_unrelated_service_cannot_be_replaced_or_removed(self):
        with (
            patch.object(app, "service_image", return_value="another-program"),
            patch.object(app, "service") as sc,
        ):
            for op in [["-X"], ["-U"], ["-C", "Remote", "-Server", "user"]]:
                args = app.parse(op)
                with self.assertRaises(app.Problem):
                    app.install(args, app.target(args, self.programs), app.options(args))
            sc.assert_not_called()

    def test_file_service_installs_uses_private_copy_and_uninstalls_only_its_name(self):
        source = self.programs / "test client.toml"
        source.write_bytes(b'network_name="example"')
        args = app.parse(["-C", "File", "-Config", str(source), "-N", "Lab", "-Offline"])
        home = app.target(args, self.programs)
        image = None
        operations = []

        def scm(command, name, *params):
            nonlocal image
            self.assertEqual(name, "Lab")
            operations.append(command)
            if command == "create":
                image = params[1]
            return b""

        def stage_config(target, path):
            dest = target / "protected.toml"
            dest.write_bytes(Path(path).read_bytes())
            return dest

        data = io.BytesIO()
        with zipfile.ZipFile(data, "w") as z:
            for key in set(app.release.baseline("windows").members) | {
                "easytier-windows-x86_64/easytier-web.exe"
            }:
                z.writestr(key, b"dummy")
        with (
            patch.object(app, "service_image", side_effect=lambda _: image),
            patch.object(app, "service", side_effect=scm),
            patch.object(app, "private_config", side_effect=stage_config),
            patch.object(app.release, "read_archive", return_value=data.getvalue()),
            patch.object(app, "wait_service"),
            patch.object(app, "register_path") as path,
            contextlib.redirect_stdout(io.StringIO()),
        ):
            app.install(args, home, app.options(args))
            self.assertNotIn(str(source), image)
            self.assertIn("protected.toml", image)
            self.assertEqual((home / "protected.toml").read_bytes(), source.read_bytes())
            app.install(app.parse(["-U", "-N", "Lab", "-Offline"]), home, [])
            app.install(app.parse(["-X", "-N", "Lab"]), home, [])
            self.assertEqual(
                operations,
                ["create", "failure", "start", "query", "stop", "start", "query", "stop", "delete"],
            )
            self.assertTrue((home / "protected.toml").is_file())
            path.assert_not_called()

    def test_core_without_capture_pair_preserves_foreign_files_and_rolls_back(self):
        home = self.programs / "binary-test"
        args = app.parse(["-Version", "stable", "-InstallDir", str(home), "-Offline"])
        old = app.release.baseline("windows")
        new = app.release.Package("windows", "v3.0.0", "a" * 64)

        def payload(package):
            raw = io.BytesIO()
            with zipfile.ZipFile(raw, "w") as z:
                for name, filename in package.members.items():
                    if package == new and filename in app.release.WINDOWS_LEGACY:
                        continue
                    z.writestr(name, b"fixture")
            return raw.getvalue()

        with (
            patch.object(app, "register_path") as register,
            patch.object(app, "archive", return_value=(old, None)) as select,
            patch.object(app.release, "read_archive", return_value=payload(old)) as raw,
            contextlib.redirect_stdout(io.StringIO()),
        ):
            app.install(args, home, [])
            select.return_value = (new, None)
            raw.return_value = payload(new)
            driver = home / "WinDivert64.sys"
            driver.write_bytes(b"foreign")
            with self.assertRaises(app.Problem):
                app.install(args, home, [])
            self.assertEqual(driver.read_bytes(), b"foreign")
            driver.write_bytes(b"fixture")
            register.side_effect = PermissionError
            with self.assertRaises(PermissionError):
                app.install(args, home, [])
            self.assertEqual(driver.read_bytes(), b"fixture")
            register.side_effect = None
            app.install(args, home, [])
            self.assertFalse(driver.exists())
            self.assertFalse((home / "Packet.dll").exists())
            self.assertTrue((home / "wintun.dll").exists())

    def test_binary_only_offline_paths_and_rollback(self):
        home = self.programs / "Independent tools"
        args = app.parse(["-Version", "stable", "-InstallDir", str(home), "-Offline"])
        package = app.release.baseline("windows")
        files = set(package.members) | {"easytier-windows-x86_64/easytier-web.exe"}

        def mock_archive(data):
            raw = io.BytesIO()
            with zipfile.ZipFile(raw, "w") as arch:
                for item in files:
                    arch.writestr(item, data)
            return raw.getvalue()

        with (
            patch.object(app, "service_image", side_effect=AssertionError("unexpected SCM call")),
            patch.object(app, "register_path") as register,
            patch.object(app.release, "read_archive") as archive,
            contextlib.redirect_stdout(io.StringIO()),
        ):
            archive.return_value = mock_archive(b"installed")
            app.install(args, home, [])
            register.assert_called_once_with(home, True)
            self.assertEqual(len(list(home.glob("*.exe"))), 4)
            archive.return_value = mock_archive(b"replacement")
            register.side_effect = PermissionError
            with self.assertRaises(PermissionError):
                app.install(args, home, [])
            self.assertTrue(all((home / Path(f).name).read_bytes() == b"installed" for f in files))
            (home / "easytier-core.exe").write_bytes(b"replaced by another user")
            with self.assertRaises(app.Problem):
                app.install(args, home, [])
            self.assertEqual((home / "easytier-core.exe").read_bytes(), b"replaced by another user")

    @unittest.skipUnless(os.name == "nt", "Windows launcher smoke test")
    def test_entry_points_without_system_changes(self):
        env = {k: v for k, v in os.environ.items() if k.upper() != "PSMODULEPATH"}
        for flags, expect in (
            (["-Help"], b"etctl doctor"),
            (["-?"], b"official"),
            (["official", "-Help"], b"-ServiceName"),
            (["-Version", "stable", "-Check"], b"EasyTier"),
            (["-C", "Remote", "-N", "SiteDemo", "-Server", "Test", "-Check"], b"SiteDemo"),
        ):
            run = subprocess.run(
                ["cmd.exe", "/d", "/c", "install.cmd", *flags],
                cwd=ROOT,
                env=env,
                capture_output=True,
                stdin=subprocess.DEVNULL,
                timeout=50,
            )
            self.assertEqual(run.returncode, 0, run.stdout + run.stderr)
            self.assertIn(expect, run.stdout)

    @unittest.skipUnless(os.name == "nt", "Windows launcher smoke test")
    def test_embedded_python_preflight(self):
        script = ROOT / "vendor/easytier/windows/official.ps1"
        env = {k: v for k, v in os.environ.items() if k.upper() != "PSMODULEPATH"}
        result = subprocess.run(
            [
                "powershell.exe",
                "-NoProfile",
                "-NonInteractive",
                "-ExecutionPolicy",
                "Bypass",
                "-File",
                str(script),
                "official",
                "-Check",
                "-C",
                "CLI",
                "-N",
                "TestNet",
                "--network-name",
                "Native Test",
            ],
            capture_output=True,
            timeout=40,
            env=env,
        )
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn(b"TestNet", result.stdout)
        self.assertNotIn(b"Native Test", result.stdout)
