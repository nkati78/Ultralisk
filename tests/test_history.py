"""Real-data backtest inputs: rebuilt index membership and the Alpaca history cache (fake clients)."""

import gzip
import json
import math
import random
from datetime import UTC, date, datetime, time, timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from ultralisk.backtest.runner import run_backtest
from ultralisk.data.alpaca import EASTERN
from ultralisk.data.alpaca_history import BASKET_ETFS, LEVERED_ETFS, SPREAD_KIND, AlpacaHistoryProvider
from ultralisk.data.membership import IndexChange, IndexHistory, parse_changes_wikitext
from ultralisk.strategies import REBOUND

WIKITEXT = """
{| class="wikitable sortable" id="changes"
! Date !! Added !! !! Removed !! !! Reason
|-
|October 30, 2026
|OKTA
|[[Okta, Inc.]]
|KVUE
|[[Kenvue]]
|Kimberly-Clark acquired Kenvue.
|-
|| October 1, 2026
|| VYLR
|| [[Vylor]]
||
||
|| Spin-off<ref name=x/>
|-
|October 6, 2026
|
|
|{{NYSE|CTVA}}
|[[Corteva]]
|Market capitalization changes.
|}
"""


def test_change_table_rows_are_parsed_including_one_sided_changes() -> None:
    assert parse_changes_wikitext(WIKITEXT, "SPX") == [
        IndexChange(date(2026, 10, 30), "SPX", "OKTA", "KVUE"),
        IndexChange(date(2026, 10, 1), "SPX", "VYLR", None),
        IndexChange(date(2026, 10, 6), "SPX", None, "CTVA"),
    ]


def test_membership_is_rolled_back_from_the_snapshot_and_drops_adrs() -> None:
    history = IndexHistory(
        {"SPX": ["AAA", "NEW"], "NDX": ["AAA", "ARM"]},
        date(2026, 12, 1),
        [
            IndexChange(date(2026, 6, 1), "SPX", "NEW", "OLD"),  # NEW replaced OLD
            IndexChange(date(2024, 6, 24), "NDX", "ARM", "SIRI"),
            IndexChange(date(2026, 12, 15), "SPX", "LATER", "AAA"),  # after the snapshot: ignored
        ],
    )

    assert history.members("SPX", date(2026, 6, 1)) == ["AAA", "NEW"]  # effective on its date
    assert history.members("SPX", date(2026, 5, 29)) == ["AAA", "OLD"]
    assert history.members("NDX", date(2026, 1, 1)) == ["AAA"]  # ADR dropped
    assert history.members("NDX", date(2024, 1, 1)) == ["AAA", "SIRI"]
    with pytest.raises(ValueError):
        history.members("SPX", date(2026, 12, 2))


# --- Alpaca history provider ---

DAYS = [date(2025, 6, 2) + timedelta(days=i) for i in range(130) if (date(2025, 6, 2) + timedelta(days=i)).weekday() < 5]


class FakeTrading:
    def get_calendar(self, request: Any) -> list[SimpleNamespace]:
        return [
            SimpleNamespace(date=d, open=datetime.combine(d, time(9, 30)), close=datetime.combine(d, time(16, 0)))
            for d in DAYS if request.start <= d <= request.end
        ]


def _close(sym: str, i: int) -> float:
    if sym == "AAA":
        return 100.0 + i
    rng = random.Random(sym)
    return 100.0 * math.prod(1 + rng.gauss(0, 0.02) for _ in range(i + 1))


class FakeData:
    """Daily bars: AAA at 100 + day number, others a random walk. 5-minute bars: open = close - 0.01, rising
    by 1 a bar to the day's close. 1-minute bars: open = close - 0.01 = 100 + minute number. Quotes: 2 bps wide."""

    def __init__(self) -> None:
        self.quote_requests = 0

    def get_stock_bars(self, request: Any) -> SimpleNamespace:
        data = {}
        for sym in request.symbol_or_symbols:
            if request.timeframe.unit.value == "Day":
                data[sym] = [
                    SimpleNamespace(timestamp=datetime.combine(d, time(4), UTC), close=_close(sym, i), volume=1e6)
                    for i, d in enumerate(DAYS) if request.start.date() <= d <= request.end.date()
                ]
            else:
                step = request.timeframe.amount
                start = request.start if request.start.tzinfo else request.start.replace(tzinfo=UTC)  # the SDK sends UTC
                n = 390 // step
                base = _close(sym, DAYS.index(start.astimezone(EASTERN).date())) - (n - 1) if step == 5 else 100.0
                data[sym] = [
                    SimpleNamespace(timestamp=start + timedelta(minutes=step * k), open=base + k - 0.01, high=base + k + 0.02,
                                    low=base + k - 0.02, close=base + k, volume=1000.0)
                    for k in range(390 // step) if not (sym == "BBB" and k < 60 // step)  # BBB doesn't trade until 10:30
                ]
        return SimpleNamespace(data=data)

    def get_stock_quotes(self, request: Any) -> SimpleNamespace:
        self.quote_requests += 1
        return SimpleNamespace(data={s: [SimpleNamespace(bid_price=99.99, ask_price=100.01)] for s in request.symbol_or_symbols})


def _provider(tmp_path: Path, data: FakeData) -> AlpacaHistoryProvider:
    history = IndexHistory({"SPX": ["AAA", "BBB", "CCC"], "NDX": []}, DAYS[-1], [])
    return AlpacaHistoryProvider(FakeTrading(), data, history, tmp_path, log=lambda _: None)


def test_download_fills_the_cache_and_a_second_run_downloads_nothing(tmp_path: Path) -> None:
    data = FakeData()
    _provider(tmp_path, data).download(DAYS[30], DAYS[-1], workers=2)
    requests = data.quote_requests

    provider = _provider(tmp_path, data)
    provider.download(DAYS[30], DAYS[-1], workers=2)

    assert data.quote_requests == requests
    assert provider.prices(["AAA"], DAYS[35], 5)["AAA"] == [131.0, 132.0, 133.0, 134.0, 135.0]
    assert provider.spreads(["AAA"], DAYS[35], 20)["AAA"] == pytest.approx([2.0] * 20)


def test_download_fetches_each_day_only_the_symbols_that_day_needs(tmp_path: Path) -> None:
    history = IndexHistory({"SPX": ["AAA", "BBB", "DDD"], "NDX": []}, DAYS[-1], [IndexChange(DAYS[60], "SPX", "DDD", "CCC")])
    provider = AlpacaHistoryProvider(FakeTrading(), FakeData(), history, tmp_path, log=lambda _: None)
    provider.download(DAYS[30], DAYS[-1], workers=2)

    def bars(d: date) -> set[str]:
        with gzip.open(tmp_path / "market" / "stocks" / "bars5" / f"{d.isoformat()}.json.gz", "rt") as f:
            return set(json.load(f))

    def spreads(d: date) -> set[str]:
        return set(provider._spreads.load(SPREAD_KIND, d) or {})

    assert bars(DAYS[59]) == {"AAA", "BBB", "CCC"}
    assert bars(DAYS[60]) == {"AAA", "BBB", "CCC", "DDD"}  # CCC can still be sold on its first day out
    assert bars(DAYS[61]) == {"AAA", "BBB", "DDD"}
    assert "DDD" not in spreads(DAYS[30]) and "DDD" in spreads(DAYS[40])  # DDD's first screens read DAYS[40]
    assert "CCC" not in spreads(DAYS[62])


def test_minute_bars_download_into_their_own_folder(tmp_path: Path) -> None:
    provider = _provider(tmp_path, FakeData())
    provider.download_minute_bars(DAYS[40], DAYS[41], workers=1)

    with gzip.open(tmp_path / "market" / "stocks" / "bars1" / f"{DAYS[41].isoformat()}.json.gz", "rt") as f:
        bars = json.load(f)
    assert set(bars) == {"AAA", "BBB", "CCC", "SPY", "QQQ", *BASKET_ETFS, *LEVERED_ETFS}
    assert len(bars["AAA"]) == 390
    assert bars["AAA"][2] == pytest.approx([101.99, 102.02, 101.98, 102.0, 1000.0])
    assert bars["BBB"][59] is None and bars["BBB"][60] is not None
    assert not {"bars5", "daily"} & {p.name for p in (tmp_path / "market" / "stocks").iterdir()}  # no other bars written
    assert provider.spreads(["SPY", "QQQ"], DAYS[41], 2) == {"SPY": pytest.approx([2.0] * 2), "QQQ": pytest.approx([2.0] * 2)}


def test_minute_bars_download_tops_up_cached_days_with_missing_etfs(tmp_path: Path) -> None:
    path = tmp_path / "market" / "stocks" / "bars1" / f"{DAYS[41].isoformat()}.json.gz"
    path.parent.mkdir(parents=True)
    with gzip.open(path, "wt") as f:
        json.dump({"AAA": [[1.0, 1.0, 1.0, 1.0, 1.0]], "SPY": [[2.0, 2.0, 2.0, 2.0, 2.0]]}, f)
    data = FakeData()
    _provider(tmp_path, data).download_minute_bars(DAYS[41], DAYS[41], workers=1)

    with gzip.open(path, "rt") as f:
        bars = json.load(f)
    assert bars["AAA"] == [[1.0, 1.0, 1.0, 1.0, 1.0]] and bars["SPY"] == [[2.0, 2.0, 2.0, 2.0, 2.0]]  # cached rows kept
    assert set(bars) == {"AAA", "SPY", "QQQ", *BASKET_ETFS, *LEVERED_ETFS} and len(bars["IWM"]) == 390


def test_decisions_use_the_last_trade_before_and_fill_at_the_first_trade_after(tmp_path: Path) -> None:
    provider = _provider(tmp_path, FakeData())
    provider.download(DAYS[30], DAYS[-1], workers=1)

    points = provider.decision_prices(["AAA", "BBB"], DAYS[40], 60)

    assert points[0].at == datetime.combine(DAYS[40], time(10, 30), EASTERN)
    base = 140.0 - 77  # AAA's 5-minute bars rise by 1 a bar to its daily close, 140
    assert points[0].decide == {"AAA": base + 11}  # close of the 10:25 bar; BBB has no trade yet
    assert points[0].fill["AAA"] == pytest.approx(base + 11.99)  # open of the 10:30 bar
    assert "BBB" in points[0].fill
    assert points[-1].at == datetime.combine(DAYS[40], time(15, 30), EASTERN)


def test_a_price_break_restarts_history_and_leaves_the_break_day_unpriced(tmp_path: Path) -> None:
    history = IndexHistory({"SPX": ["AAA", "BBB", "CCC"], "NDX": []}, DAYS[-1], [])
    provider = AlpacaHistoryProvider(FakeTrading(), FakeData(), history, tmp_path, log=lambda _: None, price_breaks={"AAA": [DAYS[40]]})
    provider.download(DAYS[30], DAYS[-1], workers=1)

    assert provider.prices(["AAA"], DAYS[39], 5)["AAA"] == [135.0, 136.0, 137.0, 138.0, 139.0]  # before: untouched
    assert provider.prices(["AAA"], DAYS[41], 5)["AAA"] == [140.0, 141.0]  # after: starts at the break
    assert "AAA" not in provider.decision_prices(["AAA", "BBB"], DAYS[40], 60)[0].decide  # sold at the last close
    assert "AAA" in provider.decision_prices(["AAA", "BBB"], DAYS[41], 60)[0].decide


def test_a_daily_close_far_from_the_last_5_minute_close_is_replaced_by_it(tmp_path: Path) -> None:
    provider = _provider(tmp_path, FakeData())
    provider.download(DAYS[40], DAYS[41], workers=1)
    path = tmp_path / "market" / "stocks" / "daily" / f"{DAYS[41].isoformat()}.json.gz"
    with gzip.open(path, "rt") as f:
        daily = json.load(f)
    daily["AAA"][0] = 150.0  # a bad print: the intraday bars end at 141
    with gzip.open(path, "wt") as f:
        json.dump(daily, f)

    assert AlpacaHistoryProvider(FakeTrading(), FakeData(), IndexHistory({"SPX": ["AAA"], "NDX": []}, DAYS[-1], []), tmp_path,
                                 log=lambda _: None).prices(["AAA"], DAYS[41], 2)["AAA"] == [140.0, 141.0]


def test_a_stock_missing_most_of_its_bars_is_not_priced_intraday(tmp_path: Path) -> None:
    provider = _provider(tmp_path, FakeData())
    provider.download(DAYS[40], DAYS[40], workers=1)
    path = tmp_path / "market" / "stocks" / "bars5" / f"{DAYS[40].isoformat()}.json.gz"
    with gzip.open(path, "rt") as f:
        bars = json.load(f)
    bars["AAA"] = [bars["AAA"][0]] + [None] * 77  # a vendor gap: one bar all day
    with gzip.open(path, "wt") as f:
        json.dump(bars, f)

    point = provider.decision_prices(["AAA", "CCC"], DAYS[40], 60)[0]

    assert "AAA" not in point.decide and "CCC" in point.decide


def test_backtest_runs_on_the_history_cache(tmp_path: Path) -> None:
    provider = _provider(tmp_path, FakeData())
    provider.download(DAYS[-3], DAYS[-1], workers=1)

    result = run_backtest(provider, REBOUND, DAYS[-3], DAYS[-1], interval_minutes=60, cost_bps=0.0, benchmark="SPY")  # plumbing, not economics

    assert [d.day for d in result.daily] == DAYS[-3:]
    assert result.daily[0].fills > 0
    spy = provider.prices(["SPY"], DAYS[-1], 4)["SPY"]  # the download caches the benchmark too
    assert [d.benchmark_return for d in result.daily] == pytest.approx([b / a - 1 for a, b in zip(spy, spy[1:])])
    assert {"benchmark_total_return", "excess_annual_return", "information_ratio"} <= set(result.summary)


def test_no_code_builds_paths_outside_the_data_layout() -> None:
    """Folders come from data/paths.py; the pre-2026-12-05 layout's names must not come back."""
    repo = Path(__file__).resolve().parent.parent
    old = ['/ "history"', '"spreads_history"', "DEFAULT_DATA_DIR", '/ "options" /']
    offenders = [f"{p.relative_to(repo).as_posix()}: {o}" for d in ("src", "scripts") for p in (repo / d).rglob("*.py")
                 if p.name != "migrate_data_layout.py"  # it moves the old folders, so it names them
                 for o in old if o in p.read_text(encoding="utf-8")]
    assert offenders == []
