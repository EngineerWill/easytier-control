#requires -Version 5.1
[CmdletBinding()]
param(
    [ValidateSet('client','start','stop','restart','status','update','uninstall','certificate','register-cli')]
    [Parameter(Position=0)] [string]$Action='client',
    [string]$Config,
    [string]$DeviceName,
    [Alias('H')] [switch]$Help,
    [Alias('U')] [switch]$Update,
    [Alias('X')] [switch]$Uninstall,
    [string]$Version,
    [string]$InstallDir,
    [switch]$Check,
    [switch]$Offline,
    [switch]$Pause,
    [switch]$NoPause,
    [Parameter(DontShow)] [switch]$Elevated,
    [Parameter(DontShow)] [string]$CallerSid
)
$ErrorActionPreference='Stop'
Set-StrictMode -Version 2.0
$target = Join-Path ([Environment]::GetFolderPath('ProgramFiles')) 'EasyTierControl'
$resources=$PSScriptRoot
if (!(Test-Path -LiteralPath (Join-Path $resources 'deploy\setup.py') -PathType Leaf)) {
    $resources=Join-Path $PSScriptRoot 'payload'
}
$archive=Join-Path $resources 'vendor\python\python-3.14.11-embed-amd64.zip'
$hash='52b9775fe08eb7344068fb2ea161482cd78fdccbbe921603271cd60aaaec5964'
$ownerFile=Join-Path $target '.owner'
$pythonDir=Join-Path $target 'python'
if ($Help) {
    Write-Host @'
EasyTier Control · Windows x64
  install.cmd                           自动识别管理员包或普通成员包
  install.cmd -Check                    只检查，不安装
  install.cmd status                    查看本机状态
  install.cmd doctor [--json]           免提权检查本机双网状态
  install.cmd start / stop / restart    管理双网服务
  install.cmd update [-Offline]         更新（-U / -Update）
  install.cmd uninstall                 卸载并备份（-X / -Uninstall）
  install.cmd register-cli              注册或修复系统命令
  install.cmd certificate               核对 CA 并导入当前用户的管理员证书
  etctl                                 打开菜单，6 检查并升级，7 回退，8 卸载
  etctl check-update                    只查询本站已发布的控制程序和核心版本
  etctl doctor --json                   只读双网诊断
  install.cmd official -Help            独立模式，File / Remote / CLI / 服务名 / 代理
  install.ps1 -Version stable           独立安装原生程序，可加 -InstallDir
  -NoPause 关闭退出等待。不要将管理员包分享给其他人。
'@
    exit 0
}
if ($Update -or $Uninstall) {
    if (($Update -and $Uninstall) -or $PSBoundParameters.ContainsKey('Action')) {
        throw '请选择一种安装操作。'
    }
    $Action=if ($Update) {'update'} else {'uninstall'}
}
if ($PSBoundParameters.ContainsKey('Version') -or $PSBoundParameters.ContainsKey('InstallDir')) {
    if ($Action -ne 'client' -or $Config -or $DeviceName -or $PSBoundParameters.ContainsKey('Action')) {
        throw '独立程序参数不能用于双网服务。'
    }
    $options=@('-Version','stable')
    if ($Version) { $options[1]=$Version }
    if ($InstallDir) { $options+=@('-InstallDir',$InstallDir) }
    if ($Offline) { $options+='-Offline' }
    if ($Check) { $options+='-Check' }
    if ($NoPause) { $options+='-NoPause' }
    & (Join-Path $resources 'vendor\easytier\windows\official.ps1') @options
    exit $LASTEXITCODE
}
$interactive = [Environment]::UserInteractive -and ![Console]::IsInputRedirected -and
    ([Environment]::GetCommandLineArgs() -notcontains '-NonInteractive')

function Start-ControlAdmin {
    # RunAs joins ArgumentList with spaces. Use -File, never evaluate user input as code.
    $exe=Join-Path ([Environment]::SystemDirectory) 'WindowsPowerShell\v1.0\powershell.exe'
    $opts=@('-NoLogo','-NoProfile','-ExecutionPolicy','Bypass','-File',('"'+$PSCommandPath+'"'),'-Action',$Action,'-Elevated')
    $opts+=@('-CallerSid',[Security.Principal.WindowsIdentity]::GetCurrent().User.Value)
    if ($Action -eq 'client' -and !$autoJoin) {
        $path=(Get-Item -LiteralPath $Config -Force).FullName
        $opts+=@('-Config',('"'+$path+'"'))
    }
    if ($DeviceName) {
        # Match join.application's display-name normalization before quoting.
        $label=$DeviceName -replace '[^\w. -]','-'
        $opts+=('-DeviceName:"'+$label+'"')
    }
    if ($Offline) { $opts+='-Offline' }
    if ($Check) { $opts+='-Check' }
    if ($NoPause -or !$interactive) { $opts+='-NoPause' } else { $opts+='-Pause' }
    Write-Host '需要管理员权限，请在 Windows 授权窗口中确认。'
    try {
        $process=Start-Process -FilePath $exe -ArgumentList $opts -WorkingDirectory $PSScriptRoot -Verb RunAs -PassThru -Wait -ErrorAction Stop
    } catch {
        $reason=$_.Exception.GetBaseException()
        if ($reason -is [ComponentModel.Win32Exception] -and $reason.NativeErrorCode -eq 1223) {
            throw '已取消管理员授权，未执行操作。'
        }
        throw ('无法启动管理员窗口。'+$reason.Message)
    }
    if ($null -eq $process.ExitCode) { throw '无法读取管理员窗口的执行结果，请在管理员终端中重试。' }
    return $process.ExitCode
}

function Initialize-ControlHome {
    if (Test-Path -LiteralPath $target) {
        $dir=Get-Item -LiteralPath $target -Force
        if (($dir.Attributes -band [IO.FileAttributes]::ReparsePoint) -or !(Test-Path -LiteralPath $ownerFile -PathType Leaf) -or [IO.File]::ReadAllText($ownerFile) -cne 'et-control-1') {
            throw '同名安装目录不属于本项目。'
        }
        return
    }
    $null=New-Item -ItemType Directory -Path $target
    $acl=[Security.AccessControl.DirectorySecurity]::new()
    $acl.SetAccessRuleProtection($true,$false)
    foreach ($sid in 'S-1-5-18','S-1-5-32-544') {
        $who=[Security.Principal.SecurityIdentifier]::new($sid)
        $acl.AddAccessRule([Security.AccessControl.FileSystemAccessRule]::new($who,'FullControl','ContainerInherit, ObjectInherit','None','Allow'))
    }
    Set-Acl -LiteralPath $target -AclObject $acl
    [IO.File]::WriteAllText($ownerFile,'et-control-1',[Text.Encoding]::ASCII)
}

function Expand-ControlPython([string]$Path) {
    if ((Get-FileHash -LiteralPath $archive -Algorithm SHA256).Hash -ne $hash) {throw '随附 Python 运行包校验失败。'}
    if (Test-Path -LiteralPath $Path) {
        if ((Get-Item -LiteralPath $Path -Force).Attributes -band [IO.FileAttributes]::ReparsePoint) {throw 'Python 目录为链接，已停止。'}
        if (Test-Path -LiteralPath (Join-Path $Path 'python.exe') -PathType Leaf) {return}
    }
    Expand-Archive -LiteralPath $archive -DestinationPath $Path -Force
}

function Test-AdminBrowserCredentials($ca,$bundle,$pass) {
    $root=[Security.Cryptography.X509Certificates.X509Certificate2]::new($ca)
    try {
        if (!(Test-Path -LiteralPath "Cert:\CurrentUser\Root\$($root.Thumbprint)")) { return $false }
    } finally { $root.Dispose() }
    # Inspect the expected certificate without persisting another copy of its key.
    $leaf=[Security.Cryptography.X509Certificates.X509Certificate2]::new(
        $bundle,$pass,[Security.Cryptography.X509Certificates.X509KeyStorageFlags]::EphemeralKeySet)
    try {
        $cert=Get-Item -LiteralPath "Cert:\CurrentUser\My\$($leaf.Thumbprint)" -ErrorAction SilentlyContinue
        return ($null -ne $cert -and $cert.HasPrivateKey)
    } finally { $leaf.Dispose() }
}

function Import-AdminCredentials([switch]$Offer) {
    $state=Get-Content -LiteralPath (Join-Path $target 'data\settings.json') -Raw -Encoding UTF8 | ConvertFrom-Json
    if ($state.role -ne 'client' -or $state.admin -ne $true) {
        if ($Offer) { return $false }
        throw '本机没有管理员证书。'
    }
    $user=[Security.Principal.WindowsIdentity]::GetCurrent()
    if ($Elevated -and $user.User.Value -ne $CallerSid) {
        throw '提权时更换了 Windows 账号。请用浏览器所在的管理员账号运行 .\install.cmd certificate。'
    }
    $ip=[ipaddress]::Parse($state.network.MGMT_IP)
    $dashboard="https://$($ip):$([uint16]$state.network.HTTPS_PORT)/"
    $store=Join-Path $target 'data\admin'
    $ca=Join-Path $store 'ca.crt'
    $bundle=Join-Path $store 'management.p12'
    if (!(Test-Path -LiteralPath $bundle)) {throw '本机没有管理员证书。'}
    $fp=(Get-FileHash -LiteralPath $ca -Algorithm SHA256).Hash
    $pass=ConvertTo-SecureString -String ([IO.File]::ReadAllText((Join-Path $store 'password.txt')).Trim()) -AsPlainText -Force
    try {
        if (Test-AdminBrowserCredentials $ca $bundle $pass) {
            Write-Host "当前用户的网页证书已就绪。管理地址 $dashboard"
            return $false
        }
        Write-Host "网页管理可选。将为 $($user.Name) 信任本站私有 CA 并导入管理员证书。"
        Write-Host '请核对浏览器账号及服务器显示的 CA 文件 SHA-256。'
        Write-Host $fp
        if ($Offer) { Write-Host "确认后将打开 $dashboard 。直接回车可跳过，不影响组网。" }
        if ((Read-Host '摘要一致且信任本站时输入 TRUST') -cne 'TRUST') {
            if ($Offer) { return $true }
            throw '已取消导入。'
        }
        $null=Import-PfxCertificate -FilePath $bundle -Password $pass -CertStoreLocation Cert:\CurrentUser\My
        $null=Import-Certificate -FilePath $ca -CertStoreLocation Cert:\CurrentUser\Root
        if (!(Test-AdminBrowserCredentials $ca $bundle $pass)) { throw '未能确认浏览器证书，请检查当前用户的证书库。' }
    } finally { $pass.Dispose() }
    Write-Host "已导入当前用户证书库。如有需要请重开浏览器并访问 $dashboard"
    if ($Offer) {
        # Hand off to the desktop shell instead of starting a browser as administrator.
        Start-Process -FilePath (Join-Path ([Environment]::GetFolderPath('Windows')) 'explorer.exe') -ArgumentList $dashboard
        return $true
    }
}

$code=0
$temp=$null
$waitForEnter=$Pause -or ($Action -eq 'client' -and !$Check)
try {
    $autoJoin = (!$Config -and (Test-Path -LiteralPath (Join-Path $PSScriptRoot 'join.json') -PathType Leaf))
    if (!$Config) { $Config=Join-Path $PSScriptRoot 'client.conf' }
    if (![Environment]::Is64BitProcess -or $env:PROCESSOR_ARCHITECTURE -ne 'AMD64') {throw '请在 Windows x64 上使用 64 位 PowerShell。'}
    if ($Check -and $Action -ne 'client') {throw '-Check 仅用于客户端预检。'}
    if ($Action -eq 'client' -and $autoJoin -and (Test-Path -LiteralPath $Config)) {throw '通用包与专属 client.conf 混在同一目录。请解压到空目录，避免安装错误身份。'}
    if ($DeviceName -and (!$autoJoin -or $Action -ne 'client')) {throw '-DeviceName 仅适用于通用包客户端申请。'}
    if ($Action -eq 'client' -and !$autoJoin -and !(Test-Path -LiteralPath $Config -PathType Leaf)) {throw '请使用本站通用包，或准备管理员首台接入文件 client.conf。'}
    # Only an existing service needs protected state for the read-only route/port check.
    $principal=[Security.Principal.WindowsPrincipal]::new([Security.Principal.WindowsIdentity]::GetCurrent())
    if (!$principal.IsInRole([Security.Principal.WindowsBuiltInRole]::Administrator) -and
        (!$Check -or (Get-Service -Name EasyTierControl -ErrorAction SilentlyContinue))) {
        if ($Elevated) { throw '未取得管理员权限。请在管理员终端中运行 install.cmd。' }
        $code=Start-ControlAdmin
        if ($code -ne 0) { Write-Host "管理员窗口操作未完成，退出码 $code。" -ForegroundColor Red }
        elseif ($Check) { Write-Host '预检通过，未执行部署。' }
        $waitForEnter=$false
        exit $code
    }
    if ($Check) {
        $temp=Join-Path ([IO.Path]::GetTempPath()) ('etctl-check-'+[guid]::NewGuid().ToString('N'))
        $pythonDir=$temp
    } else {
        if ($Action -ne 'client' -and !(Test-Path -LiteralPath $ownerFile)) {throw '尚未安装 EasyTierControl。'}
        Initialize-ControlHome
    }
    if ($Action -eq 'certificate') { $null=Import-AdminCredentials }
    else {
        if ($Action -eq 'register-cli' -and (Test-Path -LiteralPath (Join-Path $resources 'UPDATE-LINK') -PathType Leaf)) {
            $runtime=Join-Path $pythonDir 'python.exe'
            if (!(Test-Path -LiteralPath $runtime -PathType Leaf) -or
                ((Get-Item -LiteralPath $pythonDir -Force).Attributes -band [IO.FileAttributes]::ReparsePoint) -or
                ((Get-Item -LiteralPath $runtime -Force).Attributes -band [IO.FileAttributes]::ReparsePoint)) {
                throw '现有客户端运行时不可用，请使用完整安装包更新。'
            }
        } else { Expand-ControlPython $pythonDir }
        $params=@('-I','-B','-u','-X','utf8',(Join-Path $resources 'deploy\setup.py'),$Action.ToLowerInvariant())
        if ($Action -eq 'client') {
            if (!$autoJoin) { $params+=@('--config',(Get-Item -LiteralPath $Config).FullName) }
            elseif ($DeviceName) { $params+=('--label='+$DeviceName) }
            if ($Check) { $params+='--check' }
        }
        if ($Offline) { $params+='--offline' }
        & (Join-Path $pythonDir 'python.exe') @params
        $code=$LASTEXITCODE
        if ($code -eq 0 -and $Action -eq 'client' -and !$Check -and !$autoJoin -and $interactive -and !$NoPause) {
            try {
                if (Import-AdminCredentials -Offer) { $waitForEnter=$false }
            } catch {
                Write-Warning "客户端已安装。网页设置未完成。$($_.Exception.Message)"
            }
        }
    }
} catch {
    Write-Host $_.Exception.Message -ForegroundColor Red
    $waitForEnter=$true
    $code=1
} finally {
    if ($temp -and (Test-Path -LiteralPath $temp)) {
        $dir=Get-Item -LiteralPath $temp -Force
        if ($dir.Parent.FullName -eq [IO.Path]::GetTempPath().TrimEnd('\') -and $dir.Name -match '^etctl-check-[a-f0-9]{32}$' -and !($dir.Attributes -band [IO.FileAttributes]::ReparsePoint)) {
            for ($i=0;$i -lt 12;$i++) {
                try { if(Test-Path -LiteralPath $dir.FullName){ Remove-Item -LiteralPath $dir.FullName -Recurse -Force }; break }
                catch { Start-Sleep -Milliseconds 400 }
            }
        }
    }
    if ($waitForEnter -and !$NoPause -and ![Console]::IsInputRedirected) {
        try { $null=Read-Host '按回车退出' } catch { } # NonInteractive hosts cannot prompt.
    }
}
exit $code
