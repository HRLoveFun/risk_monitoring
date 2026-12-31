"""Yahoo Finance free chart API fetcher (optional yfinance first, HTTP fallback).

No paid data.  ``use_yfinance`` can be disabled in tests/offline mode.  All
responses are treated as untrusted input and parsed defensively.
"""

from __future__ import annotations

import math
import urllib.parse
from dataclasses import dataclass, field
from datetime import UTC, date, datetime
from typing import Any
from zoneinfo import ZoneInfo

from daily_report.calendar import market_timezone
from daily_report.fetchers.http import HttpClient


@dataclass
class FetchResult:
    bars: list[tuple[date, float]] = field(default_factory=list)
    source: str = "yahoo"
    status: str = "ok"
    error: str = ""
    meta: dict[str, Any] = field(default_factory=dict)


def _finite_float(value: Any) -> float | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        num = float(value)
    except (TypeError, ValueError):
        return None
    return num if math.isfinite(num) else None


def _history_timezone(symbol: str | None, market: str) -> Any:
    """Yahoo daily bar date belongs to the instrument's local exchange date.

    FX (and precious-metal spot quotes quoted like FX) use London; the dollar
    index ^NYICDX is New York; BTC is UTC.
    """
    sym = (symbol or "").strip().upper()
    if sym in ("^NYICDX", "DX-Y.NYB"):
        return ZoneInfo("America/New_York")
    if sym == "BTC-USD" or sym.startswith("BTC-"):
        return UTC
    if sym.endswith("=X"):
        return ZoneInfo("Europe/London")
    return market_timezone(market)


def parse_yahoo_chart(
    payload: dict[str, Any], market: str, symbol: str | None = None
) -> list[tuple[date, float]]:
    result = ((payload or {}).get("chart") or {}).get("result") or []
    if not result:
        return []
    first = result[0] or {}
    if (first.get("meta") or {}).get("dataGranularity") not in (None, "1d"):
        return []
    timestamps = first.get("timestamp") or []
    indicators = first.get("indicators") or {}
    quotes = indicators.get("quote") or []
    if not quotes:
        return []
    closes = (quotes[0] or {}).get("close") or []
    tz = _history_timezone(symbol, market)
    if symbol is None:
        tz_name = str((first.get("meta") or {}).get("exchangeTimezoneName") or "")
        if tz_name:
            try:
                tz = ZoneInfo(tz_name)
            except Exception:  # noqa: BLE001 - untrusted timezone name
                pass
    out: dict[date, float] = {}
    for ts, close in zip(timestamps, closes, strict=False):
        close_value = _finite_float(close)
        ts_value = _finite_float(ts)
        if close_value is None or ts_value is None:
            continue
        try:
            d = datetime.fromtimestamp(ts_value, tz=tz).date()
            out[d] = close_value
        except (TypeError, ValueError, OSError, OverflowError):
            continue
    return sorted(out.items())


class YahooFetcher:
    def __init__(
        self,
        http: HttpClient | None = None,
        *,
        use_yfinance: bool = True,
    ):
        self.http = http or HttpClient()
        self.use_yfinance = use_yfinance

    def _yfinance_history_bundle(
        self, symbol: str, market: str, period: str, interval: str
    ) -> tuple[list[tuple[date, float]], dict[str, Any]]:
        if not self.use_yfinance:
            return [], {}
        try:
            import yfinance as yf  # type: ignore
        except ImportError:
            return [], {}
        try:
            df = yf.Ticker(symbol).history(
                period=period,
                interval=interval,
                auto_adjust=False,
                prepost=False,
            )
            if df is None or df.empty or "Close" not in df:
                return [], {}
            tz = _history_timezone(symbol, market)
            out: dict[date, float] = {}
            high_low: dict[date, dict[str, float]] = {}
            for idx, row in df.iterrows():
                val = _finite_float(row.get("Close"))
                if val is None:
                    continue
                ts = idx.to_pydatetime() if hasattr(idx, "to_pydatetime") else idx
                if isinstance(ts, datetime):
                    local_ts = (
                        ts.replace(tzinfo=tz)
                        if ts.tzinfo is None
                        else ts.astimezone(tz)
                    )
                    trade_date = local_ts.date()
                elif isinstance(ts, date):
                    trade_date = ts
                else:
                    continue
                out[trade_date] = val
                high = _finite_float(row.get("High"))
                low = _finite_float(row.get("Low"))
                if high is not None and low is not None:
                    high_low[trade_date] = {"high": high, "low": low}
                else:
                    high_low.pop(trade_date, None)
            bars = sorted(out.items())
            kept_dates = {d for d, _ in bars}
            daily_high_low = {
                d.isoformat(): high_low[d]
                for d in sorted(high_low)
                if d in kept_dates
            }
            meta: dict[str, Any] = {
                "regular_session": True,
                "timezone": getattr(tz, "key", str(tz)),
            }
            meta["daily_high_low"] = daily_high_low
            return bars, meta
        except Exception:  # noqa: BLE001 - fallback to direct HTTP
            return [], {}

    def _yfinance_history(
        self, symbol: str, market: str, period: str, interval: str
    ) -> list[tuple[date, float]]:
        bars, _ = self._yfinance_history_bundle(symbol, market, period, interval)
        return bars

    def fetch_history(
        self,
        symbol: str,
        market: str,
        *,
        range_: str = "2y",
        interval: str = "1d",
    ) -> FetchResult:
        if interval != "1d":
            return FetchResult(status="not_available", error="daily_interval_required")
        bars, yf_meta = self._yfinance_history_bundle(
            symbol, market, period=range_, interval=interval
        )
        if bars:
            return FetchResult(
                bars=bars,
                source="yfinance",
                status="ok",
                meta={"symbol": symbol, **yf_meta},
            )
        encoded = urllib.parse.quote(symbol, safe="")
        errors: list[str] = []
        for host in ("query1.finance.yahoo.com", "query2.finance.yahoo.com"):
            url = (
                f"https://{host}/v8/finance/chart/{encoded}"
                f"?range={range_}&interval={interval}&includePrePost=false&events=div%2Csplit"
            )
            try:
                resp = self.http.get(url, headers={"Accept": "application/json"})
                if resp.status != 200:
                    errors.append(f"{host}:HTTP{resp.status}")
                    continue
                payload = resp.json()
                bars = parse_yahoo_chart(payload, market, symbol)
                if bars:
                    return FetchResult(
                        bars=bars,
                        source="yahoo_http",
                        status="ok",
                        meta={"symbol": symbol, "host": host},
                    )
                errors.append(f"{host}:empty")
            except Exception as exc:  # noqa: BLE001
                errors.append(f"{host}:{type(exc).__name__}")
        return FetchResult(
            bars=[],
            source="yahoo",
            status="not_available",
            error=";".join(errors),
            meta={"symbol": symbol},
        )
