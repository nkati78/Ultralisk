# Windows notification when the Schwab sign-in (a refresh token valid 7 days, can't be extended) is about to expire.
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
$body = "Sign in again: `"$python`" -m ultralisk.execution.schwab login"

# A toast through WinRT, shown under Windows PowerShell's own app id (no registration needed).
[Windows.UI.Notifications.ToastNotificationManager, Windows.UI.Notifications, ContentType = WindowsRuntime] | Out-Null
$xml = [Windows.UI.Notifications.ToastNotificationManager]::GetTemplateContent([Windows.UI.Notifications.ToastTemplateType]::ToastText02)
$text = $xml.GetElementsByTagName("text")
$text.Item(0).AppendChild($xml.CreateTextNode($title)) | Out-Null
$text.Item(1).AppendChild($xml.CreateTextNode($body)) | Out-Null
$appId = "{1AC14E77-02E7-4E5D-B744-2EB1AE5198B7}\WindowsPowerShell\v1.0\powershell.exe"
[Windows.UI.Notifications.ToastNotificationManager]::CreateToastNotifier($appId).Show([Windows.UI.Notifications.ToastNotification]::new($xml))
Write-Output $title
