"""A small on-disk store for data we collect ourselves and can't re-download later:
daily index membership snapshots and sampled daily spreads. One JSON file per (kind, date).
"""

import json
import os
from datetime import date
from pathlib import Path
from typing import Any

DEFAULT_DATA_DIR = Path(os.environ.get("ULTRALISK_DATA_DIR", "var"))


class LocalStore:
    def __init__(self, root: Path = DEFAULT_DATA_DIR) -> None:
        self._root = root

    def load(self, kind: str, day: date) -> Any | None:
        path = self._path(kind, day)
        return json.loads(path.read_text(encoding="utf-8")) if path.exists() else None

    def save(self, kind: str, day: date, value: Any) -> None:
        path = self._path(kind, day)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(value, sort_keys=True), encoding="utf-8")

    def latest_on_or_before(self, kind: str, day: date) -> tuple[date, Any] | None:
        """The most recent entry dated `day` or earlier: what was known as of `day`."""
        folder = self._root / kind
        dates = sorted(date.fromisoformat(p.stem) for p in folder.glob("*.json")) if folder.exists() else []
        known = [d for d in dates if d <= day]
        return (known[-1], self.load(kind, known[-1])) if known else None

    def _path(self, kind: str, day: date) -> Path:
        return self._root / kind / f"{day.isoformat()}.json"
