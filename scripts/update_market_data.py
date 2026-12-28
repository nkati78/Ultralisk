"""Weekly top-up of the backtest data to the latest completed session (the "Ultralisk Data" scheduled task).

    python scripts/update_market_data.py [--workers 4]

From the first session without a 1-minute file (so a day that failed is fetched again) to the last session that closed at least 20 minutes ago (Alpaca's
free plan serves SIP data 15 minutes old):
  1. the ETFs' daily bars, 1-minute bars and spreads (`AlpacaHistoryProvider.download_etfs`): QQQ, TQQQ, SPY
     and the other cached ETFs; member stocks stay at the index change list's date (membership after it is unknown);
  2. TQQQ and QQQ extended hours (`download_extended_hours.py --refresh`): this year's whole-day bars again, and
     spread samples for the new days;
  3. VIX and VXN from FRED (`download_fred.py`), if FRED_API_KEY is set.
Each step logs to <data dir>/market/logs/update_<date>.log; a failed step is logged and the rest still run, and
the exit code is non-zero if any failed. Bars are adjusted as of their download, so a dividend paid after
earlier files were fetched isn't reflected in them (QQQ ~0.15% a quarter).
"""

import argparse
import logging
import os
import subprocess
import sys
from datetime import date, datetime, timedelta
from pathlib import Path

from ultralisk.data.alpaca import EASTERN
from ultralisk.data.alpaca_history import MINUTE_BARS_DIR, AlpacaHistoryProvider
from ultralisk.data.paths import DataPaths

HERE = Path(__file__).parent
EXTENDED_SYMBOLS = ("TQQQ", "QQQ")
DELAY = timedelta(minutes=20)

log = logging.getLogger("update_market_data")


def first_missing(sessions: list[date], cached: set[date]) -> date | None:
    """The first session after the cache begins that has no file; None if there is none."""
    return next((d for d in sessions if d > min(cached) and d not in cached), None)


def cached_days() -> set[date]:
    files = (DataPaths().stock_market / MINUTE_BARS_DIR).glob("*.json.gz")
    return {date.fromisoformat(f.name.split(".")[0]) for f in files}


def last_closed(provider: AlpacaHistoryProvider) -> date:
    now = datetime.now(EASTERN)
    days = provider.trading_days(now.date() - timedelta(days=10), now.date())
    return next(d for d in reversed(days) if provider._sessions[d][1] + DELAY <= now)


def script(name: str, *args: str) -> None:
    done = subprocess.run([sys.executable, str(HERE / name), *args], cwd=HERE, capture_output=True, text=True)
    for line in (done.stdout + done.stderr).splitlines()[-20:]:
        log.info("  %s", line)
    if done.returncode:
        raise RuntimeError(f"{name} exited {done.returncode}")


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--workers", type=int, default=4)
    args = parser.parse_args()
    logs = DataPaths().stock_market.parent / "logs"
    logs.mkdir(parents=True, exist_ok=True)
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s",
                        handlers=[logging.FileHandler(logs / f"update_{date.today().isoformat()}.log", encoding="utf-8"),
                                  *([logging.StreamHandler()] if sys.stderr else [])])
    provider = AlpacaHistoryProvider.from_env()
    provider._log = log.info
    cached, end = cached_days(), last_closed(provider)
    start = first_missing(provider.trading_days(min(cached), end), cached) or max(cached) + timedelta(days=1)
    log.info("cached to %s; topping up %s .. %s", max(cached), start, end)
    failed = []
    steps = [("ETFs", lambda: provider.download_etfs(start, end, args.workers))]
    steps += [(f"{s} extended hours", lambda s=s: script("download_extended_hours.py", "--symbol", s, "--refresh",
                                                         "--start", start.isoformat(), "--end", end.isoformat()))
              for s in EXTENDED_SYMBOLS]
    if os.environ.get("FRED_API_KEY"):
        steps.append(("FRED", lambda: script("download_fred.py")))
    else:
        log.info("FRED_API_KEY not set: VIX/VXN skipped")
    for name, step in steps:
        if start > end and name == "ETFs":
            log.info("ETFs: already up to date")
            continue
        try:
            log.info("%s: start", name)
            step()
            log.info("%s: done", name)
        except Exception:
            log.exception("%s: failed", name)
            failed.append(name)
    left = first_missing(provider.trading_days(min(cached), end), cached_days())
    if left:
        log.error("still no 1-minute file for %s", left)
        failed.append(f"{left} missing")
    log.info("finished; %s", f"failed: {', '.join(failed)}" if failed else "all steps ok")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
