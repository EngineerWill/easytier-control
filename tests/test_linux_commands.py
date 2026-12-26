"""Install aliases only in a private scratch directory using fake executables."""

# ruff: noqa: E402
import os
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
        aliases = {"easytier-cli": self.cli, "easytier-core": self.core, "etctl": self.admin}
        self.assertEqual(set(files), set(aliases) | {"et-biz", "et-mgmt"})
        for name, target in aliases.items():
            self.assertEqual((self.directory / name).readlink(), target)
        for name, prefix in (
            ("easytier-cli", []),
            ("et-mgmt", ["-p", "127.0.0.1:16788"]),
            ("et-biz", ["-p", "127.0.0.1:16789"]),
        ):
            args = ["peer", "two words", "", "*", "$(not-evaluated)"]
            output = subprocess.check_output([self.directory / name, *args], text=True)
            self.assertEqual(output.splitlines(), prefix + args)
        self.assertEqual(stat.S_IMODE(self.home.stat().st_mode), 0o700)
        self.assertEqual(stat.S_IMODE((self.directory / "et-biz").stat().st_mode), 0o700)
        config.write(self.cli, "#!/bin/sh\necho upgraded\n", 0o700)
        self.sync()
        self.assertEqual(files, {p.name: p.lstat().st_ino for p in self.directory.iterdir()})
        output = subprocess.check_output([self.directory / "et-biz"], text=True)
        self.assertEqual(output.strip(), "upgraded")
        self.sync(remove=True)
        self.sync(remove=True)
        self.assertEqual(list(self.directory.iterdir()), [])
        self.assertTrue(self.cli.is_file())

    def test_client_and_old_server(self):
        self.sync("client")
        self.assertFalse(os.path.lexists(self.directory / "etctl"))
        self.assertEqual(len(list(self.directory.iterdir())), 4)
        self.sync("client", remove=True)
        self.admin.unlink()
        self.assertIn("etctl", " ".join(self.sync()))
        self.assertEqual(len(list(self.directory.iterdir())), 4)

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
