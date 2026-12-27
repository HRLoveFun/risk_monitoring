"""Yahoo Finance free chart API fetcher (optional yfinance first, HTTP fallback).

No paid data.  ``use_yfinance`` can be disabled in tests/offline mode.  All
responses are treated as untrusted input and parsed defensively.
"""

from __future__ import annotations

import math
import re
import urllib.parse
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, timedelta
from typing import Any

from daily_report.calendar import BEIJING, market_timezone, previous_trading_day, to_beijing
from daily_report.fetchers.http import HttpClient
from daily_report.fetchers.spot import StakTrakrSpotFetcher, spot_metal_for_symbol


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


def _utc_or_raise(value: datetime) -> datetime:
    if value.tzinfo is None:
        return value.replace(tzinfo=UTC)
    return value.astimezone(UTC)


def _parse_interval(value: Any, default: timedelta = timedelta(minutes=1)) -> timedelta:
    if isinstance(value, timedelta):
        return value if value > timedelta(0) else default
    if not isinstance(value, str):
        return default
    m = re.fullmatch(
        r"\s*(\d+)\s*(m|min|mins|minute|minutes|h|hr|hour|hours|d|day|days)\s*",
        value.strip().lower(),
    )
    if not m:
        return default
    amount = int(m.group(1))
    unit = m.group(2)
    if amount <= 0:
        return default
    if unit == "m" or unit.startswith("min"):
        return timedelta(minutes=amount)
    if unit == "h" or unit.startswith("hour") or unit == "hr":
        return timedelta(hours=amount)
    return timedelta(days=amount)


def parse_yahoo_chart(payload: dict[str, Any], market: str) -> list[tuple[date, float]]:
    result = ((payload or {}).get("chart") or {}).get("result") or []
    if not result:
        return []
    first = result[0] or {}
    timestamps = first.get("timestamp") or []
    indicators = first.get("indicators") or {}
    quotes = indicators.get("quote") or []
    if not quotes:
        return []
    closes = (quotes[0] or {}).get("close") or []
    tz = market_timezone(market)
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
        spot_fetcher: StakTrakrSpotFetcher | None = None,
        spot_max_wait_seconds: float = 2.0,
    ):
        self.http = http or HttpClient()
        self.use_yfinance = use_yfinance
        self.spot_fetcher = spot_fetcher or StakTrakrSpotFetcher(
            self.http, max_wait_seconds=spot_max_wait_seconds
        )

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
            tz = market_timezone(market)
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
            meta = {
                "regular_session": True,
                "timezone": getattr(tz, "key", str(tz)),
                "daily_high_low": daily_high_low,
            }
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
                bars = parse_yahoo_chart(payload, market)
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

    def fetch_snapshot_quote(
        self,
        symbol: str,
        market: str,
        now_utc: datetime,
        *,
        request_started_utc: datetime | None = None,
    ) -> dict[str, Any]:
        """Latest completed intraday quote at or before the target time.

        ``now_utc`` is the analysis cutoff (e.g. 07:30 Beijing converted to
        UTC), not a wall-clock stamp to attach to untimestamped prices.  A
        Yahoo intraday timestamp is the bar start: the bar is only usable once
        ``start + interval <= target`` (so a 07:29 1m bar completing at 07:30
        qualifies, while a 07:30-starting bar does not).  No actual timestamp,
        HTTP failure, or an overnight stale quote is never promoted to normal.
        BTC's 24h baseline is strict exact-clock matching; FX/spot use the
        previous expected early-morning snapshot from the provider's intraday
        series, with an explicit baseline date.
        """
        target = _utc_or_raise(now_utc)
        encoded = urllib.parse.quote(symbol, safe="")
        url = (
            f"https://query1.finance.yahoo.com/v8/finance/chart/{encoded}"
            "?range=5d&interval=1m&includePrePost=false"
        )
        max_staleness = timedelta(minutes=45)
        try:
            resp = self.http.get(url, headers={"Accept": "application/json"})
            if resp.status == 404 and spot_metal_for_symbol(symbol):
                try:
                    return self.spot_fetcher.fetch_snapshot(
                        symbol, target, request_started_utc=request_started_utc
                    )
                except Exception as exc:  # noqa: BLE001 - bounded fallback failure
                    return {
                        "status": "not_available",
                        "error": f"spot_fallback_{type(exc).__name__}",
                        "price": None,
                        "previous_price": None,
                        "change_24h_pct": None,
                        "captured_at_utc": None,
                        "source": "staktrakr",
                    }
            if resp.status != 200:
                return {
                    "status": "not_available",
                    "error": f"HTTP{resp.status}",
                    "price": None,
                    "previous_price": None,
                    "change_24h_pct": None,
                    "captured_at_utc": None,
                    "source": "yahoo_http",
                }
            payload = resp.json()
            result = ((payload.get("chart") or {}).get("result") or [None])[0] or {}
            meta = result.get("meta") or {}
            interval = _parse_interval(meta.get("dataGranularity"), timedelta(minutes=1))
            if interval >= timedelta(days=1):
                return {
                    "status": "not_available",
                    "error": "daily_bar_not_allowed_for_snapshot",
                    "price": None,
                    "previous_price": None,
                    "change_24h_pct": None,
                    "captured_at_utc": None,
                    "source": "yahoo_http",
                }
            timestamps = result.get("timestamp") or []
            quotes = ((result.get("indicators") or {}).get("quote") or [{}])[0]
            closes = quotes.get("close") or []
            raw_points: dict[datetime, float] = {}
            for ts, c in zip(timestamps, closes, strict=False):
                ts_value = _finite_float(ts)
                price = _finite_float(c)
                if ts_value is None or price is None:
                    continue
                try:
                    point_ts = datetime.fromtimestamp(ts_value, tz=UTC)
                except (TypeError, ValueError, OSError, OverflowError):
                    continue
                raw_points[point_ts] = price
            if not raw_points:
                return {
                    "status": "missing",
                    "error": "missing actual timestamped quote",
                    "price": None,
                    "previous_price": None,
                    "change_24h_pct": None,
                    "captured_at_utc": None,
                    "source": "yahoo_http",
                }

            # Every intraday bar (including 1m OHLC) is available only at its
            # completion time = bar-start timestamp + bar interval.
            usable: list[tuple[datetime, datetime, float]] = []
            for point_ts in sorted(raw_points):
                available_at = point_ts + interval
                if available_at > target:
                    continue
                usable.append((point_ts, available_at, raw_points[point_ts]))

            if not usable:
                return {
                    "status": "missing",
                    "error": "no completed quote at or before target time",
                    "price": None,
                    "previous_price": None,
                    "change_24h_pct": None,
                    "captured_at_utc": None,
                    "source": "yahoo_http",
                }

            latest_start, latest_available, latest_price = usable[-1]
            if latest_available < target - max_staleness:
                return {
                    "status": "stale",
                    "error": "stale_overnight_or_overnight_like_quote",
                    "price": latest_price,
                    "previous_price": None,
                    "change_24h_pct": None,
                    "captured_at_utc": latest_available,
                    "source": "yahoo_http",
                    "meta": {
                        "quote_time_utc": latest_available.isoformat(),
                        "observed_at_utc": latest_available.isoformat(),
                        "available_at_utc": latest_available.isoformat(),
                        "bar_start_utc": latest_start.isoformat(),
                        "target_time_utc": target.isoformat(),
                        "stale_seconds": (target - latest_available).total_seconds(),
                        "data_interval_seconds": interval.total_seconds(),
                    },
                }

            by_available = {available_at: price for _, available_at, price in usable}
            sym_upper = (symbol or "").upper()
            is_crypto = "BTC" in sym_upper or sym_upper.endswith("-USD")
            previous_price: float | None = None
            previous_time: datetime | None = None
            expected_prev_target: datetime | None = None
            previous_adjacent_session: bool | None = None
            baseline_gap_reason: str | None = None
            if is_crypto:
                # Strict 24h clock alignment: missing previous clock point means
                # no change (None), never a fabricated zero or fallback close.
                prev_candidate = latest_available - timedelta(hours=24)
                if prev_candidate in by_available:
                    previous_time = prev_candidate
                    previous_price = by_available[prev_candidate]
            else:
                # FX/spot: require a real adjacent-minute completion timestamp
                # at the expected 07:30 slot on the previous GLOBAL trading day.
                # Missing slots may only fall back to an older session's same
                # slot as a non-adjacent reference (report marks reference-only);
                # never relax to a different minute or a daily bar.
                target_bj = to_beijing(target)
                report_date_bj = target_bj.date()
                expected_session = previous_trading_day("GLOBAL", report_date_bj)
                session = expected_session
                previous_adjacent_session = False
                for idx in range(6):
                    prev_target = datetime(
                        session.year,
                        session.month,
                        session.day,
                        target_bj.hour,
                        target_bj.minute,
                        target_bj.second,
                        target_bj.microsecond,
                        tzinfo=BEIJING,
                    ).astimezone(UTC)
                    if idx == 0:
                        expected_prev_target = prev_target
                    exact_price = by_available.get(prev_target)
                    if exact_price is not None:
                        previous_time, previous_price = prev_target, exact_price
                        previous_adjacent_session = session == expected_session
                        if not previous_adjacent_session:
                            baseline_gap_reason = "missing_adjacent_session_minute_bar"
                        break
                    session = previous_trading_day("GLOBAL", session)
                if previous_time is None:
                    baseline_gap_reason = "missing_previous_session_minute_bar"

            change = None
            if previous_price is not None and previous_price != 0:
                candidate = (latest_price / previous_price - 1.0) * 100.0
                if math.isfinite(candidate):
                    change = candidate
            meta_out: dict[str, Any] = {
                "quote_time_utc": latest_available.isoformat(),
                "observed_at_utc": latest_available.isoformat(),
                "available_at_utc": latest_available.isoformat(),
                "bar_start_utc": latest_start.isoformat(),
                "target_time_utc": target.isoformat(),
                "captured_at_utc": latest_available.isoformat(),
                "data_interval_seconds": interval.total_seconds(),
                "snapshot_basis": "0730_beijing_intraday_completion",
                "baseline_date": to_beijing(latest_available).date().isoformat(),
            }
            if expected_prev_target is not None:
                meta_out["expected_previous_quote_time_utc"] = expected_prev_target.isoformat()
                meta_out["expected_previous_quote_date_beijing"] = (
                    to_beijing(expected_prev_target).date().isoformat()
                )
            if previous_time is not None:
                meta_out["previous_quote_time_utc"] = previous_time.isoformat()
                meta_out["previous_bar_start_utc"] = (
                    previous_time - interval
                ).isoformat()
                meta_out["previous_quote_date_beijing"] = (
                    to_beijing(previous_time).date().isoformat()
                )
                meta_out["previous_adjacent_session"] = bool(previous_adjacent_session)
            if baseline_gap_reason:
                meta_out["previous_baseline_gap_reason"] = baseline_gap_reason
            return {
                "price": latest_price,
                "previous_price": previous_price,
                "change_24h_pct": change,
                "captured_at_utc": latest_available,
                "observed_at_utc": latest_available,
                "available_at_utc": latest_available,
                "bar_start_utc": latest_start,
                "source": "yahoo_http",
                "status": "ok",
                "meta": meta_out,
            }
        except Exception as exc:  # noqa: BLE001
            return {
                "status": "not_available",
                "error": type(exc).__name__,
                "price": None,
                "previous_price": None,
                "change_24h_pct": None,
                "captured_at_utc": None,
                "source": "yahoo_http",
            }
