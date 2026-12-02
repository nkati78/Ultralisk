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
- `strategy.py` — the current strategy. Pure functions (`screen_failure`, `compute_signals`, `combine`, `expected_returns`, `target_weights`, `trades_to_make`) shared by pre-market and intraday, plus `build_premarket_pipeline(provider)`: universe → symbology → market_data → screen → (cost_model ‖ risk_model ‖ data_lake → signal_lake) → combined_signal → audit.

### Intraday trading

- `pipeline/intraday.py` — `IntradaySession`: per price update, fills orders decided on the previous update at the new price, recomputes signals with the live price as today's provisional close, queues orders for trades of at least `min_trade_usd`. Assumes a margin account: proceeds reusable immediately, intraday round trips allowed, no orders below $2,000 equity. Pending orders cancel at close. Consumes `MarketEvent`s, records `FillEvent`s.
- `pipeline/portfolio.py` — `Portfolio`: shares + cash; weights derive from live prices, so they drift with price moves. Costs charged in bps of notional.
- `backtest/runner.py` — `run_backtest(provider, start, end, ...)`: per trading day, pre-market run → exit holdings that left the universe at last close → feed 5-minute bars to an `IntradaySession`. Returns daily records + summary (Sharpe, vol, drawdown, turnover).
- `data/dummy.py` — `DummyDataProvider`: deterministic, point-in-time synthetic data. Trading days = weekdays; daily closes; 5-minute bars (09:35–16:00) pinned to each day's close. Point-in-time SPX/NDX index membership (`index_constituents`). Includes a delisted and a late-listed security, a name removed from SPX, NDX-only names, a name in neither index, plus one security failing each screen (ETF, sub-$5, illiquid, small cap, wide spread) and ordinary stocks. Stand-in for real vendors and a real-time feed.

### Data and broker integrations

- `data/base.py` — `DataProvider` / `BacktestDataProvider` Protocols the pipeline and backtest depend on. History methods are batched (`prices`, `volumes`, `spreads` take lists of ids) because real APIs are rate-limited. `security_type`/`shares_outstanding` may return None, which skips that screen.
- `data/alpaca.py` — `AlpacaDataProvider`: Alpaca calendar (holidays), adjusted daily SIP bars, spreads sampled from SIP quotes at 13 times/day and cached per day, live IEX prices (`latest_prices`). Free Basic data plan. Security ids = Alpaca symbols.
- `data/holdings.py` — index membership from SPY (S&P 500) and QQQ (Nasdaq-100) holdings files; QQQ ADRs excluded. Snapshotted daily, so point-in-time only from the first saved day.
- `data/store.py` — `LocalStore`: JSON per (kind, date) under `var/` (gitignored; `ULTRALISK_DATA_DIR` overrides) for data we can't re-download: holdings snapshots, sampled spreads.
- `execution/alpaca.py` — `AlpacaBroker`: account, positions, day market orders (fractional ok), cancel all. Refuses sells beyond the holding (a margin account would otherwise go short).
- Credentials: `ALPACA_API_KEY`, `ALPACA_SECRET_KEY`, `ALPACA_PAPER_TRADE` (default true) — same names as Alpaca's MCP server. Never commit keys.
- `.mcp.json` — Alpaca MCP server for Claude: paper only, toolsets `account,assets,stock-data,news` (no `trading`, so it can't place orders). Trading decisions stay in tested code.

### Production runtime

- `live.py` — `run_trading_day(provider, broker, now, sleep_until, dry_run)` + `main()` (`python -m ultralisk.live [--dry-run]`, console script `ultralisk-live`). Runs as a Python process (local machine for paper; a small cloud server for real money) calling Alpaca's REST APIs via `alpaca-py`. Alpaca holds the account and executes orders. **MCP is not in the trading path** — it only lets Claude read the account in chat. No LLM makes trading decisions.
- `scripts/schedule_windows.ps1` — registers the "Ultralisk" Windows scheduled task: weekdays 08:45 ET (converted to local time), `.venv` `pythonw.exe` (no console window: closing one killed a live day with exit 0xC000013A, which the scheduler doesn't restart; `main()` skips the stderr log handler when `sys.stderr` is None), repo as working dir; wake to run, start when available, restart up to 3× on failure, 10h limit. `-Remove` uninstalls. Runs only while the user is logged on; the process keeps Windows awake while it runs.
- Day: exits if `market_hours` says closed → pre-market pipeline → at each `decision_times` slot (open+5m … close−5m; 12:55 on 13:00 early closes): cancel open orders, read positions/equity from Alpaca (source of truth, not the internal `Portfolio`), poll IEX prices for universe ∪ holdings (batched, not streaming), `decide_orders` (shared with the backtest's `IntradaySession`), submit sells first then buys, rounded to 6 decimals and never above the holding → at the close cancel open orders and log equity/positions. A late start skips missed slots; a rejected order is logged and the day continues; a crash exits non-zero so the scheduler restarts it.
- Logs: `var/logs/<date>.log` (human-readable).
- Records for analysis: `var/decisions/<date>.jsonl`, one line per decision (time, equity, shares, live prices, scores, nonzero targets, orders with decision price and order id or error; a `skipped` reason if a holding had no price), appended as it happens and also written on dry runs. At the close (not on dry runs) `AlpacaBroker.order_history` pages through the day's orders (500 per call) and `reconcile_fills` joins them by order id to the decision price → `var/fills/<date>.json` with fill price, filled quantity, status and `slippage_bps` (positive = worse than the decision price). `decide_orders` returns a `Decision` (scores, targets, orders) so the journal sees what the backtest uses.
- Why 5-minute polling: slow signals (20d/5d, 5-day horizon) gain little from faster reaction but pay turnover; the free data plan streams only 30 symbols, while batched polling of ~500 fits 200 calls/min; it matches the 5-minute backtest bars. The interval is an untested default, to be compared (1/5/15/30 min) in backtests.
- Failures: crash → positions stay at Alpaca, restart reads them back; network loss → no new orders, open day orders expire at close; emergency stop → kill the process, cancel/close from Alpaca's dashboard.

### Legacy event engine (unused by the pipeline)

`core/engine.py` (`MarketEvent -> SignalEvent -> OrderEvent -> FillEvent`), `data/feed.py`, `backtest/broker.py`, `execution/broker.py`. Its per-security, fixed-quantity orders don't fit weight-based portfolio trading. `core/events.py` types are reused by the intraday session.

## Conventions

- `src/` layout; import as `ultralisk.<module>`.
- Events are immutable — create new events, never mutate.
- Handlers return `list[Event]` (empty list for no-op) rather than pushing to the queue directly.
- Type hints everywhere, using modern syntax (`list[X]`, `X | Y`).
- New components implement the ABC in their package; the engine only depends on the `Protocol`s.

## Known gaps

- Unattended runs need the machine on and the user logged on. No alerting: failures are only in `var/logs/`. No dashboard yet (planned: equity, positions, trades and slippage from `var/decisions/` and `var/fills/`). Paper trading deliberately runs on Alpaca's default $100k account (existing paper balances can't be changed). Sizing is in percentages, so only the fixed $100 `MIN_TRADE_USD` behaves differently: ~4× more small orders, turnover ~77% vs ~69%/day on the dummy backtest.
- Backtests run on dummy data only (weekdays, no holidays). Real-data backtests need a vendor with historical index membership; holdings snapshots only start when first saved.
- Live: market-cap and security-type screens are skipped (no Alpaca data); live prices are IEX-only.
- Risk model is per-security volatility only (no covariance).
- Sized for a ~$10k retail margin account (`run_backtest` defaults: $10k, half-spread costs; `cost_bps=` sets a flat override, 0 for gross). Long-only, no leverage: `target_weights` maximizes alpha·w − λ·variance·w² − cost·|Δw| per name (alpha = IC × vol × score), at most 10 names, 15% cap, ≤97% invested (3% cash buffer); trades under $100 skipped. Short sales are rejected by `Portfolio.trade`.
- Candidates are SPX ∪ NDX members (`CANDIDATE_INDEXES`); live membership comes from ETF holdings. Screens (common stock, ≥60 days history, price ≥ $5, 20-day ADV ≥ $50M, 20-day avg quoted spread ≤ 5 bps, market cap ≥ $1B) are hard-coded constants in `strategy.py`. Shares outstanding is constant per security in the dummy.
- Optimizer uses diagonal risk only, and IC = 0.05, horizon = 5 days, λ = 2 are assumptions, not estimated. Costs are half-spread only: no commissions, regulatory fees, impact, taxes, or wash-sale tracking. Turnover is ~34%/day at 5 bps.
- Fills are at the next bar's price with no slippage or market impact. Cost per trade = half the 20-day average quoted spread (`cost_model` stage), not the live spread at fill time.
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
