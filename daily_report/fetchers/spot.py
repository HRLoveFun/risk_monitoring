"""Daily spot history. A missing XAU/XAG series never falls back to futures."""

from __future__ import annotations

import json
import math
import re
from dataclasses import replace
from datetime import date, timedelta

from daily_report.calendar import is_trading_day, previous_trading_day
from daily_report.fetchers.http import HttpClient
from daily_report.fetchers.yahoo import FetchResult
from daily_report.instruments import INSTRUMENTS
from daily_report.metrics import shift_months
from daily_report.models import PriceType

_YAHOO_SOURCES = frozenset({"yahoo", "yahoo_http", "yfinance"})
_DXY_BACKFILL_TOLERANCE_PCT = 0.25


def _symbol(inst_id: str) -> str | None:
    inst = INSTRUMENTS.get(inst_id)
    if inst is None or inst.price_type not in (PriceType.FX, PriceType.SPOT):
        return None
    if inst_id == "dxy":
        return "DINIW"
    if re.fullmatch("[A-Z]{6}=X", inst.symbol):
        return "fx_s" + inst.symbol[:6].lower()
    return None


def fetch_spot_history(inst_id: str, *, http: HttpClient, as_of: date) -> FetchResult | None:
    """Validate Sina day K-lines without evaluating any part of the JSONP."""
    symbol = _symbol(inst_id)
    if not symbol:
        return None
    url = (
        f"https://vip.stock.finance.sina.com.cn/forex/api/jsonp.php/var%20_{symbol}="
        f"/NewForexService.getDayKLine?symbol={symbol}"
    )
    try:
        response = http.get(url, headers={"Referer": "https://finance.sina.com.cn/"})
        if response.status != 200:
            return None
        match = re.search(rf"(?m)^\s*var _{symbol}\s*=\s*\((.+)\);\s*\Z", response.text)
        if not match:
            return None
        lines = json.loads(match.group(1))
    except (ValueError, RuntimeError, OSError):
        return None
    if not isinstance(lines, str):
        return None
    rows = {}
    for row in lines.split("|"):
        fields = row.split(",")
        try:
            day = date.fromisoformat(fields[0])
            if day > as_of or not is_trading_day("FX", day):
                continue
            opening, low, high, close = map(float, fields[1:5])
        except ValueError:
            continue
        if not (0 < low <= opening <= high and low <= close <= high < math.inf):
            continue
        rows[day] = (close, low, high)
    if not rows:
        return None
    days = sorted(rows)[-520:]
    return FetchResult(
        source="sina_forex_daily",
        bars=[(d, rows[d][0]) for d in days],
        meta={
            "symbol": symbol,
            "regular_session": True,
            "daily_close": True,
            "daily_high_low": {
                d.isoformat(): {"low": rows[d][1], "high": rows[d][2]} for d in days
            },
        },
    )


def apply_dxy_history_backfill(
    primary: FetchResult, *, http: HttpClient, as_of: date
) -> FetchResult:
    """Fill internal ^NYICDX gaps only when both adjoining FX closes agree."""
    if primary.status != "ok" or primary.source not in _YAHOO_SOURCES:
        return primary
    yahoo = dict(primary.bars)
    if as_of not in yahoo or previous_trading_day("FX", as_of) not in yahoo:
        return primary
    start = shift_months(as_of, -12)
    days = sorted(d for d in yahoo if d <= as_of and is_trading_day("FX", d))
    gaps = []
    for left, right in zip(days, days[1:]):
        if right <= start or (right - left).days == 1:
            continue
        missing = []
        day = max(left + timedelta(days=1), start)
        while day < right:
            if is_trading_day("FX", day):
                missing.append(day)
            day += timedelta(days=1)
        if missing:
            gaps.append((left, right, missing))
    if not gaps:
        return primary

    try:
        spot = fetch_spot_history("dxy", http=http, as_of=as_of)
    except (ValueError, RuntimeError, OSError):
        return primary
    if not spot or spot.status != "ok" or spot.meta.get("symbol") != "DINIW":
        return primary
    sina = dict(spot.bars)  # Dates, positive prices and OHLC checked by fetch_spot_history.

    def check(d: date) -> dict:
        diff = None
        if d in sina and 0 < yahoo[d] < math.inf:
            diff = abs(sina[d] / yahoo[d] - 1.0) * 100.0
        return {"date": d.isoformat(), "diff_pct": diff,
                "ok": diff is not None and diff <= _DXY_BACKFILL_TOLERANCE_PCT}

    checks = []
    fills = {}
    for left, right, missing in gaps:
        before, after = check(left), check(right)
        accepted = before["ok"] and after["ok"]
        if accepted:
            fills.update((d, sina[d]) for d in missing if d in sina)
        checks.append({
            "gap_start": missing[0].isoformat(), "gap_end": missing[-1].isoformat(),
            "left": before, "right": after, "accepted": accepted,
        })
    if not fills:
        return primary

    meta = dict(primary.meta)
    ranges = dict(meta.get("daily_high_low") or {})
    for d in fills:
        key = d.isoformat()
        if key in spot.meta.get("daily_high_low", {}):
            ranges.setdefault(key, spot.meta["daily_high_low"][key])
    if ranges:
        meta["daily_high_low"] = ranges
    meta["dxy_backfill"] = {
        "source": spot.source, "symbol": "DINIW",
        "dates": [d.isoformat() for d in fills],
        "remaining_missing_dates": [
            d.isoformat() for _, _, missing in gaps for d in missing if d not in fills
        ],
        "tolerance_pct": _DXY_BACKFILL_TOLERANCE_PCT,
        "max_diff_pct": max(c[k]["diff_pct"] for c in checks for k in ("left", "right")
                            if c[k]["diff_pct"] is not None),
        "checks": checks,
    }
    return replace(primary, bars=sorted((yahoo | fills).items()), meta=meta)
