"""Stooq free CSV backup fetcher for global indices/FX."""

from __future__ import annotations

import csv
import io
from datetime import date

from daily_report.fetchers.http import HttpClient
from daily_report.fetchers.yahoo import FetchResult

# Only equivalent same-underlying symbols are mapped.  Non-equivalent
# substitutes are deliberately absent and therefore reported as missing:
#   ^STOXX (STOXX Europe 600) != ^sx5e (Euro Stoxx 50)
#   ^AXJO (ASX 200) != ^aord (All Ordinaries)
#   DX-Y.NYB / ^NYICDX (US Dollar Index) != dx.f (dollar futures)
STOOQ_SYMBOLS: dict[str, str] = {
    "^SPX": "^spx",
    "^GSPC": "^spx",
    "^NDX": "^ndx",
    "^DJI": "^dji",
    "^HSI": "^hsi",
    "^N225": "^nkx",
    "^FTSE": "^ukx",
    "EURUSD=X": "eurusd",
    "USDJPY=X": "usdjpy",
    "USDCNY=X": "usdcny",
    "GC=F": "gc.f",
    "CL=F": "cl.f",
    "BTC-USD": "btcusd",
}


def parse_stooq_csv(text: str) -> list[tuple[date, float]]:
    out: dict[date, float] = {}
    reader = csv.DictReader(io.StringIO(text or ""))
    for row in reader:
        d = row.get("Date") or row.get("date")
        c = row.get("Close") or row.get("close")
        if not d or not c or c.lower() == "null":
            continue
        try:
            out[date.fromisoformat(d[:10])] = float(c)
        except ValueError:
            continue
    return sorted(out.items())


class StooqFetcher:
    def __init__(self, http: HttpClient | None = None):
        self.http = http or HttpClient()

    def fetch_history(self, symbol: str) -> FetchResult:
        stooq_sym = STOOQ_SYMBOLS.get(symbol)
        if not stooq_sym:
            return FetchResult(bars=[], source="stooq", status="not_available", error="no mapping")
        try:
            resp = self.http.get(
                "https://stooq.com/q/d/l/", params={"s": stooq_sym, "i": "d"}
            )
            if resp.status != 200:
                return FetchResult(bars=[], source="stooq", status="not_available", error=f"HTTP{resp.status}")
            bars = parse_stooq_csv(resp.text)
            if not bars:
                return FetchResult(bars=[], source="stooq", status="not_available", error="empty")
            return FetchResult(bars=bars, source="stooq", status="ok", meta={"symbol": stooq_sym})
        except Exception as exc:  # noqa: BLE001
            return FetchResult(bars=[], source="stooq", status="not_available", error=type(exc).__name__)
