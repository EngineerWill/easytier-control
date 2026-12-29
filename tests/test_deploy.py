"""Installer contract tests. Never call a system service or bind an external address."""

# ruff: noqa: E402
import os
import socket
import sys
import tempfile
from contextlib import ExitStack
from pathlib import Path
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT / "deploy"), str(ROOT / "lab"), str(ROOT)]
import config
import platform_ops
import setup
from config import Problem


class DeployTests(TestCase):
    def setUp(self):
        stack = ExitStack()
        self.addCleanup(stack.close)
        self.folder = Path(
            stack.enter_context(tempfile.TemporaryDirectory(prefix="etctl-install-test-"))
        ).resolve()
        self.home = self.folder / "isolated"
        self.home.mkdir()
        self.pkg = SimpleNamespace(tag="v9.9.9", digest="0" * 64)
        self.server = (
            (ROOT / "server.conf.example")
            .read_text(encoding="utf-8")
            .replace("PUBLIC_HOST=\n", "PUBLIC_HOST=198.18.0.1\n")
        )
        stack.enter_context(patch.object(setup, "HOME", self.home))
        stack.enter_context(patch.object(platform_ops, "HOME", self.home))
        stack.enter_context(
            patch.object(
                platform_ops, "system", side_effect=AssertionError("real service forbidden")
            )
        )
        if not setup.WIN:
            stack.enter_context(patch.object(setup.firewall, "apply"))
        self.svc = False
        self.up = False

        def fake_register():
            if self.svc:
                raise AssertionError("duplicate")
            self.svc = True

        def remove():
            self.up = False
            self.svc = False

        def stopped():
            self.up = False

        stack.enter_context(
            patch.multiple(
                platform_ops,
                register=fake_register,
                unregister=remove,
                stop=stopped,
                owned_service=lambda: self.svc,
                running=lambda: self.up,
            )
        )

        def stage(pkg, archive, dest):
            dest.mkdir()
            config.write(dest / "version", pkg.tag)

        def init(data, role, settings):
            data.mkdir()
            config.write(data / "control.db", "source")

        stack.enter_context(
            patch.multiple(
                setup,
                verified_release=stage,
                initial_data=init,
                write_portal=lambda _: None,
                keep_baseline=lambda _: None,
            )
        )
        self.fail_start = False

        def start():
            if self.fail_start and (self.home / "bin" / "version").read_text() == self.pkg.tag:
                config.write(self.home / "data" / "control.db", "failed-new-schema")
                raise Problem("failed new version")
            self.up = True

        stack.enter_context(patch.object(setup, "start_service", start))

    def install(self, tag, existing=False):
        return setup.install_candidate(
            SimpleNamespace(tag=tag, digest=self.pkg.digest), None, "server", {}, existing
        )

    def parse(self, src):
        cfg = self.folder / "server.conf"
        config.write(cfg, src)
        return config.server(cfg)

    def test_preflight(self):
        v = self.parse(self.server)
        self.assertEqual(v["MGMT_IP"], "10.240.61.1")
        self.assertEqual(v["ADMIN_DEVICES"], ["admin-pc"])
        self.assertEqual(v["DEVICES"], [])
        self.assertNotIn(11010, [v[k] for k in config.PORT_KEYS])

    def test_core_version_identifies_full_numeric_tag_with_official_build_suffix(self):
        for version in ("2.7.2", "2.7.2-2d5d1c9e-20261223", "v2.7.2"):
            self.assertTrue(setup.core_version_matches("easytier-core " + version, "v2.7.2"))
        for output in ("", "easytier-core 12.7.2", "easytier-core 2.7.20", "other 2.7.2"):
            self.assertFalse(setup.core_version_matches(output, "v2.7.2"))

    def test_business_status_distinguishes_local_address_peer_and_relay(self):
        rows = [
            {"cost": "Local", "cidr": "10.240.62.2/24"},
            {"cost": "p2p", "ipv4": ""},
            {"cost": "p2p", "ipv4": "10.240.62.1/24"},
            {"cost": "relay", "ipv4": "0.0.0.0"},
            # The CLI may briefly retain old peer rows after a core restart.
            {"cost": "relay", "ipv4": "10.240.62.2"},
            {"cost": "p2p", "cidr": "10.240.62.1"},
        ]
        with patch.object(setup, "tool", return_value=rows), patch("builtins.print") as log:
            setup.show_business_status({"admin": True, "name": "admin-pc"})
        log.assert_called_once_with("本机业务 IP 10.240.62.2，其他有业务 IP 的设备 1 台。")

    def test_pending_administrator_gets_help_without_suggesting_approval_to_members(self):
        for admin in (False, True):
            for rows in ([{"cost": "Local"}], None, {"error": "unavailable"}):
                with (
                    self.subTest(admin=admin, rows=rows),
                    patch.object(setup, "tool", return_value=rows),
                    patch("builtins.print") as log,
                ):
                    setup.show_business_status({"admin": admin, "name": "desk"})
                    output = str(log.call_args_list)
                    self.assertIn("sudo etctl devices", output)
                    self.assertEqual("sudo etctl approve desk" in output, admin)

    def test_minimal_server_matches_full_template(self):
        short = "PUBLIC_HOST=198.18.0.1\n"
        self.assertEqual(self.parse(short), self.parse(self.server))
        overrides = self.parse(short + "ADMIN_DEVICES=desk,laptop\nOFFLINE=true\n")
        self.assertEqual(overrides["ADMIN_DEVICES"], ["desk", "laptop"])
        self.assertIs(overrides["OFFLINE"], True)
        self.assertEqual(self.parse(short)["ADMIN_DEVICES"], ["admin-pc"])
        self.assertEqual(set(config.SERVER_DEFAULTS) | {"PUBLIC_HOST"}, config.SERVER_FIELDS)

    def test_minimal_server_keeps_validation_and_client_is_strict(self):
        for bad in (
            "",
            "PUBLIC_HOST=",
            "PUBLIC_HOST=198.18.0.1\nADMIN_DEVICES=",
            "PUBLIC_HOST=198.18.0.1\nOFFLINE=true\nOFFLINE=false",
        ):
            with self.subTest(bad=bad), self.assertRaises(Problem):
                self.parse(bad)
        path = self.folder / "client.conf"
        path.write_text("SERVER_HOST=198.18.0.1\nDEVICE_NAME=alpha\n", encoding="utf-8")
        with self.assertRaisesRegex(Problem, "缺少字段"):
            config.client(path)
        path.write_bytes(b"\xff\x00")
        with self.assertRaisesRegex(Problem, "UTF-8"):
            config.server(path)

    def test_invalid_templates(self):
        for invalid in ["PUBLIC_HOST=bad", "FOO=0", "SECRET=ignored", "OFFLINE=true"]:
            with self.assertRaises(Problem):
                self.parse(self.server + "\n" + invalid)
        for old, new in [
            ("198.18.0.1", ""),
            ("12120", "11010"),
            ("12110", "12120"),
            ("12110", "12445"),
            ("12110", "19444"),
            ("10.240.62.0", "10.240.61.0"),
            ("admin-pc", "admin-pc,admin-pc"),
            ("admin-pc", "../../fake"),
            ("198.18.0.1", "127.0.0.1"),
        ]:
            with self.subTest(old=old, new=new), self.assertRaises(Problem):
                self.parse(self.server.replace(old, new))

    def test_ignore_unsafe_client(self):
        with self.assertRaises(Problem):
            config.client(ROOT / "client.conf.example")
        path = self.folder / "client.conf"
        config.write(
            path, "SERVER_HOST=198.18.0.1\nDEVICE_NAME=aa\nOFFLINE=false\nENROLLMENT_B64=???"
        )
        with self.assertRaises(Problem):
            config.client(path)

    def test_windows_file_busy_is_retried_without_deleting_old_state(self):
        path = self.home / "active.json"
        config.save(path, {"version": 1})
        actual = os.replace
        codes = [5, 32, 33]

        def locked(source, target):
            self.assertEqual(config.read(target), {"version": 1})
            if codes:
                err = PermissionError("busy")
                err.winerror = codes.pop()
                raise err
            actual(source, target)

        with (
            patch.object(config.os, "replace", side_effect=locked),
            patch.object(config.time, "sleep") as delay,
        ):
            config.save(path, {"version": 2})
        self.assertEqual(delay.call_count, 3)
        self.assertEqual(config.read(path), {"version": 2})

    def test_persistent_file_lock_or_non_windows_error_preserves_old_state(self):
        path = self.home / "active.json"
        config.save(path, {"version": 1})
        for code, attempts in [(5, 6), (112, 1), (None, 1)]:
            err = PermissionError("busy")
            if code is not None:
                err.winerror = code
            with (
                patch.object(config.os, "replace", side_effect=err) as replace,
                patch.object(config.time, "sleep"),
            ):
                with self.assertRaises(PermissionError):
                    config.save(path, {"version": 2})
                self.assertEqual(replace.call_count, attempts)
                self.assertEqual(config.read(path), {"version": 1})
                self.assertEqual(list(self.home.iterdir()), [path])

    def test_rejected_application_leaves_no_service_or_binaries(self):
        receipt = self.home / "pending.json"
        config.save(receipt, {"id": "keep"})
        signup = {"site": {}, "label": None}
        with patch.object(
            setup.join, "acquire", side_effect=setup.join.RegistrationError("expired")
        ):
            with self.assertRaises(setup.join.RegistrationError):
                setup.install_candidate(self.pkg, None, "client", None, False, signup)
        self.assertFalse(self.svc)
        self.assertEqual([], list((self.home / "backups").iterdir()))
        self.assertEqual({"id": "keep"}, config.read(receipt))

    def test_first_install_failure_undoes_registration(self):
        self.fail_start = True
        with self.assertRaises(Problem):
            self.install(self.pkg.tag)
        self.assertFalse(self.svc)
        self.assertFalse((self.home / "data").exists())
        self.install("v2.7.2")
        self.assertTrue(self.up)

    def test_upgrade_rollback_preserves_sqlite(self):
        self.install("v2.7.2")
        self.fail_start = True
        with self.assertRaises(Problem):
            self.install(self.pkg.tag, True)
        self.assertTrue(self.up)
        self.assertEqual((self.home / "data" / "control.db").read_text(), "source")
        self.assertEqual((self.home / "bin" / "version").read_text(), "v2.7.2")

    def test_stopped_service_is_restored_on_error(self):
        self.install("v2.7.2")
        self.up = False
        self.fail_start = True
        with self.assertRaises(Problem):
            self.install(self.pkg.tag, True)
        self.assertFalse(self.up)

    def test_copy_failure(self):
        self.install("v2.7.2")
        with patch.object(setup.shutil, "copytree", side_effect=OSError("out of space")):
            with self.assertRaises(OSError):
                self.install(self.pkg.tag, True)
        self.assertTrue(self.up)
        self.assertTrue((self.home / "bin" / "version").exists())

    def test_guarded_move_outside_home(self):
        bad = self.folder / "outside"
        bad.mkdir()
        with self.assertRaises(Problem):
            setup.guarded_move(bad, self.home / "outside")
        self.assertTrue(bad.exists())

    def test_staging_failure_never_leaves_uninstalled_programs_or_stops_existing_service(self):
        self.install("v2.7.2")
        backups = self.home / "backups"
        prior = set(backups.iterdir())
        with (
            patch.object(setup, "write_portal", side_effect=OSError("disk full")),
            patch.object(platform_ops, "stop") as stop,
            self.assertRaises(OSError),
        ):
            self.install("v2.9.0", True)
        stop.assert_not_called()
        self.assertTrue(self.up)
        self.assertEqual(set(backups.iterdir()), prior)

    def test_backup_location_failure_leaves_service_registered(self):
        self.install("v2.7.2")
        config.save(self.home / "data/settings.json", {"role": "server"})
        with (
            patch.object(Path, "mkdir", side_effect=OSError("disk full")),
            self.assertRaises(OSError),
        ):
            setup.manage(SimpleNamespace(action="uninstall", yes=True))
        self.assertTrue(self.svc and self.up)
        self.assertTrue((self.home / "data/control.db").is_file())

    def do_rollback(self, reply="ROLLBACK"):
        with (
            patch.object(setup, "check_upgrade"),
            patch.object(setup, "finish_install"),
            patch("builtins.input", return_value=reply),
        ):
            setup.rollback({"role": "server"})

    def test_rollback_keeps_current_identity_database_and_new_revocations(self):
        self.install("v2.7.2")
        self.install(self.pkg.tag, True)
        data = self.home / "data"
        config.write(data / "control.db", "current revocations")
        config.write(data / "lease.json", "current identity")
        self.do_rollback("")
        self.assertEqual(config.read(self.home / "version.json")["version"], self.pkg.tag)
        self.do_rollback()
        self.assertEqual((self.home / "bin/version").read_text(), "v2.7.2")
        self.assertTrue((self.home / "app/maintenance/deploy/setup.py").exists())
        self.assertTrue(self.up)
        self.assertEqual((data / "control.db").read_text(), "current revocations")
        self.assertEqual((data / "lease.json").read_text(), "current identity")
        self.assertNotIn("previous", config.read(self.home / "version.json"))

    def test_tampered_backup_does_not_stop_service(self):
        self.install("v2.7.2")
        self.install(self.pkg.tag, True)
        meta = config.read(self.home / "version.json")
        backup = self.home / "backups" / meta["previous"]["folder"]
        config.write(backup / "app/agent.py", "changed after upgrade")
        with (
            patch.object(platform_ops, "stop") as stop,
            self.assertRaisesRegex(Problem, "校验失败"),
        ):
            self.do_rollback()
        stop.assert_not_called()
        self.assertTrue(self.up)
        self.assertEqual(config.read(self.home / "version.json"), meta)

    def test_failed_manual_rollback_restores_newer_service(self):
        self.install(self.pkg.tag)
        self.install("v10.0.0", True)
        self.fail_start = True
        with self.assertRaises(Problem):
            self.do_rollback()
        self.assertEqual(config.read(self.home / "version.json")["version"], "v10.0.0")
        self.assertEqual((self.home / "data/control.db").read_text(), "source")
        self.assertTrue(self.up)

    def test_no_previous_uses_verified_offline_baseline_only(self):
        self.install(self.pkg.tag)
        with patch.object(
            setup.release, "request", side_effect=AssertionError("network forbidden")
        ):
            self.do_rollback()
        self.assertEqual(config.read(self.home / "version.json")["version"], "v2.7.2")
        with patch.object(platform_ops, "stop") as stop:
            self.do_rollback()
            stop.assert_not_called()

    def test_uninstall_needs_explicit_confirmation_and_preserves_private_backup(self):
        self.install("v2.7.2")
        args = SimpleNamespace(action="uninstall", yes=False)
        config.save(self.home / "data/settings.json", {"role": "server"})
        with patch("builtins.input", return_value="no"), self.assertRaisesRegex(Problem, "取消"):
            setup.manage(args)
        self.assertTrue(self.up)
        with patch("builtins.input", return_value="DELETE"), patch.object(setup, "sync_commands"):
            setup.manage(args)
        self.assertFalse(self.svc)
        backups = list((self.home / "backups").glob("uninstalled-*"))
        self.assertEqual(len(backups), 1)
        self.assertEqual((backups[0] / "data/control.db").read_text(), "source")

    def test_uninstall_archives_only_the_verified_join_package(self):
        self.install("v2.7.2")
        config.save(self.home / "data/settings.json", {"role": "server"})
        archive = self.home / "downloads/EasyTier-Join.zip"
        checksum = archive.with_suffix(".zip.sha256")
        config.write(archive, "site-specific intake grant")
        digest = setup.upgrade.digest(archive)
        config.save(self.home / "data/bootstrap.json", {"sha256": digest})
        config.write(checksum, f"{digest}  {archive.name}\n")
        other = archive.with_name("my-files.zip")
        config.write(other, "unrelated")
        with patch.object(setup, "sync_commands"):
            setup.manage(SimpleNamespace(action="uninstall", yes=True))
        (backup,) = (self.home / "backups").glob("uninstalled-*")
        for item in (archive, checksum):
            self.assertFalse(item.exists())
            self.assertTrue((backup / "downloads" / item.name).is_file())
        self.assertEqual(other.read_text(), "unrelated")

    def test_uninstall_keeps_foreign_file_and_warns(self):
        self.install("v2.7.2")
        config.save(self.home / "data/settings.json", {"role": "server"})
        archive = self.home / "downloads/EasyTier-Join.zip"
        config.write(archive, "foreign")
        config.save(self.home / "data/bootstrap.json", {"sha256": "f" * 64})
        with patch.object(setup, "sync_commands"), patch("builtins.print") as log:
            setup.manage(SimpleNamespace(action="uninstall", yes=True))
        self.assertIn(archive.name, str(log.call_args_list))
        self.assertEqual(archive.read_text(), "foreign")

    def test_firewall_cleanup_failure_still_preserves_a_complete_uninstall_backup(self):
        self.install("v2.7.2")
        config.save(self.home / "data/settings.json", {"role": "server"})
        with (
            patch.object(setup, "WIN", False),
            patch.object(setup, "firewall", create=True) as firewall,
            patch.object(setup, "sync_commands"),
            self.assertRaisesRegex(Problem, "备份已保存.*nftables"),
        ):
            firewall.apply.side_effect = Problem("foreign table")
            setup.manage(SimpleNamespace(action="uninstall", yes=True))
        self.assertFalse(self.svc)
        (backup,) = (self.home / "backups").glob("uninstalled-*")
        for item in ("app", "data", "bin", "version.json"):
            self.assertTrue((backup / item).exists())
        self.assertEqual((backup / "data/control.db").read_text(), "source")

    def test_local_update_rejects_older_controller_before_touching_service(self):
        self.install("v2.7.2")
        config.save(self.home / "data/settings.json", {"role": "client"})
        for filename in ("version.json", "app/maintenance/VERSION"):
            with self.subTest(filename=filename), patch.object(setup, "install") as install:
                meta = config.read(self.home / "version.json")
                meta["control"] = "v99.1.0" if filename == "version.json" else None
                config.save(self.home / "version.json", meta)
                if filename != "version.json":
                    config.write(self.home / filename, "v99.1.0")
                with self.assertRaisesRegex(Problem, "旧|低于"):
                    setup.manage(SimpleNamespace(action="update", offline=True))
                install.assert_not_called()
                self.assertTrue(self.up)

    def test_legacy_install_without_controller_version_can_update(self):
        self.install("v2.7.2")
        config.save(self.home / "data/settings.json", {"role": "client"})
        config.save(self.home / "version.json", {"role": "client", "version": "v2.7.2"})
        with patch.object(setup, "install") as installer:
            setup.manage(SimpleNamespace(action="update", offline=True))
        installer.assert_called_once_with("client", None, True, True)

    def test_upgrade_checks_new_listeners_before_stopping_the_server(self):
        self.install("v2.7.2")
        config.save(
            self.home / "data" / "settings.json",
            {"role": "server", "network": self.parse(self.server)},
        )
        with (
            patch.object(platform_ops, "check_ports", side_effect=Problem("busy")) as probe,
            patch.object(setup, "install") as installer,
        ):
            with self.assertRaisesRegex(Problem, "busy"):
                setup.manage(SimpleNamespace(action="update", offline=True))
            self.assertEqual(
                set(probe.call_args.args[0]),
                {
                    (p, t, "")
                    for p in (12445, 19444)
                    for t in (socket.SOCK_STREAM, socket.SOCK_DGRAM)
                },
            )
            self.assertTrue(self.up)
            installer.assert_not_called()
            config.write(self.home / "app" / "admission.py", "current version")
            setup.manage(SimpleNamespace(action="update", offline=True))
            installer.assert_called_once()

    def test_legacy_custom_port_conflict_stops_update_before_install(self):
        self.install("v2.7.2")
        cfg = self.parse(self.server)
        cfg["RENEW_PORT"] = 19444
        config.save(self.home / "data" / "settings.json", {"role": "server", "network": cfg})
        with patch.object(setup, "install") as installer:
            with self.assertRaisesRegex(Problem, "端口冲突"):
                setup.manage(SimpleNamespace(action="update", offline=True))
            installer.assert_not_called()
            self.assertTrue(self.up)

    def test_new_cli_arguments(self):
        self.assertIn(" -I -B ", platform_ops.command(self.home))
        self.assertIn("ExecStartPre=", platform_ops.unit_text(self.home))
