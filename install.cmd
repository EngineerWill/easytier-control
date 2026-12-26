@echo off
setlocal DisableDelayedExpansion
set "ET_SETUP=%~dp0install.ps1"
set "PS_EXE=%SystemRoot%\System32\WindowsPowerShell\v1.0\powershell.exe"
if exist "%SystemRoot%\Sysnative\WindowsPowerShell\v1.0\powershell.exe" set "PS_EXE=%SystemRoot%\Sysnative\WindowsPowerShell\v1.0\powershell.exe"
if not exist "%ET_SETUP%" (
    echo Extract the whole package before running setup.
    pause
    exit /b 1
)
if not exist "%~dp0client.conf" if not exist "%~dp0join.json" (
    echo Use the complete EasyTier-Join.zip or the administrator bootstrap file.
    pause
    exit /b 1
)
"%PS_EXE%" -NoLogo -NoProfile -Command "try { $opts = '-NoLogo -NoProfile -ExecutionPolicy Bypass -File ' + [char]34 + $env:ET_SETUP + [char]34 + ' -Action client -Pause'; $p = Start-Process -FilePath (Join-Path $PSHOME 'powershell.exe') -ArgumentList $opts -Verb RunAs -Wait -PassThru -ErrorAction Stop; exit $p.ExitCode } catch { Write-Host $_.Exception.Message; Read-Host 'Press Enter'; exit 1 }"
exit /b %errorlevel%
