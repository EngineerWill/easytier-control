#requires -Version 5.1
# Explicit standalone mode only. Keep raw EasyTier CLI switches intact.
$ErrorActionPreference = 'Stop'
Set-StrictMode -Version 2.0
$arguments = @($args)
if ($arguments.Count -gt 0 -and $arguments[0] -eq 'official') {
    $arguments = @($arguments | Select-Object -Skip 1)
}
$exitCode = 1
$work = $null
try {
    if (!$arguments.Count -or $arguments[0] -in '-?', '-h', '-Help', '--help') {
        Write-Host @'
EasyTier Windows 独立模式（与 EasyTierControl 双网服务分开）
  install.cmd official -Version stable [-InstallDir D:\EasyTier]   安装命令行并注册 PATH
  install.cmd official -C File -Config "D:\net\work.toml" -N WorkNet
  install.cmd official -C Remote -Server tcp://server:22020/user -N HomeNet
  install.cmd official -C CLI -N TestNet --ipv4 10.9.0.2 --network-name lab
  install.cmd official -U -N WorkNet      更新指定独立服务
  install.cmd official -X -N WorkNet      仅卸载指定独立服务，保留文件
  -Help/-H/-?  -Update/-U  -Uninstall/-X  -ServiceName/-N  -ConfigType/-C File|Remote|CLI
  -UseProxy/-UP [-Proxy/-P http://127.0.0.1:7890]
  -UseGitHubProxy/-UGHP [-GitHubProxy/-GHP https://ghfast.top/]
  -Version latest|stable|vX.Y.Z  -Offline  -Check  -NoPause
先填写安装选项，再附加原生 CLI 参数。-Check 仅校验输入与本地基线，不联网、不注册服务。
仅处理由此入口创建的独立服务。推荐使用 File，避免把敏感信息放在系统命令行。
'@
        exit 0
    }
    $principal=[Security.Principal.WindowsPrincipal]::new([Security.Principal.WindowsIdentity]::GetCurrent())
    if ($arguments -notcontains '-Check' -and !$principal.IsInRole([Security.Principal.WindowsBuiltInRole]::Administrator)) {
        # -File passes data directly, without parsing it as PowerShell expressions.
        $opts = @('-NoProfile','-ExecutionPolicy','Bypass','-File',('"'+$PSCommandPath+'"'))
        foreach ($value in $arguments) {
            if ($value -match '["\x00\r\n]') { throw '参数含不支持的引号或换行，请改用 File 配置。' }
            $opts += ('"' + ($value -replace '(\\+)$','$1$1') + '"')
        }
        $exe=Join-Path ([Environment]::SystemDirectory) 'WindowsPowerShell\v1.0\powershell.exe'
        $proc=Start-Process -FilePath $exe -ArgumentList $opts -WorkingDirectory (Get-Location).Path -Verb RunAs -PassThru -Wait
        if ($null -eq $proc.ExitCode) { throw '无法确认独立模式操作结果。' }
        exit $proc.ExitCode
    }
    $env:ProgramFiles=[Environment]::GetFolderPath('ProgramFiles')
    $env:SystemRoot=[Environment]::GetFolderPath('Windows')
    $archive=Join-Path $PSScriptRoot '..\..\python\python-3.14.11-embed-amd64.zip'
    if ((Get-FileHash -LiteralPath $archive -Algorithm SHA256).Hash -ne '52b9775fe08eb7344068fb2ea161482cd78fdccbbe921603271cd60aaaec5964') {
        throw '随附 Python 运行包校验失败。'
    }
    $work=Join-Path ([IO.Path]::GetTempPath()) ('et-standalone-'+[guid]::NewGuid().ToString('N'))
    Expand-Archive -LiteralPath $archive -DestinationPath $work
    & (Join-Path $work 'python.exe') -I -B -u -X utf8 (Join-Path $PSScriptRoot 'standalone.py') @arguments
    $exitCode=$LASTEXITCODE
    if ($arguments -notcontains '-Check' -and $arguments -notcontains '-NoPause' -and ![Console]::IsInputRedirected) {
        try { $null=Read-Host '按回车退出' } catch {}
    }
} catch {
    Write-Host $_.Exception.Message -ForegroundColor Red
} finally {
    if ($work -and (Test-Path -LiteralPath $work)) {
        $item=Get-Item -LiteralPath $work -Force
        if ($item.Parent.FullName -eq [IO.Path]::GetTempPath().TrimEnd('\') -and
            $item.Name -match '^et-standalone-[a-f0-9]{32}$' -and !($item.Attributes -band [IO.FileAttributes]::ReparsePoint)) {
            Remove-Item -LiteralPath $work -Recurse -Force
        }
    }
}
exit $exitCode
