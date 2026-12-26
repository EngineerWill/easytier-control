"""Run the real launcher with a fake UAC boundary, never install a service."""

import ctypes
import os
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SHELLS = [exe for exe in ("powershell.exe", "pwsh.exe") if shutil.which(exe)]

MOCK = r"""
[Console]::OutputEncoding = [Text.Encoding]::UTF8
function Get-Service { if ($env:ET_TEST_SERVICE -eq 'yes') { 'running' } }
function Start-Process {
    param($FilePath, [string[]]$ArgumentList, $Verb, $WorkingDirectory,
          [switch]$Wait, [switch]$PassThru, $ErrorAction)
    if ($Verb -ne 'RunAs' -or !$Wait -or !$PassThru) { throw 'Missing RunAs/Wait/PassThru' }
    Write-Host ('LAUNCH ' + ($ArgumentList -join ' '))
    if ($env:ET_TEST_CANCEL -eq 'yes') { throw [ComponentModel.Win32Exception]::new(1223) }
    [pscustomobject]@{ExitCode=17}
}
"""


@unittest.skipUnless(os.name == "nt", "Windows launcher")
class WindowsLauncher(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory(prefix="测试 & folder ")
        self.addCleanup(temp.cleanup)
        self.path = Path(temp.name).resolve()
        for file in ("install.cmd", "install.ps1"):
            shutil.copyfile(ROOT / file, self.path / file)

    def invoke(self, args, *, service=True, cancel=False, code=17):
        if ctypes.windll.shell32.IsUserAnAdmin():
            self.skipTest("requires a non-elevated parent")
        self.assertIn("powershell.exe", SHELLS)
        for shell in SHELLS:
            with self.subTest(shell=shell):
                result = subprocess.run(
                    [
                        shell,
                        "-NoProfile",
                        "-NonInteractive",
                        "-ExecutionPolicy",
                        "Bypass",
                        "-Command",
                        MOCK + r"& .\install.ps1 " + args + "; exit $LASTEXITCODE",
                    ],
                    cwd=self.path,
                    env=dict(
                        os.environ,
                        ET_TEST_SERVICE="yes" if service else "no",
                        ET_TEST_CANCEL="yes" if cancel else "no",
                    ),
                    capture_output=True,
                    encoding="utf-8-sig",
                    errors="replace",
                    timeout=20,
                )
                self.assertEqual(result.returncode, code, result.stdout + result.stderr)
                yield result.stdout

    def test_recheck_forwards_absolute_path_and_switches(self):
        config = self.path / "专属 [a] & b.conf"
        config.touch()
        for out in self.invoke("-Config '" + config.name + "' -Check -Offline -NoPause"):
            self.assertIn(f'-File "{self.path / "install.ps1"}" -Action client -Elevated', out)
            self.assertIn(f'-Config "{config}"', out)
            self.assertIn("-Offline -Check -NoPause", out)
            self.assertEqual(out.count("LAUNCH "), 1)

    def test_join_label_and_automatic_pause(self):
        (self.path / "join.json").touch()
        for out in self.invoke("-DeviceName '仓库 1'"):
            self.assertIn('-DeviceName:"仓库 1" -Pause', out)
            self.assertNotIn("-Config", out)

    def test_cancel_and_prevent_recursive_elevation(self):
        for out in self.invoke("status", cancel=True, code=1):
            self.assertIn("已取消管理员授权", out)
        for out in self.invoke("status -Elevated", code=1):
            self.assertNotIn("LAUNCH ", out)
            self.assertIn("未取得管理员权限", out)

    def test_no_uac_for_first_preflight_or_bad_config(self):
        # No embedded Python in this temporary package. Stop before extracting anything.
        (self.path / "client.conf").touch()
        for out in self.invoke("-Check", service=False, code=1):
            self.assertNotIn("LAUNCH ", out)
        (self.path / "join.json").touch()
        for out in self.invoke("-Check", code=1):
            self.assertIn("混在同一目录", out)
            self.assertNotIn("LAUNCH ", out)

    def test_cmd_without_configuration_validates_action(self):
        result = subprocess.run(
            ["cmd.exe", "/d", "/c", "install.cmd status -Check -NoPause"],
            cwd=self.path,
            capture_output=True,
            timeout=15,
        )
        self.assertEqual(result.returncode, 1)
        self.assertIn(b"-Check ", result.stdout)
