# Pop-up window when the Schwab sign-in (a refresh token valid 7 days, can't be extended) is about to expire.
#   powershell -ExecutionPolicy Bypass -File scripts\schwab_reminder.ps1             # check now: notify if 2 days or less left
#   powershell -ExecutionPolicy Bypass -File scripts\schwab_reminder.ps1 -Register   # task "Ultralisk Schwab Reminder":
#       at logon and daily at 07:30 local, only while you are logged on (a logged-off task can't show a notification); no admin
#   powershell -ExecutionPolicy Bypass -File scripts\schwab_reminder.ps1 -Remove
# Reads SCHWAB_REFRESH_ISSUED, written by `python -m ultralisk.execution.schwab login`.

param([switch]$Register, [switch]$Remove)
$ErrorActionPreference = "Stop"
$taskName = "Ultralisk Schwab Reminder"
$repo = Split-Path -Parent $PSScriptRoot

if ($Remove) {
    Unregister-ScheduledTask -TaskName $taskName -Confirm:$false
    Write-Output "Removed scheduled task '$taskName'."
    exit 0
}
if ($Register) {
    $action = New-ScheduledTaskAction -Execute "powershell.exe" `
        -Argument "-NoProfile -WindowStyle Hidden -ExecutionPolicy Bypass -File `"$PSCommandPath`""
    $triggers = @((New-ScheduledTaskTrigger -AtLogOn -User "$env:USERDOMAIN\$env:USERNAME"),
                  (New-ScheduledTaskTrigger -Daily -At "07:30"))
    $settings = New-ScheduledTaskSettingsSet -StartWhenAvailable -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries
    $principal = New-ScheduledTaskPrincipal -UserId "$env:USERDOMAIN\$env:USERNAME" -LogonType Interactive -RunLevel Limited
    Register-ScheduledTask -TaskName $taskName -Action $action -Trigger $triggers -Settings $settings -Principal $principal `
        -Description "Notifies when the Schwab sign-in expires within 2 days" -Force | Out-Null
    Write-Output "Scheduled '$taskName' at logon and daily at 07:30 local."
    exit 0
}

$issued = [Environment]::GetEnvironmentVariable("SCHWAB_REFRESH_ISSUED", "User")
if ($issued) {
    $expires = [DateTimeOffset]::Parse($issued).AddDays(7).ToLocalTime()
    $hoursLeft = ($expires - [DateTimeOffset]::Now).TotalHours
    if ($hoursLeft -gt 48) { exit 0 }
    $title = if ($hoursLeft -le 0) { "Schwab sign-in has expired" } else { "Schwab sign-in expires {0:ddd MM/dd HH:mm}" -f $expires }
} else {
    $title = "Schwab sign-in time not recorded"
}
$python = Join-Path $repo ".venv\Scripts\python.exe"
$body = "Sign in now? Yes opens a PowerShell window running the Schwab login."

# A pop-up window, not a toast: this account has Windows notifications turned off, which drops toasts silently.
# Popup flags: 0x40000 keeps it on top of other windows, 48 the warning icon, 4 Yes/No buttons (Yes returns 6);
# timeout 0 = wait until answered.
Write-Output $title
if ((New-Object -ComObject WScript.Shell).Popup($body, 0, $title, 0x40000 + 48 + 4) -eq 6) {
    Start-Process powershell.exe -WorkingDirectory $repo `
        -ArgumentList "-NoExit", "-NoProfile", "-Command", "& `"$python`" -m ultralisk.execution.schwab login"
}
