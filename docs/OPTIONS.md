# Options side

Strategies that trade listed options on SPY and QQQ, kept apart from the stock side (docs/STOCKS.md)
in code, research periods, trial log, data, records and the Model doc's tabs. Shared with the stock
side: the trial-log format (`backtest/trials.py`), the summary statistics (`backtest/runner.summarize`),
the noise-boundary rule (`pipeline/noise.py`), the Alpaca credentials and calendar.

## Philosophy and rules

- Programmatic only: rules that are backtested, then paper traded; no discretion in the loop. The user
  sells premium by hand; Ultralisk's options side started from the opposite (buying calls/puts on
  signals), and premium-selling strategies (credit spreads, condors) are in scope as separate strategies.
- An options strategy must beat the plain alternative: the same signal on the ETF, with margin if needed.
- Research discipline as on the stock side (docs/VISION.md): pre-declare hypothesis and expected result in
  the script or strategy docstring, commit before running, log every run. Periods are the options side's
  own (`options/periods.py`), and so is the trial count and holdout use (`research/options_trials.jsonl`).

## Code (`src/ultralisk/options/`)

- `periods.py` — options research split, declared 2026-12-05: `IN_SAMPLE` 2024-02-01..2025-06-30 (Alpaca's
  option history starts Feb 2024), `VALIDATION` 2025-07-01..2025-12-31 (the stock side already looked at 2025
  for noise momentum on the ETF), `HOLDOUT` 2026-01-01..2026-09-30 (once across options candidates),
  `EXCLUDED` Oct–Dec 2026. `TRIALS_PATH` = `research/options_trials.jsonl`; `record_trial(..., path=,
  period_map=)` and `describe(log, path, period_map)` take them.
- `contracts.py` — `Contract` (underlying, expiry, kind, strike; `.symbol` OCC, `.intrinsic`), `parse`,
  Black-Scholes `bs_price` / `implied_vol` (bisection, None if no vol in 1–500% fits) / `bs_delta`,
  `years_to_expiry`, `MULTIPLIER` 100, `RATE` 5%. Expiry-day rules shared by backtest and live:
  `OPEN_CUTOFF_MINUTES` 30 (Alpaca rejects opening orders in same-day SPY/QQQ contracts after 15:30) and
  `EXPIRY_EXIT_MINUTES` 20 (Alpaca may auto-liquidate at-risk expiring positions from 15:45; ITM longs left
  open would be exercised into shares).
- `data.py` — `OptionHistory`: cache `<data dir>/market/options/<UNDERLYING>/<day>.json.gz` = RAW underlying
  1-minute rows (strikes are raw; the stock cache's bars are dividend-adjusted, 1–3% low in 2024 — that
  bug voided stock trial 22), `chain` {expiry: {call/put: strikes}} for expiries ≤ `MAX_DTE` 7 calendar
  days and strikes within `BAND` 4% of the open (whole/half dollars only; odd adjusted strikes like 414.78
  trade thinly), and `bars` {OCC: [[minute, o, h, l, c, v, vwap]]} (minutes with trades). `download(sessions,
  underlyings, max_dte, band, workers)` is resumable (atomic file writes), retries rate limits; ~0.6 MB and
  ~2 s per underlying-day. `day(underlying, day) -> OptionDay` (underlying, chain, bars by minute).
  `OPTIONS_START` 2024-02-01; 2024-02-02 has no option bars at Alpaca. No quote history on the free plan.
- `strategy.py` — `OptionOrder(symbol, quantity)` (contracts, + buy / − sell), `Ticket` = tuple of orders
  sent together (>1 = multi-leg), `MarketView` protocol (`day`, `minute`, `session_minutes`, `underlying(sym)`
  rows so far, `chain(sym)`, `price(contract)`), `OptionStrategy` protocol (`name`, `description`,
  `underlyings`, `check_minutes`, `history_days`, `flat_at_close`, `premarket(history) -> state`,
  `decide(view, state, positions, equity) -> list[Ticket]`), `opening_blocked(...)`.
- `strategies.py` — `STRATEGIES` registry. `NoiseOptions` (noise momentum as calls while long / puts while
  short; `dte` index into listed expiries, `moneyness`, delta-matched whole contracts for min(max_leverage,
  2%/daily vol) × equity, delta from Black-Scholes at the entry price's implied vol). `noise_qqq_0dte`:
  QQQ, same-day ATM, up to 4x.
- `backtest.py` — `run_option_backtest(history, calendar, strategy, start, end, CostModel, initial_cash,
  benchmark)`: checks on `noise.check_minutes(n, strategy.check_minutes)`, decide on data through minute k,
  fill in minute k+1 at the option bar's VWAP ± `half_spread` ($0.02) plus `fee` ($0.05/contract each way),
  or `worst=True` at the minute's high (buy) / low (sell); no trade at the fill minute → nearest bar within
  `window` 5 min (later first), else the order is dropped (`unfilled_orders`). Opening same-day orders after
  the cutoff are blocked (`blocked_orders`); expiring positions are closed at n−20; `flat_at_close` closes
  all at n−1; anything left at expiry settles at intrinsic (`settled_at_expiry`). Marks at the last trade.
  Shorts allowed with no margin model (`max_short_premium_of_nav` reported). Days missing from the cache are
  skipped (`skipped_days`). Summary = `runner.summarize` + those counts.
- `alpaca.py` — `AlpacaOptionsBroker` (account, `options_level`, option `positions` {OCC: contracts},
  `submit(ticket, limit_price)` day market/limit orders, multi-leg (`OrderClass.MLEG`, ratios reduced by their
  gcd) for spreads, `cancel_all` (option orders only, including multi-leg parents, which carry no asset
  class), `order_history` (option orders only)). `AlpacaOptionsData`: live `chain(underlying, today, price,
  max_dte, band)` from active contracts, `prices(symbols)` = indicative-feed quote midpoints (OPRA needs a
  subscription). Credentials `ALPACA_OPTIONS_API_KEY` / `_SECRET_KEY` / `_PAPER_TRADE` if set (a separate
  paper account), else `ALPACA_*`. The stock `AlpacaBroker` ignores option positions and orders, and the
  options broker ignores stock ones, so both sides can share an account.
- `live.py` — `run_options_day(stocks, options, broker, strategy, now, sleep_until, dry_run, data_dir)` +
  `main()` (`python -m ultralisk.options.live --strategy NAME [--dry-run]`): pre-market on raw SIP minute
  bars (`AlpacaDataProvider.minute_rows(..., raw=True)`), then at each check, the expiry exit and the flatten:
  cancel option orders, read option positions and equity, view = IEX minute bars so far + live chain +
  indicative prices, decide, skip blocked openings, send closing tickets first. Records under
  `<data dir>/runs/options/`: `logs/<day>.log`, `decisions/<day>.jsonl` (positions, equity, underlying bar, option
  prices looked at, tickets with order ids/errors), `fills/<day>.json`.
- `__main__.py` — `python -m ultralisk.options download --start --end [--underlyings] [--max-dte] [--band]
  [--workers]` and `run --strategy --start --end [--cash 100000] [--worst-fills]` (logs to the options trial log).
- Scheduling: `scripts/schedule_windows.ps1 -Options NAME` registers a separate "Ultralisk Options" task
  (weekdays 08:45 ET). Not registered: paper trading of options starts when a strategy earns it.
- Paper account: options level 3 (calls/puts and spreads) on Alpaca's default paper account. Checked
  2026-12-05: a single-leg and a two-leg limit order were accepted and cancelled (market closed).

## Research record

- Stock trial 22 (2026-12-05, `scripts/measure_noise_options.py`, logged on the stock log before the split):
  noise_qqq's trades as QQQ calls/puts, 8 variants, Feb–Dec 2024; found no variant beating the ETF at up to 4x.
  **Void**: it chose strikes and computed deltas from dividend-adjusted QQQ prices (1.0–1.4% below the real
  ones in 2024), so "ATM" calls were ~1–1.4% ITM and puts as far OTM. To be re-run on the options cache's raw
  prices as an options trial.
- Options trials 1–2 (declared 2026-12-05, before running): `noise_qqq_0dte` on in-sample 2024-02-01..2025-06-30,
  $100k, trial 1 with the default fills (VWAP ± $0.02, $0.05/contract), trial 2 with `--worst-fills`. Run before
  the ThetaData quotes arrive, so fills are assumed. Hypothesis: same-day ATM calls/puts, delta-matched to up to
  4x, turn the noise signal's breakouts into more return per unit of risk than the ETF, because gamma pays on the
  trend days the signal catches. Expected: positive return but Sharpe below the ETF's (stock trial 21: 1.48),
  since theta and spreads on contracts bought mid-day eat most of the convexity; trial 2 near zero or negative.
  Bar to go on to validation: trial 1 Sharpe ≥ 1.48 and trial 2 Sharpe > 0. Nothing is tuned on these runs.
  Results: trial 1 24.0%/yr, Sharpe 1.14, max DD 9.2%, vol 21%, 492 fills, 0 unfilled, 14 blocked by the cutoff
  (SPY 17.7%, 0.96); trial 2 3.2%/yr, Sharpe 0.15, max DD 11.1%. **Fail**, as expected: beats SPY, not the ETF
  signal. The ~21 points/yr gap between fill models means fill assumptions decide options results; re-test on
  ThetaData bid/ask quotes (SPY first, QQQ later) before any options verdict.
- Options trial 3 (declared 2026-12-05, before running): `noise_qqq_0dte`, default fills, 2024-02-01..2024-12-31,
  against stock trial 23 (the same signal on the ETF, same window, $100k): trials 1-2's 1.48 bar came from the ETF
  over 2016-2024, not the same months. Hypothesis: the options version's Sharpe ≥ the ETF's on the same days.
  Expected: below it, as in trial 1. No tuning; fills still assumed.
  Results: first trade 2024-02-23 (warm-up), so the yardstick is stock trial 24 (same days), not 23. Options
  30.5%/yr, Sharpe 1.55, max DD 7.6%, vol 20%, 314 fills, 9 blocked; ETF 11.6%/yr, Sharpe 1.82, max DD 3.4%, vol
  6.4% (~36%/yr levered to the same vol). **Fail**, as expected.

## Known gaps

- Fills come from trades plus an assumed spread (no quote history); 0DTE contracts can go minutes without a
  trade, dropping orders. Live prices are indicative quotes, not OPRA.
- No margin model for short options in backtests; no assignment/exercise modelling beyond settling at
  intrinsic at expiry (strategies are expected to close before).
- Early-close days: Alpaca's expiry-day cutoffs aren't documented for them; the same offsets from the close apply.
- `AlpacaOptionsBroker.order_history` drops multi-leg parent orders (their symbol isn't an OCC symbol).
- The backtest warms up `history_days` sessions from the option cache itself, which starts 2024-02-01: a run from
  then first trades on 2024-02-23. Compare against ETF runs over the days actually traded (`daily[0].day`).
- The data cache covers 0–7 DTE within ±4% of the open; longer-dated or further-out strategies need a
  wider download (`--max-dte`, `--band`).
