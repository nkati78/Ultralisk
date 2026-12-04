# Ultralisk

Quant trading system for cross-sectional factor strategies, trading intraday on live prices. Python 3.11+. Core has no runtime dependencies; the Alpaca integration needs the `alpaca` extra.

Vision, target architecture, engineering standards, and research discipline: @docs/VISION.md

## Commands

```
pip install -e ".[dev]"   # install with dev deps (includes the Alpaca SDK)
pytest                    # run tests (testpaths = tests/)
```

## Architecture

**Hybrid: a daily pre-market spine plus an intraday trading loop on live prices.** Decisions use real-time prices; never wait for the open or close to act on information already available.

### Pre-market pipeline (`src/ultralisk/pipeline/`)

- `orchestrator.py` — `Stage` (name, fn, dependencies) + `Orchestrator`, which orders stages with `graphlib.TopologicalSorter`.
- `state.py` — `PipelineState`: what the pre-market run prepares for one trading day. Uses closes through the *previous* trading day only.
- `strategy.py` — the `Strategy` type (frozen dataclass: name, description, `signals` function `returns_by_id -> {signal: {sid: score}}`, candidate indexes, screen thresholds, IC, horizon, λ, sizing limits) and the building blocks every strategy shares: pure functions (`screen_failure`, `combine`, `expected_returns`, `target_weights`, `trades_to_make`) used by pre-market and intraday, plus `build_premarket_pipeline(provider, strategy)`: universe → symbology → market_data → screen → (cost_model ‖ risk_model ‖ data_lake → signal_lake) → combined_signal → audit. `LOOKBACK_DAYS` (60) and `ADV_DAYS` (20) are data windows shared by all strategies (the history download covers them). The pipeline still assumes long-only, cross-sectional ranking through this optimizer; shorts, pairs or market timing need changes to `target_weights` and `Portfolio`.

### Strategies and research trials

- `strategies.py` — named strategies, `STRATEGIES` registry, `LIVE_STRATEGY`. **`rebound`** (`REBOUND`) is the strategy traded on paper 2026-12-02..03 (paper trading paused from 2026-12-04: the scheduled task is disabled, positions left open, while strategies are researched on the longer history; `Enable-ScheduledTask Ultralisk` resumes it): long-only 5-day reversal on SPX ∪ NDX, IC 0.019, horizon 5, λ 2, ≤10 names, 15% cap, 3% cash, $100 min trade. Backtest, `measure_ic.py` and `live.py` take `--strategy NAME` (default `LIVE_STRATEGY`). New ideas are new `Strategy` objects under new names (`dataclasses.replace` for variants); never edit a strategy in place once it has been traded or tested on validation/holdout, so the trial log still names exactly what ran.
- `backtest/trials.py` — the research trial log `research/trials.jsonl` (committed): one line per backtest run and IC measurement, written by the CLIs (not by `run_backtest`, so tests don't log): time, kind, strategy, all parameters (signal function by name), dates, `periods.touched` (in_sample/validation/holdout/excluded), settings, results, git commit (`+dirty` if code differs from HEAD). Each run prints the trial count and how many trials touched each period. Purpose: with many strategies tried, the winner is judged against the number of trials (e.g. a deflated Sharpe, not built yet) and holdout use stays visible. Commit the log with other work.

### Intraday trading

- `pipeline/intraday.py` — `decide_orders(premarket, strategy, prices, shares, nav, cost_bps) -> Decision` (scores, targets, orders): recomputes the strategy's signals with the live price as today's provisional close and returns share orders for trades of at least the strategy's `min_trade_usd`. Shared by live trading and the backtest. Assumes a margin account: proceeds reusable immediately, intraday round trips allowed, no orders below $2,000 equity.
- `pipeline/portfolio.py` — `Portfolio`: shares + cash; weights derive from live prices, so they drift with price moves. Costs charged in bps of notional.
- `backtest/runner.py` — `run_backtest(provider, strategy, start, end, interval_minutes=5, ...)`: per trading day, pre-market run → at each decision time (the live schedule: open+interval … close−5m) `decide_orders` on the last trade before it, fill at the first trade after it (live fills take seconds), pay the cost. Holdings that left the universe are sold at the first decision, like live; a holding with no trade that day (delisted) uses its last close. Returns daily records + summary (Sharpe, vol, drawdown, turnover).
- `backtest/periods.py` — research split, declared 2026-12-02 before results: `IN_SAMPLE` 2016-04-01..2024-12-31 (adjust freely; extended back from 2021-12-01 on 2026-12-02 before any 2016–2021 data was downloaded — Alpaca SIP data starts Jan 2016, +60 trading days of history), `VALIDATION` 2025 (check a few times), `HOLDOUT` 2026-01-01..2026-09-30 (open once, final verdict — once across all candidate strategies, not once each). Oct–Dec 2026 (`EXCLUDED`) is excluded from verdicts (already seen). `touched(start, end)` names the periods a range overlaps. Never tune on validation or holdout.
- `scripts/measure_ic.py [in_sample|validation|holdout] [--strategy NAME] [--spread]` — rank IC of each signal vs the next 1/5/20-day return; t-stats on non-overlapping days; forward returns stay inside the period. In-sample (no spread screen): reversal_5d +0.019 (t 2.2), momentum_20d −0.008 (t −0.9), old equal blend +0.009 at h=5; a 1-month reversal blend +0.015. So the strategy now uses reversal_5d alone with IC = 0.019 (was an assumed 0.05). The script still reports the retired and candidate signals.
- `scripts/measure_crossover.py [period] [--pairs 5,13 9,21 ...]` — edge per trade of an intraday EMA crossover (5-minute bars, EMAs carried across days, hold while fast > slow, flat at the close, the backtest's fill rule) on NDX members: gross, round-trip cost (full 20-day avg spread), net, t over days, net by year. Logged as a `study` trial (`record_trial` takes a name instead of a `Strategy`). In-sample (trial 2, 2026-12-04): gross 0–1 bps per trade (not significant) vs ~3 bps cost on spread-screened names, net −2 to −3 bps (t −3 to −7) for every pair, negative in almost every year; rejected before building a strategy. Trial 2's logged `excess_*` fields are invalid (compared with the same stock's average bar that day, which has lookahead bias; removed from the script).
- `backtest/__main__.py` — `python -m ultralisk.backtest download|run --start --end [--strategy] [--interval] [--cash] [--cost-bps] [--workers]`; `run` appends to the trial log. **Backtests run on real data only**: `AlpacaHistoryProvider`.
- `data/dummy.py` — `DummyDataProvider`: **test fixture only** (offline, deterministic, no keys). Trading days = weekdays; daily closes; 5-minute bars (09:35–16:00) pinned to each day's close. Point-in-time SPX/NDX membership. Includes a delisted and a late-listed security, a name removed from SPX, NDX-only names, a name in neither index, plus one security failing each screen (ETF, sub-$5, illiquid, small cap, wide spread) and ordinary stocks.

### Data and broker integrations

- `data/base.py` — `DataProvider` / `BacktestDataProvider` Protocols the pipeline and backtest depend on. History methods are batched (`prices`, `volumes`, `spreads` take lists of ids) because real APIs are rate-limited. `security_type`/`shares_outstanding` may return None, which skips that screen. `BacktestDataProvider.decision_prices(ids, day, interval)` → `DecisionPrices` (at, decide, fill) per decision time.
- `data/alpaca.py` — `AlpacaDataProvider`: Alpaca calendar (holidays), adjusted daily SIP bars, spreads sampled from SIP quotes at 13 times/day and cached per day (`spread_times`/`spread_kind` configurable), live IEX prices (`latest_prices`). Free Basic data plan. Security ids = Alpaca symbols.
- `data/membership.py` + `data/index_changes.csv` — point-in-time SPX/NDX membership for backtests: `IndexHistory` rolls a holdings snapshot back through dated changes (effective at the open of their date; ADRs in `ADRS` dropped, as live drops them via QQQ types). The CSV is parsed from Wikipedia's "Historical components" tables by `scripts/fetch_index_changes.py`, committed, and headed `# fetched <date>`: the snapshot used must be on or before that date, since later changes are unknown. Rolled back from 2026-12-02 to 2021-12: SPX 503–507 names, NDX 97–100; one known gap: EchoStar (SATS, added 2026-03-23) has no recorded removal and its ticker now trades for a different company, so it is missing for Mar–Oct 2026.
- `data/alpaca_history.py` — `AlpacaHistoryProvider` (`BacktestDataProvider`): reads a local cache under `<data dir>/history` (gzipped JSON per day: `daily` adjusted closes+volumes, `bars5` 5-minute open/close) plus `spreads_history` (3 samples/day at 09:45/12:45/15:45, the same definition as live at a quarter of the download). `download(start, end, workers)` fills it, resumable; daily bars cover every symbol that was a member in the range, but each day's 5-minute bars cover only that day's and the previous day's members, and each day's spreads only those who are members within the ADV window that reads it, so long ranges don't fetch every symbol every day; ~19 s/day at 4 workers, ~250 KB/day. 8 workers hit Alpaca's per-minute rate limit after ~700 days, so a rate-limited day waits 60 s and retries (up to 10×); use 4 workers. Prices are adjusted as of the download, so extending the range rewrites all daily bars. Alpaca keeps a renamed stock's full history under its current symbol and a delisted one's under its last symbol.
- `data/holdings.py` — index membership from SPY (S&P 500) and QQQ (Nasdaq-100) holdings files; QQQ ADRs excluded. Snapshotted daily, so point-in-time only from the first saved day.
- `data/store.py` — `LocalStore`: JSON per (kind, date) under `var/` (gitignored; `ULTRALISK_DATA_DIR` overrides) for data we can't re-download: holdings snapshots, sampled spreads. The history cache, logs, decisions and fills live under the same root. On the user's machine the repo sits in OneDrive, so since 2026-12-02 the data lives in `C:\UltraliskData` (user env var `ULTRALISK_DATA_DIR`): OneDrive was syncing thousands of cache files and can lock a file mid-write. Paths below written `var/...` mean that root.
- `execution/alpaca.py` — `AlpacaBroker`: account, positions, day market orders (fractional ok), cancel all. Refuses sells beyond the holding (a margin account would otherwise go short).
- Broker plan: Alpaca for research and paper trading; TradeStation is the likely real-money broker (not built). Switching needs a TradeStation `Broker` adapter (OAuth refresh tokens), whole-share order rounding (no fractional shares) backtested first, and confirming API real-time data entitlement and the reported $10k API minimum. IBKR was ruled out: $1 minimum per order.
- Credentials: `ALPACA_API_KEY`, `ALPACA_SECRET_KEY`, `ALPACA_PAPER_TRADE` (default true) — same names as Alpaca's MCP server. Never commit keys.
- `.mcp.json` — Alpaca MCP server for Claude: paper only, toolsets `account,assets,stock-data,news` (no `trading`, so it can't place orders). Trading decisions stay in tested code.

### Production runtime

- `live.py` — `run_trading_day(provider, broker, strategy, now, sleep_until, dry_run)` + `main()` (`python -m ultralisk.live [--dry-run] [--strategy NAME]`, default `LIVE_STRATEGY`; console script `ultralisk-live`). Runs as a Python process (local machine for paper; a small cloud server for real money) calling Alpaca's REST APIs via `alpaca-py`. Alpaca holds the account and executes orders. **MCP is not in the trading path** — it only lets Claude read the account in chat. No LLM makes trading decisions.
- `scripts/schedule_windows.ps1` — registers the "Ultralisk" Windows scheduled task: weekdays 08:45 ET (converted to local time), `.venv` `pythonw.exe` (no console window: closing one killed a live day with exit 0xC000013A, which the scheduler doesn't restart; `main()` skips the stderr log handler when `sys.stderr` is None), repo as working dir; wake to run, start when available, restart up to 3× on failure, 10h limit. `-Remove` uninstalls. Runs only while the user is logged on; the process keeps Windows awake while it runs.
- Day: exits if `market_hours` says closed → pre-market pipeline → at each `decision_times` slot (open+5m … close−5m; 12:55 on 13:00 early closes): cancel open orders, read positions/equity from Alpaca (source of truth, not the internal `Portfolio`), poll IEX prices for universe ∪ holdings (batched, not streaming), `decide_orders` (shared with the backtest), submit sells first then buys, rounded to 6 decimals and never above the holding → at the close cancel open orders and log equity/positions. A late start skips missed slots; a rejected order is logged and the day continues; a crash exits non-zero so the scheduler restarts it.
- Logs: `var/logs/<date>.log` (human-readable).
- Records for analysis: `var/decisions/<date>.jsonl`, one line per decision (time, strategy name, equity, shares, live prices, scores, nonzero targets, orders with decision price and order id or error; a `skipped` reason if a holding had no price), appended as it happens and also written on dry runs. At the close (not on dry runs) `AlpacaBroker.order_history` pages through the day's orders (500 per call) and `reconcile_fills` joins them by order id to the decision price → `var/fills/<date>.json` with fill price, filled quantity, status and `slippage_bps` (positive = worse than the decision price). `decide_orders` returns a `Decision` (scores, targets, orders) so the journal sees what the backtest uses.
- Why 5-minute polling: slow signals (5-day reversal, 5-day horizon) gain little from faster reaction but pay turnover; the free data plan streams only 30 symbols, while batched polling of ~500 fits 200 calls/min; it matches the 5-minute backtest bars. A 40-day replay (Oct–Dec 2026, fixed universe) found no benefit from deciding more often than hourly, at 3–5× the orders; compare intervals with `run --interval`.
- Failures: crash → positions stay at Alpaca, restart reads them back; network loss → no new orders, open day orders expire at close; emergency stop → kill the process, cancel/close from Alpaca's dashboard.

### Legacy event engine (unused by the pipeline)

`core/engine.py` (`MarketEvent -> SignalEvent -> OrderEvent -> FillEvent`), `data/feed.py`, `backtest/broker.py`, `execution/broker.py`. Its per-security, fixed-quantity orders don't fit weight-based portfolio trading. `core/events.py` `MarketEvent` is still used by the dummy provider's intraday bars.

## Conventions

- **Benchmark: the S&P 500, via SPY** (Alpaca has no index data; dividend-adjusted SPY tracks its total return less the 0.09%/yr fee) for every backtest and performance comparison. `run_backtest(benchmark="SPY")` adds `benchmark_return` per day and benchmark total/annual return, Sharpe, excess annual return and information ratio to the summary; the CLI always passes it. The history download caches SPY daily bars (`BENCHMARK`).

- `src/` layout; import as `ultralisk.<module>`.
- Events are immutable — create new events, never mutate.
- Handlers return `list[Event]` (empty list for no-op) rather than pushing to the queue directly.
- Type hints everywhere, using modern syntax (`list[X]`, `X | Y`).
- New components implement the ABC in their package; the engine only depends on the `Protocol`s.

## Known gaps

- Unattended runs need the machine on and the user logged on. No alerting: failures are only in `var/logs/`. No dashboard yet (planned: equity, positions, trades and slippage from `var/decisions/` and `var/fills/`). Paper trading deliberately runs on Alpaca's default $100k account (existing paper balances can't be changed). Sizing is in percentages, so only the fixed $100 `min_trade_usd` behaves differently (a smaller share of the book at $100k).
- Backtests run on real Alpaca data, cached 2016-04..2026-12 (daily bars from 2015-11). Membership vs Alpaca symbols was audited on 2026-12-03 (63 members lack daily bars on some member days); decided to document, not fix. About 40 are 1–5 day gaps at the end of a membership (deal closed or delisted before the index change; the backtest uses the last close). About 20 are renamed or reused tickers: Wikipedia and the holdings files use one ticker, Alpaca stores the history under another, split across old and new symbols, or the old ticker now belongs to another company. Such a member is simply absent from the universe on those days. Affected: FI (Fiserv: absent throughout, including 2021–2026; Alpaca has it as FISV), WLTW (to 2022-01; WTW), BBWI (to 2021-08; LB), VTRS (to 2020-11; MYL), CTRA (to 2018-11; COG), LIN (to 2018-10; PX), ANDV (to 2017-07; TSO), QRTEA (to 2018-03; QVCA), DAY (2018-04..2024-01; CDAY), DPS and NLOK (all; KDP, GEN), SKYD/Paramount (to 2025-08; Alpaca's PARA bars are broken), and with no usable data: APTV before 2017-11 (Delphi), TFCF/TFCFA, CCE, TE, AA before 2016-10, SNDK in 2016, STI, Q (Aug–Nov 2017), FTI before 2017-01. Most are survivors, so the gap slightly understates large-cap coverage; acquired names that vanished add some survivorship bias. A fix would be a dated alias table (index ticker → Alpaca symbol) applied by the download. Data present under a reused ticker for the wrong company would not show up in this audit. Index membership before the first holdings snapshot is rebuilt from Wikipedia's change tables, hand-edited data: review diffs when regenerating. Market-cap and security-type screens are skipped, as live.
- Live: market-cap and security-type screens are skipped (no Alpaca data); live prices are IEX-only.
- Risk model is per-security volatility only (no covariance).
- Sized for a ~$10k retail margin account (`run_backtest` defaults: $10k, half-spread costs; `cost_bps=` sets a flat override, 0 for gross). Long-only, no leverage: `target_weights` maximizes alpha·w − λ·variance·w² − cost·|Δw| per name (alpha = IC × vol × score), at most 10 names, 15% cap, ≤97% invested (3% cash buffer); trades under $100 skipped. Short sales are rejected by `Portfolio.trade`.
- Candidates are SPX ∪ NDX members (`rebound`'s `candidate_indexes`); live membership comes from ETF holdings. Screens (common stock, ≥60 days history, price ≥ $5, 20-day ADV ≥ $50M, 20-day avg quoted spread ≤ 5 bps, market cap ≥ $1B) are `rebound`'s settings in `strategies.py`; the 60-day history window is shared by all strategies.
- Optimizer uses diagonal risk only, and IC = 0.019 is measured in-sample (2021-12..2024-12, no spread screen); horizon = 5 days and λ = 2 are assumptions. Most weights sit at the 15% cap on real prices, so IC barely changes exposure or turnover; turnover comes from top-10 rotation. Costs are half-spread only: no commissions, regulatory fees, impact, taxes, or wash-sale tracking. Turnover on real prices is ~70–90%/day at 5–60 minute intervals.
- Backtest fills are at the first trade after the decision with no market impact. Cost per trade = half the 20-day average quoted spread (`cost_model` stage), not the live spread at fill time; spreads are sampled from 09:45 ET, so the much wider spreads at the open (~12 bps vs ~2 on the first paper day) are not charged.
- Pre-market stages run sequentially (no parallel branches).
- Legacy event engine: `SimulatedBroker` fills at `fill_price=0.0`; single strategy only.

## Keeping docs in sync

Before every commit, check all three and update whichever the change makes stale, in the same commit/task:

1. **CLAUDE.md** — for agents: architecture, file roles, conventions, known gaps, workflow rules.
2. **README.md** — for developers: what the system does, how to install, run, backtest, and connect Alpaca.
3. **Ultralisk Model doc** — for the user: the strategy, decisions, and tactics. "Ultralisk Model" (https://claude.ai/artifact/HXJ3BiEb3J4XtdTt38TtnU), edited via the Claude Docs connector: project `85cd0810-0ec3-48bb-a0de-d5db44c118f9`, prose node `d122764a-ffa5`.

Model doc scope: universe and screens, signals, sizing and parameters, costs, account and broker rules, how a live day runs, data choices, results, open items, and the reasoning behind each decision. Keep implementation details out of it (file and class names, env vars, ids, code structure) — those belong in CLAUDE.md or the README. Read the doc before editing (it may have been edited by hand), change only what is affected, add sections for new decisions, and tick or remove "Not built yet" items as they ship.

## Git workflow

This overrides the global "don't commit unless asked" rule for this repo.

When a task is complete and `pytest` passes, commit and push to `main` (`git push origin main`) without asking. Write commit messages that explain the why. If tests fail, don't commit — report the failure instead.

## Claude model

Use **Claude Opus 5.5** (`claude-opus-5-5`) for work in this repo, and as the default model for any Claude API integration added to the project (e.g. via the `anthropic` Python SDK). Use the exact ID — no date suffix. Don't switch to another model unless explicitly asked.
