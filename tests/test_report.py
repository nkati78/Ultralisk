"""The end-of-day summary, alerts and dashboard, read from a live run's records."""

import json
from datetime import date
from pathlib import Path

import pytest

from ultralisk import report

DAY1, DAY2 = date(2026, 12, 14), date(2026, 12, 15)


def _write_day(root: Path, day: date, lines: list[dict], fills: list[dict] | None = None, log: str = "") -> None:
    runs = root / "runs" / "stocks"
    for folder in ("decisions", "fills", "logs"):
        (runs / folder).mkdir(parents=True, exist_ok=True)
    (runs / "decisions" / f"{day}.jsonl").write_text("".join(json.dumps(r) + "\n" for r in lines), encoding="utf-8")
    if fills is not None:
        (runs / "fills" / f"{day}.json").write_text(json.dumps(fills), encoding="utf-8")
    (runs / "logs" / f"{day}.log").write_text(log, encoding="utf-8")


FILL = {"symbol": "TQQQ", "side": "buy", "quantity": 100.0, "filled_quantity": 100.0, "fill_price": 50.0,
        "decision_price": 49.99, "slippage_bps": 2.0, "status": "filled", "filled_at": "2026-12-15T15:00:01+00:00"}


@pytest.fixture
def records(tmp_path: Path) -> Path:
    # day 1: written before the journal had a close line, so equity and positions come from the log
    _write_day(tmp_path, DAY1, [{"time": "t", "strategy": "s", "equity": 10_000.0, "held": 0.0, "orders": []}], [],
               "2026-12-14 15:00:00,1 INFO close: equity 10100.00, cash 0.00, positions {'TQQQ': 200.0}\n")
    _write_day(tmp_path, DAY2, [
        {"time": "t", "strategy": "s", "equity": 10_100.0, "held": 200.0,
         "orders": [{"symbol": "TQQQ", "quantity": 5.0, "error": "rejected"}]},
        {"time": "t", "strategy": "s", "close": True, "dry_run": False, "equity": 9_999.0, "cash": 1.0, "positions": {}},
    ], [FILL], "2026-12-15 10:30:00,1 WARNING no live price or open for QQQ; skipping this check\n"
               "2026-12-15 10:30:00,2 ERROR order failed: TQQQ 5.0\n")
    _write_day(tmp_path, date(2026, 12, 16), [{"time": "t", "strategy": "other", "equity": 1.0}])  # another strategy
    _write_day(tmp_path, date(2026, 12, 17), [{"time": "t", "strategy": "s", "close": True, "dry_run": True, "equity": 1.0}])
    return tmp_path


def test_days_come_from_the_journal_with_the_log_for_older_closes(records: Path) -> None:
    days = report.load_days(records, "s")
    assert [d.day for d in days] == [DAY1, DAY2]  # other strategies and dry runs left out
    assert (days[0].close_equity, days[0].positions) == (10_100.0, {"TQQQ": 200.0})
    assert (days[1].first_equity, days[1].close_equity, days[1].positions) == (10_100.0, 9_999.0, {})
    assert days[1].problems == ["order TQQQ 5.0: rejected", "no live price or open for QQQ; skipping this check"]


def test_summary_reports_the_change_from_the_previous_close_and_fill_cost(records: Path) -> None:
    days = report.load_days(records, "s")
    text = report.day_summary(days[1], days[0].close_equity)
    assert "Equity $9,999.00 (-1.00%)" in text
    assert "1 of 1 orders filled, fill cost +2.0 bps avg (+$1.00)" in text
    assert "Flat overnight" in text and "2 problem(s)" in text
    assert "Holding 200 TQQQ" in report.day_summary(days[0], None)


def test_notify_sends_only_with_a_topic_and_never_raises(monkeypatch: pytest.MonkeyPatch) -> None:
    sent = []
    monkeypatch.delenv("ULTRALISK_NTFY_TOPIC", raising=False)
    assert not report.notify("t", "m", send=sent.append)
    monkeypatch.setenv("ULTRALISK_NTFY_TOPIC", "topic123")
    assert report.notify("Title", "body", urgent=True, send=sent.append)
    assert sent[0].full_url == "https://ntfy.sh/topic123" and sent[0].data == b"body"
    assert sent[0].get_header("Priority") == "high"

    def fail(_: object) -> None:
        raise OSError("offline")
    assert not report.notify("t", "m", send=fail)


def test_dashboard_compares_with_benchmarks_over_the_same_days(records: Path) -> None:
    days = report.load_days(records, "s")
    bench = {"QQQ": {date(2026, 12, 11): 100.0, DAY1: 102.0, DAY2: 101.0}, "SPY": {date(2026, 12, 11): 50.0, DAY1: 50.5, DAY2: 50.5}}
    page = report.dashboard_html("s", days, bench, "now")
    labels, series = report._growth(days, bench)
    assert labels[0] == "2026-12-11 start"
    assert series["Account"] == [1.0, 1.01, 0.9999]
    assert series["QQQ"] == [1.0, 1.02, 1.01]
    assert "+2.00%" in page and "-0.98%" in page  # QQQ on day 1, then day 2 from day 1's close
    assert "10:00:01" in page  # fill time in Eastern
    assert "No live days" in report.dashboard_html("s", [], {}, "now")


def test_finish_day_never_raises(records: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    def broken(*_: object) -> None:
        raise RuntimeError("no network")
    monkeypatch.setattr(report, "write_dashboard", broken)
    report.finish_day("s", DAY2, records)
    report.finish_day("s", date(2026, 12, 25), records)  # no record that day: nothing to do
