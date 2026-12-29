"""Use tiny archives and fake transports. No downloaded executable is run."""

import contextlib
import hashlib
import io
import json
import sys
import tempfile
import unittest
import zipfile
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT), str(ROOT / "tools")]
import package  # noqa: E402

import release as rel  # noqa: E402


def fixture(tag):
    stream = io.BytesIO()
    with zipfile.ZipFile(stream, "w") as archive:
        for path in rel.Package("linux", tag, "").members:
            archive.writestr(path, (tag + ":" + path).encode())
    raw = stream.getvalue()
    return rel.Package("linux", tag, hashlib.sha256(raw).hexdigest(), len(raw)), raw


class PackagingTests(unittest.TestCase):
    def test_starter_lists_optional_networks_without_setting_them(self):
        lines = package.START.splitlines()
        self.assertEqual([s for s in lines if s and not s.startswith("#")], ["PUBLIC_HOST="])
        for key in ("MGMT_CIDR", "BUSINESS_CIDR"):
            self.assertIn(f"# {key}={package.config.SERVER_DEFAULTS[key]}", lines)

    def test_changed_bundled_dependencies_abort_packaging(self):
        with patch.object(rel, "read_archive", return_value=b"verified core"):
            with (
                patch.object(package.config, "H11_SHA256", "0" * 64),
                self.assertRaisesRegex(ValueError, "h11"),
            ):
                package.payload("linux", None)
            with (
                patch.object(package, "PYHASH", "0" * 64),
                self.assertRaisesRegex(ValueError, "Python"),
            ):
                package.payload("windows", None)

    def test_site_details_in_examples_cannot_enter_a_release(self):
        for name, line in (
            ("server.conf.example", b"# missing fields"),
            ("client.conf.example", b"DEVICE_NAME="),
            ("client.conf.example", b"ENROLLMENT_B64=private-test-data"),
            ("server.conf.example", b"PUBLIC_HOST=example.invalid"),
            ("server.conf.example", b"PASSWORD=private-test-data"),
            ("server.conf.example", b"PUBLIC_HOST=\nPUBLIC_HOST="),
        ):
            with self.subTest(name=name), self.assertRaises(package.config.Problem) as error:
                package.check_example(name, line)
            self.assertNotIn("private-test-data", str(error.exception))

    def test_private_prefill_keeps_only_explicit_validated_values(self):
        with tempfile.TemporaryDirectory() as t:
            path = Path(t) / "server.conf"
            path.write_text(
                "# private note\nPUBLIC_HOST= 192.0.2.1\nADMIN_DEVICES=one, two\n"
                "DEVICES=\nMGMT_PORT=41000\nOFFLINE=true\n",
                encoding="utf-8-sig",
            )
            self.assertEqual(
                package.server_profile(path),
                b"PUBLIC_HOST=192.0.2.1\nADMIN_DEVICES=one,two\n"
                b"DEVICES=\nMGMT_PORT=41000\nOFFLINE=true\n",
            )

    def test_zip_entries_do_not_depend_on_host_clock_or_compressor(self):
        buf = io.BytesIO()
        with patch.object(zipfile, "zlib", None), zipfile.ZipFile(buf, "w") as archive:
            package.write_zip_item(archive, "install.sh", b"echo ready\n")
        with zipfile.ZipFile(buf) as archive:
            member = archive.getinfo("install.sh")
            self.assertEqual(member.date_time, (1980, 1, 1, 0, 0, 0))
            self.assertEqual(member.compress_type, zipfile.ZIP_STORED)
            self.assertEqual(member.external_attr >> 16, 0o100700)


class ReleaseTests(unittest.TestCase):
    def test_new_windows_layout_allows_only_both_legacy_files_to_be_omitted(self):
        for version, omitted, allowed in (
            (rel.BASE, rel.WINDOWS_LEGACY, False),
            ("v3.0.0", (), True),
            ("v3.0.0", rel.WINDOWS_LEGACY, True),
            ("v3.0.0", ("wintun.dll",), False),
            ("v3.0.0", ("Packet.dll",), False),
            ("v3.0.0", ("WinDivert64.sys",), False),
        ):
            with self.subTest(version=version, omitted=omitted), tempfile.TemporaryDirectory() as t:
                path = Path(t) / "core.zip"
                with zipfile.ZipFile(path, "w") as z:
                    for key, name in rel.Package("windows", version, "").members.items():
                        if name not in omitted:
                            z.writestr(key, b"test")
                pkg = rel.Package("windows", version, hashlib.sha256(path.read_bytes()).hexdigest())
                if not allowed:
                    with self.assertRaises(ValueError):
                        rel.read_archive(pkg, path)
                    continue
                with patch.object(rel, "RUNTIME", Path(t) / "run"):
                    target = rel.prepare(pkg, path)
                    self.assertTrue(rel.matches_install(pkg, path.read_bytes(), target))
                    self.assertTrue((target / "wintun.dll").exists())
                    self.assertEqual((target / "Packet.dll").exists(), not omitted)

    def setUp(self):
        stack = contextlib.ExitStack()
        self.addCleanup(stack.close)
        base = Path(stack.enter_context(tempfile.TemporaryDirectory(prefix="et-versions-")))
        self.fallback, old = fixture(rel.BASE)
        self.candidate, self.body = fixture("v99.0.0")
        self.path = base / "vendor" / "easytier" / rel.BASE / self.fallback.name
        self.path.parent.mkdir(parents=True)
        self.path.write_bytes(old)
        self.pointer = base / "runtime" / "linux" / "current.json"
        stack.enter_context(
            patch.multiple(
                rel,
                ROOT=base,
                CACHE=base / "cache",
                RUNTIME=base / "runtime",
                DIGEST={"linux": self.fallback.digest},
            )
        )
        self.info = dict(
            tag_name=self.candidate.tag,
            draft=False,
            prerelease=False,
            assets=[
                dict(
                    name=self.candidate.name,
                    size=len(self.body),
                    state="uploaded",
                    digest="sha256:" + self.candidate.digest,
                    browser_download_url=self.candidate.url,
                )
            ],
        )
        self.network = stack.enter_context(patch.object(rel, "request", side_effect=self.fetch))
        self.health = stack.enter_context(patch.object(rel, "test_release"))
        stack.enter_context(contextlib.redirect_stdout(io.StringIO()))
        stack.enter_context(contextlib.redirect_stderr(io.StringIO()))

    def fetch(self, url):
        if url == self.candidate.url:
            return io.BytesIO(self.body)
        if url == rel.API or url.endswith("/releases/tags/" + self.candidate.tag):
            return io.BytesIO(json.dumps(self.info).encode())
        raise AssertionError("unexpected URL")

    def do_install(self, offline=False):
        return rel.select_and_run("linux", rel.install, offline=offline)

    def selected(self):
        return json.loads(self.pointer.read_text(encoding="utf-8"))["version"]

    def test_latest_and_verified_cache(self):
        target = self.do_install()
        self.assertEqual(self.selected(), self.candidate.tag)
        self.assertTrue((target / "easytier-core").exists())
        self.assertEqual(self.do_install(), target)
        self.assertEqual(self.network.call_count, 3)
        self.assertEqual(rel.verify_current("linux"), target)
        self.assertEqual(self.selected(), self.candidate.tag)

    def test_offline_never_contacts_github(self):
        self.do_install(True)
        self.network.assert_not_called()
        self.assertEqual(self.selected(), rel.BASE)

    def test_download_timeout_uses_baseline(self):
        self.network.side_effect = TimeoutError()
        self.do_install()
        self.assertEqual(self.selected(), rel.BASE)
        self.assertEqual(self.health.call_count, 1)

    def test_corrupt_download_never_runs(self):
        self.body = b"x" * len(self.body)
        self.do_install()
        self.assertEqual(self.selected(), rel.BASE)
        self.assertEqual(self.health.call_count, 1)
        self.assertEqual(self.health.call_args.args[0].tag, rel.BASE)

    def test_download_bounds_and_progress(self):
        cache = rel.CACHE / self.candidate.digest
        for data, elapsed in ((self.body[:-1], 1), (self.body + b"x", 1), (self.body, 181)):
            with (
                self.subTest(size=len(data), elapsed=elapsed),
                patch.object(rel, "request", return_value=io.BytesIO(data)),
                patch.object(rel.time, "monotonic", side_effect=[0, elapsed]),
                self.assertRaises(ValueError),
            ):
                rel.download(self.candidate)
            self.assertEqual(list(cache.iterdir()), [])
        with (
            patch.object(rel.time, "monotonic", side_effect=[0, 5]),
            contextlib.redirect_stdout(io.StringIO()) as output,
        ):
            path = rel.download(self.candidate)
        self.assertEqual(path.read_bytes(), self.body)
        self.assertIn("已下载", output.getvalue())

    def test_prerelease_or_bad_metadata(self):
        for field, value in [
            ("prerelease", True),
            ("draft", True),
            ("tag_name", "v0.0.1"),
            ("tag_name", "v9.0.0-rc1"),
            ("tag_name", "v099.0.0"),
            ("assets", []),
        ]:
            with self.subTest(field=field):
                self.assertRaises(
                    ValueError, rel.parse_release, "linux", {**self.info, field: value}
                )
        for key, value in [
            ("size", rel.LIMIT + 1),
            ("size", True),
            ("size", float(len(self.body))),
            ("state", "new"),
            ("digest", None),
            ("digest", 1),
            ("browser_download_url", "https://example.invalid/test"),
        ]:
            asset = {**self.info["assets"][0], key: value}
            self.assertRaises(
                ValueError, rel.parse_release, "linux", {**self.info, "assets": [asset]}
            )

    def test_noncanonical_tag_cannot_bypass_pinned_baseline(self):
        tag = "v02.7.2"
        pkg = rel.Package("linux", tag, self.candidate.digest)
        asset = self.info["assets"][0] | {"name": pkg.name, "browser_download_url": pkg.url}
        with self.assertRaises(ValueError):
            rel.parse_release("linux", self.info | {"tag_name": tag, "assets": [asset]})

    def test_runtime_failure_retries_exactly_once(self):
        self.health.side_effect = [RuntimeError("simulated unhealthy client"), None]
        self.do_install()
        self.assertEqual(
            [call.args[0].tag for call in self.health.call_args_list],
            [self.candidate.tag, rel.BASE],
        )
        self.assertEqual(self.selected(), rel.BASE)

    def test_install_failure_during_promotion(self):
        original = rel.prepare

        def install_file(pkg, archive):
            if pkg.tag != rel.BASE:
                raise OSError("simulated install failure")
            return original(pkg, archive)

        with patch.object(rel, "prepare", side_effect=install_file):
            self.do_install()
        self.assertEqual(self.selected(), rel.BASE)
        self.assertEqual(self.health.call_count, 2)

    def test_post_install_runtime_failure(self):
        self.do_install()
        self.health.side_effect = [RuntimeError("runtime failed"), None]
        rel.verify_current("linux")
        self.assertEqual(self.selected(), rel.BASE)

    def test_corruption_after_install_preserves_previous_files(self):
        old = self.do_install()
        (old / "easytier-cli").write_bytes(b"broken")
        chosen = rel.verify_current("linux")
        self.assertEqual(self.selected(), rel.BASE)
        self.assertNotEqual(old, chosen)
        self.assertEqual((old / "easytier-cli").read_bytes(), b"broken")
        (chosen / "easytier-core").write_bytes(b"broken")
        repaired = rel.verify_current("linux")
        self.assertNotEqual(chosen, repaired)
        self.assertTrue(rel.matches_install(self.fallback, self.path.read_bytes(), repaired))

    def test_bad_pointer_never_read_as_a_path(self):
        self.do_install()
        pointer = json.loads(self.pointer.read_text())
        pointer["directory"] = "../elsewhere"
        self.pointer.write_text(json.dumps(pointer), encoding="utf-8")
        rel.verify_current("linux")
        self.assertEqual(self.selected(), rel.BASE)

    def test_invalid_offline_zip_stops_with_previous_selection_intact(self):
        self.do_install()
        pointer = self.pointer.read_bytes()
        self.path.write_bytes(b"broken")
        self.network.side_effect = OSError()
        self.assertRaises(ValueError, self.do_install)
        self.assertEqual(self.pointer.read_bytes(), pointer)

    def test_both_failed_do_not_switch_selection(self):
        self.do_install()
        before = self.pointer.read_bytes()
        self.health.side_effect = RuntimeError("unhealthy")
        self.assertRaises(RuntimeError, self.do_install)
        self.assertEqual(self.pointer.read_bytes(), before)
        self.assertEqual(self.health.call_count, 3)

    def test_user_cancellation_does_not_trigger_rollback(self):
        self.health.side_effect = KeyboardInterrupt()
        self.assertRaises(KeyboardInterrupt, self.do_install)
        self.assertEqual(self.health.call_count, 1)
        self.assertFalse(self.pointer.exists())


if __name__ == "__main__":
    unittest.main()
