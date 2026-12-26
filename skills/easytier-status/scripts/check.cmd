@echo off
setlocal DisableDelayedExpansion
set "PSModulePath="
set "ET_DIAG=%ProgramFiles%\EasyTierControl\commands\windows_etctl.ps1"
if not exist "%ET_DIAG%" set "ET_DIAG=%~dp0..\..\..\deploy\windows_etctl.ps1"
if not exist "%ET_DIAG%" exit /b 2
set "PS_EXE=%SystemRoot%\System32\WindowsPowerShell\v1.0\powershell.exe"
if exist "%SystemRoot%\Sysnative\WindowsPowerShell\v1.0\powershell.exe" set "PS_EXE=%SystemRoot%\Sysnative\WindowsPowerShell\v1.0\powershell.exe"
"%PS_EXE%" -NoLogo -NoProfile -NonInteractive -ExecutionPolicy Bypass -File "%ET_DIAG%" doctor --json
exit /b %errorlevel%
