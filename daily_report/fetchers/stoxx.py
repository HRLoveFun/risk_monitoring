"""Fill Yahoo ^STOXX close gaps using the official STOXX Europe 600 EUR price index."""

from __future__ import annotations

import json
import math
import re
from dataclasses import replace
from datetime import UTC, date, datetime, timedelta

from daily_report.calendar import is_trading_day
from daily_report.fetchers.http import HttpClient
from daily_report.fetchers.yahoo import FetchResult
from daily_report.metrics import shift_months

STOXX_URL = "https://stoxx.com/index/SXXP/"
STOXX_ISIN = "EU0009658202"
VSTOXX_URL = "https://stoxx.com/index/V2TX/"
VSTOXX_ISIN = "DE000A0C3QF1"
V2TX_URL = VSTOXX_URL
V2TX_ISIN = VSTOXX_ISIN


def _parse_chart_data(
    html: str,
    *,
    isin: str,
    as_of: date,
    identity_ok: bool,
    trading_calendar: str | None = None,
) -> list[tuple[date, float]]:
    if not re.search(rf"""window\.index_isin\s*=\s*['"]{isin}['"]""", html):
        return []
    if not identity_ok:
        return []
    match = re.search(r"window\.chart_data\s*=\s*", html)
    if not match:
        return []
    try:
        rows, _ = json.JSONDecoder().raw_decode(html, match.end())
    except ValueError:
        return []
    if not isinstance(rows, list):
        return []
    closes = {}
    for row in rows:
        if not isinstance(row, list) or len(row) < 2:
            continue
        timestamp, price = row[:2]
        if isinstance(timestamp, bool) or isinstance(price, bool):
            continue
        try:
            day = datetime.fromtimestamp(float(timestamp) / 1000, tz=UTC).date()
            value = float(price)
        except (TypeError, ValueError, OverflowError, OSError):
            continue
        if float(timestamp) <= 0 or day > as_of:
            continue
        if trading_calendar is not None and not is_trading_day(trading_calendar, day):
            continue
        if math.isfinite(value) and value > 0:
            closes[day] = value
    return sorted(closes.items())


def parse_stoxx_chart_data(html: str, *, as_of: date) -> list[tuple[date, float]]:
    """Read the historical series only. The dropdown also lists other return variants."""
    identity_ok = "SXXP" in html and bool(re.search(r"EUR\s+\(?Price\b", html, re.I))
    return _parse_chart_data(
        html,
        isin=STOXX_ISIN,
        as_of=as_of,
        identity_ok=identity_ok,
    )


def parse_vstoxx_chart_data(html: str, *, as_of: date) -> list[tuple[date, float]]:
    """Read the VSTOXX (V2TX) EUR price series from the STOXX index page."""
    identity_ok = bool(re.search(r"\bVSTOXX\b", html, re.I)) and bool(
        re.search(r"EUR\s+\(?Price\b", html, re.I)
    )
    return _parse_chart_data(
        html,
        isin=VSTOXX_ISIN,
        as_of=as_of,
        identity_ok=identity_ok,
        trading_calendar="EUREX",
    )


parse_v2tx_chart_data = parse_vstoxx_chart_data


def apply_stoxx_official_backfill(
    instrument_id: str, primary: FetchResult, *, http: HttpClient, as_of: date
) -> FetchResult:
    if instrument_id != "eu_stoxx600" or primary.status != "ok" or not primary.bars:
        return primary
    start = shift_months(as_of, -12)
    existing = dict(primary.bars)
    dates = (start + timedelta(days=i) for i in range((as_of - start).days + 1))
    missing = {d for d in dates if d not in existing and is_trading_day("SXXP", d)}
    if not missing:
        return primary
    try:
        response = http.get(STOXX_URL, headers={"Accept": "text/html"})
        if response.status != 200:
            return primary
        official = dict(parse_stoxx_chart_data(response.text, as_of=as_of))
    except Exception:  # Network errors must not discard an otherwise valid Yahoo series.
        return primary
    fills = sorted(missing.intersection(official))
    overlap = [d for d in existing if start <= d <= as_of and d in official]
    if not fills or not overlap:
        return primary
    # Same 0.05% tolerance used to cross-check other equity indices.
    if any(not math.isfinite(existing[d]) or existing[d] <= 0 for d in overlap):
        return primary
    max_diff = max(abs(official[d] / existing[d] - 1) * 100 for d in overlap)
    if max_diff > 0.05:
        return primary
    detail = {
        "source": "stoxx_official",
        "isin": STOXX_ISIN,
        "dates": [d.isoformat() for d in fills],
        "remaining_missing_dates": [d.isoformat() for d in sorted(missing.difference(official))],
        "overlap_count": len(overlap),
        "max_diff_pct": max_diff,
    }
    return replace(
        primary,
        bars=sorted(primary.bars + [(d, official[d]) for d in fills]),
        meta={**primary.meta, "official_backfill": detail},
    )
