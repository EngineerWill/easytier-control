#requires -Version 5.1
# The installed script runs from commands/ and needs no access to data/ or bin/.
$ErrorActionPreference='Stop'
Set-StrictMode -Version 2.0
$cli=Join-Path $PSScriptRoot 'tools\easytier-cli.exe'
if (!(Test-Path -LiteralPath $cli -PathType Leaf)) {
    # A fresh package can diagnose older installations before their PATH is refreshed.
    $cli=Join-Path ([Environment]::GetFolderPath('ProgramFiles')) 'EasyTierControl\commands\tools\easytier-cli.exe'
}
$ports=@{mgmt=16788; biz=16789}
$serviceName='EasyTierControl'
$repairHint='未找到命令工具。请在新版安装包目录运行 .\install.cmd register-cli，然后重新打开终端。'

function Show-ControlMenu {
    while ($true) {
        Write-Host "`nEasyTier Control · 本机管理"
        Write-Host '  1  业务网节点'
        Write-Host '  2  管理网节点'
        Write-Host '  3  入网帮助'
        Write-Host '  4  查看运行状态'
        Write-Host '  5  重启本机服务'
        Write-Host '  6  检查更新并升级（仅正式版）'
        Write-Host '  7  回退版本'
        Write-Host '  8  卸载本机服务并保留备份'
        Write-Host '  0  退出'
        Write-Host '请选择 › ' -NoNewline
        $choice=[Console]::ReadLine()
        if ($null -eq $choice -or $choice -in '0','q') { return }
        if ($choice -eq '3') {
            Write-Host '管理网负责接收配置，业务网用于设备互访。请先按 2 检查管理连接。'
            Write-Host '使用通用包时，把 8 位核对码交给管理员。获批后会自动加入业务网。'
            Write-Host '使用专属包时，管理员设备也需单独授权业务网。'
            Write-Host '服务器上运行 sudo etctl tui，按 1 审批申请，或按 3 选择专属设备并按 A 授权。'
            Write-Host '本机运行 etctl doctor 可检查双网连接。'
            continue
        }
        if ($choice -eq '4') { $null=Show-ControlStatus $true $false; continue }
        if ($choice -eq '5') {
            Write-Host '重启会短暂断开连接，输入 RESTART 确认 › ' -NoNewline
            if ([Console]::ReadLine() -ceq 'RESTART') { Invoke-ControlService 'restart' $false }
            else { Write-Host '已取消重启。' }
            continue
        }
        if ($choice -in '6','7','8') {
            $operation=@{'6'='update';'7'='rollback';'8'='uninstall'}[$choice]
            Invoke-ControlMaintenance $operation $false
            exit $LASTEXITCODE
        }
        if ($choice -eq '1') { $port=$ports.biz; Write-Host '业务网节点' }
        elseif ($choice -eq '2') { $port=$ports.mgmt; Write-Host '管理网节点' }
        else { Write-Host '请输入菜单中的数字。'; continue }
        if (!(Test-Path -LiteralPath $cli -PathType Leaf -ErrorAction SilentlyContinue)) {
            Write-Warning $repairHint
            continue
        }
        $result=Invoke-ControlPeerQuery $port
        if ($result -and $result.text) { Write-Host $result.text.TrimEnd() }
        if (!$result -or $result.exitCode -ne 0 -or !($result.text.Trim())) {
            Write-Warning '节点查询失败或超时。请按 4 查看服务状态，或运行 etctl doctor 检查双网连接。'
            continue
        }
        Write-Host 'Local 为本机，p2p 为直连，relay 为经中继转发。'
        if ($choice -eq '1') {
            Write-Host '业务中继通常没有 IPv4。地址为空的行不能作为业务 IP 使用。'
        }
    }
}

function Get-ControlIPv4($Row) {
    # A relay or a device waiting for approval may omit the field altogether.
    foreach ($key in 'ipv4','cidr') {
        if (!$Row.PSObject.Properties[$key]) { continue }
        $text=([string]$Row.$key).Split('/')[0]
        $ip=$null
        if ($text -match '^\d{1,3}(\.\d{1,3}){3}$' -and
            [ipaddress]::TryParse($text,[ref]$ip) -and !$ip.Equals([ipaddress]::Any)) {
            return $ip.IPAddressToString
        }
    }
    return $null
}

function Invoke-ControlPeerQuery([int]$Port, [switch]$Json) {
    # Limit the wait even if a local RPC endpoint accepts connections but never replies.
    $p=[Diagnostics.Process]::new()
    try {
        $p.StartInfo.FileName=$cli
        $command=if ($Json) { '-o json peer' } else { 'peer' }
        $p.StartInfo.Arguments="-p 127.0.0.1:$Port $command"
        $p.StartInfo.UseShellExecute=$false
        $p.StartInfo.RedirectStandardOutput=$true
        $p.StartInfo.RedirectStandardError=$true
        $p.StartInfo.StandardOutputEncoding=[Text.Encoding]::UTF8
        $p.StartInfo.CreateNoWindow=$true
        $null=$p.Start()
        $output=$p.StandardOutput.ReadToEndAsync()
        $null=$p.StandardError.ReadToEndAsync()
        if (!$p.WaitForExit(6000)) { $p.Kill(); return }
        return [pscustomobject]@{exitCode=$p.ExitCode; text=$output.Result}
    } catch { return } finally { $p.Dispose() }
}

function Get-ControlNetwork([int]$Port) {
    $result=Invoke-ControlPeerQuery $Port -Json
    if (!$result -or $result.exitCode -ne 0) { return }
    try {
        $rows=ConvertFrom-Json -InputObject $result.text
        $me=@($rows | Where-Object cost -eq 'Local')
        $others=@($rows | Where-Object cost -ne 'Local')
        if ($me.Count -ne 1) { return }
        $address=Get-ControlIPv4 $me[0]
        # Keep the original row count, but avoid double-counting a peer during a restart.
        $remote=[Collections.Generic.HashSet[string]]::new()
        foreach ($row in $others) {
            $ip=Get-ControlIPv4 $row
            if ($ip -and $ip -ne $address) { $null=$remote.Add($ip) }
        }
        $members=$remote.Count
        [pscustomobject]@{rpc="127.0.0.1:$Port"; reachable=$true; ip=$address; peers=$others.Count; ipv4_peers=$members}
    } catch { return }
}

function Show-ControlStatus([bool]$Doctor,[bool]$Json) {
    $service=Get-Service -Name $serviceName -ErrorAction SilentlyContinue
    $state=if ($service) { [string]$service.Status } else { 'NotInstalled' }
    $report=[ordered]@{
        schema=1; ok=$false; service=[ordered]@{name=$serviceName; status=$state}
        mgmt=$null; biz=$null; issues=@(); notes=@()
    }
    $cliReady=Test-Path -LiteralPath $cli -PathType Leaf -ErrorAction SilentlyContinue
    if (!$service) { $report.issues+='未找到 EasyTierControl 服务，请先运行安装包中的 install.cmd。' }
    elseif ($state -ne 'Running') { $report.issues+='启动服务请执行 etctl start。' }
    elseif (!$cliReady) { $report.issues+=$repairHint }
    if (!$Json) { Write-Host "$serviceName  $state" }
    foreach ($key in 'mgmt','biz') {
        $label=if ($key -eq 'mgmt') {'管理网'} else {'业务网'}
        $port=$ports[$key]
        $report[$key]=[ordered]@{rpc="127.0.0.1:$port"; reachable=$false; ip=$null; peers=0; ipv4_peers=0}
        if ($state -ne 'Running' -or !$cliReady) { continue }
        $net=Get-ControlNetwork $port
        if (!$net) {
            $report.issues+="$label  本机 RPC 127.0.0.1:$port 暂不可用。"
            if ($key -eq 'biz' -and $report.mgmt.reachable) {
                $report.notes+='管理网已响应。若业务网尚未接入，请在服务器运行 sudo etctl devices 核对当前授权。'
            }
            continue
        }
        $report[$key]=$net
        if (!$Json) {
            $addr=if ($net.ip) { $net.ip } else { '未分配' }
            Write-Host "$label  $addr  对端记录 $($net.peers) 条  不同的对端 IPv4 共 $($net.ipv4_peers) 个"
        }
        if (!$Doctor) { continue }
        if ($key -eq 'mgmt' -and (!$net.ip -or !$net.ipv4_peers)) {
            $report.issues+='未发现管理连接，请检查服务器地址、入站端口和设备认证。'
        } elseif ($key -eq 'biz' -and !$net.ip) {
            $report.issues+='尚无业务地址，请等待同步，或在服务器运行 sudo etctl devices 核对授权。'
        } elseif ($key -eq 'biz' -and !$net.peers) {
            $report.issues+='已有业务地址，但当前没有在线对端。请检查业务入口，并在控制服务器运行 sudo etctl doctor 核对密钥。'
        } elseif ($key -eq 'biz' -and !$net.ipv4_peers) {
            $report.notes+='暂未发现其他有业务 IP 的设备。无 IP 的中继不计入业务终端。'
        }
    }
    $report.ok=($report.issues.Count -eq 0)
    if ($Json) {
        [Console]::OutputEncoding=[Text.UTF8Encoding]::new($false)
        [Console]::WriteLine(($report | ConvertTo-Json -Depth 4 -Compress))
    } else {
        foreach ($line in ($report.issues+$report.notes)) { Write-Host $line }
    }
    return [int](!$report.ok)
}

function Get-ControlInstallRoot {
    $root=Join-Path ([Environment]::GetFolderPath('ProgramFiles')) 'EasyTierControl'
    $expected='"'+$root+'\python\python.exe" -I -B "'+$root+'\app\agent.py" "'+$root+'"'
    $key="HKLM:\SYSTEM\CurrentControlSet\Services\$serviceName"
    $service=Get-ItemProperty -LiteralPath $key -Name ImagePath -ErrorAction SilentlyContinue
    if (!$service) { throw '未找到 EasyTierControl 服务，请先检查是否已安装。' }
    if ($service.ImagePath -ne $expected) {
        throw '同名服务不属于本项目，已停止操作。'
    }
    return $root
}

function Start-ControlElevation([string]$Root, [string]$Action, [bool]$Child) {
    $principal=[Security.Principal.WindowsPrincipal]::new([Security.Principal.WindowsIdentity]::GetCurrent())
    if ($principal.IsInRole([Security.Principal.WindowsBuiltInRole]::Administrator)) { return }
    if ($Child) { throw '未取得管理员权限。' }
    $exe=Join-Path ([Environment]::SystemDirectory) 'WindowsPowerShell\v1.0\powershell.exe'
    # Elevate only the protected installed command, never a script from the caller's directory.
    $installed=Join-Path $Root 'commands\windows_etctl.ps1'
    if (!(Test-Path -LiteralPath $installed -PathType Leaf)) { throw $repairHint }
    $opts=@('-NoLogo','-NoProfile','-ExecutionPolicy','Bypass','-File',('"'+$installed+'"'),$Action,'--elevated')
    # Only interactive maintenance prompts need a visible child console.
    $style=if ($Action -in 'start','stop','restart') { 'Hidden' } else { 'Normal' }
    $process=Start-Process -FilePath $exe -ArgumentList $opts -Verb RunAs -Wait -PassThru -WindowStyle $style -WorkingDirectory ([Environment]::SystemDirectory)
    if ($null -eq $process.ExitCode) { throw '无法读取管理员窗口的结果。' }
    return $process.ExitCode
}

function Invoke-ControlMaintenance([string]$Action, [bool]$Child) {
    $root=Get-ControlInstallRoot
    $exitCode=Start-ControlElevation $root $Action $Child
    if ($null -ne $exitCode) { exit $exitCode }
    $python=Join-Path $root 'python\python.exe'
    $runner=Join-Path $root 'app\maintenance\deploy\setup.py'
    if (!(Test-Path -LiteralPath $runner -PathType Leaf)) { throw $repairHint }
    $operation=if ($Action -eq 'update') { 'online-update' } else { $Action }
    try {
        & $python -I -B -u -X utf8 $runner $operation
    } finally {
        if ($Child -and ![Console]::IsInputRedirected) { $null=Read-Host '按回车关闭管理员窗口' }
    }
}

function Invoke-ControlService([string]$Action, [bool]$Child) {
    $root=Get-ControlInstallRoot
    $exitCode=Start-ControlElevation $root $Action $Child
    if ($null -ne $exitCode) {
        if ($exitCode -ne 0) { throw '未完成操作，请在管理员终端重试。' }
    } else {
        switch ($Action) {
            'start'   { Start-Service -Name $serviceName }
            'stop'    { Stop-Service -Name $serviceName }
            'restart' { Restart-Service -Name $serviceName }
        }
    }
    if (!$Child) { Write-Host "$serviceName  $((Get-Service -Name $serviceName).Status)" }
}

try {
    $action=if ($args.Count) { ([string]$args[0]).ToLowerInvariant() } else {'menu'}
    $tail=@($args | Select-Object -Skip 1)
    switch ($action) {
        'menu' {
            if ($tail.Count) { throw '请直接运行 etctl。' }
            Show-ControlMenu
        }
        {$_ -in 'help','--help','-h','-?','/?'} {
            Write-Host @'
EasyTier Control · Windows
  etctl                              打开中文菜单，1 业务网节点，2 管理网节点，3 入网帮助
  etctl status / doctor              查看双网状态 / 排查连接，支持 --json
  etctl peer / route                 查看业务网节点 / 路由
  etctl mgmt peer                    查看管理网节点
  etctl biz -o json peer             原生 CLI 参数，mgmt 和 biz 均支持
  etctl start / stop / restart       管理 EasyTierControl 服务（需管理员权限）
  etctl version                      查看 CLI 版本
  etctl check-update                 只查询两个仓库的正式版
  etctl update                       检查更新，确认后升级
  etctl rollback / uninstall         回退版本 / 卸载并保留备份
  配置证书请在安装包中运行 install.cmd certificate
'@
        }
        {$_ -in 'status','doctor'} {
            if ($tail.Count -gt 1 -or ($tail.Count -and $tail[0] -ne '--json')) {
                throw '请使用 etctl status 或 etctl doctor，可添加 --json。'
            }
            exit (Show-ControlStatus ($action -eq 'doctor') ($tail.Count -eq 1))
        }
        {$_ -in 'start','stop','restart'} {
            $child=($tail.Count -eq 1 -and $tail[0] -eq '--elevated')
            if ($tail.Count -and !$child) { throw '服务命令不接受其他参数。' }
            Invoke-ControlService $action $child
        }
        {$_ -in 'mgmt','biz','peer','route'} {
            if (!(Test-Path -LiteralPath $cli -PathType Leaf)) { throw $repairHint }
            if ($action -in 'peer','route') { $tail+=@($action); $action='biz' }
            if (!$tail.Count) { $tail=@('peer') }
            & $cli -p "127.0.0.1:$($ports[$action])" @tail
            exit $LASTEXITCODE
        }
        {$_ -in 'version','-v','--version'} { & $cli --version; exit $LASTEXITCODE }
        {$_ -in 'check-update','update','rollback','uninstall'} {
            $child=($tail.Count -eq 1 -and $tail[0] -eq '--elevated')
            if ($tail.Count -and !$child) { throw '维护命令不接受额外参数。' }
            Invoke-ControlMaintenance $action $child
            exit $LASTEXITCODE
        }
        {$_ -in 'certificate','register-cli'} {
            Write-Host "请在安装包目录运行 .\install.cmd $action"
            exit 2
        }
        default { throw '未知命令，使用 etctl help 查看帮助。' }
    }
    exit 0
} catch {
    [Console]::Error.WriteLine($_.Exception.Message)
    exit 1
}
