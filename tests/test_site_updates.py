"""Site updates never need a real repository, site or system service."""

# ruff: noqa: E402
import copy
import hashlib
import io
import json
import shutil
import sys
import tempfile
import unittest
import zipfile
from pathlib import Path
from unittest.mock import Mock, patch

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT / f) for f in ("deploy", "lab", "tools", "")]
import authority
import config
import package
import release
import site_updates as site
import update_hub as hub
import upgrade


def sample(tag="v1.2.0"):
    control = dict(tag=tag, digest="1" * 64, size=1000)
    baseline = {s: dict(site.asset(release.baseline(s)), size=32) for s in site.SYSTEMS}
    return dict(
        control=control,
        clients={s: dict(control) for s in site.SYSTEMS},
        cores=copy.deepcopy(baseline),
        baseline=baseline,
    )


def approval(bundle, scope="all"):
    return dict(manifest=dict(bundle=bundle, scope=scope, serial="a" * 64, issued=1))


class ClientTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.home = Path(folder.name).resolve()
        config.save(
            self.home / "version.json",
            dict(control="v1.1.0", version=release.BASE, digest=release.DIGEST["linux"]),
        )
        config.save(
            self.home / "data/settings.json",
            dict(
                role="client",
                ip="10.240.61.2",
                network={
                    "MGMT_CIDR": "10.240.61.0/24",
                    "MGMT_IP": "10.240.61.1",
                    "RENEW_PORT": 19443,
                },
            ),
        )
        self.repo = site.Repository(self.home, "linux")

    def test_unavailable_and_empty_management_never_fall_back_to_github(self):
        with (
            patch.object(release, "request", side_effect=AssertionError("no public request")),
            patch.object(upgrade, "run_installer") as launch,
            patch.object(self.repo, "_fetch", side_effect=[OSError("offline"), None]),
        ):
            with self.assertRaisesRegex(config.Problem, "管理网"):
                upgrade.run(self.home, "linux", source=self.repo)
            upgrade.run(self.home, "linux", source=self.repo)
            launch.assert_not_called()
        self.assertFalse(list(self.home.glob("release-*")))

    def test_client_never_sends_credentials_from_a_pending_lease(self):
        config.save(self.home / "data/lease.json", dict(phase="pending"))
        with (
            patch.object(site.socket, "create_connection") as connect,
            self.assertRaisesRegex(config.Problem, "凭据"),
        ):
            self.repo.fetch()
        connect.assert_not_called()

    def test_failed_manifest_cannot_prompt_or_launch(self):
        with (
            patch.object(self.repo, "fetch", return_value=approval(sample())),
            patch.object(upgrade, "run_installer") as launch,
            self.assertRaisesRegex(config.Problem, "签名"),
        ):
            upgrade.run(
                self.home,
                "linux",
                source=self.repo,
                prompt=Mock(side_effect=AssertionError("no consent requested")),
            )
        launch.assert_not_called()

    def test_control_only_requires_exact_members_for_target_platform(self):
        path = self.home / "client.zip"
        for system, extra in [
            ("linux", None),
            ("windows", None),
            ("linux", "deploy/desk.py"),
            ("linux", "data/site.pem"),
        ]:
            with self.subTest(system=system, extra=extra):
                with zipfile.ZipFile(path, "w") as z:
                    for filename in upgrade.client_files(system):
                        z.writestr(
                            upgrade.CONTROL + filename,
                            b"v1.2.0" if filename == "VERSION" else b"test",
                        )
                    if extra:
                        z.writestr(upgrade.CONTROL + extra, b"extra")
                item = upgrade.Control("v1.2.0", upgrade.digest(path), path.stat().st_size)
                if system == "linux" and extra is None:
                    upgrade.validate_zip(path, item, client="linux")
                else:
                    with self.assertRaises(config.Problem):
                        upgrade.validate_zip(path, item, client="linux")

    def test_release_list_does_not_accept_commands_or_other_platforms(self):
        site.packages(sample())
        for bad in [
            {"url": "file:///tmp/anything"},
            {"system": "arm64"},
            {"size": True},
            {"size": 0},
            {"digest": "x" * 64},
            {"tag": "v1.2.1"},
            {"size": release.LIMIT + 1},
        ]:
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                b = sample()
                b["clients"]["linux"].update(bad)
                site.packages(b)
        changed = sample()
        changed["baseline"]["windows"]["digest"] = "f" * 64
        with self.assertRaises(ValueError):
            site.packages(changed)
        with self.assertRaises(config.Problem):
            site.copy_blob(io.BytesIO(b"short"), self.home / "test", 42)

    def test_recheck_during_download_and_scope_change_blocks_handoff(self):
        current = approval(sample())
        self.repo.offer = current
        ctl, cores = site.packages(current["manifest"]["bundle"])
        with (
            tempfile.TemporaryDirectory(dir=self.home) as tmp,
            patch.object(self.repo, "fetch", side_effect=[None, None, None]),
            patch.object(upgrade, "extract_control", return_value=Path(tmp) / upgrade.CONTROL),
            patch.object(release, "check_archive"),
            self.assertRaisesRegex(config.Problem, "撤回"),
        ):
            self.repo.stage(ctl, cores["linux"], Path(tmp))

    def test_previous_release_and_same_version_replacement_are_explained(self):
        current = approval(sample())
        self.assertTrue(hub.publication_block(sample("v1.1.0"), current))
        self.assertFalse(hub.publication_block(sample("v1.2.1"), current))
        other = sample()
        other["control"]["digest"] = "e" * 64
        self.assertIn("摘要", hub.publication_block(other, current))


@unittest.skipUnless(sys.platform == "linux", "Ubuntu control server")
class PublicationTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        tmp = tempfile.TemporaryDirectory(prefix="test-hub-")
        cls.addClassCleanup(tmp.cleanup)
        cls.home = Path(tmp.name).resolve()
        (cls.home / "app").mkdir()
        authority.init_server(cls.home / "data", dict(MGMT_IP="10.240.61.1", OFFLINE=False))
        hub.install_seed(cls.home / "app", package)
        cls.server = hub.Hub(cls.home)
        cls.bundle = cls.server._local()
        cls.ctl, cls.cores = site.packages(cls.bundle)
        cls.path = cls.home / "app/update-base.zip"

    def setUp(self):
        self.server.path.unlink(missing_ok=True)
        self.server._storage()
        config.save(
            self.home / "data/settings.json",
            dict(role="server", network=dict(MGMT_IP="10.240.61.1", OFFLINE=False)),
        )
        fake = patch.object(
            release, "request", side_effect=AssertionError("unexpected network access")
        )
        fake.start()
        self.addCleanup(fake.stop)

    def change(self, action, **kwargs):
        msg = dict(
            action=action,
            confirm=hub.CONFIRM[action],
            revision=self.server.snapshot()["revision"],
            id=site.identifier(self.bundle),
        )
        self.server.change(msg | kwargs)

    def test_offline_schedule_and_invalid_approval_leave_no_release(self):
        config.save(
            self.home / "data/settings.json", dict(role="server", network={"OFFLINE": True})
        )
        with patch.object(self.server, "refresh") as sync:
            self.server.schedule(automatic=True)
            with self.assertRaises(config.Problem):
                self.server.schedule()
            sync.assert_not_called()
        for extra in [dict(confirm=""), dict(id="invalid"), dict(revision="stale")]:
            with self.assertRaises(config.Problem):
                self.change("publish", **extra)
        self.assertIsNone(self.server.offered(True))
        self.change("sync-on")
        self.assertFalse(hub.Hub(self.home).offline)
        self.change("sync-off")
        self.assertTrue(hub.Hub(self.home).offline)
        self.assertIsNone(self.server.offered(True))

    def test_download_once_never_auto_publish_and_failed_refresh_retains_approvals(self):
        path = self.server._path(self.ctl)
        path.unlink(missing_ok=True)

        def download(url, size, dest):
            self.assertEqual(url, self.ctl.url)
            self.assertEqual(size, self.ctl.size)
            shutil.copyfile(self.path, dest)

        with (
            patch.object(upgrade, "latest_control", return_value=self.ctl),
            patch.object(hub, "_release_metadata", return_value=self.cores),
            patch.object(release, "download_file", side_effect=download) as get,
        ):
            # Exercise the normal fetch branch with an older local release.
            old = sample("v1.1.0")
            with patch.object(self.server, "_local", return_value=old):
                self.server.refresh()
                self.server.refresh()
                self.server.refresh(automatic=True)
            self.assertEqual(get.call_count, 1)
        self.assertIsNone(self.server.offered(False))
        self.assertIsNone(self.server.offered(True))
        self.change("publish")
        first = self.server.offered(False)
        with (
            patch.object(upgrade, "latest_control", side_effect=OSError("offline")),
            self.assertRaises(config.Problem),
        ):
            self.server.refresh()
        self.assertEqual(first, self.server.offered(False))
        self.assertIn("未更改本机", self.server.snapshot()["message"])
        self.assertEqual(self.server._state()["github"], self.bundle)

    def test_real_site_signature_wrong_site_purpose_and_tampering(self):
        self.change("trial")
        trial = self.server.offered(True)
        self.assertIsNone(self.server.offered(False))
        self.assertEqual(site.verify_offer(self.home, trial, True)[0], self.ctl)
        with self.assertRaises(config.Problem):
            site.verify_offer(self.home, trial, False)
        foreign = copy.deepcopy(trial)
        foreign["manifest"]["site"] = "a" * 64
        changed = copy.deepcopy(trial)
        changed["manifest"]["bundle"]["clients"]["windows"]["digest"] = "1" * 64
        for invalid in [
            foreign,
            changed,
            trial | {"signature": "not base64"},
            trial | {"cert": (self.home / "data/pki/gateway.crt").read_text()},
        ]:
            with self.assertRaises(config.Problem):
                site.verify_offer(self.home, invalid, True)
        self.change("end-trial")
        self.assertIsNone(self.server.offered(True))

    def test_only_approved_objects_are_served_and_no_other_files_are_pruned(self):
        target = self.home / "updates" / ("e" * 64 + ".zip")
        config.write(target, b"unrelated")
        self.change("publish")
        offer = self.server.offered(False)
        serial = offer["manifest"]["serial"]
        for platform, part in (("windows", "control"), ("linux", "control"), ("linux", "core")):
            stream, length = self.server.open_part(False, serial, platform, part)
            with stream:
                raw = stream.read()
            expected = self.bundle["clients" if part == "control" else "cores"][platform]
            self.assertEqual(len(raw), length)
            self.assertEqual(hashlib.sha256(raw).hexdigest(), expected["digest"])
        for system, part in (("linux", "../../data"), ("arm", "core"), ("windows", "../app")):
            with self.assertRaises(config.Problem):
                self.server.open_part(False, serial, system, part)
        self.change("withdraw")
        with self.assertRaises(config.Problem):
            self.server.open_part(False, serial, "linux", "control")
        self.assertTrue(target.exists())

    def test_import_rejects_mismatch_private_profiles_and_modified_control(self):
        with self.assertRaises(config.Problem):
            self.server.import_zip(self.path, "0" * 64)
        temp = self.home / "incoming.zip"
        with zipfile.ZipFile(temp, "w") as z:
            z.writestr(upgrade.CONTROL + "VERSION", b"v1.2.0")
            z.writestr(upgrade.CONTROL + "join.json", b"{}")
        with self.assertRaises(config.Problem):
            self.server.import_zip(temp, upgrade.digest(temp))
        self.assertIsNone(self.server.offered(False))
        self.assertNotIn("imported", self.server._state())

    def test_core_only_refresh_keeps_new_cores_separate_until_publication(self):
        # Synthetic package members validate staging only. Never execute these bytes.
        cores, objects = {}, {}
        for system in site.SYSTEMS:
            raw = io.BytesIO()
            with zipfile.ZipFile(raw, "w") as z:
                for member in release.baseline(system).members:
                    z.writestr(member, b"fixture only")
            data = raw.getvalue()
            item = release.Package(system, "v2.8.1", hashlib.sha256(data).hexdigest(), len(data))
            cores[system] = item
            objects[item.url] = data

        def download(url, size, dest):
            self.assertEqual(size, len(objects[url]))
            dest.write_bytes(objects[url])

        with (
            patch.object(upgrade, "latest_control", return_value=self.ctl),
            patch.object(hub, "_release_metadata", return_value=cores),
            patch.object(release, "download_file", side_effect=download) as fetch,
        ):
            self.server.refresh()
            self.server.refresh()
            self.assertCountEqual([c.args[0] for c in fetch.call_args_list], objects.keys())
        self.assertIsNone(self.server.offered(False))
        candidate = self.server._state()["github"]
        self.change("publish", id=site.identifier(candidate))
        offer = self.server.offered(False)
        serial = offer["manifest"]["serial"]
        self.assertEqual(site.verify_offer(self.home, offer, False)[1], cores)
        for system, item in cores.items():
            stream, size = self.server.open_part(False, serial, system, "core")
            self.assertEqual(size, item.size)
            with stream:
                self.assertEqual(stream.read(), objects[item.url])
        client = self.home / "client-fixture"
        config.save(client / "data/settings.json", dict(role="client", network={}))
        repo = site.Repository(client, "linux")
        repo.offer = offer
        requests = []

        def from_hub(part="index", dest=None, item=None):
            if part == "index":
                return self.server.offered(False)
            requests.append(part)
            stream, length = self.server.open_part(False, serial, "linux", part)
            self.assertEqual(length, item.size)
            with stream:
                site.copy_blob(stream, dest, length)

        with (
            tempfile.TemporaryDirectory(dir=client) as tmp,
            patch.object(repo, "fetch", side_effect=from_hub),
        ):
            ctl = upgrade.Control(**candidate["clients"]["linux"])
            staged = repo.stage(ctl, cores["linux"], Path(tmp))
            self.assertEqual(requests, ["control", "core", "baseline"])
            self.assertEqual(upgrade.digest(Path(tmp) / "core.zip"), cores["linux"].digest)
            base = release.baseline("linux")
            release.check_archive(base, staged / "vendor/easytier" / base.tag / base.name)
        self.server._path(cores["linux"]).write_bytes(b"bad")
        with self.assertRaises(config.Problem):
            self.server.open_part(False, serial, "linux", "core")

    def test_approved_server_release_can_be_staged_offline(self):
        self.change("publish")
        original = self.server.offered(False)
        repo = site.Repository(self.home, "linux")
        repo.offer = original
        with tempfile.TemporaryDirectory(dir=self.home) as temp:
            path = repo.stage(self.ctl, self.cores["linux"], Path(temp))
            self.assertTrue((path / "deploy/etctl.py").is_file())
            self.assertFalse((path.parent / "server.conf").exists())

    def test_server_verifies_one_core_manifest_for_both_architectures(self):
        assets = []
        for core in self.cores.values():
            assets.append(
                dict(
                    name=core.name,
                    state="uploaded",
                    digest="sha256:" + core.digest,
                    size=core.size,
                    browser_download_url=core.url,
                )
            )
        meta = dict(tag_name=release.BASE, draft=False, prerelease=False, assets=assets)
        with patch.object(
            release, "request", return_value=io.BytesIO(json.dumps(meta).encode())
        ) as get:
            self.assertEqual(hub._release_metadata(), self.cores)
            get.assert_called_once_with(release.API)
