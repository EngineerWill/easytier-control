"""Exercise the Windows console with fake peers, a fake SCM and no elevation."""

import json
import os
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SHELLS = [s for s in ("powershell.exe", "pwsh.exe") if shutil.which(s)]

CLI = r"""
using System;
public class MockCLI {
    public static int Main(string[] args) {
        if (args.Length == 5 && args[2] == "-o" && args[4] == "peer") {
            bool management = args[1] == "127.0.0.1:16788";
            var ip = management ? "10.1.0.2" : "10.2.0.1";
            if (!management && Environment.GetEnvironmentVariable("MOCK_OFFLINE") == "yes")
                return 5;
            if (!management && Environment.GetEnvironmentVariable("MOCK_OFFLINE") == "alone") {
                Console.WriteLine("[{\"cost\":\"Local\",\"ipv4\":\"10.2.0.1\"}]");
                return 0;
            }
            if (!management && Environment.GetEnvironmentVariable("MOCK_OFFLINE") == "pending") {
                Console.WriteLine("[{\"cost\":\"Local\"},{\"cost\":\"p2p\",\"ipv4\":\"0.0.0.0\"}]");
                return 0;
            }
            if (!management && Environment.GetEnvironmentVariable("MOCK_OFFLINE") == "cidr") {
                Console.WriteLine("[{\"cost\":\"Local\",\"cidr\":\"10.2.0.1/24\"},"
                    + "{\"cost\":\"p2p\",\"ipv4\":\"10.2.0.1\"},"
                    + "{\"cost\":\"p2p\",\"ipv4\":\"10.2.0.3\"},"
                    + "{\"cost\":\"p2p\",\"ipv4\":\"0.0.0.0\",\"cidr\":\"10.2.0.3/24\"}]");
                return 0;
            }
            Console.WriteLine("[{\"cost\":\"Local\",\"hostname\":\"not-for-report\",\"ipv4\":\""
                + ip + "\"},{\"cost\":\"p2p\",\"ipv4\":\""
                + (management ? "10.1.0.1" : "") + "\"}]");
            return 0;
        }
        Console.WriteLine(string.Join("|",args));
        if (Environment.GetEnvironmentVariable("MOCK_OFFLINE") == "success")
            return 0;
        if (Environment.GetEnvironmentVariable("MOCK_OFFLINE") == "hang")
            System.Threading.Thread.Sleep(30000);
        return 17;
    }
}
"""

SERVICE = r"""
[Console]::OutputEncoding=[Text.Encoding]::UTF8
function Get-Service { [pscustomobject]@{Status=$env:MOCK_STATUS} }
function Get-ItemProperty { [pscustomobject]@{ImagePath='other service'} }
function Start-Process { throw 'unexpected elevation' }
function Start-Service { throw 'unexpected service operation' }
function Stop-Service { throw 'unexpected service operation' }
function Restart-Service { throw 'unexpected service operation' }
"""


@unittest.skipUnless(os.name == "nt", "Windows shell")
class WindowsEtctl(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        temp = tempfile.TemporaryDirectory(prefix="etctl 新目录 ")
        cls.addClassCleanup(temp.cleanup)
        cls.path = Path(temp.name)
        (cls.path / "tools").mkdir()
        shutil.copyfile(ROOT / "deploy/windows_etctl.ps1", cls.path / "windows_etctl.ps1")
        cls.env = {k: v for k, v in os.environ.items() if k.upper() != "PSMODULEPATH"}
        subprocess.run(
            [
                "powershell.exe",
                "-NoProfile",
                "-NonInteractive",
                "-Command",
                "$ErrorActionPreference='Stop'; Add-Type -OutputType ConsoleApplication "
                "-OutputAssembly .\\tools\\easytier-cli.exe -TypeDefinition @'\n" + CLI + "\n'@",
            ],
            cwd=cls.path,
            env=cls.env,
            check=True,
            timeout=25,
        )

    def invoke(self, args, code=0, status="Running", offline="no", *, keys="", extra=""):
        for shell in SHELLS:
            proc = subprocess.run(
                [
                    shell,
                    "-NoProfile",
                    "-NonInteractive",
                    "-ExecutionPolicy",
                    "Bypass",
                    "-Command",
                    SERVICE + extra + r"& .\windows_etctl.ps1 " + args + "; exit $LASTEXITCODE",
                ],
                cwd=self.path,
                # A real keyboard never sends a UTF-8 BOM before the first menu selection.
                input=keys.encode("ascii"),
                capture_output=True,
                timeout=20,
                env=dict(self.env, MOCK_STATUS=status, MOCK_OFFLINE=offline),
            )
            output = proc.stdout.decode("utf-8-sig") + proc.stderr.decode("utf-8-sig")
            self.assertEqual(proc.returncode, code, output)
            yield output

    def test_default_menu_dispatches_both_queries_without_elevation(self):
        for out in self.invoke("", keys="invalid\n1\n2\n3\n0\n"):
            self.assertIn("请选择", out)
            self.assertIn("请输入菜单中的数字", out)
            self.assertEqual(out.count("-p|127.0.0.1:16789|peer"), 1)
            self.assertEqual(out.count("-p|127.0.0.1:16788|peer"), 1)
            self.assertNotIn("服务器管理台", out)
            self.assertIn("3  入网帮助", out)
            self.assertIn("sudo etctl tui", out)
            # The mock CLI exits with 17. The menu must remain available after failure.
            self.assertIn("节点查询失败", out)

    def test_menu_explains_peers_and_recovers_from_stalled_cli(self):
        for out in self.invoke("menu", keys="1\n2\n0\n", offline="success"):
            self.assertEqual(out.count("p2p 为直连"), 2)
            self.assertEqual(out.count("业务中继通常没有 IPv4"), 1)
            self.assertNotIn("节点查询失败", out)
        for out in self.invoke("menu", keys="1\n3\n0\n", offline="hang"):
            self.assertIn("超时", out)
            self.assertIn("sudo etctl tui", out)

    def test_menu_dispatches_maintenance_only_to_owned_service(self):
        for key in ("6", "7", "8"):
            for out in self.invoke("", 1, keys=key + "\n"):
                self.assertIn("同名服务", out)
                self.assertNotIn("unexpected elevation", out)
        for out in self.invoke("", keys="4\n5\nno\n0\n"):
            self.assertIn("Running", out)
            self.assertIn("RESTART", out)
            self.assertIn("已取消重启", out)

    def test_doctor_reports_missing_cli_before_rpc(self):
        for out in self.invoke("doctor --json", 1, extra="function Test-Path { $false }\n"):
            report = json.loads(out)
            self.assertFalse(report["ok"])
            self.assertEqual(len(report["issues"]), 1)
            self.assertIn("register-cli", report["issues"][0])
            self.assertNotIn("本机 RPC", out)
        for out in self.invoke("", keys="1\n3\n4\n0\n", extra="function Test-Path { $false }\n"):
            self.assertIn("register-cli", out)
            self.assertIn("sudo etctl tui", out)
            self.assertIn("Running", out)
            self.assertNotIn("127.0.0.1", out)
        for out in self.invoke("peer", 1, extra="function Test-Path { $false }\n"):
            self.assertIn("register-cli", out)

    def test_doctor_distinguishes_relay_from_other_clients(self):
        for out in self.invoke("doctor --json"):
            self.assertNotIn("not-for-report", out)
            data = json.loads(out)
            self.assertTrue(data["ok"])
            self.assertEqual(data["mgmt"]["ip"], "10.1.0.2")
            self.assertEqual(data["mgmt"]["ipv4_peers"], 1)
            self.assertEqual(data["biz"]["ip"], "10.2.0.1")
            self.assertEqual(data["biz"]["peers"], 1)
            self.assertEqual(data["biz"]["ipv4_peers"], 0)
            self.assertIn("中继", data["notes"][0])
        for out in self.invoke("doctor --json", offline="cidr"):
            data = json.loads(out)
            self.assertTrue(data["ok"])
            self.assertEqual(data["biz"]["ip"], "10.2.0.1")
            self.assertEqual(data["biz"]["peers"], 3)
            self.assertEqual(data["biz"]["ipv4_peers"], 1)
            self.assertEqual(data["notes"], [])

    def test_failed_rpc_and_stopped_service(self):
        for out in self.invoke("doctor --json", 1, offline="alone"):
            data = json.loads(out)
            self.assertEqual(data["biz"]["peers"], 0)
            self.assertIn("没有在线对端", data["issues"][0])
            self.assertIn("sudo etctl doctor", data["issues"][0])
        for out in self.invoke("doctor --json", 1, offline="pending"):
            data = json.loads(out)
            self.assertTrue(data["biz"]["reachable"])
            self.assertIsNone(data["biz"]["ip"])
            self.assertEqual(data["biz"]["ipv4_peers"], 0)
            self.assertIn("授权", data["issues"][0])
        for out in self.invoke("status --json", 1, offline="yes"):
            data = json.loads(out)
            self.assertTrue(data["mgmt"]["reachable"])
            self.assertFalse(data["biz"]["reachable"])
            self.assertFalse(data["ok"])
            self.assertIn("sudo etctl devices", data["notes"][0])
        for out in self.invoke("status --json", 1, status="Stopped"):
            data = json.loads(out)
            self.assertEqual(data["service"]["status"], "Stopped")
            self.assertFalse(data["mgmt"]["reachable"])

    def test_passthrough_and_exit_codes(self):
        for cmd, expected in [
            ("mgmt --no-trunc route", "-p|127.0.0.1:16788|--no-trunc|route"),
            ("biz node info", "-p|127.0.0.1:16789|node|info"),
            ("peer", "-p|127.0.0.1:16789|peer"),
        ]:
            for out in self.invoke(cmd, 17):
                self.assertIn(expected, out)

    def test_start_uses_only_the_registered_service_or_installed_helper(self):
        # The CI account may already be elevated. Both possible branches are mocked.
        service = r"""
$testRoot=Join-Path ([Environment]::GetFolderPath('ProgramFiles')) 'EasyTierControl'
function Get-ItemProperty {
    [pscustomobject]@{ImagePath='"'+$testRoot+'\python\python.exe" -I -B "'+$testRoot+'\app\agent.py" "'+$testRoot+'"'}
}
function Test-Path { $true }
function Start-Process {
    param($FilePath, $ArgumentList, $Verb, [switch]$PassThru, [switch]$Wait, $WorkingDirectory, $WindowStyle)
    if ($ArgumentList -notcontains ('"'+$testRoot+'\commands\windows_etctl.ps1"') -or
        $ArgumentList -notcontains 'start' -or $Verb -ne 'RunAs' -or
        $WindowStyle -ne 'Hidden' -or $WorkingDirectory -ne [Environment]::SystemDirectory) {
        throw 'wrong helper'
    }
    Write-Host 'mock-start'
    [pscustomobject]@{ExitCode=0}
}
function Start-Service {
    param($Name)
    if ($Name -ne 'EasyTierControl') { throw 'wrong service' }
    Write-Host 'mock-start'
}
"""
        for out in self.invoke("start", extra=service):
            self.assertEqual(out.count("mock-start"), 1)
            self.assertIn("Running", out)

    def test_foreign_service_and_unknown_arguments_are_rejected(self):
        for out in self.invoke("start", 1, extra="function Get-ItemProperty { $null }\n"):
            self.assertIn("未找到 EasyTierControl 服务", out)
        for out in self.invoke("start", 1):
            self.assertIn("同名服务", out)
        for out in self.invoke("stop OtherService", 1):
            self.assertIn("不接受其他参数", out)
        for action in ("update", "rollback", "uninstall", "check-update"):
            for out in self.invoke(action, 1):
                self.assertIn("同名服务", out)
        for out in self.invoke("uninstall --yes", 1):
            self.assertIn("不接受", out)
        for out in self.invoke("certificate", 2):
            self.assertIn(r".\install.cmd certificate", out)
