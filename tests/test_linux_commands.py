"""Install aliases only in a private scratch directory using fake executables."""

# ruff: noqa: E402
import os
import shlex
import shutil
import stat
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "deploy"))
import config
import linux_commands


@unittest.skipUnless(sys.platform.startswith("linux"), "Ubuntu command registration")
class LinuxCommandTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory(prefix="et-commands-")
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        self.home = self.root / "control 'test'"
        self.home.mkdir(mode=0o700)
        self.directory = self.root / "local-bin"
        self.system = self.root / "system-bin"
        self.system.mkdir(mode=0o700)
        self.cli = self.home / "bin/easytier-cli"
        self.core = self.home / "bin/easytier-core"
        self.admin = self.home / "app/etctl.py"
        for path in (self.cli, self.core, self.admin):
            config.write(path, "#!/bin/sh\nprintf '%s\\n' \"$@\"\n", 0o700)

    def sync(self, role="server", remove=False):
        return linux_commands.sync(
            self.home,
            role,
            remove=remove,
            directory=self.directory,
            search=[self.directory, self.system],
        )

    def test_server_arguments_and_idempotent_upgrade(self):
        self.sync()
        files = {p.name: p.lstat().st_ino for p in self.directory.iterdir()}
        self.assertEqual(
            set(files), {"easytier-cli", "easytier-core", "etctl", "et-biz", "et-mgmt"}
        )
        for name in files:
            path = self.directory / name
            self.assertFalse(path.is_symlink())
            self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o755)
        for name, prefix in (
            ("easytier-cli", []),
            ("easytier-core", []),
            ("et-mgmt", ["-p", "127.0.0.1:16788"]),
            ("et-biz", ["-p", "127.0.0.1:16789"]),
        ):
            args = ["peer", "two words", "", "*", "$(not-evaluated)"]
            output = subprocess.check_output([self.directory / name, *args], text=True)
            self.assertEqual(output.splitlines(), prefix + args)
        self.assertEqual(stat.S_IMODE(self.home.stat().st_mode), 0o700)
        for target in (self.cli, self.core, self.admin):
            self.assertEqual(stat.S_IMODE(target.stat().st_mode), 0o700)
        config.write(self.cli, "#!/bin/sh\necho upgraded\n", 0o700)
        self.sync()
        self.assertEqual(files, {p.name: p.lstat().st_ino for p in self.directory.iterdir()})
        output = subprocess.check_output([self.directory / "et-biz"], text=True)
        self.assertEqual(output.strip(), "upgraded")
        self.sync(remove=True)
        self.sync(remove=True)
        self.assertEqual(list(self.directory.iterdir()), [])
        self.assertTrue(self.cli.is_file())

    def test_maintenance_only_dispatches_supported_actions(self):
        self.sync("client")
        runner = self.home / "app/maintenance/deploy/setup.py"
        config.write(runner, "import sys\nprint('MAINT', *sys.argv[1:])\n")
        ctl = self.directory / "etctl"
        help_text = subprocess.check_output([ctl, "--help"], text=True)
        self.assertIn("sudo etctl start", help_text)
        self.assertIn("sudo etctl stop", help_text)
        for command, action in (
            ("status", "status"),
            ("start", "start"),
            ("stop", "stop"),
            ("restart", "restart"),
            ("check-update", "check-update"),
            ("update", "online-update"),
            ("rollback", "rollback"),
            ("uninstall", "uninstall"),
        ):
            result = subprocess.run([ctl, command], check=True, capture_output=True, text=True)
            self.assertEqual(result.stdout.strip(), "MAINT " + action)
        for command in ("start", "stop", "restart", "update", "rollback", "uninstall"):
            self.assertEqual(
                subprocess.run([ctl, command, "--yes"], capture_output=True).returncode, 2
            )
        if shutil.which("script"):
            for digit, action in [("6", "online-update"), ("7", "rollback"), ("8", "uninstall")]:
                result = subprocess.run(
                    ["script", "-qec", shlex.quote(str(ctl)), "/dev/null"],
                    input="4\n5\nno\n" + digit + "\n",
                    capture_output=True,
                    text=True,
                    timeout=10,
                    check=True,
                )
                self.assertIn("MAINT status", result.stdout)
                self.assertNotIn("MAINT restart", result.stdout)
                self.assertIn("已取消重启", result.stdout)
                self.assertIn("MAINT " + action, result.stdout)

    def test_server_operations_use_protected_runner_and_preserve_arguments(self):
        runner = self.home / "app/maintenance/deploy/setup.py"
        config.write(runner, "import sys\nprint(*sys.argv[1:], sep='\\n')\n")
        ctl = self.directory / "etctl"
        operations = (
            ["doctor"],
            ["doctor", "--json"],
            ["repair-biz-key"],
            ["issue", "desk", "--admin"],
            ["approve", "desk", "--ip", "10.240.62.9"],
            ["withdraw", "desk"],
            ["revoke", "desk"],
            ["sync-admin"],
        )
        for role in ("client", "server"):
            self.sync(role)
            help_text = subprocess.check_output([ctl, "--help"], text=True)
            for args in operations:
                with self.subTest(role=role, operation=args[0]):
                    result = subprocess.run([ctl, *args], capture_output=True, text=True)
                    self.assertEqual("sudo etctl " + args[0] in help_text, role == "server")
                    if role == "server":
                        self.assertEqual(result.returncode, 0, result.stderr)
                        self.assertEqual(result.stdout.splitlines(), args)
                    else:
                        self.assertEqual(result.returncode, 2)
                        self.assertEqual(result.stdout, "")

    def test_client_and_old_server(self):
        self.sync("client")
        ctl = self.directory / "etctl"
        self.assertTrue(ctl.is_file())
        self.assertNotIn(str(self.admin), ctl.read_text())
        self.assertEqual(len(list(self.directory.iterdir())), 5)
        self.assertEqual(subprocess.run([ctl, "queue"], capture_output=True).returncode, 2)
        for args, port in [
            (["peer"], "16789"),
            (["biz"], "16789"),
            (["mgmt", "peer"], "16788"),
            (["mgmt"], "16788"),
        ]:
            out = subprocess.check_output([ctl, *args], text=True)
            self.assertEqual(out.splitlines(), ["-p", "127.0.0.1:" + port, "peer"])
        self.sync("client", remove=True)
        self.admin.unlink()
        self.assertIn("etctl", " ".join(self.sync()))
        self.assertTrue(ctl.exists())
        self.assertEqual(subprocess.run([ctl, "tui"], capture_output=True).returncode, 2)

    def test_missing_cli_keeps_installed_maintenance_available(self):
        self.sync("client")
        runner = self.home / "app/maintenance/deploy/setup.py"
        config.write(runner, "import sys\nprint('MAINT', *sys.argv[1:])\n")
        self.cli.unlink()
        ctl = self.directory / "etctl"
        for query in ("peer", "mgmt"):
            result = subprocess.run([ctl, query], text=True, capture_output=True)
            self.assertEqual(result.returncode, 126)
            self.assertIn("sudo etctl status", result.stderr)
            self.assertFalse(result.stdout)
        self.assertEqual(subprocess.check_output([ctl, "status"], text=True), "MAINT status\n")

    def test_migrate_legacy_root_only_commands_and_links(self):
        self.directory.mkdir(mode=0o755)
        entries = {}
        for name, path in (
            ("easytier-cli", self.cli),
            ("easytier-core", self.core),
            ("etctl", self.admin),
        ):
            (self.directory / name).symlink_to(path)
        for name, port in (("et-mgmt", 16788), ("et-biz", 16789)):
            cmd = shlex.join([str(self.cli), "-p", f"127.0.0.1:{port}"])
            config.write(
                self.directory / name, f'#!/bin/sh\n# EasyTier Control\nexec {cmd} "$@"\n', 0o700
            )
        for path in self.directory.iterdir():
            st = path.lstat()
            entries[path.name] = [str(path), st.st_dev, st.st_ino, st.st_ctime_ns]
        config.save(
            self.home / "linux-commands.json", {"owner": config.VERSION, "entries": entries}
        )
        # Do not reclaim a replacement during migration or cleanup.
        config.write(self.directory / "et-biz", "replaced by operator", 0o700)
        self.sync()
        for name in ("et-mgmt", "etctl", "easytier-cli", "easytier-core"):
            launcher = self.directory / name
            self.assertFalse(launcher.is_symlink())
            self.assertEqual(stat.S_IMODE(launcher.stat().st_mode), 0o755)
        self.assertEqual(stat.S_IMODE(self.home.stat().st_mode), 0o700)
        self.assertEqual(stat.S_IMODE(self.cli.stat().st_mode), 0o700)
        out = subprocess.check_output([self.directory / "etctl", "queue", "--json"], text=True)
        self.assertEqual(out.splitlines(), ["queue", "--json"])
        self.sync(remove=True)
        self.assertEqual([p.name for p in self.directory.iterdir()], ["et-biz"])
        self.assertEqual((self.directory / "et-biz").read_text(), "replaced by operator")

    @unittest.skipUnless(shutil.which("script"), "requires a pseudo-terminal")
    def test_interactive_menu_both_roles_and_server_handoff(self):
        runner = self.home / "app/maintenance/deploy/setup.py"
        config.write(runner, "import sys\nprint('MAINT', *sys.argv[1:])\n")
        for role in ("client", "server"):
            self.sync(role)
            command = shlex.quote(str(self.directory / "etctl"))
            process = subprocess.run(
                ["script", "-qec", command + (" menu" if role == "client" else ""), "/dev/null"],
                input="invalid\n1\n2\n3\n9\n0\n",
                capture_output=True,
                text=True,
                timeout=10,
                check=True,
            )
            out = process.stdout
            self.assertIn("请输入菜单中的数字", out)
            self.assertIn("127.0.0.1:16789\npeer", out)
            self.assertIn("127.0.0.1:16788\npeer", out)
            self.assertEqual(out.count("p2p 为直连"), 2)
            self.assertEqual(out.count("业务中继通常没有 IPv4"), 1)
            self.assertEqual("3  服务器管理台" in out, role == "server")
            self.assertEqual(any(s.endswith("tui") for s in out.splitlines()), role == "server")
            self.assertEqual("3  入网帮助" in out, role == "client")
            self.assertEqual("sudo etctl tui" in out, role == "client")
            self.assertEqual("9  业务网检查与密钥修复" in out, role == "server")
            self.assertEqual("MAINT repair-biz-key" in out, role == "server")
            bypass = subprocess.run(
                [self.directory / "etctl", "repair-biz-key", "--yes"], capture_output=True
            )
            self.assertEqual(bypass.returncode, 2)
            self.assertNotIn(b"MAINT", bypass.stdout)

    @unittest.skipUnless(shutil.which("script"), "requires a pseudo-terminal")
    def test_query_timeout_returns_to_menu(self):
        self.sync("client")
        config.write(self.cli, "#!/bin/sh\nexec /usr/bin/sleep 30\n", 0o700)
        process = subprocess.run(
            ["script", "-qec", shlex.quote(str(self.directory / "etctl")), "/dev/null"],
            input="1\n3\n0\n",
            capture_output=True,
            text=True,
            timeout=12,
            check=True,
        )
        self.assertIn("超时", process.stdout)
        self.assertIn("sudo etctl tui", process.stdout)

    @unittest.skipUnless(
        Path("/usr/share/bash-completion/completions/sudo").is_file(), "requires bash-completion"
    )
    def test_sudo_tab_in_bash_without_executing_sudo(self):
        mask = os.umask(0o077)
        try:
            self.sync("client")
        finally:
            os.umask(mask)
        self.assertEqual(stat.S_IMODE(self.directory.stat().st_mode), 0o755)
        rc = self.root / "rc"
        rc.write_text(r"""
source /usr/share/bash-completion/bash_completion
set -o emacs
finish() { printf 'COMPLETION=<%s>\n' "$READLINE_LINE"; exit; }
bind -x '"\C-x\C-y":finish'
""")
        env = dict(
            HOME=str(self.root),
            TERM="dumb",
            PATH=f"{self.directory}:/usr/bin:/bin",
            HISTFILE="/dev/null",
            INPUTRC="/dev/null",
        )
        for prefix, name in (("et-mg", "et-mgmt"), ("et-b", "et-biz"), ("etct", "etctl")):
            result = subprocess.run(
                ["bash", "--noprofile", "--rcfile", str(rc), "-i"],
                input="sudo " + prefix + "\t\x18\x19",
                capture_output=True,
                text=True,
                env=env,
                cwd=self.root,
                timeout=8,
            )
            self.assertIn("COMPLETION=<sudo " + name + " >", result.stdout)

    def test_external_commands_and_identical_preexisting_link_are_not_claimed(self):
        self.directory.mkdir(mode=0o700)
        foreign = self.system / "easytier-cli"
        config.write(foreign, "#!/bin/sh\nexit 0\n", 0o700)
        (self.system / "et-biz").symlink_to(self.root / "missing")
        (self.directory / "easytier-core").symlink_to(self.core)
        (self.directory / "et-mgmt").symlink_to(self.root / "absent")
        (self.directory / "etctl").write_text("unrelated")
        self.sync()
        self.sync(remove=True)
        self.assertFalse(os.path.lexists(self.directory / "easytier-cli"))
        self.assertFalse(os.path.lexists(self.directory / "et-biz"))
        self.assertEqual((self.directory / "easytier-core").readlink(), self.core)
        self.assertEqual((self.directory / "et-mgmt").readlink(), self.root / "absent")
        self.assertEqual((self.directory / "etctl").read_text(), "unrelated")
        self.assertTrue(foreign.exists())

    def test_replaced_or_edited_aliases_survive_uninstall(self):
        self.sync()
        replacement = self.directory / "new"
        replacement.symlink_to(self.cli)
        replacement.replace(self.directory / "easytier-cli")
        wrapper = self.directory / "et-mgmt"
        wrapper.write_text("replaced")
        self.sync(remove=True)
        self.assertEqual(wrapper.read_text(), "replaced")
        self.assertEqual((self.directory / "easytier-cli").readlink(), self.cli)
        self.assertEqual(len(list(self.directory.iterdir())), 2)

    def test_later_official_install_takes_precedence(self):
        self.sync()
        official = self.system / "easytier-cli"
        config.write(official, "other installation", 0o700)
        self.sync()
        self.assertFalse(os.path.lexists(self.directory / "easytier-cli"))
        self.sync(remove=True)
        self.assertEqual(official.read_text(), "other installation")

    def test_untrusted_directory_and_damaged_ownership_record(self):
        self.directory.symlink_to(self.system, target_is_directory=True)
        self.assertTrue(self.sync())
        self.assertEqual(list(self.system.iterdir()), [])
        self.directory.unlink()
        self.directory.mkdir(mode=0o700)
        self.directory.chmod(0o777)
        self.assertTrue(self.sync())
        self.assertEqual(list(self.directory.iterdir()), [])
        self.directory.chmod(0o700)
        self.sync()
        (self.home / "linux-commands.json").write_text("invalid")
        self.assertTrue(self.sync(remove=True))
        self.assertEqual(len(list(self.directory.iterdir())), 5)
