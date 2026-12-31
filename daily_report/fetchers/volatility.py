"""Official fallbacks for volatility indices (STOXX VSTOXX and Cboe history)."""

from __future__ import annotations

import math
import re
from dataclasses import replace
from datetime import date, datetime

from daily_report.calendar import is_trading_day, last_trading_day, previous_trading_day
from daily_report.fetchers.http import HttpClient
from daily_report.fetchers.stoxx import (
    VSTOXX_ISIN,
    VSTOXX_URL,
    parse_vstoxx_chart_data,
)
from daily_report.fetchers.yahoo import FetchResult

CBOE_HISTORY_URL = "https://cdn.cboe.com/api/global/us_indices/daily_prices/{ticker}_History.csv"
CBOE_TOLERANCE_PCT = 0.05
STOXX_TOLERANCE_PCT = 0.05

# Explicit mapping keeps the requested ticker tied to the instrument symbol.
CBOE_FALLBACK_TICKERS: dict[str, str] = {
    "vix": "VIX",
    "vix9d": "VIX9D",
    "vix3m": "VIX3M",
    "vix6m": "VIX6M",
    "vvix": "VVIX",
    "skew": "SKEW",
    "vxn": "VXN",
    "vxd": "VXD",
    "shortvol": "SHORTVOL",
    "vin": "VIN",
    "gvz": "GVZ",
    "ovx": "OVX",
}


def cboe_history_url(ticker: str) -> str:
    clean = ticker.strip().lstrip("^").upper()
    return CBOE_HISTORY_URL.format(ticker=clean)


def parse_cboe_history_csv(
    text: str, *, ticker: str, as_of: date
) -> list[tuple[date, float]]:
    """Parse a Cboe daily history CSV strictly; malformed rows are ignored."""
    expected_ticker = ticker.strip().lstrip("^").upper()
    if not re.fullmatch(r"[A-Z0-9]+", expected_ticker):
        return []
    lines = [line.strip() for line in (text or "").lstrip("\ufeff").splitlines() if line.strip()]
    if not lines:
        return []
    header = [cell.strip().strip('"').upper() for cell in lines[0].split(",")]
    if header == ["DATE", "OPEN", "HIGH", "LOW", "CLOSE"]:
        close_index = 4
    elif header == ["DATE", expected_ticker]:
        close_index = 1
    else:
        return []
    closes: dict[date, float] = {}
    for line in lines[1:]:
        cells = [cell.strip().strip('"') for cell in line.split(",")]
        if len(cells) <= close_index:
            continue
        try:
            day = datetime.strptime(cells[0], "%m/%d/%Y").date()
        except ValueError:
            continue
        if day > as_of or day.weekday() >= 5 or not is_trading_day("US", day):
            continue
        try:
            value = float(cells[close_index].replace(",", ""))
        except (TypeError, ValueError):
            continue
        if not math.isfinite(value) or value <= 0:
            continue
        if day in closes:
            if abs(closes[day] - value) > 1e-9:
                return []
            continue
        closes[day] = value
    return sorted(closes.items())


def _session_dates(market: str, as_of: date) -> tuple[date, date]:
    expected = as_of if is_trading_day(market, as_of) else last_trading_day(market, as_of)
    return expected, previous_trading_day(market, expected)


def _valid_map(result: FetchResult, as_of: date) -> dict[date, float]:
    out: dict[date, float] = {}
    for day, raw in result.bars or []:
        if day is None or day > as_of:
            continue
        if isinstance(raw, bool):
            continue
        try:
            value = float(raw)
        except (TypeError, ValueError):
            continue
        if math.isfinite(value) and value > 0:
            out[day] = value
    return out


def _fallback_needed(
    result: FetchResult, expected: date, previous: date, as_of: date
) -> bool:
    if str(result.status).lower() not in ("ok", "normal", "success"):
        return True
    usable = _valid_map(result, as_of)
    if not usable:
        return True
    return expected not in usable or previous not in usable


def _detail(
    *,
    source: str,
    dates: list[date],
    remaining: list[date],
    overlap_count: int,
    max_diff: float,
    ticker: str = "",
    isin: str = "",
) -> dict[str, object]:
    detail: dict[str, object] = {
        "source": source,
        "dates": [d.isoformat() for d in dates],
        "remaining_missing_dates": [d.isoformat() for d in sorted(remaining)],
        "overlap_count": overlap_count,
        "max_diff_pct": max_diff,
    }
    if ticker:
        detail["ticker"] = ticker
    if isin:
        detail["isin"] = isin
    return detail


def _merge_official(
    primary: FetchResult,
    official: dict[date, float],
    *,
    expected: date,
    previous: date,
    as_of: date,
    source: str,
    ticker: str = "",
    isin: str = "",
    tolerance_pct: float = 0.05,
) -> FetchResult:
    if not official:
        return primary
    # Keep primary values at every date (including dates after as_of) when merging.
    all_existing: dict[date, float] = {}
    for day, raw in primary.bars or []:
        if day is None or isinstance(raw, bool):
            continue
        try:
            value = float(raw)
        except (TypeError, ValueError):
            continue
        if math.isfinite(value):
            all_existing[day] = value
    overlaps = [d for d in official if d in all_existing]
    max_diff = 0.0
    for day in overlaps:
        value = all_existing[day]
        if value <= 0:
            return primary
        diff = abs(official[day] / value - 1.0) * 100.0
        if not math.isfinite(diff):
            return primary
        max_diff = max(max_diff, diff)
    if max_diff > tolerance_pct:
        return primary

    if all_existing:
        needed = [d for d in (expected, previous) if d not in all_existing]
        fills = sorted(d for d in needed if d in official)
        if not fills:
            return primary
        merged = dict(all_existing)
        for day in fills:
            merged[day] = official[day]
        status = primary.status
        if str(status).lower() not in ("ok", "normal", "success") and expected in merged:
            status = "ok"
        detail = _detail(
            source=source,
            dates=fills,
            remaining=[d for d in (expected, previous) if d not in merged],
            overlap_count=len(overlaps),
            max_diff=max_diff,
            ticker=ticker,
            isin=isin,
        )
        meta = {**primary.meta, "official_backfill": detail, "volatility_fallback": detail}
        return replace(primary, bars=sorted(merged.items()), status=status, meta=meta)

    bars = sorted(official.items())
    detail = _detail(
        source=source,
        dates=[d for d, _ in bars],
        remaining=[d for d in (expected, previous) if d not in official],
        overlap_count=len(overlaps),
        max_diff=max_diff,
        ticker=ticker,
        isin=isin,
    )
    meta = {**primary.meta, "official_backfill": detail, "volatility_fallback": detail}
    return FetchResult(bars=bars, source=source, status="ok", error="", meta=meta)


def _v2tx_fallback(result: FetchResult, *, http: HttpClient, as_of: date) -> FetchResult:
    if str(result.status).lower() == "conflict":
        return result
    expected, previous = _session_dates("EUREX", as_of)
    if not _fallback_needed(result, expected, previous, as_of):
        return result
    try:
        response = http.get(VSTOXX_URL, headers={"Accept": "text/html"})
        if response.status != 200:
            return result
        bars = parse_vstoxx_chart_data(response.text, as_of=as_of)
    except Exception:  # Network/parse failures must not discard an existing result.
        return result
    if not bars:
        return result
    return _merge_official(
        result,
        dict(bars),
        expected=expected,
        previous=previous,
        as_of=as_of,
        source="stoxx_official",
        ticker="V2TX",
        isin=VSTOXX_ISIN,
        tolerance_pct=STOXX_TOLERANCE_PCT,
    )


def _cboe_fallback(
    inst_id: str, result: FetchResult, *, http: HttpClient, as_of: date
) -> FetchResult:
    ticker = CBOE_FALLBACK_TICKERS.get(inst_id)
    if not ticker:
        return result
    if str(result.status).lower() == "conflict":
        return result
    expected, previous = _session_dates("US", as_of)
    if not _fallback_needed(result, expected, previous, as_of):
        return result
    try:
        response = http.get(cboe_history_url(ticker), headers={"Accept": "text/csv"})
        if response.status != 200:
            return result
        bars = parse_cboe_history_csv(response.text, ticker=ticker, as_of=as_of)
    except Exception:  # Network/parse failures must not discard an existing result.
        return result
    if not bars:
        return result
    return _merge_official(
        result,
        dict(bars),
        expected=expected,
        previous=previous,
        as_of=as_of,
        source="cboe_official",
        ticker=ticker,
        tolerance_pct=CBOE_TOLERANCE_PCT,
    )


def volatility_fallback(
    inst_id: str, result: FetchResult, *, http: HttpClient, as_of: date
) -> FetchResult:
    """Fill missing volatility closes from official sources without fabricating values.

    V2TX uses the STOXX VSTOXX page.  Other Cboe volatility indices try the
    official Cboe history CSV only when Yahoo lacks the latest or adjacent
    previous session.  MOVE and computed alias rows are left untouched.
    """
    if inst_id == "v2tx":
        return _v2tx_fallback(result, http=http, as_of=as_of)
    return _cboe_fallback(inst_id, result, http=http, as_of=as_of)
