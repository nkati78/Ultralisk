# Ultralisk Engine

Ultralisk Engine (package `ultralisk`) is a quant trading system for systematic strategies on stocks/ETFs and on SPY/QQQ options, trading intraday on live prices.

A strategy is `(asset universe, signals, signal combination, objective, constraints)`. Strategies are
named and registered in `src/ultralisk/strategies.py`; backtests, IC measurement and live trading each
take `--strategy NAME`. The main ones:

| Strategy | What it does | Status |
|---|---|---|
| `ultralisk_strat` | `ultralisk_3x` with last night's hold sold at 07:00 ET pre-market | Default; live with real money at TradeStation from 21 Dec 2026 (simulated account 18 Dec) |
| `ultralisk_3x` | `ultralisk_1x`'s QQQ decisions and sizes, every order in TQQQ (3x QQQ) | Paper traded on Alpaca 14-17 Dec 2026 |
| `ultralisk_1x` | Noise-boundary momentum on QQQ during the day, plus QQQ held overnight | Paper traded 8-10 Dec 2026 |
| `ultralisk_2x_margin`, `ultralisk_2x_qld`, `ultralisk_3x_own_bands`, ... | Other leverage routes, tested and not used | Research |
| `noise_qqq`, `rebound` | The day part alone; long-only 5-day reversal on large caps | Retired |

The `ultralisk_*` strategies were called Tidewater until 15 Dec 2026 (`tidewater`, `tidewater_qqq_to_tqqq`, ...); the
old names stay registered because the trial log uses them. To try
an idea, add a new `Strategy` (or `NoiseMomentum`) under a new name rather than editing one that has been traded or tested.
See [docs/VISION.md](docs/VISION.md) for the target design.

## How a trading day works

**Pre-market** prepares everything that changes slowly, using closes through the previous trading day:

```
universe -> symbology -> market_data -> screen -> ┬ cost_model
                                                  ├ risk_model
                                                  └ data_lake -> signal_lake
         -> combined_signal -> audit
```

| Stage | Does |
|---|---|
| `universe` | Candidates: point-in-time members of the S&P 500 (SPX) or Nasdaq-100 (NDX, tracked by QQQ), including later-removed names |
| `symbology` | Maps vendor tickers to permanent security IDs |
| `market_data` | Daily close and volume history per security |
| `screen` | `rebound`'s screens: keeps common stock with ≥60 days of history, price ≥ $5, 20-day avg dollar volume ≥ $50M, 20-day avg bid-ask spread ≤ 5 bps, market cap ≥ $1B |
| `risk_model` | Per-security volatility |
| `data_lake` / `signal_lake` | Returns, then the strategy's signals (`rebound`: 5-day reversal; 20-day momentum was dropped after measuring it) |
| `cost_model` | Expected cost per trade: half the 20-day average quoted spread |
| `combined_signal` | Averages signal z-scores into one forecast per security |
| `audit` | Stops the day if any data is missing or invalid |

**Intraday**, at each decision time (every 5 minutes live; any multiple of 5 in a backtest):

1. Recompute signals with the live price as today's provisional close.
2. Target weights (long-only): convert scores to expected returns (IC × volatility × score), then per security maximize expected return − λ·risk − trading cost, with at most 10 names, 15% per name, and 97% invested (3% cash buffer). Costs make holdings sticky: positions only move when the expected gain beats the cost.
3. Compare against current weights (shares × live price), and send orders for trades of at least $100.

Sizing assumes a ~$10k margin account: no leverage, sale proceeds reusable immediately, no new orders below the $2,000 margin minimum.

### `ultralisk_*`: the noise-momentum strategies

A different kind of day for one ETF (QQQ), long or short (`src/ultralisk/pipeline/noise.py`):

1. Pre-market: from the previous 14 sessions' 1-minute bars, the average move from the open at each minute (the "noise area"); the size is min(1, 2% / the last 14 days' daily volatility) of equity.
2. Every 30 minutes from 10:00: buy if the price is above max(open, yesterday's close) × (1 + noise), sell short if below min(...) × (1 − noise); exit a long below max(upper band, VWAP), a short above min(lower band, VWAP). Longs in fractional shares, shorts in whole shares (Alpaca doesn't short fractional shares; TradeStation has no fractions at all).
3. One minute before the close, go flat (`noise_qqq`), or for the `ultralisk_*` strategies buy the fund worth 100% of equity (one order for the difference).
4. Next morning, sell that overnight hold: at the 09:30 open, or for `ultralisk_strat` at 07:00 ET pre-market with a limit order (see TradeStation below).

It only trades its ETF; other holdings in the account are left alone. With `trade_symbol` (`ultralisk_3x`) the bands,
prices and VWAP still come from QQQ, but the position, sizing and every order are in the other fund (TQQQ).

## Running a backtest

Backtests run on real historical data only: Alpaca prices and quotes (free plan), with S&P 500 /
Nasdaq-100 membership rebuilt for each past date from the dated index changes in
`src/ultralisk/data/index_changes.csv` (regenerate with `python scripts/fetch_index_changes.py`).
Download once into a local cache (about 250 KB and 19 seconds per trading day at 4 workers;
resumable), then run as often as you like:

```
python -m ultralisk.backtest download --start 2016-04-01 --end 2026-12-01 --workers 4
python -m ultralisk.backtest download-1m --start 2016-04-01 --end 2026-12-01 --workers 4   # optional: 1-minute bars for research (~4 GB: index members, SPY, QQQ and 15 more liquid ETFs), kept separately in market/stocks/bars1
python -m ultralisk.backtest run --start 2021-12-01 --end 2024-12-31 --strategy rebound --interval 60 --cash 10000
python -m ultralisk.backtest run ... --cost-bps 0   # gross of costs
python -m ultralisk.backtest run ... --fee tradestation   # with TradeStation's tiered clearing fee (default: none)
python -m ultralisk.backtest run --start 2016-04-01 --end 2024-12-31 --strategy ultralisk_3x   # needs the 1-minute bars
python scripts/download_extended_hours.py --symbol TQQQ --start 2016-04-01 --end 2026-12-15   # 04:00-20:00 bars and pre-market spreads
python -m ultralisk.backtest run --start 2016-04-01 --end 2025-12-31 --strategy ultralisk_strat   # sells the hold at 07:00: needs the extended-hours data
```

How a noise-strategy backtest runs (`run_noise_backtest`, sharing `pipeline/noise.py` with the live run): each
trading day the bands are rebuilt from the previous 14 sessions of QQQ 1-minute bars (noise per minute = average
|close / open - 1| at that minute; size = min(1, 2% / 14-day daily vol)); at each check (10:00 ... 15:30) the
decision uses the close of the minute before, against max(open, previous close) x (1 + noise) and
min(open, previous close) x (1 - noise); orders fill at the traded fund's first trade in the next minute, sized
from equity then, paying half its 20-day average quoted spread (no impact, no broker fee unless `--fee`); the
session's last minute sets the overnight hold, sold at the first pre-market trade from 07:00 (or the open); NAV is
marked at the last 1-minute close and daily returns compound. `scripts/compare_live_backtest.py` replays live days
against the journal.

After the first download, `scripts/update_market_data.py` keeps it current: the ETFs (QQQ, TQQQ, SPY and the
others), QQQ and TQQQ extended hours, and VIX/VXN (with `FRED_API_KEY`) up to the last completed session. Index
members' data stops at the date of the index change list. To run it every Saturday at 09:00 ET (admin PowerShell):

```
powershell -ExecutionPolicy Bypass -File scripts\schedule_windows.ps1 -Data   # "Ultralisk Data" task; log in market/logs/update_<date>.log
```

The caches run to 2026-12-01 for index members and to 2026-12-15 for the ETFs (SPY, QQQ, TQQQ, QLD and the
basket ETFs): index membership after 2026-12-02 isn't known yet, so stock downloads refuse later days.

Headline results ($10k, half-spread costs, compounded a year, 22 Apr 2016 - 31 Dec 2025; SPY 14.8%, Sharpe 0.87):
`ultralisk_1x` 25.7%, Sharpe 1.51; `ultralisk_3x` 69.1%, Sharpe 1.35, worst drawdown 64%; `ultralisk_strat`
70.5%, Sharpe 1.45, worst drawdown 57%. In 2026 to 15 Dec: `ultralisk_strat` +49%, SPY +2%. Every trial, failures
included, is in [docs/STOCKS.md](docs/STOCKS.md).

Research periods are fixed in `src/ultralisk/backtest/periods.py`: tune on in-sample (Apr 2016 –
2024) only, check on validation (2025), open the holdout (Jan – Sep 2026) once. Measure a signal's
predictive power with `python scripts/measure_ic.py in_sample --strategy rebound`. Studies that aren't
registered strategies (overnight exits, VXN-sized holds, release mornings, weekend holds) are scripts in
`scripts/measure_*.py`, each with its hypothesis and expected result in the docstring, written before it ran.

Every backtest run and IC measurement is appended to `research/trials.jsonl` (the strategy and its
parameters, dates, research periods touched, settings, results, git commit), failures included, and
each run prints how many trials have touched each period. Commit the log: when many strategies are
tried, the best one has to be judged against how many were tried and how often validation and
holdout have been looked at.

Results are always compared with the S&P 500 (SPY, dividend-adjusted): the summary shows the
benchmark's return and Sharpe, the strategy's excess return and its information ratio.

Known data gap: about 20 index members are renamed or reused tickers whose Alpaca history sits
under another symbol (e.g. Fiserv as FISV, not FI), so they are missing from the universe for some
or all of the period; see "Known gaps" in CLAUDE.md for the list. Prices were audited against Yahoo
(`python scripts/audit_prices.py`): daily closes that disagree with the intraday bars are repaired on
read, and days whose return isn't real (unadjusted spin-offs, share-class changes, reused tickers) are
listed in `src/ultralisk/data/price_breaks.csv`; the backtest treats the stock as a new security from
such a day.

Economic data comes from FRED (the St. Louis Fed's free API): today, the dates of the 08:30 ET
releases (CPI, PPI, jobs report, retail sales, GDP) in `src/ultralisk/data/release_dates.csv`, used
by the release-exit studies. Get a free key at fredaccount.stlouisfed.org ("API Keys"), set it as the
user env var `FRED_API_KEY`, and regenerate with `python scripts/fetch_release_dates.py`. Only scripts
that fetch from FRED need the key; the committed CSV is enough to run the studies.
`python scripts/download_fred.py` downloads daily series into `market/macro/` (default: VIX and VXN,
the Nasdaq-100's VIX, daily closes), used by the VXN-sized hold studies; no strategy uses them yet.

Each decision uses the last trade before its time and fills at the first trade after it, paying
half the stock's average quoted spread. `DummyDataProvider` (synthetic data) is only a fixture
for the unit tests.

## Options (SPY and QQQ)

The options side lives in `src/ultralisk/options/`, separate from the stock side: its own strategies
(`options/strategies.py`), research periods (`options/periods.py`: in-sample Feb 2024 – Jun 2025, validation
Jul – Dec 2025, holdout Jan – Sep 2026), trial log (`research/options_trials.jsonl`) and records
(`<data dir>/runs/options/`). Details and rules: [docs/OPTIONS.md](docs/OPTIONS.md); the stock side's research
record is in [docs/STOCKS.md](docs/STOCKS.md).

```
python -m ultralisk.options download --start 2024-02-01 --end 2026-12-04   # SPY/QQQ option 1-minute bars, 0-7 days to expiry, strikes within 4% (~0.9 GB, resumable)
python -m ultralisk.options run --strategy noise_qqq_0dte --start 2024-02-01 --end 2025-06-30 [--worst-fills]
python -m ultralisk.options.live --strategy noise_qqq_0dte --dry-run       # one live (paper) options day
powershell -ExecutionPolicy Bypass -File scripts\schedule_windows.ps1 -Options noise_qqq_0dte   # a separate "Ultralisk Options" task
```

Alpaca's option history starts in February 2024 and the free plan has no historical quotes, so backtest
fills use each minute's traded price plus an assumed $0.02 half-spread and $0.05 per contract in fees
(`--worst-fills`: buy at the minute's high, sell at its low). The underlying's prices in the option cache
are unadjusted, because strikes are. Backtest and live share the strategy code and Alpaca's expiry-day
rules: no new same-day positions in the last 30 minutes, expiring positions closed 20 minutes before the
close. Live option prices are Alpaca's free indicative quotes. Paper trading needs options level 2 (calls
and puts) or 3 (spreads); Alpaca's paper account has 3. Set `ALPACA_OPTIONS_API_KEY` /
`ALPACA_OPTIONS_SECRET_KEY` to trade options in a separate paper account; otherwise both sides share one
account and each touches only its own positions and orders.

## Alpaca (live data and broker)

Alpaca is the broker and live data source; paper trading by default.

```
export ALPACA_API_KEY=...       # from your Alpaca paper account
export ALPACA_SECRET_KEY=...
# export ALPACA_PAPER_TRADE=false   # only to trade real money
```

```python
from ultralisk.data.alpaca import AlpacaDataProvider
from ultralisk.execution.alpaca import AlpacaBroker

provider = AlpacaDataProvider.from_env()   # calendar, daily bars, sampled spreads, IEX live prices
broker = AlpacaBroker.from_env()           # account, positions, market orders (never short)
```

How it runs in production: Ultralisk Engine is a Python process that calls Alpaca's APIs directly. Before
the open it runs the pre-market pipeline; then every 5 minutes it polls live prices, reads positions
back from Alpaca, decides, and sends market orders, which Alpaca executes. Alpaca holds the cash and
shares. The MCP server is not in this path: it only lets Claude read the account in chat. If the
process stops, positions stay at Alpaca and are read back on restart.

### Running unattended

```
python -m ultralisk.live --dry-run     # one day: decide and log orders, send nothing
python -m ultralisk.live               # one day: trade (paper unless ALPACA_PAPER_TRADE=false)
python -m ultralisk.live --strategy NAME   # trade another registered strategy (default: ultralisk_strat)
python -m ultralisk.live --broker tradestation   # orders at TradeStation instead (see below)
python -m ultralisk.live --broker schwab --dry-run   # Schwab's data and account, no orders (see below)
python -m ultralisk.live --broker schwab --max-shares 1 --tag schwab1   # real orders, never more than 1 share; records in <date>.schwab1.*

powershell -ExecutionPolicy Bypass -File scripts\schedule_windows.ps1          # run every weekday (admin PowerShell)
powershell -ExecutionPolicy Bypass -File scripts\schedule_windows.ps1 -Remove  # stop scheduling
python scripts/alert_popup.py --register   # show errors from the live run in a window on screen (no admin)
```

The scheduled task starts at 08:45 ET each weekday; Ultralisk Engine exits on holidays and stops at the close
(including 13:00 early closes); `ultralisk_strat` sells last night's TQQQ at 07:00 pre-market (at 09:30 on Alpaca, or if the 07:00 sale doesn't fill), checks every 30 minutes from 10:00 and buys the overnight hold a minute before the close (not on dates listed in `runs/stocks/no_hold.txt`, one a line, or ever if it says `always`, when it goes flat instead). Logs go to `runs/stocks/logs/<date>.log`. For analysis, each 5-minute decision
(prices, scores, targets, orders) is appended to `runs/stocks/decisions/<date>.jsonl`, and after the close the
day's orders and fills are read back from Alpaca into `runs/stocks/fills/<date>.json`, with slippage in bps
against the price seen when deciding. If something fails, noise strategies (`ultralisk_strat` and
the others) try the step again, then skip it and carry on; an error that still stops the day starts it again until the close, reading
the position back from the broker. Reads are retried, orders are never sent twice blindly, and the last trade of the day is
checked against the position and sent again if it didn't go through. Errors go to `runs/alerts.log`, shown on screen by
`scripts/alert_popup.py`. The machine must be on or asleep (the task wakes it);
you needn't be logged on (the task runs as you in the background; `-Interactive` registers it to run only while
you are logged on, without admin rights). The process runs without a window and keeps Windows awake while it runs. Paper trading ran on a $10k Alpaca paper
account (2026-12-11..17; $100k before) and moved to TradeStation's simulated account on 2026-12-18; position sizes are percentages, so results compare in % terms.

All data lives under `var/` in the repo, or wherever `ULTRALISK_DATA_DIR` points, in four folders
(`src/ultralisk/data/paths.py`): `market/` (downloads that can be rebuilt: stock and option caches),
`captured/` (collected live and not re-downloadable: holdings snapshots, live spread samples; back it up),
`runs/stocks|options/` (logs, decisions, fills) and `research/`. Paths above are relative to it. Point it outside synced folders such as OneDrive or Dropbox (e.g.
`C:\UltraliskData`): they upload thousands of cache files and can lock a file while it is written.

Index members come from the SPY and QQQ holdings files, saved daily under `captured/` with the sampled
live spreads. `.mcp.json` also connects Claude to Alpaca's MCP server (paper, read-only toolsets).

## TradeStation (broker for real money; tested on the simulated account)

`--broker tradestation` sends orders to TradeStation and, for the `ultralisk_*` strategies, reads live prices and
1-minute bars from TradeStation's real-time all-exchange data, with the NYSE calendar (holidays, early closes)
computed from rules by `exchange_calendars` (`pip install -e ".[tradestation]"`), so no Alpaca keys are needed. TradeStation has no
fractional shares, so positions are sized in whole shares. Set up once:

```
# user env vars: TRADESTATION_CLIENT_ID, TRADESTATION_CLIENT_SECRET (your API key)
python -m ultralisk.execution.tradestation login   # browser sign-in; stores TRADESTATION_REFRESH_TOKEN
# optional: TRADESTATION_ACCOUNT_ID (default: your only margin account)
# TRADESTATION_SIM=false only to trade real money (default: simulated account)
```

The real-money strategy (live since 21 Dec 2026) is `ultralisk_strat` (Ultralisk Strategy): `ultralisk_3x` with
last night's hold sold at 07:00 ET pre-market, by a Day+ limit order 0.5% under TradeStation's real-time bid
(unfilled after a minute: cancelled and sold at the open). It needs the task started before 07:00 ET:

```
powershell -ExecutionPolicy Bypass -File scripts\schedule_windows.ps1 -Strategy ultralisk_strat -Broker tradestation -StartEt 06:45
```

On Alpaca there is no pre-market bid on the free data plan, so the same strategy sells at the open.

## Schwab (possible replacement for TradeStation; dry runs only so far)

`--broker schwab` does what `--broker tradestation` does through Schwab's Trader API (orders, positions, real-time
prices, 1-minute bars, the pre-market bid; calendar from rules), without TradeStation's $0.003-a-share clearing
fee. Schwab has no simulated account, so every order is real: run it with `--dry-run` beside the live broker
first. Its log and journal go to `<date>.schwab.log` / `<date>.schwab.jsonl`, so both runs can share a day. Whole
shares; the pre-market sale is a limit order in the SEAMLESS session. Set up once (developer app "Trader API -
Individual", callback `https://127.0.0.1:8182`), then sign in every week:

```
# user env vars: SCHWAB_APP_KEY, SCHWAB_APP_SECRET (your app's key and secret)
python -m ultralisk.execution.schwab login   # browser sign-in, paste back the address; stores SCHWAB_REFRESH_TOKEN, SCHWAB_REFRESH_ISSUED
# optional: SCHWAB_ACCOUNT_NUMBER (default: your only margin account)
powershell -ExecutionPolicy Bypass -File scripts\schedule_windows.ps1 -Strategy ultralisk_strat -Broker schwab -StartEt 06:45 -MaxHoldShares 1
powershell -ExecutionPolicy Bypass -File scripts\schwab_reminder.ps1 -Register   # no admin needed
```

That trades real money (Schwab has no simulated account); add `-DryRun` to log decisions without orders.
`-MaxHoldShares 1` keeps at most 1 share overnight while day trades keep their size.

The sign-in lasts 7 days and can't be extended: the run logs a warning when it expires before the next session's
close, and doesn't trade if it expires before today's. `schwab_reminder.ps1 -Register` adds the task "Ultralisk
Schwab Reminder" (at logon and daily at 16:45 ET, only while you're logged on): a pop-up window asking
"Sign in now?" when the sign-in runs out before the next weekday's close; Yes opens a PowerShell window running the
login. It never shows while a run may be using the sign-in (weekdays 06:30-16:40 ET) and closes itself at 06:30 ET.

## Layout

```
src/ultralisk/
  strategies.py  Named stock/ETF strategies (signals and parameters); the live one is ultralisk_strat
  options/     The options side: SPY/QQQ option data cache, strategies, backtester, broker and live runner
  pipeline/    Orchestrator, pre-market state, the Strategy type and shared rules, intraday session, portfolio, noise-boundary momentum rule
  backtest/    Backtest runner, research periods, trial log, research-only variants (study.py)
  data/        Data provider protocols, Alpaca live and history providers, index membership, ETF holdings, data folder layout (paths.py), local store, test dummy
  execution/   Alpaca, TradeStation and Schwab broker adapters, and their shared HTTP requests with retries
  live.py      The unattended live trading day
```

## Development

GitHub Actions runs `ruff check src tests scripts`, `mypy` and `pytest` on every push.

```
pip install -e ".[dev]"
pytest
```
