"""Shared data loading for the research study scripts (not part of the trading system)."""

import warnings
from dataclasses import dataclass
from datetime import date

import numpy as np

from ultralisk.data.alpaca_history import MINUTE_BARS_DIR, SPREAD_KIND, AlpacaHistoryProvider, _load

MIN_PRICE, MIN_ADV, MAX_SPREAD = 5.0, 50_000_000.0, 5.0  # Rebound's screens
DEFAULT_SPREAD_BPS = 5.0

warnings.filterwarnings("ignore", "Mean of empty slice")  # stocks with no volume or spread data in a window


@dataclass
class Daily:
    """Daily cache as (days, symbols) matrices: adjusted closes, volumes, sampled spreads (bps)."""

    days: list[date]
    symbols: list[str]
    col: dict[str, int]
    C: np.ndarray
    V: np.ndarray
    S: np.ndarray

    def screened(self, provider: AlpacaHistoryProvider, t: int) -> tuple[np.ndarray, np.ndarray]:
        """SPX/NDX members on day t passing the price, 20-day ADV and 20-day spread screens, and
        the 20-day average spread (bps) of every symbol."""
        with np.errstate(invalid="ignore", divide="ignore"):
            adv = np.nanmean(self.C[t - 19:t + 1] * self.V[t - 19:t + 1], axis=0)
            spread = np.nanmean(self.S[t - 19:t + 1], axis=0)
        members = {s for ix in ("SPX", "NDX") for s in provider.index_constituents(ix, self.days[t])}
        mask = np.zeros(len(self.symbols), dtype=bool)
        mask[[self.col[s] for s in members if s in self.col]] = True
        with np.errstate(invalid="ignore"):
            mask &= (self.C[t] >= MIN_PRICE) & (adv >= MIN_ADV) & (spread <= MAX_SPREAD)
        return mask, spread


def load_daily(provider: AlpacaHistoryProvider, end: date) -> Daily:
    all_days = provider.trading_days(date(2015, 1, 1), end)
    daily = {d: b for d in all_days if (b := _load(provider._cache / "daily" / f"{d.isoformat()}.json.gz"))}
    days = sorted(daily)
    symbols = sorted({s for b in daily.values() for s in b})
    col = {s: i for i, s in enumerate(symbols)}
    C = np.full((len(days), len(symbols)), np.nan)
    V = np.full((len(days), len(symbols)), np.nan)
    S = np.full((len(days), len(symbols)), np.nan)
    for i, d in enumerate(days):
        for s, (c, v) in daily[d].items():
            C[i, col[s]], V[i, col[s]] = c, v
        for s, x in (provider._spreads.load(SPREAD_KIND, d) or {}).items():
            if x is not None and s in col:
                S[i, col[s]] = x
    return Daily(days, symbols, col, C, V, S)


def provisional(provider: AlpacaHistoryProvider, data: Daily, t: int, columns: set[int]) -> np.ndarray:
    """The 15:55 price (last 5-minute close before the final bar), scaled onto the daily adjusted
    series: what the live engine sees just before a market-on-close order. NaN where unknown."""
    bars = _load(provider._cache / "bars5" / f"{data.days[t].isoformat()}.json.gz") or {}
    p = np.full(len(data.symbols), np.nan)
    for j in columns:
        row = bars.get(data.symbols[j])
        if not row or np.isnan(data.C[t, j]):
            continue
        decide = next((b[1] for b in reversed(row[:len(row) - 1]) if b), None)
        last = next((b[1] for b in reversed(row) if b), None)
        if decide and last:
            p[j] = data.C[t, j] * decide / last
    return p


def minute_bars(provider: AlpacaHistoryProvider, day: date) -> dict | None:
    """One day of 1-minute bars: symbol -> per-minute [open, high, low, close, volume] or None."""
    return _load(provider._cache / MINUTE_BARS_DIR / f"{day.isoformat()}.json.gz")


def wilder_rsi(closes: np.ndarray, n: int) -> np.ndarray:
    """Wilder's RSI per column of a (days, columns) close matrix, one row per day from the
    (n+1)-th close on."""
    diff = np.diff(closes, axis=0)
    gain, loss = np.clip(diff, 0, None), np.clip(-diff, 0, None)
    avg_gain, avg_loss = gain[:n].mean(axis=0), loss[:n].mean(axis=0)
    rows = [(avg_gain, avg_loss)]
    for k in range(n, len(diff)):
        avg_gain = (avg_gain * (n - 1) + gain[k]) / n
        avg_loss = (avg_loss * (n - 1) + loss[k]) / n
        rows.append((avg_gain, avg_loss))
    g, lo = np.array([r[0] for r in rows]), np.array([r[1] for r in rows])
    with np.errstate(divide="ignore", invalid="ignore"):
        return np.where(lo == 0, 100.0, 100 - 100 / (1 + g / lo))


def t_stat(xs: list[float] | np.ndarray) -> float:
    xs = np.asarray(xs, dtype=float)
    if len(xs) < 2 or xs.std(ddof=1) == 0:
        return float("nan")
    return float(xs.mean() / (xs.std(ddof=1) / np.sqrt(len(xs))))


def nav_stats(nav: np.ndarray) -> dict[str, float]:
    """Annual return, volatility, Sharpe and max drawdown of a daily value series."""
    r = np.diff(nav) / nav[:-1]
    years = len(r) / 252
    return {
        "annual_return": float((nav[-1] / nav[0]) ** (1 / years) - 1),
        "annual_vol": float(r.std() * np.sqrt(252)),
        "sharpe": float(r.mean() / r.std() * np.sqrt(252)) if r.std() > 0 else float("nan"),
        "max_drawdown": float(np.min(nav / np.maximum.accumulate(nav) - 1)),
    }


def returns_by_year(days: list[date], nav: np.ndarray) -> dict[int, float]:
    """Compounded return per calendar year of a daily value series aligned with `days`."""
    out: dict[int, float] = {}
    for k in range(1, len(nav)):
        y = days[k].year
        out[y] = (1 + out.get(y, 0.0)) * nav[k] / nav[k - 1] - 1
    return out
