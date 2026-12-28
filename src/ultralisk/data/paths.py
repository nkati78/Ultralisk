"""Where Ultralisk keeps data on disk. Every module gets its folders from here.

    <data dir>/                         ULTRALISK_DATA_DIR (default: var/ in the repo, gitignored)
      market/                           downloads that can be rebuilt (Alpaca; FRED for macro)
        stocks/  daily  bars5  bars1  spreads  extended (QQQ and TQQQ pre/after-hours bars, pre-market spreads)
        options/ SPY  QQQ
        macro/                          FRED daily series, one file each (e.g. VIXCLS, VXNCLS), both sides
        logs/                           download logs
      captured/                         collected live, can't be re-downloaded: back it up
        holdings  live_spreads
      runs/                             what live (paper) trading did, per side
        stocks/  logs  decisions  fills
                 no_hold.txt            dates (YYYY-MM-DD), or `always`, on which the main live run skips the overnight buy, set by hand
        options/ logs  decisions  fills
        alerts.log                      errors from the live runs, shown on screen by scripts/alert_popup.py
      research/                         output of study scripts
"""

import os
from dataclasses import dataclass
from pathlib import Path
from typing import Literal

DATA_DIR = Path(os.environ.get("ULTRALISK_DATA_DIR", "var"))

Side = Literal["stocks", "options"]


@dataclass(frozen=True)
class DataPaths:
    root: Path = DATA_DIR

    @property
    def stock_market(self) -> Path:
        return self.root / "market" / "stocks"

    @property
    def option_market(self) -> Path:
        return self.root / "market" / "options"

    @property
    def macro(self) -> Path:
        return self.root / "market" / "macro"

    @property
    def captured(self) -> Path:
        return self.root / "captured"

    def runs(self, side: Side) -> Path:
        return self.root / "runs" / side

    @property
    def alerts(self) -> Path:
        return self.root / "runs" / "alerts.log"

    @property
    def no_hold(self) -> Path:
        return self.root / "runs" / "stocks" / "no_hold.txt"

    @property
    def research(self) -> Path:
        return self.root / "research"
