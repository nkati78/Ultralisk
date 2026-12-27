"""Extended-hours prices and sampled quoted spreads from <data dir>/market/stocks/extended (written by
scripts/download_extended_hours.py), for backtests that sell the overnight hold before the open."""

import gzip
import json
from bisect import bisect_right
from collections import defaultdict
from datetime import date, datetime, time
from pathlib import Path
from statistics import median

from ultralisk.data.alpaca import EASTERN
from ultralisk.data.paths import DATA_DIR, DataPaths

SPREAD_DAYS = 20  # sampled days in the spread median (sampled every second trading day)
OPEN = time(9, 30)


class ExtendedHours:
    def __init__(self, root: Path = DATA_DIR) -> None:
        self._folder = DataPaths(root).stock_market / "extended"
        self._bars: dict[tuple[str, int], dict[date, list[tuple[time, float]]]] = {}
        self._spreads: dict[str, dict[str, tuple[list[date], list[float]]]] = {}

    def first_trade(self, symbol: str, day: date, at: time, before: time = OPEN) -> float | None:
        """The first trade (minute's open) in [at, before) ET on `day`."""
        key = (symbol, day.year)
        if key not in self._bars:
            by_day: dict[date, list[tuple[time, float]]] = defaultdict(list)
            path = self._folder / f"{symbol}_{day.year}.json.gz"
            if path.exists():
                with gzip.open(path, "rt") as f:
                    for t, o, *_ in json.load(f):
                        dt = datetime.fromisoformat(t).astimezone(EASTERN)
                        by_day[dt.date()].append((dt.time(), o))
            self._bars[key] = by_day
        return next((o for t, o in self._bars[key].get(day, []) if at <= t < before), None)

    def half_spread_bps(self, symbol: str, day: date, at: time) -> float | None:
        """Half the median quoted spread sampled at `at` over the last SPREAD_DAYS sampled days up to `day`."""
        if symbol not in self._spreads:
            raw = json.loads((self._folder / f"{symbol}_spreads.json").read_text())
            self._spreads[symbol] = {}
            for d in sorted(raw):
                for hhmm, v in raw[d].items():
                    if v is not None:
                        days, values = self._spreads[symbol].setdefault(hhmm, ([], []))
                        days.append(date.fromisoformat(d))
                        values.append(v)
        days, values = self._spreads[symbol].get(at.strftime("%H:%M"), ([], []))
        window = values[max(0, bisect_right(days, day) - SPREAD_DAYS):bisect_right(days, day)]
        return median(window) / 2 if window else None

    def sale(self, symbol: str, day: date, at: time) -> tuple[float, float] | None:
        """(price, cost in bps) of a sale at the first trade from `at` until the open, or None if none."""
        price, cost = self.first_trade(symbol, day, at), self.half_spread_bps(symbol, day, at)
        return (price, cost) if price is not None and cost is not None else None

    def sale_rebased(self, symbol: str, day: date, at: time, regular_open: float | None) -> tuple[float, float] | None:
        """`sale`, with the price scaled by `regular_open` (the day's 09:30 open in the caller's minute bars) over this
        file's 09:30 open. Both are dividend-adjusted as of their own download, so a dividend between the two downloads
        (TQQQ 2026-12-23: this year's file re-fetched by the weekly refresh, older minute bars not) would otherwise
        put every sale ~0.4% off the buy it closes. Unscaled if either open is missing."""
        sale = self.sale(symbol, day, at)
        basis = self.first_trade(symbol, day, OPEN, time(9, 31))
        if sale is None or not basis or not regular_open:
            return sale
        return sale[0] * regular_open / basis, sale[1]
