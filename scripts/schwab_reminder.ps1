# Pop-up window when the Schwab sign-in (a refresh token valid 7 days, can't be extended) runs out before the next
# weekday's close. Shown only while no Schwab run is using the sign-in: never on weekdays from 06:30 to 16:40 ET, and an
# unanswered one closes by itself at 06:30 ET.
#   powershell -ExecutionPolicy Bypass -File scripts\schwab_reminder.ps1             # check now
#   powershell -ExecutionPolicy Bypass -File scripts\schwab_reminder.ps1 -Register   # task "Ultralisk Schwab Reminder":
#       at logon and daily at 16:45 ET, only while you are logged on (a logged-off task can't show a notification); no admin
#   powershell -ExecutionPolicy Bypass -File scripts\schwab_reminder.ps1 -Remove
# Reads SCHWAB_REFRESH_ISSUED, written by `python -m ultralisk.execution.schwab login`.

param([switch]$Register, [switch]$Remove)
$ErrorActionPreference = "Stop"
$taskName = "Ultralisk Schwab Reminder"
$repo = Split-Path -Parent $PSScriptRoot
$eastern = [TimeZoneInfo]::FindSystemTimeZoneById("Eastern Standard Time")

if ($Remove) {
    Unregister-ScheduledTask -TaskName $taskName -Confirm:$false
    Write-Output "Removed scheduled task '$taskName'."
    exit 0
}
if ($Register) {
    $easternToday = [TimeZoneInfo]::ConvertTime([DateTimeOffset]::Now, $eastern).Date
    $at = [TimeZoneInfo]::ConvertTime($easternToday.AddHours(16.75), $eastern, [TimeZoneInfo]::Local)
    $action = New-ScheduledTaskAction -Execute "powershell.exe" `
        -Argument "-NoProfile -WindowStyle Hidden -ExecutionPolicy Bypass -File `"$PSCommandPath`""
    $triggers = @((New-ScheduledTaskTrigger -AtLogOn -User "$env:USERDOMAIN\$env:USERNAME"),
                  (New-ScheduledTaskTrigger -Daily -At $at))
    $settings = New-ScheduledTaskSettingsSet -StartWhenAvailable -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries
    $principal = New-ScheduledTaskPrincipal -UserId "$env:USERDOMAIN\$env:USERNAME" -LogonType Interactive -RunLevel Limited
    Register-ScheduledTask -TaskName $taskName -Action $action -Trigger $triggers -Settings $settings -Principal $principal `
        -Description "Notifies when the Schwab sign-in runs out before the next weekday's close" -Force | Out-Null
    Write-Output "Scheduled '$taskName' at logon and daily at $($at.ToString('HH:mm')) local (16:45 ET)."
    exit 0
}

$now = [TimeZoneInfo]::ConvertTime([DateTimeOffset]::Now, $eastern).DateTime
$isWeekday = $now.DayOfWeek -notin "Saturday", "Sunday"
if ($isWeekday -and $now.TimeOfDay -ge "06:30" -and $now.TimeOfDay -lt "16:40") { exit 0 }
$next = $now.Date  # the next weekday with a run still to come (holidays count as weekdays: it only asks a day early)
while ($next.DayOfWeek -in "Saturday", "Sunday" -or $next.AddHours(6.5) -le $now) { $next = $next.AddDays(1) }

$issued = [Environment]::GetEnvironmentVariable("SCHWAB_REFRESH_ISSUED", "User")
if ($issued) {
    $expires = [DateTimeOffset]::Parse($issued).AddDays(7).ToLocalTime()
    $expiresEastern = [TimeZoneInfo]::ConvertTime($expires, $eastern).DateTime
    if ($expiresEastern -ge $next.AddHours(16).AddMinutes(5)) { exit 0 }  # the live run needs it until 5 minutes past the close
    $title = if ($expiresEastern -le $now) { "Schwab sign-in has expired" } else { "Schwab sign-in expires {0:ddd MM/dd HH:mm}" -f $expires }
} else {
    $title = "Schwab sign-in time not recorded"
}
$python = Join-Path $repo ".venv\Scripts\python.exe"
$body = "Sign in now? Yes opens a PowerShell window and the browser.`n`nAfter you approve, the browser ends on an error page (127.0.0.1): that is expected. " +
    "Copy that page's full address straight away, paste it into the PowerShell window (it may be behind the browser) and press Enter. It is done when the window says 'Signed in'."

# A pop-up window, not a toast: this account has Windows notifications turned off, which drops toasts silently.
# Popup flags: 0x40000 keeps it on top of other windows, 48 the warning icon, 4 Yes/No buttons (Yes returns 6);
# the timeout closes it when the next run is about to start.
Write-Output $title
$timeout = [int]($next.AddHours(6.5) - $now).TotalSeconds
if ((New-Object -ComObject WScript.Shell).Popup($body, $timeout, $title, 0x40000 + 48 + 4) -eq 6) {
    Start-Process powershell.exe -WorkingDirectory $repo `
        -ArgumentList "-NoExit", "-NoProfile", "-Command", "& `"$python`" -m ultralisk.execution.schwab login"
}
