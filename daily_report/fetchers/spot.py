"""Daily spot history. A missing XAU/XAG series never falls back to futures."""

from __future__ import annotations

import json
import math
import re
from datetime import date

from daily_report.calendar import is_trading_day
from daily_report.fetchers.http import HttpClient
from daily_report.fetchers.yahoo import FetchResult
from daily_report.instruments import INSTRUMENTS
from daily_report.models import PriceType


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
