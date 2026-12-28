"""Test publishing into a disposable home using an in-memory machine PATH."""

# ruff: noqa: E402
import os
import sys
import tempfile
from contextlib import ExitStack
from pathlib import Path
from unittest import TestCase
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "deploy"))
import windows_commands as commands
from config import Problem


class WindowsCommandsTests(TestCase):
    def setUp(self):
        stack = ExitStack()
        self.addCleanup(stack.close)
        self.home = Path(stack.enter_context(tempfile.TemporaryDirectory())).resolve()
        self.bin = self.home / "bin"
        self.folder = self.home / "commands"
        self.bin.mkdir()
        for name in commands.TOOLS:
            (self.bin / name).write_bytes(name.encode())
        (self.bin / "not-published.exe").write_text("private")
        self.original = r"%SystemRoot%\System32;X:\Other Apps"
        self.path = self.original
        self.writes = 0

        def machine(replace=None):
            if replace:
                self.assertEqual(self.path, replace[0])
                self.path = replace[1]
                self.writes += 1
            return self.path

        stack.enter_context(patch.dict(os.environ, PATH=""))
        stack.enter_context(patch.object(commands, "_machine_path", machine))
        self.acl = stack.enter_context(patch.object(commands, "_allow_execution"))

    def test_new_core_without_capture_driver_retires_only_managed_copies(self):
        commands.sync(self.home)
        for name in ("WinDivert64.sys", "Packet.dll"):
            (self.bin / name).unlink()
        commands.sync(self.home)
        for name in ("WinDivert64.sys", "Packet.dll"):
            self.assertFalse((self.folder / "tools" / name).exists())
        self.assertTrue((self.folder / "tools/wintun.dll").exists())
        self.assertTrue((self.folder / "etctl.cmd").is_file())

    def test_install_update_repair_remove(self):
        commands.sync(self.home)
        self.acl.assert_called_once_with(self.folder)
        self.assertEqual(self.path, self.original + ";" + str(self.folder))
        self.assertEqual({p.name for p in (self.folder / "tools").iterdir()}, set(commands.TOOLS))
        for name, port in (("et-mgmt", "16788"), ("et-biz", "16789")):
            text = (self.folder / f"{name}.cmd").read_text()
            self.assertIn('"%~dp0tools\\easytier-cli.exe" -p 127.0.0.1:' + port + " %*", text)
        self.assertNotIn("-p ", (self.folder / "easytier-cli.cmd").read_text())
        self.assertTrue((self.folder / "easytier-core.cmd").exists())
        for name in ("easytier-web", "easytier-web-embed"):
            self.assertIn(name + ".exe", (self.folder / (name + ".cmd")).read_text())
        self.assertIn("windows_etctl.ps1", (self.folder / "etctl.cmd").read_text())
        self.assertTrue(
            (self.folder / "windows_etctl.ps1").read_bytes().startswith(b"\xef\xbb\xbf")
        )
        (self.bin / "easytier-cli.exe").write_bytes(b"upgrade")
        (self.folder / "et-biz.cmd").unlink()
        commands.sync(self.home)
        self.assertEqual((self.folder / "tools/easytier-cli.exe").read_bytes(), b"upgrade")
        self.assertTrue((self.folder / "et-biz.cmd").is_file())
        self.assertEqual(self.writes, 1)
        self.path += ";later"
        commands.sync(self.home, remove=True)
        self.assertEqual(self.path, self.original + ";later")
        self.assertFalse(self.folder.exists())
        commands.sync(self.home, remove=True)
        self.assertEqual(self.writes, 2)

    def test_missing_legacy_binary_does_not_break_registration(self):
        (self.bin / "easytier-web.exe").unlink()
        commands.sync(self.home)
        self.assertFalse((self.folder / "easytier-web.cmd").exists())
        self.assertTrue((self.folder / "etctl.cmd").exists())
        (self.bin / "easytier-web.exe").write_bytes(b"restored")
        commands.sync(self.home)
        self.assertTrue((self.folder / "easytier-web.cmd").exists())

    def test_preexisting_path_and_commands_preserved(self):
        other = self.home / "previous"
        other.mkdir()
        (other / "easytier-cli.exe").write_text("old")
        self.path = str(other) + ';"' + str(self.folder) + '"'
        commands.sync(self.home)
        self.assertFalse((self.folder / "easytier-cli.cmd").exists())
        self.assertTrue((self.folder / "et-mgmt.cmd").is_file())
        commands.sync(self.home, remove=True)
        self.assertEqual(self.writes, 0)
        self.assertEqual((other / "easytier-cli.exe").read_text(), "old")

    def test_unowned_directory_and_replacements(self):
        self.folder.mkdir()
        with self.assertRaises(Problem):
            commands.sync(self.home)
        self.folder.rmdir()
        commands.sync(self.home)
        replacement = self.folder / "et-biz.cmd"
        replacement.write_text("other")
        with self.assertRaises(Problem):
            commands.sync(self.home)
        commands.sync(self.home, remove=True)
        self.assertEqual(self.original, self.path)
        self.assertEqual(replacement.read_text(), "other")

    def test_path_write_failure_can_be_repaired(self):
        def unavailable(replace=None):
            if replace:
                raise PermissionError
            return self.path

        with (
            patch.object(commands, "_machine_path", unavailable),
            self.assertRaises(PermissionError),
        ):
            commands.sync(self.home)
        self.assertEqual(self.path, self.original)
        commands.sync(self.home)
        self.assertEqual(self.path, self.original + ";" + str(self.folder))
