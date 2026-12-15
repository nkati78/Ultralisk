"""Fetch the dates of the major 08:30 ET US economic releases from FRED, for stock trials 43-44.

    python scripts/fetch_release_dates.py [--start 2016-01-01] [--end 2025-12-31]

Needs a free FRED API key in FRED_API_KEY (fredaccount.stlouisfed.org, "API Keys"). Writes
src/ultralisk/data/release_dates.csv: '# ' header lines, then one line per day with any of the releases,
"<ISO date>,<names joined by ;>". All five are published at 08:30 ET: CPI and PPI (BLS), the Employment
Situation (BLS), advance retail sales (Census) and GDP, every estimate (BEA). FRED lists the dates each
release actually came out, so shutdown delays (2018-19, 2025) are as they happened.
"""

import argparse
import json
import os
import urllib.parse
import urllib.request
from collections import defaultdict
from datetime import date
from pathlib import Path

RELEASES = {"cpi": 10, "employment": 50, "ppi": 46, "retail_sales": 9, "gdp": 53}  # FRED release ids
OUT = Path(__file__).resolve().parents[1] / "src" / "ultralisk" / "data" / "release_dates.csv"


def fred(path: str, **params: str) -> dict:
    query = urllib.parse.urlencode({**params, "api_key": os.environ["FRED_API_KEY"], "file_type": "json"})
    with urllib.request.urlopen(f"https://api.stlouisfed.org/fred/{path}?{query}", timeout=30) as r:
        return json.load(r)


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--start", type=date.fromisoformat, default=date(2016, 1, 1))
    parser.add_argument("--end", type=date.fromisoformat, default=date(2025, 12, 31))
    args = parser.parse_args()
    days: dict[date, list[str]] = defaultdict(list)
    for name, rid in RELEASES.items():
        title = fred("release", release_id=str(rid))["releases"][0]["name"]
        dates = [date.fromisoformat(d["date"]) for d in fred("release/dates", release_id=str(rid), limit="10000",
                                                              include_release_dates_with_no_data="false")["release_dates"]]
        dates = [d for d in dates if args.start <= d <= args.end]
        print(f"{name:13} {rid:3}  {title}: {len(dates)} dates")
        for d in dates:
            days[d].append(name)
    lines = [f"# fetched {date.today().isoformat()} from FRED release dates, {args.start}..{args.end}",
             "# " + ", ".join(f"{n}={rid}" for n, rid in RELEASES.items()) + " (FRED release ids); all at 08:30 ET"]
    lines += [f"{d.isoformat()},{';'.join(days[d])}" for d in sorted(days)]
    OUT.write_text("\n".join(lines) + "\n", encoding="utf-8")
    print(f"{len(days)} days -> {OUT}")


if __name__ == "__main__":
    main()
