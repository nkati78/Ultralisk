"""Index membership from ETF holdings files: SPY for the S&P 500, QQQ for the Nasdaq-100.

These files only show today's holdings, so they are point-in-time for live trading only.
Saving a snapshot each day builds a membership history going forward.
"""

import io
import json
import re
import urllib.request

SPY_HOLDINGS_URL = (
    "https://www.ssga.com/us/en/intermediary/library-content/products/fund-data/etfs/us/holdings-daily-us-en-spy.xlsx"
)
QQQ_HOLDINGS_URL = (
    "https://dng-api.invesco.com/cache/v1/accounts/en_US/shareclasses/QQQ/holdings/fund"
    "?idType=ticker&interval=monthly&productType=ETF"
)

# Exchange tickers like AAPL or BRK.B. Excludes cash lines, CVRs and other non-stock holdings.
_TICKER = re.compile(r"^[A-Z]{1,5}(\.[A-Z])?$")


def parse_spy_holdings(xlsx: bytes) -> list[str]:
    """Tickers from State Street's SPY holdings workbook (header row starts with "Name", "Ticker")."""
    import openpyxl

    sheet = openpyxl.load_workbook(io.BytesIO(xlsx), read_only=True).worksheets[0]
    tickers: list[str] = []
    in_table = False
    for row in sheet.iter_rows(values_only=True):
        if not in_table:
            in_table = row[:2] == ("Name", "Ticker")
            continue
        ticker = row[1]
        if ticker is None:
            break  # end of the holdings table
        if isinstance(ticker, str) and _TICKER.match(ticker):
            tickers.append(ticker)
    return tickers


def parse_qqq_holdings(payload: bytes) -> list[str]:
    """Common-stock tickers from Invesco's QQQ holdings JSON."""
    holdings = json.loads(payload)["holdings"]
    return [
        h["ticker"]
        for h in holdings
        if h.get("securityTypeName") == "Common Stock" and _TICKER.match(h.get("ticker") or "")
    ]


def fetch_index_members() -> dict[str, list[str]]:
    """Current members of each candidate index, downloaded from the ETF issuers."""
    return {
        "SPX": parse_spy_holdings(_download(SPY_HOLDINGS_URL)),
        "NDX": parse_qqq_holdings(_download(QQQ_HOLDINGS_URL)),
    }


def _download(url: str) -> bytes:
    request = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
    with urllib.request.urlopen(request, timeout=30) as response:
        return response.read()
