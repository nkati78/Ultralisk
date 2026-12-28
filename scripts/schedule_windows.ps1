# Registers a Windows scheduled task that runs one Ultralisk trading day every weekday.
#   powershell -ExecutionPolicy Bypass -File scripts\schedule_windows.ps1            # install / update
#   powershell -ExecutionPolicy Bypass -File scripts\schedule_windows.ps1 -Remove    # uninstall
#   ... schedule_windows.ps1 -Strategy ultralisk_strat -Broker tradestation -StartEt 06:45
#       # a strategy other than LIVE_STRATEGY, orders at TradeStation, started early for a 07:00 pre-market sale
#   ... schedule_windows.ps1 -Strategy ultralisk_strat -Broker schwab -DryRun -StartEt 06:45
#       # -Broker schwab registers a separate task "Ultralisk Schwab" (so it runs beside the TradeStation one);
#       # -DryRun decides and logs without sending orders; -MaxHoldShares 1 keeps at most 1 share overnight
# While a trading day should be running, Windows also tries to start it every 5 minutes: ignored if it is running,
# so it only matters after the process was killed. (Errors are handled inside the program; the scheduler's own
# restart setting does not restart a program that exits with an error.)
#   powershell -ExecutionPolicy Bypass -File scripts\schedule_windows.ps1 -Options noise_qqq_0dte   # the options side:
#       a separate task "Ultralisk Options" running python -m ultralisk.options.live --strategy NAME (-Remove works with it too)
#   powershell -ExecutionPolicy Bypass -File scripts\schedule_windows.ps1 -Data   # weekly backtest data top-up:
#       a separate task "Ultralisk Data" running scripts\update_market_data.py on Saturdays at -StartEt (default here 09:00 ET)
# The task starts at 08:45 US Eastern (-StartEt to change it) (converted to this machine's time zone). Ultralisk itself
# exits on market holidays and stops at the close. It runs as you, whether or not you are logged on
# (S4U logon: no stored password, no network-share access, which it doesn't need), using the
# ALPACA_* and ULTRALISK_DATA_DIR environment variables set for your user account. Registering it
# needs an administrator PowerShell. -Interactive registers the old way instead (only while logged
# on, no admin needed): a reboot overnight then skips the day until you log on.

param([switch]$Remove, [string]$Options = "", [switch]$Data, [switch]$Interactive, [string]$Strategy = "", [string]$Broker = "", [string]$StartEt = "", [switch]$DryRun, [int]$MaxHoldShares = -1)
$ErrorActionPreference = "Stop"

$taskName = if ($Data) { "Ultralisk Data" } elseif ($Options) { "Ultralisk Options" } elseif ($Broker -eq "schwab") { "Ultralisk Schwab" } else { "Ultralisk" }
$module = if ($Data) { "scripts\update_market_data.py" } elseif ($Options) { "-m ultralisk.options.live --strategy $Options" } else { "-m ultralisk.live" }
if (-not $StartEt) { $StartEt = if ($Data) { "09:00" } else { "08:45" } }
if (-not $Options -and -not $Data -and $Strategy) { $module += " --strategy $Strategy" }
if (-not $Options -and -not $Data -and $Broker) { $module += " --broker $Broker" }
if (-not $Options -and -not $Data -and $DryRun) { $module += " --dry-run" }
if (-not $Options -and -not $Data -and $MaxHoldShares -ge 0) { $module += " --max-hold-shares $MaxHoldShares" }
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
$hour, $minute = $StartEt.Split(":") | ForEach-Object { [int]$_ }
$startEastern = [DateTime]::SpecifyKind([DateTime]::Today.AddHours($hour).AddMinutes($minute), [DateTimeKind]::Unspecified)
$startLocal = [TimeZoneInfo]::ConvertTime($startEastern, $eastern, [TimeZoneInfo]::Local)

$action = New-ScheduledTaskAction -Execute $python -Argument $module -WorkingDirectory $repo
$days = if ($Data) { @("Saturday") } else { @("Monday", "Tuesday", "Wednesday", "Thursday", "Friday") }
$trigger = New-ScheduledTaskTrigger -Weekly -DaysOfWeek $days -At $startLocal
if (-not $Data) {  # until 15:55 ET
    $until = [TimeSpan]::FromMinutes(15 * 60 + 55) - [TimeSpan]::FromMinutes($hour * 60 + $minute)
    $trigger.Repetition = (New-ScheduledTaskTrigger -Once -At $startLocal -RepetitionInterval (New-TimeSpan -Minutes 5) -RepetitionDuration $until).Repetition
}
$settings = New-ScheduledTaskSettingsSet `
    -MultipleInstances IgnoreNew `
    -WakeToRun `
    -StartWhenAvailable `
    -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries `
    -ExecutionTimeLimit (New-TimeSpan -Hours 10)

$logon = if ($Interactive) { "Interactive" } else { "S4U" }
$principal = New-ScheduledTaskPrincipal -UserId "$env:USERDOMAIN\$env:USERNAME" -LogonType $logon -RunLevel Limited

Register-ScheduledTask -TaskName $taskName -Action $action -Trigger $trigger -Settings $settings -Principal $principal `
    -Description "${taskName}: $(if ($Data) { "weekly backtest data top-up" } else { "one trading day" }) (logs in the data dir)" -Force | Out-Null
Write-Output ("Scheduled '$taskName' $($days -join ',') at {0:HH:mm} local ({5} ET), logon {1}, running {2} {3} in {4}" -f $startLocal, $logon, $python, $module, $repo, $StartEt)
