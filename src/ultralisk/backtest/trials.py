"""The research trial log: one JSON line per backtest or IC measurement, kept in git.

Every run is a trial, including failures: with many strategies tested, the best one looks good
partly by luck, so its result has to be judged against how many were tried, and against how
often validation and holdout data have been looked at. The log is that count. Each entry holds
enough to rerun the trial: strategy parameters, dates, settings and the git commit.
"""

import json
import subprocess
from dataclasses import asdict, fields, is_dataclass
from datetime import UTC, date, datetime, time
from pathlib import Path
from typing import Any

from ultralisk.backtest import periods
from ultralisk.pipeline.noise import NoiseMomentum
from ultralisk.pipeline.strategy import Strategy

REPO_ROOT = Path(__file__).resolve().parents[3]
TRIALS_PATH = REPO_ROOT / "research" / "trials.jsonl"


def strategy_parameters(strategy: Any) -> dict[str, Any]:
    """The strategy's settings, with its signal function by name."""
    out: dict[str, Any] = {}
    for f in fields(strategy):
        value = getattr(strategy, f.name)
        if f.name in ("name", "description"):
            continue
        out[f.name] = (value.__name__ if callable(value) else asdict(value) if is_dataclass(value) and not isinstance(value, type)
                       else value.isoformat() if isinstance(value, time) else value)
    return out


def record_trial(
    kind: str,  # "backtest", "ic", or "study" (a signal measured before it is a Strategy)
    strategy: Strategy | NoiseMomentum | Any,  # any strategy dataclass; a study names itself (str) names itself; its parameters go in settings
    start: date,
    end: date,
    settings: dict[str, Any],
    results: dict[str, Any],
    path: Path = TRIALS_PATH,
    period_map: dict[str, tuple[date, date]] | None = None,  # the options side has its own periods
) -> list[dict[str, Any]]:
    """Append one trial to the log and return the whole log, this trial last."""
    entry = {
        "time": datetime.now(UTC).isoformat(timespec="seconds"),
        "kind": kind,
        "strategy": strategy if isinstance(strategy, str) else strategy.name,
        "start": start.isoformat(),
        "end": end.isoformat(),
        "periods": _touched(start, end, period_map or periods.PERIODS),
        "commit": _git_commit(),
        "parameters": {} if isinstance(strategy, str) else strategy_parameters(strategy),
        "settings": settings,
        "results": results,
    }
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8") as f:
        f.write(json.dumps(entry) + "\n")
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line]


def describe(log: list[dict[str, Any]], path: Path = TRIALS_PATH, period_map: dict[str, tuple[date, date]] | None = None) -> str:
    """One line for the console: this trial's number and how often each period has been used."""
    per_period = {name: sum(name in t["periods"] for t in log) for name in period_map or periods.PERIODS}
    counts = ", ".join(f"{name} {n}" for name, n in per_period.items() if n)
    return f"trial {len(log)} logged to {path.relative_to(REPO_ROOT)} (trials touching: {counts})"


def _touched(start: date, end: date, period_map: dict[str, tuple[date, date]]) -> list[str]:
    return [name for name, (lo, hi) in period_map.items() if start <= hi and lo <= end]


def _git_commit() -> str | None:
    """HEAD, with "+dirty" if code differs from it (the trial log itself aside)."""
    def git(*args: str) -> str:
        return subprocess.run(["git", *args], cwd=REPO_ROOT, capture_output=True, text=True, check=True).stdout.strip()

    try:
        commit = git("rev-parse", "--short", "HEAD")
        dirty = git("status", "--porcelain", "--", ".", ":!research/trials.jsonl")
    except (OSError, subprocess.CalledProcessError):
        return None
    return commit + ("+dirty" if dirty else "")
