<#
.SYNOPSIS
  Registers the agentic loop as a Windows Task Scheduler task.

  Called by install.sh --schedule task-scheduler (the default on Windows),
  or run directly:

    pwsh -NoProfile -ExecutionPolicy Bypass -File deploy/agentic-loop-windows.ps1
#>
param(
    [string]$RepoDir  = (Get-Location),
    [string]$Python   = "python3",
    [int]$IntervalMinutes = 15
)

$ErrorActionPreference = "Continue"
$TaskName = "AgenticLoop"
$Script   = Join-Path $RepoDir "loop.py"

# One cycle every IntervalMinutes; a new instance is skipped if one is
# already running, so no flock equivalent is needed on Windows.
$Action    = New-ScheduledTaskAction -Execute $Python -Argument "--once" -WorkingDirectory $RepoDir
$Trigger   = New-ScheduledTaskTrigger -Once -At (Get-Date) -RepetitionInterval (New-TimeSpan -Minutes $IntervalMinutes) -RepeatIndefinitely
$Settings  = New-ScheduledTaskSettingsSet `
    -AllowStartIfOnBatteries `
    -DontStopIfGoingOnBatteries `
    -StartWhenAvailable `
    -RunOnlyIfNetworkAvailable `
    -MultipleInstancePolicy Queue
$Principal = New-ScheduledTaskPrincipal -UserId $env:USERNAME -LogonType Interactive -RunLevel HighestAvailable

try {
    Register-ScheduledTask -TaskName $TaskName -Action $Action -Trigger $Trigger `
        -Settings $Settings -Principal $Principal -Force | Out-Null
    Write-Host "Registered Windows task '$TaskName' (every $IntervalMinutes minutes; skips if already running)."
}
catch {
    Write-Warning "Failed to register Windows task '$TaskName': $_"
    exit 1
}
