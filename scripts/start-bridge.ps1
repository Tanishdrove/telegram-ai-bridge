<#
.SYNOPSIS
  Runs telegram-ai-bridge with auto-restart, keeping Windows awake while it runs.
.DESCRIPTION
  Uses the repository root (or $env:TELEGRAM_AI_BRIDGE_HOME) as the home folder holding .env.
  Works from a git checkout (adds src\ to PYTHONPATH) or a pip/pipx install. Ctrl+C to stop.
#>
$ErrorActionPreference = 'Stop'
$root = Split-Path $PSScriptRoot -Parent
$home_ = if ($env:TELEGRAM_AI_BRIDGE_HOME) { $env:TELEGRAM_AI_BRIDGE_HOME } else { $root }

if (-not (Test-Path (Join-Path $home_ '.env'))) {
    Write-Error "Missing $home_\.env. Run: python -m telegram_ai_bridge --init --home `"$home_`""
}
$python = Get-Command python -ErrorAction SilentlyContinue
if (-not $python) { $python = Get-Command py -ErrorAction SilentlyContinue }
if (-not $python) { Write-Error 'Python 3.10+ not found on PATH.' }
$env:PYTHONPATH = (Join-Path $root 'src') + [IO.Path]::PathSeparator + $env:PYTHONPATH
Write-Host "Using $($python.Source): $(& $python.Source --version)"

# ES_CONTINUOUS | ES_SYSTEM_REQUIRED: prevent sleep while this process lives (display may still turn off)
Add-Type -Namespace Win32 -Name Power -MemberDefinition @'
[DllImport("kernel32.dll")] public static extern uint SetThreadExecutionState(uint esFlags);
'@
[void][Win32.Power]::SetThreadExecutionState([uint32]'0x80000001')
Write-Host 'Sleep prevention enabled while the bridge runs. Ctrl+C to stop.'

try {
    while ($true) {
        & $python.Source -m telegram_ai_bridge --home $home_
        Write-Warning "Bridge exited with code $LASTEXITCODE. Restarting in 10s..."
        Start-Sleep -Seconds 10
    }
}
finally {
    [void][Win32.Power]::SetThreadExecutionState([uint32]'0x80000000')
    Write-Host 'Sleep prevention released.'
}
