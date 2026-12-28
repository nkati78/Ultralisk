"""Shows errors from the live runs in a window on screen, and warns if the live run isn't running.

    pythonw scripts/alert_popup.py             # check once: show what's new, then exit
    python scripts/alert_popup.py --register   # task "Ultralisk Alerts": every 5 minutes while you are logged on (no admin)
    python scripts/alert_popup.py --remove

A live run can't open a window itself (its task runs without a desktop), so it writes errors to
<data dir>/runs/alerts.log and this task, which has one, shows them. The same error is shown once a day. It
also asks Windows whether the "Ultralisk Schwab" task is running during a trading day, which catches a run that was killed or
never started and so couldn't write anything. A window, not a toast: toasts are switched off on this account."""

import argparse
import ctypes
import json
import subprocess
import sys
from datetime import datetime, timedelta
from pathlib import Path

from ultralisk.data.alpaca import EASTERN
from ultralisk.data.calendar import NyseCalendar
from ultralisk.data.paths import DataPaths

TASK, LIVE_TASK = "Ultralisk Alerts", "Ultralisk Schwab"
RUN_FROM = (6, 55)  # ET: the live run starts at 06:45
SHOWN_AT_ONCE = 8
NO_WINDOW = 0x08000000


def new_alerts(text: str, state: dict, today: str) -> list[str]:
    """The lines after the last one read, without repeats of what was already shown today. Updates `state`."""
    if state.get("day") != today:
        state |= {"day": today, "shown": []}
    lines = text.splitlines()
    read = state.get("read", 0)
    unread = lines[read:] if read <= len(lines) else lines  # a shorter file is a new one
    state["read"] = len(lines)
    out = []
    for line in unread:
        message = line[24:]  # after the time
        if message not in state["shown"]:
            state["shown"].append(message)
            out.append(line)
    return out


def should_run(now: datetime, hours: tuple[datetime, datetime] | None) -> bool:
    return hours is not None and now.replace(hour=RUN_FROM[0], minute=RUN_FROM[1], second=0) <= now < hours[1] - timedelta(minutes=1)


def running_or_off(name: str) -> bool:
    """Running, or switched off on purpose: disabled before today's run (one disabled during it still counts as on)."""
    command = (f"$t = Get-ScheduledTask -TaskName '{name}'; if ($t.State -eq 'Disabled' -and "
               "($t | Get-ScheduledTaskInfo).LastRunTime.Date -ne (Get-Date).Date) { 'Running' } else { \"$($t.State)\" }")
    done = subprocess.run(["powershell.exe", "-NoProfile", "-Command", command], capture_output=True, text=True, creationflags=NO_WINDOW)
    return done.stdout.strip() == "Running"


def show(title: str, body: str) -> None:
    ctypes.windll.user32.MessageBoxW(None, body, title, 0x40000 | 0x10)  # on top of other windows, error icon


def register() -> None:
    pythonw = Path(sys.executable).with_name("pythonw.exe")
    command = f"""
    $action = New-ScheduledTaskAction -Execute '{pythonw}' -Argument '"{Path(__file__).resolve()}"' -WorkingDirectory '{Path(__file__).resolve().parent.parent}'
    $trigger = New-ScheduledTaskTrigger -Once -At (Get-Date).Date -RepetitionInterval (New-TimeSpan -Minutes 5)
    $settings = New-ScheduledTaskSettingsSet -StartWhenAvailable -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries
    $user = New-ScheduledTaskPrincipal -UserId "$env:USERDOMAIN\\$env:USERNAME" -LogonType Interactive -RunLevel Limited
    Register-ScheduledTask -TaskName '{TASK}' -Action $action -Trigger $trigger -Settings $settings -Principal $user -Description 'Shows errors from the live runs' -Force -ErrorAction Stop | Out-Null
    """
    subprocess.run(["powershell.exe", "-NoProfile", "-Command", command], check=True)
    print(f"Scheduled '{TASK}' every 5 minutes.")


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--register", action="store_true")
    parser.add_argument("--remove", action="store_true")
    args = parser.parse_args()
    if args.register:
        return register()
    if args.remove:
        subprocess.run(["powershell.exe", "-NoProfile", "-Command", f"Unregister-ScheduledTask -TaskName '{TASK}' -Confirm:$false"], check=True)
        return None

    alerts, state_path = DataPaths().alerts, DataPaths().alerts.with_name("alerts_shown.json")
    state = json.loads(state_path.read_text(encoding="utf-8")) if state_path.exists() else {}
    now = datetime.now(EASTERN)
    lines = new_alerts(alerts.read_text(encoding="utf-8") if alerts.exists() else "", state, now.date().isoformat())
    if state.get("not_running") != state["day"] and should_run(now, NyseCalendar().market_hours(now.date())) and not running_or_off(LIVE_TASK):
        state["not_running"] = state["day"]
        lines.append(f"{now:%H:%M} ET: the live run is not running. Start the task \"{LIVE_TASK}\" in Task Scheduler, and check the position at the broker.")
    alerts.parent.mkdir(parents=True, exist_ok=True)
    state_path.write_text(json.dumps(state), encoding="utf-8")
    if lines:
        more = [f"... and {len(lines) - SHOWN_AT_ONCE} more in {alerts}"] if len(lines) > SHOWN_AT_ONCE else []
        show("Ultralisk: a live run needs attention", "\n\n".join(lines[:SHOWN_AT_ONCE] + more))


if __name__ == "__main__":
    main()
