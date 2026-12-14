"""How live trading is going: phone alerts, the end-of-day summary and the dashboard.

    python -m ultralisk.report                    # rebuild the dashboard for the live strategy
    python -m ultralisk.report --strategy NAME    # another strategy's days
    python -m ultralisk.report --summary DAY      # print one day's summary (YYYY-MM-DD)

Everything is read from the live run's records under `<data dir>/runs/stocks/`: the decisions journal
(`decisions/<day>.jsonl`, whose last line is the close: equity, cash, positions), the fills
(`fills/<day>.json`) and the log (`logs/<day>.log`; days before the journal's close line existed
take the closing equity from the log). The dashboard is one self-contained HTML file,
`runs/stocks/dashboard.html`, compared with QQQ and SPY closes from Alpaca.

Alerts go to ntfy (https://ntfy.sh, a free push service with a phone app) when the user env var
`ULTRALISK_NTFY_TOPIC` is set; anyone who knows the topic name can read it, so pick a long random one.
`ULTRALISK_NTFY_SERVER` points at a self-hosted server instead. Unset: no alerts.
"""

import argparse
import ast
import html
import json
import logging
import os
import re
import sys
import urllib.request
import webbrowser
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any

from ultralisk.data.paths import DATA_DIR, DataPaths

log = logging.getLogger("ultralisk.report")

BENCHMARKS = ("QQQ", "SPY")
_CLOSE_LOG = re.compile(r" close: equity ([\d.]+), cash [\d.-]+, positions (\{.*\})")
_PROBLEM_LOG = re.compile(r" (WARNING|ERROR) (.*)")


# --- alerts ---


def notify(title: str, message: str, urgent: bool = False,
           send: Callable[[urllib.request.Request], Any] = lambda r: urllib.request.urlopen(r, timeout=10)) -> bool:
    """Push `message` to the phone. Returns whether it was sent. Never raises: an alert that
    can't be delivered must not stop a trading day."""
    topic = os.environ.get("ULTRALISK_NTFY_TOPIC")
    if not topic:
        return False
    server = os.environ.get("ULTRALISK_NTFY_SERVER", "https://ntfy.sh").rstrip("/")
    request = urllib.request.Request(
        f"{server}/{topic}", data=message.encode("utf-8"), method="POST",
        headers={"Title": title, "Priority": "high" if urgent else "default", "Tags": "warning" if urgent else "chart_with_upwards_trend"},
    )
    try:
        send(request)
        return True
    except Exception:
        log.exception("could not send the alert %r", title)
        return False


# --- one day's records ---


@dataclass
class Day:
    day: date
    strategy: str
    first_equity: float | None  # the first equity the journal saw (before that day's first check order)
    close_equity: float | None
    positions: dict[str, float] = field(default_factory=dict)
    fills: list[dict[str, Any]] = field(default_factory=list)
    problems: list[str] = field(default_factory=list)  # order errors and the log's warnings/errors
    dry_run: bool = False


def load_day(data_dir: Path, day: date) -> Day | None:
    """The day's records, or None if the live run left no journal that day."""
    runs = DataPaths(data_dir).runs("stocks")
    journal = runs / "decisions" / f"{day.isoformat()}.jsonl"
    if not journal.exists():
        return None
    records = [json.loads(line) for line in journal.read_text(encoding="utf-8").splitlines() if line.strip()]
    if not records:
        return None
    close = next((r for r in reversed(records) if r.get("close")), None)
    result = Day(
        day=day,
        strategy=records[0].get("strategy", ""),
        first_equity=next((r["equity"] for r in records if r.get("equity") is not None), None),
        close_equity=close["equity"] if close else None,
        positions=close.get("positions", {}) if close else {},
        dry_run=bool(close and close.get("dry_run")),
    )
    fills_path = runs / "fills" / f"{day.isoformat()}.json"
    if fills_path.exists():
        result.fills = json.loads(fills_path.read_text(encoding="utf-8"))
    result.problems = [f"order {o['symbol']} {o['quantity']}: {o['error']}" for r in records for o in r.get("orders", []) if o.get("error")]
    log_path = runs / "logs" / f"{day.isoformat()}.log"
    if log_path.exists():
        for line in log_path.read_text(encoding="utf-8").splitlines():
            if close is None and (m := _CLOSE_LOG.search(line)):
                result.close_equity, result.positions = float(m.group(1)), ast.literal_eval(m.group(2))
            if (m := _PROBLEM_LOG.search(line)) and not m.group(2).startswith("order failed"):  # order errors are listed above
                result.problems.append(m.group(2))
    return result


def load_days(data_dir: Path, strategy: str) -> list[Day]:
    """Every day the live run traded `strategy`, in date order."""
    folder = DataPaths(data_dir).runs("stocks") / "decisions"
    days = [load_day(data_dir, date.fromisoformat(p.stem)) for p in sorted(folder.glob("*.jsonl"))]
    return [d for d in days if d is not None and d.strategy == strategy and not d.dry_run]


def slippage_dollars(fill: dict[str, Any]) -> float:
    """What a fill cost against the price seen when deciding (positive = worse)."""
    if fill.get("slippage_bps") is None or not fill.get("fill_price"):
        return 0.0
    return fill["slippage_bps"] / 1e4 * fill["fill_price"] * fill["filled_quantity"]


def day_summary(today: Day, previous_close: float | None) -> str:
    """A few lines for the phone: equity and the day's change, trades, fill cost, problems."""
    start = previous_close or today.first_equity
    lines = []
    if today.close_equity is not None:
        change = f" ({today.close_equity / start - 1:+.2%})" if start else ""
        lines.append(f"Equity ${today.close_equity:,.2f}{change}")
    filled = [f for f in today.fills if f.get("filled_quantity")]
    bps = [f["slippage_bps"] for f in filled if f.get("slippage_bps") is not None]
    lines.append(f"{len(filled)} of {len(today.fills)} orders filled"
                 + (f", fill cost {sum(bps) / len(bps):+.1f} bps avg ({_money(sum(map(slippage_dollars, filled)))}) vs decision prices" if bps else ""))
    held = ", ".join(f"{q:g} {s}" for s, q in today.positions.items() if q)
    lines.append(f"Holding {held}" if held else "Flat overnight")
    if today.problems:
        lines.append(f"{len(today.problems)} problem(s): " + "; ".join(today.problems[:3]))
    return "\n".join(lines)


# --- dashboard ---


def _eastern_time(stamp: str | None) -> str:
    from ultralisk.data.alpaca import EASTERN

    return datetime.fromisoformat(stamp).astimezone(EASTERN).strftime("%H:%M:%S") if stamp else "–"


def _money(x: float) -> str:
    return f"{'-' if x < 0 else '+'}${abs(x):,.2f}"


def _fmt_pct(x: float | None) -> str:
    return "" if x is None else f"{x:+.2%}"


def _growth(days: list[Day], bench: dict[str, dict[date, float]]) -> tuple[list[str], dict[str, list[float | None]]]:
    """Each series as growth of 1 from the close before the first day: the account from its first
    equity, each benchmark from its previous close."""
    before_first = [d for c in bench.values() for d in c if d < days[0].day]
    labels = [(max(before_first).isoformat() if before_first else "") + " start"] + [d.day.isoformat() for d in days]
    start = days[0].first_equity
    series: dict[str, list[float | None]] = {
        "Account": [1.0] + [d.close_equity / start if d.close_equity and start else None for d in days]}
    for sym, closes in bench.items():
        before = [c for d, c in sorted(closes.items()) if d < days[0].day]
        base = before[-1] if before else None
        series[sym] = [1.0] + [closes[d.day] / base if base and d.day in closes else None for d in days]
    return labels, series


def dashboard_html(strategy: str, days: list[Day], bench: dict[str, dict[date, float]], built: str) -> str:
    """The dashboard as one HTML page (no external files)."""
    esc = html.escape
    if not days:
        return f"<!DOCTYPE html><meta charset=utf-8><title>Ultralisk</title><p>No live days for {esc(strategy)} yet.</p>"
    labels, series = _growth(days, bench)
    final = {name: next((v for v in reversed(vals) if v is not None), None) for name, vals in series.items()}
    fills = [f | {"day": d.day} for d in days for f in d.fills if f.get("filled_quantity")]
    bps = [f["slippage_bps"] for f in fills if f.get("slippage_bps") is not None]
    last = days[-1]
    tiles = [
        ("Equity", f"${last.close_equity:,.2f}" if last.close_equity else "–", f"after {len(days)} day(s), from ${days[0].first_equity:,.2f}" if days[0].first_equity else ""),
        ("Account", _fmt_pct(final["Account"] - 1 if final["Account"] else None), "since the start"),
        *((sym, _fmt_pct(final[sym] - 1 if final.get(sym) else None), "same days, held") for sym in BENCHMARKS if sym in series),
        ("Fill cost", f"{sum(bps) / len(bps):+.1f} bps" if bps else "–", f"avg of {len(bps)} fills vs decision price, {_money(sum(map(slippage_dollars, fills)))} total"),
    ]

    def change(name: str, i: int) -> float | None:  # since the previous row (spans any day without a record)
        a, b = series.get(name, [None] * (i + 2))[i], series.get(name, [None] * (i + 2))[i + 1]
        return b / a - 1 if a and b else None

    rows = []
    for i, d in enumerate(days):
        filled = [f for f in d.fills if f.get("filled_quantity")]
        day_bps = [f["slippage_bps"] for f in filled if f.get("slippage_bps") is not None]
        rows.append("<tr>" + "".join(f"<td>{c}</td>" for c in [
            d.day.isoformat(), f"${d.close_equity:,.2f}" if d.close_equity else "–",
            *(_fmt_pct(change(name, i)) for name in ("Account", *BENCHMARKS)), f"{len(filled)}/{len(d.fills)}",
            f"{sum(day_bps) / len(day_bps):+.1f}" if day_bps else "–",
            esc(", ".join(f"{q:g} {s}" for s, q in d.positions.items() if q) or "flat"),
            esc("; ".join(d.problems)) or "–"]) + "</tr>")

    trade_rows = "".join("<tr>" + "".join(f"<td>{c}</td>" for c in [
        f["day"].isoformat(), _eastern_time(f.get("filled_at")), esc(f["side"]), f"{f['filled_quantity']:g}", esc(f["symbol"]),
        f"{f['decision_price']:.2f}" if f.get("decision_price") else "–", f"{f['fill_price']:.2f}" if f.get("fill_price") else "–",
        f"{f['slippage_bps']:+.1f}" if f.get("slippage_bps") is not None else "–", _money(slippage_dollars(f))]) + "</tr>"
        for f in reversed(fills))

    data = json.dumps({"labels": labels, "series": series})
    tile_html = "".join(f'<div class="tile"><div class="k">{esc(k)}</div><div class="v">{esc(v)}</div><div class="s">{esc(s)}</div></div>' for k, v, s in tiles)
    bench_heads = "".join(f"<th>{s}</th>" for s in BENCHMARKS)
    return _PAGE.format(strategy=esc(strategy), built=esc(built), tiles=tile_html, data=data, rows="".join(reversed(rows)),
                        trades=trade_rows or '<tr><td colspan="9">No fills yet</td></tr>', bench_heads=bench_heads)


_PAGE = """<!DOCTYPE html>
<html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1">
<title>Ultralisk – {strategy}</title>
<style>
.viz-root {{ color-scheme: light; --surface-1:#ffffff; --surface-2:#f6f6f4; --text-primary:#191919; --text-secondary:#666666;
  --grid:#e4e4e4; --series-1:#257de0; --series-2:#f47230; --series-3:#00b894; }}
@media (prefers-color-scheme: dark) {{ .viz-root {{ color-scheme: dark; --surface-1:#191919; --surface-2:#232323; --text-primary:#efefef;
  --text-secondary:#9c9c9c; --grid:#333333; --series-1:#338ced; --series-2:#e76624; --series-3:#00a888; }} }}
body {{ margin:0; }}
.viz-root {{ background:var(--surface-1); color:var(--text-primary); font:14px/1.45 system-ui, sans-serif; padding:24px; max-width:1100px; margin:0 auto; }}
h1 {{ font-size:20px; margin:0 0 2px; }} h2 {{ font-size:16px; margin:28px 0 8px; }}
.sub {{ color:var(--text-secondary); margin-bottom:18px; }}
.tiles {{ display:flex; flex-wrap:wrap; gap:12px; }}
.tile {{ background:var(--surface-2); border-radius:8px; padding:12px 16px; min-width:150px; flex:1; }}
.tile .k {{ color:var(--text-secondary); font-size:12px; }} .tile .v {{ font-size:22px; font-weight:600; font-variant-numeric:tabular-nums; }}
.tile .s {{ color:var(--text-secondary); font-size:12px; }}
.chart {{ position:relative; }} svg {{ width:100%; height:auto; display:block; }}
.legend {{ display:flex; gap:16px; color:var(--text-secondary); font-size:12px; margin:8px 0; }}
.legend i {{ display:inline-block; width:14px; height:2px; vertical-align:middle; margin-right:6px; }}
.tip {{ position:absolute; pointer-events:none; background:var(--surface-1); border:1px solid var(--grid); border-radius:6px;
  padding:6px 10px; font-size:12px; display:none; white-space:nowrap; box-shadow:0 2px 8px rgba(0,0,0,.12); }}
.tip b {{ font-variant-numeric:tabular-nums; }}
table {{ border-collapse:collapse; width:100%; font-size:13px; font-variant-numeric:tabular-nums; }}
th, td {{ text-align:left; padding:6px 8px; border-bottom:1px solid var(--grid); vertical-align:top; }}
th {{ color:var(--text-secondary); font-weight:500; }}
.wrap {{ overflow-x:auto; }}
</style></head>
<body><div class="viz-root">
<h1>Ultralisk – {strategy}</h1>
<div class="sub">Live (paper) record · built {built} · closes as of each day's 16:00</div>
<div class="tiles">{tiles}</div>
<h2>Growth of $1 since the start</h2>
<div class="legend" id="legend"></div>
<div class="chart" id="chart"><div class="tip" id="tip"></div></div>
<h2>Days</h2>
<div class="wrap"><table><thead><tr><th>Day</th><th>Close equity</th><th>Account</th>{bench_heads}<th>Filled</th><th>Slippage bps</th><th>Held overnight</th><th>Problems</th></tr></thead>
<tbody>{rows}</tbody></table></div>
<h2>Fills</h2>
<div class="wrap"><table><thead><tr><th>Day</th><th>Time (ET)</th><th>Side</th><th>Qty</th><th>Symbol</th><th>Decision</th><th>Fill</th><th>Slippage bps</th><th>Cost</th></tr></thead>
<tbody>{trades}</tbody></table></div>
</div>
<script>
const D = {data};
const names = Object.keys(D.series), colors = names.map((_, i) => `var(--series-${{i + 1}})`);
const W = 1000, H = 320, L = 56, R = 90, T = 12, B = 28, n = D.labels.length;
const vals = names.flatMap(k => D.series[k]).filter(v => v !== null);
let lo = Math.min(...vals), hi = Math.max(...vals); const pad = Math.max((hi - lo) * 0.1, 0.005); lo -= pad; hi += pad;
const x = i => L + (n > 1 ? i * (W - L - R) / (n - 1) : 0), y = v => T + (hi - v) * (H - T - B) / (hi - lo);
const ns = "http://www.w3.org/2000/svg", el = (t, a) => {{ const e = document.createElementNS(ns, t); for (const k in a) e.setAttribute(k, a[k]); return e; }};
const svg = el("svg", {{viewBox: `0 0 ${{W}} ${{H}}`, role: "img", "aria-label": "Growth of $1: account vs benchmarks"}});
const raw = (hi - lo) / 5, mag = 10 ** Math.floor(Math.log10(raw));
const tick = [1, 2, 2.5, 5, 10].map(m => m * mag).find(t => t >= raw);
for (let v = Math.ceil(lo / tick) * tick; v <= hi + 1e-12; v += tick) {{
  svg.append(el("line", {{x1: L, x2: W - R, y1: y(v), y2: y(v), stroke: "var(--grid)", "stroke-width": 1}}));
  const t = el("text", {{x: L - 8, y: y(v) + 4, "text-anchor": "end", "font-size": 11, fill: "var(--text-secondary)"}});
  t.textContent = ((v - 1) * 100).toFixed(tick * 100 < 1 ? 1 : 0) + "%"; svg.append(t);
}}
const step = Math.max(1, Math.ceil(n / 8));
D.labels.forEach((lab, i) => {{ if (i % step && i !== n - 1) return;
  const t = el("text", {{x: x(i), y: H - 8, "text-anchor": "middle", "font-size": 11, fill: "var(--text-secondary)"}});
  t.textContent = i ? lab.slice(5, 10) : "start"; svg.append(t); }});
const ends = [];
names.forEach((k, s) => {{
  const pts = D.series[k].map((v, i) => v === null ? null : [x(i), y(v)]).filter(Boolean);
  if (!pts.length) return;
  svg.append(el("path", {{d: "M" + pts.map(p => p.join(",")).join("L"), fill: "none", stroke: colors[s], "stroke-width": 2,
    "stroke-linejoin": "round", "stroke-linecap": "round"}}));
  const p = pts[pts.length - 1];
  svg.append(el("circle", {{cx: p[0], cy: p[1], r: 4, fill: colors[s], stroke: "var(--surface-1)", "stroke-width": 2}}));
  ends.push([p[1], k]);
}});
ends.sort((a, b) => a[0] - b[0]); for (let i = 1; i < ends.length; i++) ends[i][0] = Math.max(ends[i][0], ends[i - 1][0] + 14);
ends.forEach(([yy, k]) => {{ const t = el("text", {{x: W - R + 10, y: yy + 4, "font-size": 12, fill: "var(--text-primary)"}}); t.textContent = k; svg.append(t); }});
const hair = el("line", {{y1: T, y2: H - B, stroke: "var(--text-secondary)", "stroke-width": 1, visibility: "hidden"}}); svg.append(hair);
const chart = document.getElementById("chart"), tip = document.getElementById("tip"); chart.prepend(svg);
names.forEach((k, s) => {{ const sp = document.createElement("span"), i = document.createElement("i"); i.style.background = colors[s];
  sp.append(i, document.createTextNode(k)); document.getElementById("legend").append(sp); }});
svg.addEventListener("pointermove", ev => {{
  const r = svg.getBoundingClientRect(), px = (ev.clientX - r.left) * W / r.width;
  const i = Math.max(0, Math.min(n - 1, Math.round(n > 1 ? (px - L) * (n - 1) / (W - L - R) : 0)));
  hair.setAttribute("x1", x(i)); hair.setAttribute("x2", x(i)); hair.setAttribute("visibility", "visible");
  tip.replaceChildren(); const h = document.createElement("div"); h.textContent = D.labels[i]; tip.append(h);
  names.forEach(k => {{ const v = D.series[k][i], row = document.createElement("div"), b = document.createElement("b");
    b.textContent = v === null ? "–" : ((v - 1) * 100).toFixed(2) + "%"; row.append(b, document.createTextNode(" " + k)); tip.append(row); }});
  tip.style.display = "block";
  const left = x(i) * r.width / W; tip.style.left = (left > r.width / 2 ? left - tip.offsetWidth - 12 : left + 12) + "px"; tip.style.top = "8px";
}});
svg.addEventListener("pointerleave", () => {{ hair.setAttribute("visibility", "hidden"); tip.style.display = "none"; }});
</script></body></html>
"""


def benchmark_closes(days: list[Day]) -> dict[str, dict[date, float]]:
    """QQQ and SPY adjusted daily closes from Alpaca over the days, plus the close before the first."""
    from ultralisk.data.alpaca import AlpacaDataProvider

    provider = AlpacaDataProvider.from_env()
    sessions = provider.trading_days(days[0].day - timedelta(days=10), days[-1].day)
    sessions = sessions[max(0, sessions.index(days[0].day) - 1):] if days[0].day in sessions else sessions
    closes = provider.prices(list(BENCHMARKS), sessions[-1], len(sessions))
    return {sym: dict(zip(sessions[-len(c):], c)) for sym, c in closes.items()}


def write_dashboard(strategy: str, data_dir: Path = DATA_DIR) -> Path:
    """Rebuild `runs/stocks/dashboard.html` and return its path."""
    days = load_days(data_dir, strategy)
    bench = benchmark_closes(days) if days else {}
    path = DataPaths(data_dir).runs("stocks") / "dashboard.html"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(dashboard_html(strategy, days, bench, datetime.now().strftime("%Y-%m-%d %H:%M")), encoding="utf-8")
    return path


def finish_day(strategy: str, day: date, data_dir: Path = DATA_DIR) -> None:
    """After a live day: push its summary and rebuild the dashboard. Never raises, so a report
    problem can't make the scheduler rerun a finished trading day."""
    try:
        days = [d for d in load_days(data_dir, strategy) if d.day <= day]
        if not days or days[-1].day != day:
            return  # market closed: nothing traded
        notify(f"Ultralisk {day.isoformat()}", day_summary(days[-1], days[-2].close_equity if len(days) > 1 else None),
               urgent=bool(days[-1].problems))
        log.info("dashboard: %s", write_dashboard(strategy, data_dir))
    except Exception:
        log.exception("end-of-day report failed")


def main(argv: list[str] | None = None) -> int:
    from ultralisk import strategies

    parser = argparse.ArgumentParser(description="Live trading dashboard and daily summary.")
    parser.add_argument("--strategy", choices=sorted(strategies.STRATEGIES), default=strategies.LIVE_STRATEGY)
    parser.add_argument("--summary", type=date.fromisoformat, help="print this day's summary instead")
    parser.add_argument("--open", action="store_true", help="open the dashboard in the browser")
    args = parser.parse_args(argv)
    if args.summary:
        days = [d for d in load_days(DATA_DIR, args.strategy) if d.day <= args.summary]
        if not days or days[-1].day != args.summary:
            print(f"no live record for {args.strategy} on {args.summary}")
            return 1
        print(day_summary(days[-1], days[-2].close_equity if len(days) > 1 else None))
        return 0
    path = write_dashboard(args.strategy)
    print(path)
    if args.open:
        webbrowser.open(path.resolve().as_uri())
    return 0


if __name__ == "__main__":
    sys.exit(main())
