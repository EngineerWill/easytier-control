"""The maintenance workflow uses only public metadata and temporary fake releases here."""

# ruff: noqa: E402
import hashlib
import io
import json
import subprocess
import sys
import tempfile
import time
import unittest
import zipfile
from http.client import IncompleteRead
from pathlib import Path
from unittest.mock import Mock, patch
from urllib.error import HTTPError

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT / "deploy"), str(ROOT / "lab"), str(ROOT)]
import config
import upgrade as u

import release


class UpgradeTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory(prefix="etctl-update-test-")
        self.addCleanup(tmp.cleanup)
        self.home = Path(tmp.name).resolve()
        self.pkg = release.baseline("linux")
        self.state = dict(role="client", version=self.pkg.tag, digest=self.pkg.digest)
        config.save(self.home / "version.json", self.state)
        self.installer = "v1.0.0"
        self.sample = self.make_zip()
        self.control = self.asset(self.sample)
        self.meta = dict(
            tag_name=self.installer,
            draft=False,
            prerelease=False,
            assets=[
                dict(
                    name=u.ASSET,
                    size=len(self.sample),
                    state="uploaded",
                    digest="sha256:" + self.control.digest,
                    browser_download_url=self.control.url,
                )
            ],
        )
        # Unexpected HTTP is always an error, even when a test simulates a download.
        self.http = patch.object(
            release, "request", side_effect=AssertionError("network forbidden")
        )
        self.http.start()
        self.addCleanup(self.http.stop)

    def make_zip(self, extra=None, version=None, template="PUBLIC_HOST=\n", omit=None, empty=None):
        b = io.BytesIO()
        files = {
            u.CONTROL + f: b"test"
            for f in (
                *u.RUN_FILES,
                *u.WIN_FILES,
                *u.LINUX_FILES,
                *u.SERVER_FILES,
                "install.cmd",
                "install.ps1",
                "install.sh",
            )
        }
        files["EasyTier-Server/install.sh"] = b"test"
        files["EasyTier-Server/server.conf"] = template.encode()
        files[u.CONTROL + "VERSION"] = (version or self.installer).encode()
        with zipfile.ZipFile(b, "w") as z:
            for name, data in files.items():
                if name != omit:
                    z.writestr(name, b"" if name == empty else data)
            if extra is not None:
                z.writestr(extra, b"not an installer")
        return b.getvalue()

    def asset(self, blob):
        return u.Control(self.installer, hashlib.sha256(blob).hexdigest(), len(blob))

    def test_official_control_asset(self):
        self.assertEqual(u.parse_control(self.meta), self.control)
        with patch.object(
            release, "request", return_value=io.BytesIO(json.dumps(self.meta).encode())
        ) as get:
            self.assertEqual(u.latest_control(), self.control)
            get.assert_called_once_with(
                "https://api.github.com/repos/EngineerWill/easytier-control/releases/latest"
            )

    def test_untrusted_release_is_rejected(self):
        for changes in [
            dict(tag_name="nightly"),
            dict(tag_name="v1.0.1-test"),
            dict(tag_name="v01.0.0"),
            dict(prerelease=True),
            dict(draft=True),
            dict(assets=[]),
            dict(assets=self.meta["assets"] * 2),
        ]:
            with self.subTest(changes=changes), self.assertRaises(config.Problem):
                u.parse_control(self.meta | changes)
        for changes in [
            dict(state="new"),
            dict(browser_download_url="https://example.invalid/test.zip"),
            dict(digest=""),
            dict(size=release.LIMIT + 1),
            dict(size=True),
        ]:
            with self.subTest(changes=changes), self.assertRaises(config.Problem):
                u.parse_control(self.meta | {"assets": [self.meta["assets"][0] | changes]})

    def test_read_only_plan_and_no_change_do_not_fetch_packages(self):
        with (
            patch.object(u, "latest_control", return_value=self.control),
            patch.object(release, "latest", return_value=self.pkg),
            patch.object(u, "download_control") as download,
        ):
            ask = Mock(side_effect=AssertionError("unexpected prompt"))
            u.run(self.home, "linux", check_only=True, prompt=ask)
            config.save(self.home / "version.json", self.state | {"control": self.installer})
            u.run(self.home, "linux", prompt=ask)
            download.assert_not_called()
            ask.assert_not_called()
            self.assertEqual([p.name for p in self.home.iterdir()], ["version.json"])

    def test_core_only_update_and_no_downgrade(self):
        with (
            patch.object(u, "latest_control", return_value=self.control),
            patch.object(release, "latest", return_value=self.pkg),
        ):
            self.assertIsNotNone(
                u.plan(dict(self.state, control=self.installer, version="v2.7.1"), "linux")
            )
            for changes in [dict(control="v2.0.0"), dict(version="v9.0.0"), dict(digest="a" * 64)]:
                with self.assertRaises(config.Problem):
                    u.plan(self.state | changes, "linux")

    def test_decline_and_changed_local_state_cancel_before_download(self):
        with (
            patch.object(u, "latest_control", return_value=self.control),
            patch.object(release, "latest", return_value=self.pkg),
            patch.object(u, "download_control") as download,
        ):
            u.run(self.home, "linux", prompt=lambda q: "")

            def intervening_change(q):
                config.save(self.home / "version.json", self.state | {"updated": True})
                return "UPDATE"

            with self.assertRaises(config.Problem):
                u.run(self.home, "linux", prompt=intervening_change)
            download.assert_not_called()

    def test_unavailable_repository_leaves_original_installation(self):
        with (
            patch.object(u, "latest_control", side_effect=TimeoutError()),
            patch.object(u.subprocess, "run") as child,
        ):
            with self.assertRaises(config.Problem):
                u.run(self.home, "linux")
            child.assert_not_called()
            self.assertEqual(config.read(self.home / "version.json"), self.state)

    def test_private_repository_suggests_local_update_without_requesting_credentials(self):
        error = HTTPError(u.API, 404, "not found", {}, None)
        with (
            patch.object(release, "request", side_effect=error) as request,
            patch.object(u.subprocess, "run") as child,
            self.assertRaisesRegex(config.Problem, "404.*私有") as failure,
        ):
            u.run(self.home, "windows", prompt=Mock(side_effect=AssertionError("no prompts")))
        self.assertIn("安装包", str(failure.exception))
        self.assertIn(r".\app\install.cmd update -Offline", str(failure.exception))
        request.assert_called_once_with(u.API)
        child.assert_not_called()
        self.assertEqual(config.read(self.home / "version.json"), self.state)

    def test_quota_exhaustion_shows_local_time_and_windows_offline_command(self):
        error = HTTPError(
            u.API,
            403,
            "do not print",
            {"X-RateLimit-Remaining": "0", "X-RateLimit-Reset": "1798635661"},
            None,
        )
        with (
            patch.object(u.time, "time", return_value=1798635122),
            patch.object(release, "request", side_effect=error) as request,
            patch.object(release, "latest") as core,
            patch.object(u, "download_control") as download,
            self.assertRaises(config.Problem) as failure,
        ):
            u.run(self.home, "windows", prompt=Mock(side_effect=AssertionError("no prompts")))
        message = str(failure.exception)
        self.assertIn("EasyTier Control", message)
        self.assertIn("HTTP 403", message)
        self.assertIn("匿名查询额度已用完", message)
        self.assertIn(time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(1798635661)), message)
        self.assertIn(r".\app\install.cmd update -Offline", message)
        self.assertNotIn("sudo", message)
        self.assertNotIn("do not print", message)
        request.assert_called_once_with(u.API)
        core.assert_not_called()
        download.assert_not_called()
        self.assertEqual(config.read(self.home / "version.json"), self.state)
        self.assertEqual([p.name for p in self.home.iterdir()], ["version.json"])

    def test_core_throttle_uses_retry_after_and_linux_offline_command(self):
        error = HTTPError("https://api.github.com/", 429, "", {"retry-after": "90"}, None)
        with (
            patch.object(u.time, "time", return_value=1798635122.1),
            patch.object(u, "latest_control", return_value=self.control),
            patch.object(release, "latest", side_effect=error) as core,
            patch.object(u, "download_control") as download,
            self.assertRaises(config.Problem) as failure,
        ):
            u.run(self.home, "linux", check_only=True)
        message = str(failure.exception)
        self.assertIn("EasyTier 查询失败（GitHub HTTP 429）", message)
        self.assertIn(time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(1798635213)), message)
        self.assertIn("sudo bash install.sh update --offline", message)
        self.assertNotIn("install.cmd", message)
        core.assert_called_once_with("linux")
        download.assert_not_called()

    def test_throttle_headers_are_optional_and_never_displayed_verbatim(self):
        for status, headers, expected in [
            (403, {}, "访问被拒绝"),
            (403, {"X-RateLimit-Remaining": "25"}, "访问被拒绝"),
            (429, None, "至少等待一分钟"),
            (429, {"Retry-After": "invalid"}, "至少等待一分钟"),
            (403, {"x-ratelimit-remaining": "0", "x-ratelimit-reset": "1"}, "至少等待一分钟"),
            (
                403,
                {"x-ratelimit-remaining": "0", "x-ratelimit-reset": "9" * 5000},
                "至少等待一分钟",
            ),
        ]:
            with (
                self.subTest(status=status, expected=expected),
                HTTPError(u.API, status, "invalid", headers, None) as error,
            ):
                hint = u._retry_hint(error)
                self.assertIn(expected, hint)
                self.assertNotIn("invalid", hint)
                self.assertNotIn("9" * 11, hint)

    def test_incomplete_http_response_leaves_no_staging_directory(self):
        with (
            patch.object(release, "request", side_effect=IncompleteRead(b"partial")),
            self.assertRaises(config.Problem),
        ):
            u.run(self.home, "linux", check_only=True)
        with (
            patch.object(u, "latest_control", return_value=self.control),
            patch.object(release, "latest", return_value=self.pkg),
            patch.object(release, "request", side_effect=IncompleteRead(b"partial")),
            patch.object(u.subprocess, "run") as child,
            self.assertRaises(config.Problem),
        ):
            u.run(self.home, "linux", prompt=lambda q: "UPDATE")
        child.assert_not_called()
        self.assertEqual([p.name for p in self.home.iterdir()], ["version.json"])

    def test_no_traversal_mixed_credentials_or_special_files(self):
        link = zipfile.ZipInfo(u.CONTROL + "link")
        link.external_attr = 0o120777 << 16
        for entry in (
            "../control",
            "EasyTier-Server/app/../secret",
            "/abs",
            "EasyTier-Server/app/C:/setup",
            u.CONTROL + "evil\\name",
            u.CONTROL + "NUL.txt",
            u.CONTROL + "Deploy/Setup.py",
            u.CONTROL + "join.json",
            u.CONTROL + "CLIENT.CONF",
            u.CONTROL + "browser.p12",
            u.CONTROL + "admin-login.txt",
            u.CONTROL + "admin/password.txt",
            u.CONTROL + "EasyTier-Join.zip",
            u.CONTROL + "exports/EASYTIER-ADMIN-PC.ZIP",
            u.CONTROL + "control.db-wal",
            u.CONTROL + ".env.local",
            link,
        ):
            # Windows normalizes separators when constructing ZipInfo, so preserve
            # a raw backslash in both file headers when simulating foreign archives.
            if entry == u.CONTROL + "evil\\name":
                blob = self.make_zip(u.CONTROL + "evil/name").replace(b"evil/name", b"evil\\name")
            else:
                blob = self.make_zip(entry)
            with (
                self.subTest(path=str(entry)),
                self.assertRaises(config.Problem),
                tempfile.TemporaryDirectory(dir=self.home) as t,
                patch.object(release, "request", return_value=io.BytesIO(blob)),
            ):
                u.download_control(self.asset(blob), Path(t))
        self.assertFalse((self.home / "control").exists())

    def test_wrong_tag_or_private_profile_is_not_executed(self):
        for blob in [
            self.make_zip(version="v2.0.0"),
            self.make_zip(template="PUBLIC_HOST=198.18.0.1\n"),
        ]:
            with (
                self.assertRaises(config.Problem),
                tempfile.TemporaryDirectory(dir=self.home) as t,
                patch.object(release, "request", return_value=io.BytesIO(blob)),
            ):
                u.download_control(self.asset(blob), Path(t))

    def test_incomplete_server_bundle_is_rejected_before_extraction(self):
        for case in (
            {"omit": "EasyTier-Server/server.conf"},
            {"omit": u.CONTROL + "deploy/desk/desk.js"},
            {"omit": u.CONTROL + "deploy/business.py"},
            {"omit": u.CONTROL + "deploy/management.py"},
            {"omit": u.CONTROL + "deploy/controller.py"},
            {"omit": u.CONTROL + "deploy/desk/network.js"},
            {"omit": u.CONTROL + "install.cmd"},
            {"empty": u.CONTROL + u.ENTRY},
        ):
            blob = self.make_zip(**case)
            with (
                self.subTest(**case),
                tempfile.TemporaryDirectory(dir=self.home) as t,
                patch.object(release, "request", return_value=io.BytesIO(blob)),
                self.assertRaisesRegex(config.Problem, "缺少"),
            ):
                u.download_control(self.asset(blob), Path(t))

    def test_corruption_is_rejected_before_execution(self):
        for bad in [self.sample[1:], self.sample + b"bad", b"#" + self.sample[1:]]:
            with (
                patch.object(u, "latest_control", return_value=self.control),
                patch.object(release, "latest", return_value=self.pkg),
                patch.object(release, "request", return_value=io.BytesIO(bad)),
                patch.object(u.subprocess, "run") as child,
            ):
                with self.assertRaises(config.Problem):
                    u.run(self.home, "linux", prompt=lambda q: "UPDATE")
                child.assert_not_called()
                self.assertEqual([p.name for p in self.home.iterdir()], ["version.json"])

    def test_verified_handoff_is_pinned_to_confirmed_versions_and_installed_state(self):
        core = release.Package("linux", self.pkg.tag, self.pkg.digest, 123)

        def handoff(cmd, **kw):
            root = Path(cmd[-2]).parents[1]
            self.assertEqual(cmd[-1], "apply-release")
            self.assertEqual(cmd[1:6], ["-I", "-B", "-u", "-X", "utf8"])
            self.assertFalse((root.parent / "server.conf").exists())
            self.assertEqual(u.approved(self.home, root, "linux"), core)
            config.save(self.home / "version.json", self.state | {"drift": True})
            with self.assertRaises(config.Problem):
                u.approved(self.home, root, "linux")
            return subprocess.CompletedProcess(cmd, 0)

        with (
            patch.object(u, "latest_control", return_value=self.control),
            patch.object(release, "latest", return_value=core),
            patch.object(release, "request", return_value=io.BytesIO(self.sample)),
            patch.object(u.subprocess, "run", side_effect=handoff) as child,
        ):
            u.run(self.home, "linux", prompt=lambda q: "UPDATE")
            child.assert_called_once()
        self.assertEqual([p.name for p in self.home.iterdir()], ["version.json"])

    def test_runner_survives_removing_source_zip_and_never_includes_secrets(self):
        app = self.home / "app"
        app.mkdir()
        for server, win in [(False, True), (False, False), (True, False)]:
            u.install_runner(ROOT, app, server, win)
            root = app / u.RUNNER
            self.assertEqual(u.version(root), u.version(ROOT))
            self.assertTrue((root / u.ENTRY).exists())
            self.assertFalse(list(root.rglob("*.conf")))
            self.assertFalse(list(root.rglob("*.json")))
            self.assertEqual((root / "deploy/admin_packages.py").exists(), server)
            self.assertEqual((root / "deploy/business.py").exists(), server)
            self.assertEqual((root / "deploy/windows_etctl.ps1").exists(), win)
            self.assertEqual((root / "deploy/linux_etctl.sh").exists(), not win)
            # Match both installed launchers. Isolated child Python ignores PYTHONUTF8
            # and does not inherit the parent interpreter's -X settings on Windows.
            result = subprocess.run(
                [sys.executable, "-I", "-B", "-u", "-X", "utf8", str(root / u.ENTRY), "--help"],
                capture_output=True,
            )
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertIn("双网部署", result.stdout.decode("utf-8"))
            self.assertIn("check-update", result.stdout.decode("utf-8"))

    def test_previous_cannot_escape_backup_folder(self):
        for name in ["../existing", "20260101-080808-../../fake", "/tmp"]:
            with self.assertRaises(config.Problem):
                u.previous(self.home, dict(self.state, previous=dict(folder=name, sha256="0" * 64)))
