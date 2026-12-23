"""`ultralisk_strat`: deflated Sharpe after all the trials, and returns by market regime (stock trials 94-95)

    python scripts/measure_deflated_regimes.py

Declared 2026-12-22 before running, at the user's request (robustness tests after the first two real-money days;
the user's tests 5 and 6). Both are diagnostics on one `ultralisk_strat` run through `run_noise_backtest`,
2016-04-01..2026-12-22, $10k, half-spread costs, no broker fee. Neither has a pass rule.

Trial 94 `ultralisk_strat_deflated_sharpe`: Bailey and Lopez de Prado's deflated Sharpe ratio. With many trials,
the best Sharpe found is inflated by luck; the DSR is the probability that the strategy's true Sharpe is above
the best Sharpe expected from N trials of skill-less strategies, given the variance of the Sharpes those trials
found, the sample length and the returns' skew and fat tails. Daily Sharpe SR, T days, skew g3, kurtosis g4 (not
excess); SR0 = sqrt(V) x ((1 - gamma) x Z(1 - 1/N) + gamma x Z(1 - 1/(N e))), gamma = 0.5772;
DSR = Phi((SR - SR0) sqrt(T - 1) / sqrt(1 - g3 SR + (g4 - 1) / 4 SR^2)). N = every stock trial logged before this
one (93), V = the variance of the annual Sharpes the trial log holds (49 trials report one) / 252, with N = 300 as
a sensitivity (many trials ran several variants). Expected: SR0 ~0.9-1.1 a year; DSR 0.85-0.99 at N = 93, a few
points lower at 300.

Trial 95 `ultralisk_strat_regimes`: the strategy's daily return (close to close, so a day includes the
overnight hold sold that morning) split by QQQ's day, from its 1-minute bars, and by VXN:
- day shape: efficiency |close - open| / (high - low): trend >= 0.5, chop < 0.25, else middle (known only at the
  close: describes where the money comes from, not a filter);
- opening gap: open / previous close - 1: down < -0.5%, up > +0.5%, else flat;
- VXN level: the previous VXN close's percentile among the 252 before it: low < 1/3, high > 2/3, else middle.
Per bucket: days, share of days, mean and median daily return, share of days up, annualised Sharpe, summed log
return (the bucket's share of the total), and QQQ's mean day return. Also the regimes of the 20 worst days.
Expected: trend days earn most of it (mean +0.8% to +1.5% a day), chop days lose (-0.3% to -0.8%); high VXN has
a higher mean and much higher volatility; gap-down days roughly flat (the hold's loss against the day's shorts).
Output also saved to <data dir>/research/trial94_95_deflated_regimes.txt.
"""

import io
import json
import math
from bisect import bisect_left
from contextlib import redirect_stdout
from datetime import date
from pathlib import Path
from statistics import NormalDist

import numpy as np

from overnight import CASH
from ultralisk.backtest import trials
from ultralisk.backtest.runner import run_noise_backtest
from ultralisk.data.alpaca_history import AlpacaHistoryProvider
from ultralisk.data.paths import DataPaths
from ultralisk.strategies import ULTRALISK_STRAT

START, END = date(2016, 4, 1), date(2026, 12, 22)
OUT = "trial94_95_deflated_regimes.txt"
BASE = ULTRALISK_STRAT.name
TRIALS_PATH = Path(__file__).resolve().parents[1] / "research" / "trials.jsonl"
GAMMA = 0.5772156649
Z = NormalDist()


def deflated_sharpe(rets: np.ndarray, n_trials: int, var_annual: float) -> dict:
    sr = rets.mean() / rets.std(ddof=1)
    t = len(rets)
    x = (rets - rets.mean()) / rets.std(ddof=0)
    g3, g4 = float((x ** 3).mean()), float((x ** 4).mean())
    sr0 = math.sqrt(var_annual / 252) * ((1 - GAMMA) * Z.inv_cdf(1 - 1 / n_trials) + GAMMA * Z.inv_cdf(1 - 1 / (n_trials * math.e)))
    dsr = Z.cdf((sr - sr0) * math.sqrt(t - 1) / math.sqrt(1 - g3 * sr + (g4 - 1) / 4 * sr ** 2))
    return {"sharpe_annual": sr * math.sqrt(252), "sr0_annual": sr0 * math.sqrt(252), "dsr": dsr, "skew": g3,
            "kurtosis": g4, "days": t, "n_trials": n_trials}


def qqq_days(provider: AlpacaHistoryProvider, days: list[date]) -> dict[date, dict]:
    out: dict[date, dict] = {}
    prev_close = None
    first = provider.previous_trading_day(days[0])
    for day in [first, *days]:
        rows = [r for r in (provider.minute_rows("QQQ", day) or []) if r]
        if not rows:
            prev_close = None
            continue
        o, c = rows[0][0], rows[-1][3]
        h, lo = max(r[1] for r in rows), min(r[2] for r in rows)
        if prev_close and day != first:
            out[day] = {"eff": abs(c - o) / (h - lo) if h > lo else 0.0, "gap": o / prev_close - 1, "ret": c / prev_close - 1}
        prev_close = c
    return out


def vxn_percentile() -> callable:
    raw = json.loads((DataPaths().macro / "VXNCLS.json").read_text())["observations"]
    vdays = sorted(date.fromisoformat(d) for d in raw)
    values = [raw[d.isoformat()] for d in vdays]

    def pct(day: date) -> float | None:
        i = bisect_left(vdays, day)  # closes before `day`
        if i < 253:
            return None
        window, last = values[i - 253:i - 1], values[i - 1]
        return sum(v < last for v in window) / len(window)

    return pct


def bucket_table(title: str, labels: dict[date, str], order: list[str], rets: dict[date, float], qqq: dict) -> None:
    total = sum(math.log1p(r) for r in rets.values())
    print(f"\n{title}")
    print(f"{'bucket':10}{'days':>7}{'share':>8}{'mean':>9}{'median':>9}{'up':>7}{'Sharpe':>8}{'log sum':>9}{'of total':>10}{'QQQ mean':>10}")
    for b in order:
        ds = [d for d, lab in labels.items() if lab == b and d in rets]
        if not ds:
            continue
        r = np.array([rets[d] for d in ds])
        logsum = float(np.log1p(r).sum())
        sharpe = r.mean() / r.std(ddof=1) * math.sqrt(252) if len(r) > 1 else 0.0
        print(f"{b:10}{len(ds):7d}{len(ds) / len(labels):8.1%}{r.mean():9.3%}{float(np.median(r)):9.3%}{(r > 0).mean():7.1%}"
              f"{sharpe:8.2f}{logsum:9.3f}{logsum / total:10.1%}{np.mean([qqq[d]['ret'] for d in ds]):10.3%}")


def run() -> None:
    n_logged = sum(1 for _ in TRIALS_PATH.open(encoding="utf-8"))
    sharpes = [json.loads(l)["results"]["sharpe"] for l in TRIALS_PATH.open(encoding="utf-8")
               if "sharpe" in (json.loads(l).get("results") or {})]
    var_annual = float(np.var(sharpes, ddof=1))
    provider = AlpacaHistoryProvider.from_env()
    result = run_noise_backtest(provider, ULTRALISK_STRAT, START, END, initial_cash=CASH, benchmark="SPY")
    days = [d.day for d in result.daily]
    rets = np.array([d.daily_return for d in result.daily])
    print(f"{days[0]} .. {days[-1]}; {len(days)} days; half-spread costs, no broker fee")

    print(f"\nTrial 94, deflated Sharpe: {n_logged} trials logged, {len(sharpes)} report a Sharpe "
          f"(annual: mean {np.mean(sharpes):.2f}, sd {math.sqrt(var_annual):.2f}, min {min(sharpes):.2f}, max {max(sharpes):.2f})")
    dsr = {}
    for n in (n_logged, 300):
        d = deflated_sharpe(rets, n, var_annual)
        dsr[n] = d
        print(f"N = {n:4d}: Sharpe {d['sharpe_annual']:.2f} a year vs {d['sr0_annual']:.2f} expected from luck; "
              f"DSR {d['dsr']:.4f} (skew {d['skew']:.2f}, kurtosis {d['kurtosis']:.1f}, {d['days']} days)")
    trials.record_trial("study", f"{BASE}_deflated_sharpe", START, END,
                        {"strategy": BASE, "variant": "deflated_sharpe", "initial_cash": CASH, "fee": "none",
                         "sharpe_variance_annual": var_annual, "trials_reporting_sharpe": len(sharpes)},
                        {f"n{n}": v for n, v in dsr.items()})

    qqq = qqq_days(provider, days)
    rmap = {d: float(r) for d, r in zip(days, rets) if d in qqq}
    shape = {d: ("trend" if q["eff"] >= 0.5 else "chop" if q["eff"] < 0.25 else "middle") for d, q in qqq.items()}
    gap = {d: ("down" if q["gap"] < -0.005 else "up" if q["gap"] > 0.005 else "flat") for d, q in qqq.items()}
    pct = vxn_percentile()
    vxn = {}
    for d in qqq:
        p = pct(d)
        if p is not None:
            vxn[d] = "low" if p < 1 / 3 else "high" if p > 2 / 3 else "middle"
    print("\nTrial 95, returns by regime (strategy's day = close to close, including the overnight hold sold that morning)")
    bucket_table("QQQ day shape (efficiency |close - open| / range)", shape, ["trend", "middle", "chop"], rmap, qqq)
    bucket_table("QQQ opening gap", gap, ["down", "flat", "up"], rmap, qqq)
    bucket_table("VXN level (previous close's percentile in the prior 252)", vxn, ["low", "middle", "high"], rmap, qqq)
    worst = sorted(rmap, key=rmap.get)[:20]
    print("\n20 worst days: date, return, shape, gap, VXN, QQQ day")
    for d in worst:
        print(f"{d}  {rmap[d]:8.2%}  {shape[d]:7} {gap[d]:5} {vxn.get(d, '-'):7} {qqq[d]['ret']:8.2%}")
    summary = {}
    for name, labels in (("shape", shape), ("gap", gap), ("vxn", vxn)):
        for b in set(labels.values()):
            r = np.array([rmap[d] for d, lab in labels.items() if lab == b and d in rmap])
            summary[f"{name}_{b}"] = {"days": len(r), "mean": float(r.mean()), "sum_log": float(np.log1p(r).sum())}
    log = trials.record_trial("study", f"{BASE}_regimes", START, END,
                              {"strategy": BASE, "variant": "regimes", "initial_cash": CASH, "fee": "none"}, summary)
    print(trials.describe(log))


def main() -> None:
    out = io.StringIO()
    with redirect_stdout(out):
        run()
    print(out.getvalue())
    research = DataPaths().research
    research.mkdir(parents=True, exist_ok=True)
    (research / OUT).write_text(out.getvalue(), encoding="utf-8")


if __name__ == "__main__":
    main()
