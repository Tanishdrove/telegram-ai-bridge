<#
.SYNOPSIS
  Registers a Scheduled Task that starts telegram-ai-bridge (hidden) when you log on.
#>
$ErrorActionPreference = 'Stop'
$taskName = 'TelegramAIBridge'
$start = Join-Path $PSScriptRoot 'start-bridge.ps1'
$user = "$env:USERDOMAIN\$env:USERNAME"

$action = New-ScheduledTaskAction -Execute 'powershell.exe' `
    -Argument "-NoProfile -ExecutionPolicy Bypass -WindowStyle Hidden -File `"$start`"" `
    -WorkingDirectory (Split-Path $PSScriptRoot -Parent)
$trigger = New-ScheduledTaskTrigger -AtLogOn -User $user
# ExecutionTimeLimit 0 = run indefinitely (the default would stop the bridge after 72h)
$settings = New-ScheduledTaskSettingsSet -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries `
    -ExecutionTimeLimit ([TimeSpan]::Zero) -MultipleInstances IgnoreNew
$principal = New-ScheduledTaskPrincipal -UserId $user -LogonType Interactive -RunLevel Limited

Register-ScheduledTask -TaskName $taskName -Action $action -Trigger $trigger -Settings $settings `
    -Principal $principal -Description 'Telegram -> AI CLI bridge' -Force | Out-Null
Write-Host "Registered '$taskName' (runs at logon for $user)."
Write-Host "Start it now with: Start-ScheduledTask -TaskName $taskName"
