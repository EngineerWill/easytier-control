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
if /i "%~1"=="doctor" goto doctor
if /i "%~1"=="official" goto official
if /i "%~1"=="-ConfigType" goto official
if /i "%~1"=="-C" goto official
if /i "%~1"=="-ServiceName" goto official
if /i "%~1"=="-N" goto official
if /i "%~1"=="-UseProxy" goto official
if /i "%~1"=="-UP" goto official
if /i "%~1"=="-UseGitHubProxy" goto official
if /i "%~1"=="-UGHP" goto official
if /i "%~1"=="-Proxy" goto official
if /i "%~1"=="-P" goto official
if /i "%~1"=="-GitHubProxy" goto official
if /i "%~1"=="-GHP" goto official
if /i "%~1"=="-?" goto help
if /i "%~1"=="--help" goto help
if /i "%~1"=="/?" goto help
"%PS_EXE%" -NoLogo -NoProfile -ExecutionPolicy Bypass -File "%ET_SETUP%" %*
exit /b %errorlevel%
:help
"%PS_EXE%" -NoLogo -NoProfile -ExecutionPolicy Bypass -File "%ET_SETUP%" -Help
exit /b %errorlevel%
:official
set "ET_OFFICIAL=%~dp0vendor\easytier\windows\official.ps1"
if not exist "%ET_OFFICIAL%" set "ET_OFFICIAL=%~dp0payload\vendor\easytier\windows\official.ps1"
"%PS_EXE%" -NoLogo -NoProfile -ExecutionPolicy Bypass -File "%ET_OFFICIAL%" %*
exit /b %errorlevel%
:doctor
set "ET_DIAG=%~dp0deploy\windows_etctl.ps1"
if not exist "%ET_DIAG%" set "ET_DIAG=%~dp0payload\deploy\windows_etctl.ps1"
"%PS_EXE%" -NoLogo -NoProfile -NonInteractive -ExecutionPolicy Bypass -File "%ET_DIAG%" %*
exit /b %errorlevel%
