<#
.SYNOPSIS
  Stops and removes the TelegramAIBridge Scheduled Task.
#>
$ErrorActionPreference = 'Stop'
$taskName = 'TelegramAIBridge'

if (-not (Get-ScheduledTask -TaskName $taskName -ErrorAction SilentlyContinue)) {
    Write-Host "Task '$taskName' is not registered."
    return
}
Stop-ScheduledTask -TaskName $taskName -ErrorAction SilentlyContinue
Unregister-ScheduledTask -TaskName $taskName -Confirm:$false
Write-Host "Removed '$taskName'. If python.exe is still running the bridge, end it in Task Manager."
