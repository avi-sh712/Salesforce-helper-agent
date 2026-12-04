@echo off
setlocal
set "SF_AGENT_ROOT=%~dp0"
powershell -NoProfile -Command "$root = $env:SF_AGENT_ROOT.TrimEnd('\'); $listeners = @(Get-NetTCPConnection -LocalPort 7860 -State Listen -ErrorAction SilentlyContinue); if (-not $listeners) { Write-Host 'No app is running on port 7860.'; exit 0 }; foreach ($serverId in ($listeners.OwningProcess | Select-Object -Unique)) { $server = Get-CimInstance Win32_Process -Filter ('ProcessId = ' + $serverId); if (-not $server -or -not $server.CommandLine -or -not $server.CommandLine.Contains($root) -or $server.CommandLine -notmatch 'app\.py(?:[\s\x22]|$)') { Write-Error 'Port 7860 belongs to another process. It was not stopped.'; exit 1 }; Stop-Process -Id $serverId -ErrorAction Stop; Write-Host 'Salesforce AI Admin Agent stopped.' }"
exit /b %errorlevel%
