@echo off
setlocal DisableDelayedExpansion
rem Let Windows PowerShell resolve its own modules even when called from PowerShell 7.
set "PSModulePath="
set "ET_SETUP=%~dp0install.ps1"
set "PS_EXE=%SystemRoot%\System32\WindowsPowerShell\v1.0\powershell.exe"
if exist "%SystemRoot%\Sysnative\WindowsPowerShell\v1.0\powershell.exe" set "PS_EXE=%SystemRoot%\Sysnative\WindowsPowerShell\v1.0\powershell.exe"
if not exist "%ET_SETUP%" (
    echo Extract the whole package before running setup.
    pause
    exit /b 1
)
if not "%~1"=="" goto withArgs
rem Double-click launch. Keep even a script loading error visible.
"%PS_EXE%" -NoLogo -NoProfile -ExecutionPolicy Bypass -Command "try { & $env:ET_SETUP -Pause; exit $LASTEXITCODE } catch { Write-Host $_.Exception.Message; Read-Host 'Press Enter'; exit 1 }"
exit /b %errorlevel%
:withArgs
"%PS_EXE%" -NoLogo -NoProfile -ExecutionPolicy Bypass -File "%ET_SETUP%" %*
exit /b %errorlevel%
