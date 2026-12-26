"""Run the real launcher with a fake UAC boundary, never install a service."""

import ctypes
import json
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

    def powershell(self, script, *, code, **env):
        self.assertIn("powershell.exe", SHELLS)
        clean = {k: v for k, v in os.environ.items() if k.upper() != "PSMODULEPATH"}
        for shell in SHELLS:
            result = subprocess.run(
                [
                    shell,
                    "-NoProfile",
                    "-NonInteractive",
                    "-ExecutionPolicy",
                    "Bypass",
                    "-Command",
                    script,
                ],
                cwd=self.path,
                env=dict(clean, **env),
                capture_output=True,
                encoding="utf-8-sig",
                errors="replace",
                timeout=20,
            )
            self.assertEqual(result.returncode, code, shell + result.stdout + result.stderr)
            yield result.stdout

    def invoke(self, args, *, service=True, cancel=False, code=17):
        if ctypes.windll.shell32.IsUserAnAdmin():
            self.skipTest("requires a non-elevated parent")
        return self.powershell(
            MOCK + r"& .\install.ps1 " + args + "; exit $LASTEXITCODE",
            code=code,
            ET_TEST_SERVICE="yes" if service else "no",
            ET_TEST_CANCEL="yes" if cancel else "no",
        )

    def test_recheck_forwards_absolute_path_and_switches(self):
        config = self.path / "专属 [a] & b.conf"
        config.touch()
        for out in self.invoke("-Config '" + config.name + "' -Check -Offline -NoPause"):
            self.assertIn(f'-File "{self.path / "install.ps1"}" -Action client -Elevated', out)
            self.assertIn(f'-Config "{config}"', out)
            self.assertIn("-Offline -Check -NoPause", out)
            self.assertEqual(out.count("LAUNCH "), 1)

    def test_join_label_and_noninteractive_child(self):
        (self.path / "join.json").touch()
        for out in self.invoke("-DeviceName '仓库 1'"):
            self.assertIn('-DeviceName:"仓库 1" -NoPause', out)
            self.assertIn("-CallerSid S-1-", out)
            self.assertNotIn("-Config", out)

    def browser(self, *, admin=True, answer="", mode="missing"):
        # Load only function definitions. Never touch Program Files, certificates or a browser.
        script = (self.path / "install.ps1").read_text(encoding="utf-8-sig")
        defs, marker, _ = script.partition("\n$code=0\n")
        self.assertTrue(marker)
        (self.path / "definitions.ps1").write_text(defs, encoding="utf-8-sig")
        data = self.path / "data"
        (data / "admin").mkdir(parents=True, exist_ok=True)
        state = dict(role="client", admin=admin, network=dict(MGMT_IP="10.4.2.1", HTTPS_PORT=13999))
        (data / "settings.json").write_text(json.dumps(state), encoding="utf-8")
        for file in ("ca.crt", "management.p12", "password.txt"):
            (data / "admin" / file).write_text("test-only", encoding="ascii")
        return self.powershell(
            r"""
[Console]::OutputEncoding = [Text.Encoding]::UTF8
. .\definitions.ps1
$target=(Get-Location).Path
$Elevated=$true
$CallerSid=[Security.Principal.WindowsIdentity]::GetCurrent().User.Value
if ($env:ET_TEST_MODE -eq 'other') { $CallerSid='S-1-0-0' }
$script:ready=$env:ET_TEST_MODE -eq 'present'
function Test-AdminBrowserCredentials { return $script:ready }
function Read-Host { Write-Host 'PROMPT'; return $env:ET_TEST_ANSWER }
function Import-PfxCertificate { param($FilePath,$Password,$CertStoreLocation)
    Write-Host "PFX $CertStoreLocation" }
function Import-Certificate { param($FilePath,$CertStoreLocation)
    Write-Host "ROOT $CertStoreLocation"
    $script:ready=$env:ET_TEST_MODE -ne 'failed' }
function Start-Process { param($FilePath,$ArgumentList)
    Write-Host "BROWSER $ArgumentList" }
try {
    $consumed=Import-AdminCredentials -Offer
    Write-Host "CONSUMED $consumed"
} catch { Write-Host "SKIPPED $($_.Exception.Message)" }
""",
            code=0,
            ET_TEST_MODE=mode,
            ET_TEST_ANSWER=answer,
        )

    def test_admin_trust_and_custom_url(self):
        for out in self.browser(answer="TRUST"):
            self.assertIn("CA 文件 SHA-256", out)
            self.assertEqual(out.count("PROMPT"), 1)
            self.assertIn(r"PFX Cert:\CurrentUser\My", out)
            self.assertIn(r"ROOT Cert:\CurrentUser\Root", out)
            self.assertIn("BROWSER https://10.4.2.1:13999/", out)
            self.assertIn("CONSUMED True", out)

    def test_ordinary_already_installed_and_cross_account_do_not_prompt(self):
        for options, result in [
            ({"admin": False}, "CONSUMED False"),
            ({"mode": "present"}, "证书已就绪"),
            ({"mode": "other"}, "更换了 Windows 账号"),
        ]:
            for out in self.browser(answer="TRUST", **options):
                self.assertIn(result, out)
                self.assertNotRegex(out, "PROMPT|PFX |ROOT |BROWSER ")

    def test_skipping_is_allowed_and_failed_verification_never_opens_browser(self):
        for out in self.browser(answer="trust"):
            self.assertIn("CONSUMED True", out)
            self.assertNotRegex(out, "PFX |ROOT |BROWSER ")
        for out in self.browser(answer="TRUST", mode="failed"):
            self.assertIn("未能确认浏览器证书", out)
            self.assertNotIn("BROWSER ", out)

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

    def test_double_click_uses_windows_powershell_modules(self):
        (self.path / "install.ps1").write_text(
            r"""
param([switch]$Pause)
if (!$Pause -or $env:PSModulePath -match 'unrelated-modules') { exit 2 }
$null=Get-Command Get-FileHash,ConvertTo-SecureString,Expand-Archive -ErrorAction Stop
exit 0
""",
            encoding="utf-8-sig",
        )
        result = subprocess.run(
            ["cmd.exe", "/d", "/c", "install.cmd"],
            cwd=self.path,
            env=dict(os.environ, PSModulePath=str(self.path / "unrelated-modules")),
            input=b"\r\n",
            capture_output=True,
            timeout=15,
        )
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
