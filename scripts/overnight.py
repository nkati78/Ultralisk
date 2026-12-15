"""Shared by the TQQQ Tidewater overnight-hold studies from stock trial 43 on (trial 42's script has its own copy).

The day leg is TQQQ Tidewater flat overnight through run_noise_backtest; the overnight leg is computed here
from the extended-hours 1-minute bars (market/stocks/extended/<SYMBOL>_<year>.json.gz) and sampled quoted
spreads (<SYMBOL>_spreads.json). Unlike trial 42, the hold is bought at the first trade of the session's last
minute on early closes too (12:59, not 15:59).
"""

import gzip
import json
import math
from bisect import bisect_right
from collections import defaultdict
from dataclasses import dataclass, replace
from datetime import date, datetime, time, timedelta
from functools import lru_cache
from pathlib import Path
from statistics import median

import numpy as np

from ultralisk.backtest.runner import run_noise_backtest
from ultralisk.data.alpaca import EASTERN
from ultralisk.data.alpaca_history import AlpacaHistoryProvider
from ultralisk.data.paths import DataPaths
from ultralisk.strategies import TIDEWATER_QQQ_TO_TQQQ

CASH = 10_000.0
SPREAD_DAYS = 20
OPEN = time(9, 30)
RELEASES_PATH = Path(__file__).resolve().parents[1] / "src" / "ultralisk" / "data" / "release_dates.csv"

Bar = tuple[time, float, float]  # minute (ET), open, close


def minute_after(t: time, minutes: int = 1) -> time:
    return (datetime.combine(date.min, t) + timedelta(minutes=minutes)).time()


class Minutes:
    """One symbol's 1-minute bars over the whole day (04:00-20:00 ET), per ET day."""

    def __init__(self, symbol: str, start: date, end: date) -> None:
        folder = DataPaths().stock_market / "extended"
        self.by_day: dict[date, list[Bar]] = defaultdict(list)
        for year in range(start.year - 1, end.year + 1):
            path = folder / f"{symbol}_{year}.json.gz"
            if path.exists():
                for t, o, _h, _l, c, _v in json.load(gzip.open(path, "rt")):
                    dt = datetime.fromisoformat(t).astimezone(EASTERN)
                    self.by_day[dt.date()].append((dt.time(), o, c))

    def first_trade(self, day: date, at: time, before: time) -> tuple[time, float] | None:
        """The first trade (minute's open) in [at, before)."""
        return next(((t, o) for t, o, _ in self.by_day[day] if at <= t < before), None)

    def last_close(self, day: date, before: time, since: time = time(4)) -> tuple[time, float] | None:
        """The close of the last minute with trades in [since, before)."""
        return next(((t, c) for t, _, c in reversed(self.by_day[day]) if since <= t < before), None)


class Spreads:
    """Half the median sampled quoted spread (a fraction) over the last SPREAD_DAYS sampled days up to a day,
    drawn from a pool of days: "all", "release" (08:30 release days) or "other"."""

    def __init__(self, symbol: str, release_days: set[date]) -> None:
        raw = json.loads((DataPaths().stock_market / "extended" / f"{symbol}_spreads.json").read_text())
        self.data = {date.fromisoformat(d): v for d, v in raw.items()}
        self.release_days = release_days

    @lru_cache(maxsize=None)
    def _series(self, at: str, pool: str) -> tuple[list[date], list[float]]:
        keep = {"all": lambda d: True, "release": lambda d: d in self.release_days,
                "other": lambda d: d not in self.release_days}[pool]
        days = sorted(d for d, v in self.data.items() if v.get(at) is not None and keep(d))
        return days, [self.data[d][at] for d in days]

    def half(self, day: date, at: time, pool: str = "all") -> float | None:
        days, values = self._series(at.strftime("%H:%M"), pool)
        i = bisect_right(days, day)
        window = values[max(0, i - SPREAD_DAYS):i]
        return median(window) / 2 / 10_000 if window else None


def load_release_days() -> dict[date, list[str]]:
    out: dict[date, list[str]] = {}
    for line in RELEASES_PATH.read_text().splitlines():
        if line and not line.startswith("#"):
            d, names = line.split(",")
            out[date.fromisoformat(d)] = names.split(";")
    return out


@dataclass
class DayLeg:
    days: list[date]
    returns: np.ndarray  # TQQQ Tidewater flat overnight, per day
    spy: np.ndarray
    close: dict[date, time]  # regular session close (16:00, or 13:00 on early closes)


def day_leg(start: date, end: date) -> DayLeg:
    provider = AlpacaHistoryProvider.from_env()
    strategy = replace(TIDEWATER_QQQ_TO_TQQQ, name="tidewater_qqq_to_tqqq_flat", overnight=0.0)
    result = run_noise_backtest(provider, strategy, start, end, initial_cash=CASH, benchmark="SPY")
    days = [d.day for d in result.daily]
    close = {d: minute_after(OPEN, len(provider.minute_rows("QQQ", d) or [None] * 390)) for d in days}
    return DayLeg(days, np.array([d.daily_return for d in result.daily]),
                  np.array([d.benchmark_return or 0.0 for d in result.daily]), close)


def stats(days: list[date], rets: np.ndarray, overnight: np.ndarray | None = None) -> dict:
    years = len(days) / 252
    nav = np.cumprod(1 + rets)
    by_year: dict[int, float] = {}
    for k in range(1, len(nav)):
        by_year[days[k].year] = (1 + by_year.get(days[k].year, 0.0)) * nav[k] / nav[k - 1] - 1
    out = {"annual_return": float(rets.mean() * 252), "compounded_annual": float(nav[-1] ** (1 / years) - 1),
           "annual_vol": float(rets.std(ddof=1) * math.sqrt(252)),
           "sharpe": float(rets.mean() / rets.std(ddof=1) * math.sqrt(252)),
           "max_drawdown": float((nav / np.maximum.accumulate(nav) - 1).min()), "by_year": by_year}
    if overnight is not None:
        out["overnight_vol"] = float(overnight.std(ddof=1) * math.sqrt(252))
    return out


def line(name: str, r: dict) -> str:
    extra = f"  overnight vol {r['overnight_vol']:5.1%}" if "overnight_vol" in r else ""
    return (f"{name:16} {r['compounded_annual']:6.1%}/yr  vol {r.get('annual_vol', 0):5.1%}  Sharpe {r['sharpe']:.2f}"
            f"  worst DD {r.get('max_drawdown', 0):6.1%}{extra}")


def passes(test: dict, base: dict, sharpe_margin: float = 0.2) -> bool:
    """Trials 43-47's rule (the user judges on real return): compounded return above the baseline's,
    Sharpe no more than `sharpe_margin` below it."""
    return test["compounded_annual"] > base["compounded_annual"] and test["sharpe"] >= base["sharpe"] - sharpe_margin


def year_table(results: dict[str, dict], shown: list[str]) -> str:
    rows = ["by year " + "".join(f"{k:>13}" for k in shown)]
    for y in sorted(results[shown[0]]["by_year"]):
        rows.append(f"{y}    " + "".join(f"{results[k]['by_year'][y]:13.1%}" for k in shown))
    return "\n".join(rows)
