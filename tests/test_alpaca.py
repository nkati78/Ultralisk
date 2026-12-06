"""Alpaca integration, tested against fake clients (no network, no keys)."""

import io
import json
import random
from datetime import UTC, date, datetime, time, timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import openpyxl
import pytest

from ultralisk.data.alpaca import EASTERN, SPREAD_SAMPLE_TIMES, AlpacaDataProvider, quoted_spread_bps
from ultralisk.data.holdings import parse_qqq_holdings, parse_spy_holdings
from ultralisk.data.store import LocalStore
from ultralisk.execution.alpaca import AlpacaBroker
from ultralisk.pipeline.state import PipelineState
from ultralisk.pipeline.strategy import build_premarket_pipeline
from ultralisk.strategies import REBOUND

HOLIDAY = date(2025, 7, 4)  # a Friday
TODAY = date(2025, 9, 2)


def _is_trading_day(d: date) -> bool:
    return d.weekday() < 5 and d != HOLIDAY


class FakeTradingClient:
    def __init__(self) -> None:
        self.orders: list[Any] = []
        self.held: dict[str, float] = {}

    def get_calendar(self, request: Any) -> list[SimpleNamespace]:
        days = (request.start + timedelta(days=i) for i in range((request.end - request.start).days + 1))
        return [SimpleNamespace(date=d) for d in days if _is_trading_day(d)]

    def get_all_positions(self) -> list[SimpleNamespace]:
        return [SimpleNamespace(symbol=s, qty=str(q), asset_class="us_equity") for s, q in self.held.items()]

    def submit_order(self, request: Any) -> SimpleNamespace:
        self.orders.append(request)
        return SimpleNamespace(id=f"order-{len(self.orders)}")


class FakeDataClient:
    """Daily bars: a seeded random walk per symbol. Quotes: a fixed spread per symbol."""

    def __init__(self, spreads_bps: dict[str, float | None]) -> None:
        self.spreads_bps = spreads_bps
        self.bar_requests: list[Any] = []
        self.quote_requests: list[Any] = []

    def get_stock_bars(self, request: Any) -> SimpleNamespace:
        self.bar_requests.append(request)
        data = {}
        for sym in request.symbol_or_symbols:
            rng = random.Random(sym)
            price, bars = 100.0, []
            day = date(2024, 1, 1)  # fixed start, so every request sees the same history
            while day <= request.end.date():
                if _is_trading_day(day):
                    price *= 1 + rng.gauss(0, 0.02)
                    if day >= request.start.date():
                        stamp = datetime.combine(day, time(), EASTERN).astimezone(UTC)
                        bars.append(SimpleNamespace(timestamp=stamp, close=price, volume=2_000_000.0))
                day += timedelta(days=1)
            data[sym] = bars
        return SimpleNamespace(data=data)

    def get_stock_quotes(self, request: Any) -> SimpleNamespace:
        self.quote_requests.append(request)
        data = {}
        for sym in request.symbol_or_symbols:
            bps = self.spreads_bps.get(sym)
            if bps is not None:
                half = 100.0 * bps / 20_000
                data[sym] = [SimpleNamespace(bid_price=100.0 - half, ask_price=100.0 + half)]
        return SimpleNamespace(data=data)


def _provider(tmp_path: Path, data: FakeDataClient, members: dict[str, list[str]] | None = None) -> AlpacaDataProvider:
    return AlpacaDataProvider(
        FakeTradingClient(), data, LocalStore(tmp_path),
        fetch_members=lambda: members or {"SPX": ["AAA", "BBB"], "NDX": ["BBB", "CCC"]},
        today=lambda: TODAY,
    )


# --- holdings ---

def test_spy_holdings_keep_stock_tickers_only() -> None:
    book = openpyxl.Workbook()
    for row in [
        ("Fund Name:", "SPDR S&P 500"), ("Holdings:", "As of 30-Nov-2026"), (None, None),
        ("Name", "Ticker", "Identifier"),
        ("APPLE INC", "AAPL", "037833100"), ("BERKSHIRE HATHAWAY CL B", "BRK.B", "084670702"),
        ("CONTRA HOLOGIC", "2602335D", "436CVR021"), ("US DOLLAR", "-", "-"),
        (None, None), ("Disclaimer text", "NOTE"),
    ]:
        book.active.append(row)
    buffer = io.BytesIO()
    book.save(buffer)

    assert parse_spy_holdings(buffer.getvalue()) == ["AAPL", "BRK.B"]


def test_qqq_holdings_keep_common_stock_only() -> None:
    payload = json.dumps({"holdings": [
        {"ticker": "AAPL", "securityTypeName": "Common Stock"},
        {"ticker": "ASML", "securityTypeName": "American Depository Receipt"},
        {"ticker": "NQZ6", "securityTypeName": "Index Future"},
        {"ticker": None, "securityTypeName": "Currency"},
    ]}).encode()

    assert parse_qqq_holdings(payload) == ["AAPL"]


def test_index_membership_snapshots_are_point_in_time(tmp_path: Path) -> None:
    provider = _provider(tmp_path, FakeDataClient({}))
    assert provider.index_constituents("NDX", TODAY) == ["BBB", "CCC"]  # downloaded and saved

    def no_download() -> dict[str, list[str]]:
        raise AssertionError("past dates must use the saved snapshot")

    next_week = AlpacaDataProvider(
        FakeTradingClient(), FakeDataClient({}), LocalStore(tmp_path),
        fetch_members=no_download, today=lambda: TODAY + timedelta(days=7),
    )
    assert next_week.index_constituents("SPX", TODAY + timedelta(days=1)) == ["AAA", "BBB"]
    with pytest.raises(LookupError):
        next_week.index_constituents("SPX", TODAY - timedelta(days=1))  # nothing was saved back then


# --- calendar and bars ---

def test_previous_trading_day_skips_holidays(tmp_path: Path) -> None:
    provider = _provider(tmp_path, FakeDataClient({}))

    assert provider.previous_trading_day(date(2025, 7, 7)) == date(2025, 7, 3)


def test_prices_and_volumes_come_from_one_bar_request_up_to_as_of(tmp_path: Path) -> None:
    data = FakeDataClient({})
    provider = _provider(tmp_path, data)
    as_of = date(2025, 8, 29)

    closes = provider.prices(["AAA", "BBB"], as_of, 20)
    volumes = provider.volumes(["AAA", "BBB"], as_of, 20)

    assert len(data.bar_requests) == 1
    assert data.bar_requests[0].feed.value == "sip" and data.bar_requests[0].adjustment.value == "all"
    assert len(closes["AAA"]) == len(volumes["AAA"]) == 20
    later = provider.prices(["AAA"], date(2025, 9, 30), 60)["AAA"]
    assert closes["AAA"] == later[later.index(closes["AAA"][0]):][:20]  # history unchanged by a later as_of


# --- spreads ---

def test_quoted_spread_bps() -> None:
    assert quoted_spread_bps(99.99, 100.01) == pytest.approx(2.0)
    assert quoted_spread_bps(100.0, 100.0) is None  # locked
    assert quoted_spread_bps(0.0, 1.0) is None


def test_spreads_are_sampled_once_per_day_and_kept_on_disk(tmp_path: Path) -> None:
    data = FakeDataClient({"AAA": 2.0, "BBB": 8.0, "NOQ": None})
    as_of = date(2025, 8, 29)

    first = _provider(tmp_path, data).spreads(["AAA", "BBB", "NOQ"], as_of, 3)
    requests_after_first = len(data.quote_requests)
    second = _provider(tmp_path, data).spreads(["AAA", "BBB", "NOQ"], as_of, 3)

    assert requests_after_first == 3 * len(SPREAD_SAMPLE_TIMES)  # 3 days x sample times, one batch each
    assert len(data.quote_requests) == requests_after_first  # nothing re-sampled, including NOQ
    assert first == second
    assert first["AAA"] == pytest.approx([2.0, 2.0, 2.0])
    assert first["NOQ"] == []


# --- pre-market pipeline on Alpaca data ---

def test_premarket_pipeline_runs_on_alpaca_data(tmp_path: Path) -> None:
    data = FakeDataClient({"AAA": 2.0, "BBB": 3.0, "CCC": 1.5, "WIDE": 12.0})
    provider = _provider(tmp_path, data, members={"SPX": ["AAA", "BBB", "WIDE"], "NDX": ["CCC"]})

    state = build_premarket_pipeline(provider, REBOUND).run(PipelineState(as_of=TODAY))

    assert set(state.combined_signal) == {"AAA", "BBB", "CCC"}
    assert state.excluded == {"WIDE": "spread"}
    assert state.cost_bps["CCC"] == pytest.approx(0.75)


# --- broker ---

def test_broker_submits_day_market_orders_and_refuses_shorts() -> None:
    client = FakeTradingClient()
    client.held = {"AAA": 3.0}
    broker = AlpacaBroker(client)

    broker.submit("BBB", 1.5)
    broker.submit("AAA", -3.0)
    with pytest.raises(ValueError):
        broker.submit("AAA", -3.5)

    assert [(o.symbol, o.qty, o.side.value, o.time_in_force.value) for o in client.orders] == [
        ("BBB", 1.5, "buy", "day"),
        ("AAA", 3.0, "sell", "day"),
    ]


def test_order_history_pages_past_the_500_limit() -> None:
    start = datetime(2026, 12, 2, 9, 30, tzinfo=EASTERN)
    history = [
        SimpleNamespace(
            id=f"id-{i}", symbol="AAA", side=SimpleNamespace(value="buy"), qty="2", filled_qty="2" if i % 2 else "0",
            filled_avg_price="100.5" if i % 2 else None, status=SimpleNamespace(value="filled" if i % 2 else "canceled"),
            submitted_at=start + timedelta(seconds=i + 1), filled_at=start + timedelta(seconds=i + 1) if i % 2 else None,
        )
        for i in range(700)
    ]

    class Client:
        def get_orders(self, request: Any) -> list[SimpleNamespace]:
            return [o for o in history if o.submitted_at > request.after][:request.limit]

    records = AlpacaBroker(Client()).order_history(start)

    assert [r.id for r in records] == [o.id for o in history]
    assert records[1].fill_price == 100.5 and records[1].filled_quantity == 2.0
    assert records[0].fill_price is None and records[0].status == "canceled"
