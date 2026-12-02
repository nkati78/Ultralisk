"""Regenerate src/ultralisk/data/index_changes.csv from Wikipedia's historical components tables.

    python scripts/fetch_index_changes.py

Review the diff before committing: Wikipedia is edited by hand, and backtests depend on this file.
"""

import json
import urllib.request
from datetime import date
from pathlib import Path

from ultralisk.data.membership import CHANGES_FILE, parse_changes_wikitext, save_changes

PAGES = {
    "SPX": "Historical_components_of_the_S%26P_500",
    "NDX": "Historical_components_of_the_Nasdaq-100",
}
API = "https://en.wikipedia.org/w/api.php?action=parse&page={}&prop=wikitext&format=json&formatversion=2"


def main() -> None:
    changes = []
    for index, page in PAGES.items():
        request = urllib.request.Request(API.format(page), headers={"User-Agent": "ultralisk-index-history/1.0"})
        with urllib.request.urlopen(request) as response:
            text = json.load(response)["parse"]["wikitext"]
        parsed = parse_changes_wikitext(text, index)
        print(f"{index}: {len(parsed)} changes, {min(c.day for c in parsed)} .. {max(c.day for c in parsed)}")
        changes.extend(parsed)
    out = Path(__file__).resolve().parent.parent / "src" / "ultralisk" / "data" / CHANGES_FILE
    save_changes(changes, str(out), date.today())
    print(f"wrote {out}")


if __name__ == "__main__":
    main()
