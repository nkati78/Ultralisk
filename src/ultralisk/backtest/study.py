"""One-change variants of the noise backtest, for research trials only (`run_noise_backtest(study=)`).

None of these is part of a strategy: each was a trial (docs/STOCKS.md) and none is traded. They live here so the
trials can be re-run without the backtest itself carrying them. The defaults change nothing."""

from collections.abc import Callable
from dataclasses import dataclass, replace
from datetime import date

from ultralisk.pipeline import noise


@dataclass(frozen=True)
class StudyHooks:
    overnight_scale: Callable[[date], float] | None = None  # day -> multiplier on that night's hold (trials 49, 55-56)
    day_mode: Callable[[date], str] | None = None  # day -> "long_short", "long_only" or "flat", no day trades (57-62, 98)
    checks: Callable[[int], list[int]] | None = None  # session minutes -> check minutes (59, 78-82)
    vwap_exit: bool = True  # False: exit on the band alone (61)
    close_scale: Callable[[int], float] | None = None  # side held at the close (1, -1, 0) -> multiplier on that night's hold (66)
    exit_buffer: float = 0.0  # fraction of the band's sigma a position gives back before it exits (67, 69-70)
    entry_scale: Callable[[float, int], float] | None = None  # (open / previous close - 1, side) -> multiplier on a day position's size (68)
    band_scale: float = 1.0  # multiplier on the noise per minute, so on the bands' distance from their anchors (71-73, 99-100)
    fill_delay: int = 0  # extra minutes between a check's decision and its fill; the close trade is unchanged (90-92)
    entry_ok: Callable[[date, int, int], bool] | None = None  # (day, check minute, new side) -> enter? exits are never blocked (96-97)
    limit_window: int = 0  # minutes a check's order rests as a limit at the traded fund's last price before going to market (101-103)
    price_at: Callable[[date, int], float | None] | None = None  # (day, check minute) -> signal price the check decides on; None: the usual close (105)
    fill_at: Callable[[date, int], float | None] | None = None  # (day, check minute) -> traded fund's price the check's order fills at; None: the usual fill (105-106)

    def levels(self, levels: noise.NoiseLevels) -> noise.NoiseLevels:
        return levels if self.band_scale == 1.0 else replace(levels, sigma=[s * self.band_scale for s in levels.sigma])

    def decide(self, side: int, price: float, bands: tuple[float, float], anchors: tuple[float, float], vwap: float, long_short: bool) -> int:
        """`noise.decide` with this study's exit rule. `anchors`: the prices the upper and lower bands start from."""
        upper, lower = bands
        if not self.vwap_exit:
            vwap = (upper + lower) / 2  # between the bands: the bands decide
        if self.exit_buffer and side:  # exit on looser bands; an exit is then a fresh decision on the entry bands
            high, low = anchors
            give = self.exit_buffer * (upper / high - 1)
            if noise.decide(side, price, upper - high * give, lower + low * give, vwap, long_short) == side:
                return side
            side = 0
        return noise.decide(side, price, upper, lower, vwap, long_short)


def limit_fill(quantity: float, limit: float, rows: list[noise.Row], fills: list[float | None], arrival: int, window: int) -> tuple[str, float] | None:
    """How a check's order fills as a limit arriving at minute `arrival`: (kind, price), None if the session ends first.
    "marketable": at that minute's open, if at or better than the limit. "rested": at the limit, in the first of `window`
    minutes that trades strictly through it. "to_market": the first trade once the window is over."""
    buy, first = quantity > 0, rows[arrival]
    if first and (first[0] <= limit if buy else first[0] >= limit):
        return "marketable", first[0]
    if any(r and (r[2] < limit if buy else r[1] > limit) for r in rows[arrival:arrival + window]):
        return "rested", limit
    late = fills[arrival + window] if arrival + window < len(fills) else None
    return ("to_market", late) if late is not None else None
