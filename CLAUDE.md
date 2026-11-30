# Ultralisk

Quant trading system for cross-sectional factor strategies, trading intraday on live prices. Python 3.11+, no runtime dependencies yet.

Vision, target architecture, engineering standards, and research discipline: @docs/VISION.md

## Commands

```
pip install -e ".[dev]"   # install with dev deps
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

### Legacy event engine (unused by the pipeline)

`core/engine.py` (`MarketEvent -> SignalEvent -> OrderEvent -> FillEvent`), `data/feed.py`, `backtest/broker.py`, `execution/broker.py`. Its per-security, fixed-quantity orders don't fit weight-based portfolio trading. `core/events.py` types are reused by the intraday session.

## Conventions

- `src/` layout; import as `ultralisk.<module>`.
- Events are immutable — create new events, never mutate.
- Handlers return `list[Event]` (empty list for no-op) rather than pushing to the queue directly.
- Type hints everywhere, using modern syntax (`list[X]`, `X | Y`).
- New components implement the ABC in their package; the engine only depends on the `Protocol`s.

## Known gaps

- Data is dummy and in-memory (no real vendors, lakes, or real-time feed adapter). Calendar has no holidays.
- Risk model is per-security volatility only (no covariance).
- Sized for a ~$10k retail margin account (`run_backtest` defaults: $10k, half-spread costs; `cost_bps=` sets a flat override, 0 for gross). Long-only, no leverage: `target_weights` maximizes alpha·w − λ·variance·w² − cost·|Δw| per name (alpha = IC × vol × score), at most 10 names, 15% cap, ≤97% invested (3% cash buffer); trades under $100 skipped. Short sales are rejected by `Portfolio.trade`.
- Candidates are SPX ∪ NDX members (`CANDIDATE_INDEXES`); production needs a vendor with point-in-time index membership. Screens (common stock, ≥60 days history, price ≥ $5, 20-day ADV ≥ $50M, 20-day avg quoted spread ≤ 5 bps, market cap ≥ $1B) are hard-coded constants in `strategy.py`. Shares outstanding is constant per security in the dummy.
- Optimizer uses diagonal risk only, and IC = 0.05, horizon = 5 days, λ = 2 are assumptions, not estimated. Costs are half-spread only: no commissions, regulatory fees, impact, taxes, or wash-sale tracking. Turnover is ~34%/day at 5 bps.
- Fills are at the next bar's price with no slippage or market impact. Cost per trade = half the 20-day average quoted spread (`cost_model` stage), not the live spread at fill time.
- Pre-market stages run sequentially (no parallel branches).
- Legacy event engine: `SimulatedBroker` fills at `fill_price=0.0`; single strategy only.

## Strategy doc

"Ultralisk: Strategy & Assumptions" (https://claude.ai/artifact/HXJ3BiEb3J4XtdTt38TtnU) is the readable summary of the strategy, trading day, assumptions/parameters, latest backtest results, and what isn't built yet. Edit it via the Claude Docs connector: project `85cd0810-0ec3-48bb-a0de-d5db44c118f9`, prose node `d122764a-ffa5`.

Whenever a change alters anything the doc states (universe, screens, signals, sizing, parameters, costs, account rules, execution, data, results, open items), update the doc in the same task, before committing. Add sections when new components appear; tick or remove "Not built yet" items as they ship. Read the doc first (it may have been edited by hand) and change only what is affected.

## Git workflow

This overrides the global "don't commit unless asked" rule for this repo.

When a task is complete and `pytest` passes, commit and push to `main` (`git push origin main`) without asking. Write commit messages that explain the why. If tests fail, don't commit — report the failure instead.

## Claude model

Use **Claude Opus 5.5** (`claude-opus-5-5`) for work in this repo, and as the default model for any Claude API integration added to the project (e.g. via the `anthropic` Python SDK). Use the exact ID — no date suffix. Don't switch to another model unless explicitly asked.
