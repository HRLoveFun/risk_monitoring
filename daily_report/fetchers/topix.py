"""TOPIX price index history, checked against JPX for the same completed session."""

from __future__ import annotations

import json
import math
import re
import unicodedata
from datetime import date, datetime
from typing import Any

from daily_report.calendar import is_trading_day, market_timezone
from daily_report.fetchers.http import HttpClient
from daily_report.fetchers.yahoo import FetchResult

_HISTORY = "https://nikkeiyosoku.com/data/?topix_chart"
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


def _jpx_check(http: HttpClient, last_date: date, last_close: float) -> dict[str, Any]:
    out: dict[str, Any] = {"status": "not_comparable", "conflict": False}
    try:
        resp = http.get(_JPX)
        if getattr(resp, "status", None) != 200:
            return out
        root = (json.loads(resp.text) or {}).get("MainStockIndex")
        if isinstance(root, list):
            item = next((x for x in root if isinstance(x, dict) and x.get("marketName") == "TOPIX"), None)
        else:
            item = root.get("Topix") if isinstance(root, dict) else None
        if not isinstance(item, dict) or item.get("marketName") != "TOPIX":
            return out
        jpx_close = _num(item.get("currentPrice"))
        t_resp = http.get(_JPX_TIME)
        if getattr(t_resp, "status", None) != 200:
            return out
        stamp = (getattr(t_resp, "text", "") or "").strip()
        if not re.fullmatch(r"\d{12}", stamp):
            return out
        ts = datetime.strptime(stamp, "%Y%m%d%H%M")
        if jpx_close is None or ts.date() != last_date or (ts.hour, ts.minute) < (15, 30):
            return out
        diff = abs(jpx_close - last_close) / last_close * 100.0
        out.update(
            status="conflict" if diff > 0.05 else "ok", ok=diff <= 0.05,
            conflict=diff > 0.05,
            jpx_close=jpx_close,
            jpx_time=stamp,
            diff_pct=diff,
        )
    except Exception:  # noqa: BLE001 - cross-check is best effort, never invents data
        return out
    return out


def fetch_topix(http: HttpClient, as_of: date) -> FetchResult | None:
    """Read the TOPIX series only, excluding holidays and mismatched axis dates."""
    try:
        response = http.post_json(_HISTORY, {"period": 6}, form=True)
        if response.status != 200:
            return None
        payload = response.json()
        series = next(
            s for s in payload["series"]
            if s.get("name") == "TOPIX" and s.get("id") == "main-series" and s.get("type") == "line"
        )
        closes = {}
        tz = market_timezone("JP")
        for label, point in zip(payload["axis"], series["data"], strict=True):
            if not isinstance(point, list) or len(point) != 2:
                continue
            price = _num(point[1])
            if price is None or not isinstance(point[0], (int, float)):
                continue
            d = datetime.fromtimestamp(point[0] / 1000, tz).date()
            if d.isoformat() == label and d <= as_of and is_trading_day("JP", d):
                closes[d] = price
    except Exception:  # Provider failure leaves the existing source chain available.
        return None
    if not closes:
        return None
    bars = sorted(closes.items())[-500:]
    check = _jpx_check(http, *bars[-1])
    meta = {"symbol": "TOPIX", "price_basis": "close"}
    if "diff_pct" in check:
        meta["cross_check_jpx"] = check
    return FetchResult(
        bars=bars, source="nikkeiyosoku", meta=meta,
        status="conflict" if check["conflict"] else "ok",
        error="TOPIX与JPX同日收盘值不一致" if check["conflict"] else "",
    )
