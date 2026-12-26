#requires -Version 5.1
[CmdletBinding()]
param(
    [ValidateSet('client','start','stop','restart','status','update','uninstall','certificate','register-cli')]
    [Parameter(Position=0)] [string]$Action='client',
    [string]$Config,
    [string]$DeviceName,
    [switch]$Check,
    [switch]$Offline,
    [switch]$Pause,
    [switch]$NoPause,
    [Parameter(DontShow)] [switch]$Elevated
)
$ErrorActionPreference='Stop'
Set-StrictMode -Version 2.0
$target = Join-Path ([Environment]::GetFolderPath('ProgramFiles')) 'EasyTierControl'
$archive=Join-Path $PSScriptRoot 'vendor\python\python-3.14.11-embed-amd64.zip'
$hash='52b9775fe08eb7344068fb2ea161482cd78fdccbbe921603271cd60aaaec5964'
$ownerFile=Join-Path $target '.owner'
$pythonDir=Join-Path $target 'python'

function Start-ControlAdmin {
    # RunAs joins ArgumentList with spaces. Use -File, never evaluate user input as code.
    $exe=Join-Path ([Environment]::SystemDirectory) 'WindowsPowerShell\v1.0\powershell.exe'
    $opts=@('-NoLogo','-NoProfile','-ExecutionPolicy','Bypass','-File',('"'+$PSCommandPath+'"'),'-Action',$Action,'-Elevated')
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
    if ($NoPause) { $opts+='-NoPause' } else { $opts+='-Pause' }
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

function Import-AdminCredentials {
    $store=Join-Path $target 'data\admin'
    $ca=Join-Path $store 'ca.crt'
    $bundle=Join-Path $store 'management.p12'
    if (!(Test-Path -LiteralPath $bundle)) {throw '本机没有管理员证书。'}
    $fp=(Get-FileHash -LiteralPath $ca -Algorithm SHA256).Hash
    $account=[Security.Principal.WindowsIdentity]::GetCurrent().Name
    Write-Host "将为 Windows 用户 $account 导入私有 CA 和管理员证书。请确认这是浏览器登录账号，并核对服务器 ca.crt 文件 SHA-256。"
    Write-Host $fp
    if ((Read-Host '确认信任该 CA 后输入 TRUST') -cne 'TRUST') {throw '已取消导入。'}
    $pass=ConvertTo-SecureString -String ([IO.File]::ReadAllText((Join-Path $store 'password.txt')).Trim()) -AsPlainText -Force
    try {
        $null=Import-PfxCertificate -FilePath $bundle -Password $pass -CertStoreLocation Cert:\CurrentUser\My
        $null=Import-Certificate -FilePath $ca -CertStoreLocation Cert:\CurrentUser\Root
    } finally { $pass.Dispose() }
    Write-Host '已导入当前用户证书库。重开浏览器，访问安装完成时显示的管理地址。'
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
    if ($Action -eq 'certificate') { Import-AdminCredentials }
    else {
        Expand-ControlPython $pythonDir
        $params=@('-I','-B','-u','-X','utf8',(Join-Path $PSScriptRoot 'deploy\setup.py'),$Action.ToLowerInvariant())
        if ($Action -eq 'client') {
            if (!$autoJoin) { $params+=@('--config',(Get-Item -LiteralPath $Config).FullName) }
            elseif ($DeviceName) { $params+=('--label='+$DeviceName) }
            if ($Check) { $params+='--check' }
        }
        if ($Offline) { $params+='--offline' }
        & (Join-Path $pythonDir 'python.exe') @params
        $code=$LASTEXITCODE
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
