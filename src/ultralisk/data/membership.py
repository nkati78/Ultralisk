"""Point-in-time index membership for backtests: a saved holdings snapshot, rolled back through
the dated additions and removals that happened after each past date.

The change lists come from Wikipedia's "Historical components of the S&P 500" and "Historical
components of the Nasdaq-100" tables (`scripts/fetch_index_changes.py` regenerates
`index_changes.csv`). A change is effective at the open of its date: a stock added on D is a
member on D, a stock removed on D is not.
"""

import csv
import re
from dataclasses import dataclass
from datetime import date, datetime
from importlib.resources import files

CHANGES_FILE = "index_changes.csv"
# Nasdaq-100 members that are ADRs, not common stock. Live membership drops them using QQQ's
# security types; the change list has no types, so history drops them by name.
ADRS = frozenset({"ASML", "ARM", "PDD", "AZN", "JD", "BIDU", "NTES"})


@dataclass(frozen=True)
class IndexChange:
    day: date
    index: str  # "SPX" or "NDX"
    added: str | None
    removed: str | None


def parse_changes_wikitext(text: str, index: str) -> list[IndexChange]:
    """Rows of the first `{| ... id="changes"` table: date, added ticker, added name, removed
    ticker, removed name, reason (and refs)."""
    start = text.index('id="changes"')
    table = text[start:text.index("\n|}", start)]
    changes: list[IndexChange] = []
    for row in table.split("\n|-")[1:]:
        cells: list[str] = []
        for line in row.strip().splitlines():
            if line.startswith("!") or not line.startswith("|"):
                continue
            cells.extend(c.strip() for c in line.lstrip("|").split("||"))
        if len(cells) < 4:
            continue
        day = _parse_date(cells[0])
        if day is None:
            continue
        added, removed = _ticker(cells[1]), _ticker(cells[3])
        if added or removed:
            changes.append(IndexChange(day, index, added, removed))
    return changes


def _parse_date(cell: str) -> date | None:
    cell = re.sub(r"<ref.*", "", cell).strip()
    for fmt in ("%B %d, %Y", "%Y-%m-%d", "%b %d, %Y"):
        try:
            return datetime.strptime(cell, fmt).date()
        except ValueError:
            continue
    return None


def _ticker(cell: str) -> str | None:
    """'AAPL', '{{NYSE|BRK.B}}' or '[[...|XYZ]]' -> the ticker; '' -> None."""
    cell = re.sub(r"<ref.*", "", cell).strip()
    cell = re.sub(r"[{}\[\]]", "", cell).split("|")[-1].strip()
    return cell.upper() or None


def save_changes(changes: list[IndexChange], path: str, fetched: date) -> None:
    with open(path, "w", newline="", encoding="utf-8") as f:
        f.write(f"# fetched {fetched.isoformat()}\n")
        writer = csv.writer(f)
        writer.writerow(["date", "index", "added", "removed"])
        for c in sorted(changes, key=lambda c: (c.day, c.index, c.added or "", c.removed or "")):
            writer.writerow([c.day.isoformat(), c.index, c.added or "", c.removed or ""])


def load_changes() -> tuple[date, list[IndexChange]]:
    """(the day the list was fetched, the changes). Changes after that day are unknown, so a
    snapshot rolled back with this list must not be newer than it."""
    first, *rows = files("ultralisk.data").joinpath(CHANGES_FILE).read_text(encoding="utf-8").splitlines()
    fetched = date.fromisoformat(first.removeprefix("# fetched "))
    return fetched, [
        IndexChange(date.fromisoformat(r["date"]), r["index"], r["added"] or None, r["removed"] or None)
        for r in csv.DictReader(rows)
    ]


class IndexHistory:
    """Members of each index on any date from `earliest` up to the snapshot date."""

    def __init__(self, snapshot: dict[str, list[str]], snapshot_day: date, changes: list[IndexChange]) -> None:
        self._snapshot = {index: set(members) for index, members in snapshot.items()}
        self._snapshot_day = snapshot_day
        self._changes = sorted(changes, key=lambda c: c.day, reverse=True)  # newest first, undone in order

    def members(self, index: str, as_of: date) -> list[str]:
        if as_of > self._snapshot_day:
            raise ValueError(f"membership after the snapshot ({self._snapshot_day}) is not known")
        members = set(self._snapshot.get(index, set()))
        for c in self._changes:
            if c.index != index or c.day > self._snapshot_day:
                continue
            if c.day <= as_of:
                break
            if c.added:
                members.discard(c.added)
            if c.removed:
                members.add(c.removed)
        return sorted(members - ADRS)
