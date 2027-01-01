"""TOPIX price index history from Naver, checked against the same completed JPX session."""

from __future__ import annotations

import json
import math
import re
import unicodedata
from datetime import date, datetime
from typing import Any

from daily_report.calendar import (
    is_trading_day,
    last_trading_day,
    market_close_utc,
    market_timezone,
)
from daily_report.fetchers.http import HttpClient
from daily_report.fetchers.yahoo import FetchResult
from daily_report.metrics import shift_months

_NAVER = "https://api.stock.naver.com/index/.TOPX/price"
_NAVER_PAGE_SIZE = 60
# A rolling year needs about 5 pages; the cap bounds reruns for older dates.
_NAVER_MAX_PAGES = 16
_JPX = "https://www.jpx.co.jp/market/indices/e_indices_stock_price3.txt"
_JPX_TIME = "https://www.jpx.co.jp/market/indices/e_indices_stock_price3.time.txt"


def _num(value: Any) -> float | None:
    if isinstance(value, bool):
        return None
    try:
        num = float(unicodedata.normalize("NFKC", str(value)).replace(",", "").strip())
    except (TypeError, ValueError):
        return None
    return num if math.isfinite(num) and num > 0 else None


def _jpx_snapshot(http: HttpClient) -> tuple[float, str, datetime] | None:
    try:
        resp = http.get(_JPX)
        if getattr(resp, "status", None) != 200:
            return None
        root = (json.loads(resp.text) or {}).get("MainStockIndex")
        if isinstance(root, list):
            item = next((x for x in root if isinstance(x, dict) and x.get("marketName") == "TOPIX"), None)
        else:
            item = root.get("Topix") if isinstance(root, dict) else None
        if not isinstance(item, dict) or item.get("marketName") != "TOPIX":
            return None
        price = _num(item.get("currentPrice"))
        if price is None:
            return None
        t_resp = http.get(_JPX_TIME)
        if getattr(t_resp, "status", None) != 200:
            return None
        stamp = (getattr(t_resp, "text", "") or "").strip()
        if not re.fullmatch(r"\d{12}", stamp):
            return None
        ts = datetime.strptime(stamp, "%Y%m%d%H%M")
        return price, stamp, ts
    except Exception:  # noqa: BLE001 - cross-check/fallback is best effort, never invents data
        return None


def _naver_row_identity(row: Any) -> bool:
    if not isinstance(row, dict) or row.get("worldIndexSymbol") != ".TOPX":
        return False
    market = row.get("stockExchangeType")
    return (
        isinstance(market, dict)
        and market.get("code") == "TYO"
        and market.get("name") == "TOKYO"
        and market.get("zoneId") == "Asia/Tokyo"
    )


def _naver_local_time(row: dict[str, Any]) -> datetime | None:
    raw = row.get("localTradedAt")
    if not isinstance(raw, str):
        return None
    try:
        ts = datetime.fromisoformat(raw.strip())
    except ValueError:
        return None
    if ts.tzinfo is None:
        return None
    return ts.astimezone(market_timezone("JP"))


def _parse_naver_row(row: Any) -> tuple[date, float] | None:
    if not _naver_row_identity(row):
        return None
    local = _naver_local_time(row)
    if local is None:
        return None
    day = local.date()
    if not is_trading_day("JP", day) or local < market_close_utc("JP", day):
        return None
    open_ = _num(row.get("openPrice"))
    high = _num(row.get("highPrice"))
    low = _num(row.get("lowPrice"))
    close = _num(row.get("closePrice"))
    if open_ is None or high is None or low is None or close is None:
        return None
    if not (low <= open_ <= high and low <= close <= high):
        return None
    return day, close


def _fetch_naver_history(http: HttpClient, target: date) -> dict[date, float]:
    # Include the preceding session when the one-year comparison date is a holiday.
    cutoff = last_trading_day("JP", shift_months(target, -12))
    closes: dict[date, float] = {}
    disputed: set[date] = set()
    oldest = None
    for page in range(1, _NAVER_MAX_PAGES + 1):
        try:
            resp = http.get(_NAVER, params={"pageSize": _NAVER_PAGE_SIZE, "page": page})
            if resp.status != 200:
                break
            rows = resp.json()
        except (ValueError, RuntimeError, OSError):
            break
        if not isinstance(rows, list) or not rows:
            break
        previous = oldest
        for row in rows:
            parsed = _parse_naver_row(row)
            if not parsed:
                continue
            day, close = parsed
            if oldest is None or day < oldest:
                oldest = day
            if day > target or day in disputed:
                continue
            if day in closes and closes[day] != close:
                disputed.add(day)
                del closes[day]
                continue
            closes[day] = close
        if oldest == previous or oldest <= cutoff or len(rows) < _NAVER_PAGE_SIZE:
            break
    return closes


def fetch_topix(http: HttpClient, as_of: date) -> FetchResult | None:
    """Keep TOPIX close history and compare or supply the target close from JPX."""
    target = last_trading_day("JP", as_of)
    closes = _fetch_naver_history(http, target)
    meta: dict[str, Any] = {"symbol": "TOPIX", "price_basis": "close"}
    source = "naver"
    conflict = False
    snapshot = _jpx_snapshot(http)
    if snapshot:
        price, stamp, ts = snapshot
        if ts.date() == target and (ts.hour, ts.minute) >= (15, 30):
            if target in closes:
                diff = abs(price - closes[target]) / closes[target] * 100.0
                conflict = diff > 0.05
                meta["cross_check_jpx"] = {
                    "status": "conflict" if conflict else "ok",
                    "ok": not conflict, "conflict": conflict, "diff_pct": diff,
                    "jpx_close": price, "jpx_time": stamp,
                }
            else:
                source = "naver+jpx" if closes else "jpx"
                meta["fallback"] = {"source": "jpx", "date": target.isoformat(), "time": stamp}
                if not closes:
                    meta["history_missing"] = True
                closes[target] = price
    if not closes:
        return None
    if target not in closes:
        meta["latest_missing"] = target.isoformat()
    return FetchResult(
        bars=sorted(closes.items()), source=source, meta=meta,
        status="conflict" if conflict else "ok",
        error="TOPIX与JPX同日收盘值不一致" if conflict else "",
    )
