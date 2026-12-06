# Registers a Windows scheduled task that runs one Ultralisk trading day every weekday.
#   powershell -ExecutionPolicy Bypass -File scripts\schedule_windows.ps1            # install / update
#   powershell -ExecutionPolicy Bypass -File scripts\schedule_windows.ps1 -Remove    # uninstall
#   powershell -ExecutionPolicy Bypass -File scripts\schedule_windows.ps1 -Options noise_qqq_0dte   # the options side:
#       a separate task "Ultralisk Options" running python -m ultralisk.options.live --strategy NAME (-Remove works with it too)
# The task starts at 08:45 US Eastern (converted to this machine's time zone). Ultralisk itself
# exits on market holidays and stops at the close. It runs as you, only while you are logged on,
# using the ALPACA_* environment variables set for your user account.

param([switch]$Remove, [string]$Options = "")
$ErrorActionPreference = "Stop"

$taskName = if ($Options) { "Ultralisk Options" } else { "Ultralisk" }
$module = if ($Options) { "-m ultralisk.options.live --strategy $Options" } else { "-m ultralisk.live" }
if ($Remove) {
    Unregister-ScheduledTask -TaskName $taskName -Confirm:$false
    Write-Output "Removed scheduled task '$taskName'."
    exit 0
}

$repo = Split-Path -Parent $PSScriptRoot
# pythonw.exe: no console window, so closing a window can't stop a trading day by accident.
$python = Join-Path $repo ".venv\Scripts\pythonw.exe"
if (-not (Test-Path $python)) { throw "Python not found at $python; create the .venv and pip install -e '.[alpaca]' first." }

$eastern = [TimeZoneInfo]::FindSystemTimeZoneById("Eastern Standard Time")
# "Unspecified" kind: the clock time is Eastern, not this machine's local time.
$startEastern = [DateTime]::SpecifyKind([DateTime]::Today.AddHours(8).AddMinutes(45), [DateTimeKind]::Unspecified)
$startLocal = [TimeZoneInfo]::ConvertTime($startEastern, $eastern, [TimeZoneInfo]::Local)

$action = New-ScheduledTaskAction -Execute $python -Argument $module -WorkingDirectory $repo
$trigger = New-ScheduledTaskTrigger -Weekly -DaysOfWeek Monday, Tuesday, Wednesday, Thursday, Friday -At $startLocal
$settings = New-ScheduledTaskSettingsSet `
    -WakeToRun `
    -StartWhenAvailable `
    -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries `
    -RestartCount 3 -RestartInterval (New-TimeSpan -Minutes 5) `
    -ExecutionTimeLimit (New-TimeSpan -Hours 10)

Register-ScheduledTask -TaskName $taskName -Action $action -Trigger $trigger -Settings $settings `
    -Description "${taskName}: one trading day on Alpaca (logs in the data dir)" -Force | Out-Null
Write-Output ("Scheduled '$taskName' weekdays at {0:HH:mm} local (08:45 ET), running {1} {2} in {3}" -f $startLocal, $python, $module, $repo)
