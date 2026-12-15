"""Download daily FRED series into <data dir>/market/macro/<SERIES>.json.

    python scripts/download_fred.py [--series VIXCLS,VXNCLS] [--start 1990-01-01]

Needs FRED_API_KEY (see scripts/fetch_release_dates.py). Each file: {"series", "title", "units",
"frequency", "fetched", "observations": {ISO date: value}}; FRED's missing values (".", market holidays)
are left out. Re-running replaces the file with FRED's current values (FRED revises some series; VIX
closes are final). Defaults: VIXCLS (CBOE VIX, S&P 500 30-day implied volatility, daily close, from
1990) and VXNCLS (CBOE VXN, the same for the Nasdaq-100, from 2001).
"""

import argparse
import json
from datetime import date

from fetch_release_dates import fred
from ultralisk.data.paths import DataPaths


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--series", default="VIXCLS,VXNCLS")
    parser.add_argument("--start", default="1990-01-01")
    args = parser.parse_args()
    folder = DataPaths().macro
    folder.mkdir(parents=True, exist_ok=True)
    for series in args.series.split(","):
        info = fred("series", series_id=series)["seriess"][0]
        obs = fred("series/observations", series_id=series, observation_start=args.start)["observations"]
        values = {o["date"]: float(o["value"]) for o in obs if o["value"] != "."}
        (folder / f"{series}.json").write_text(json.dumps({
            "series": series, "title": info["title"], "units": info["units"], "frequency": info["frequency"],
            "fetched": date.today().isoformat(), "observations": values}))
        first, last = min(values), max(values)
        print(f"{series}: {info['title']} ({info['units']}), {len(values)} days {first}..{last}")


if __name__ == "__main__":
    main()
