"""Sina A-share index kline fetcher and CSIndex cross-check."""

from __future__ import annotations

import json
import math
import re
from datetime import date
from typing import Any

from daily_report.calendar import beijing_date, is_trading_day, previous_trading_day
from daily_report.fetchers.http import HttpClient
from daily_report.fetchers.yahoo import FetchResult

# Only verified real index codes are allowed in the fallback.  The explicit
# name/market/code tuple prevents accepting an ETF or stock response that
# happens to be returned by a mis-mapped vendor endpoint.
_CN_INDEX_SPECS: dict[str, dict[str, str]] = {
    "000300": {"prefix": "sh", "market": "1", "secid": "1.000300", "name": "沪深300"},
    "000985": {"prefix": "sh", "market": "1", "secid": "1.000985", "name": "中证全指"},
    "000688": {"prefix": "sh", "market": "1", "secid": "1.000688", "name": "科创50"},
    "931643": {"prefix": "sh", "market": "2", "secid": "2.931643", "name": "科创创业50"},
}


def _finite_float(value: Any) -> float | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        num = float(value)
    except (TypeError, ValueError):
        return None
    return num if math.isfinite(num) else None


def _index_symbol_parts(sina_symbol: str) -> tuple[dict[str, str], str] | None:
    m = re.fullmatch(r"\s*([A-Za-z]{2})?(\d{6})\s*", sina_symbol or "")
    if not m:
        return None
    prefix = (m.group(1) or "sh").lower()
    code = m.group(2)
    spec = _CN_INDEX_SPECS.get(code)
    if spec is None or prefix != spec["prefix"]:
        return None
    return spec, code


def parse_sina_kline(text: str) -> list[tuple[date, float]]:
    """Parse Sina kline JSON/JSONP array into (date, close)."""
    s = (text or "").strip()
    if not s:
        return []
    # Some endpoints return JSONP-like or single-quoted data.
    m = re.search(r"(\[.*\])", s, re.S)
    if m:
        s = m.group(1)
    try:
        data = json.loads(s)
    except ValueError:
        s2 = s.replace("'", '"')
        try:
            data = json.loads(s2)
        except ValueError:
            return []
    if not isinstance(data, list):
        return []
    out: dict[date, float] = {}
    for row in data:
        if not isinstance(row, dict):
            continue
        day = row.get("day") or row.get("date") or row.get("d")
        raw_close = row["close"] if "close" in row else row.get("c")
        close = _finite_float(raw_close)
        if not day or close is None:
            continue
        try:
            out[date.fromisoformat(str(day)[:10])] = close
        except (ValueError, TypeError):
            continue
    return sorted(out.items())


def parse_eastmoney_index_kline(
    payload: Any, sina_symbol: str
) -> list[tuple[date, float]]:
    """Parse an Eastmoney index kline response after strict identity checks."""
    parts = _index_symbol_parts(sina_symbol)
    if parts is None or not isinstance(payload, dict):
        return []
    spec, code = parts
    data = payload.get("data")
    if not isinstance(data, dict):
        return []
    if str(data.get("code", "")).strip() != code:
        return []
    name = data.get("name")
    if name is not None and str(name).strip() and spec["name"] not in str(name):
        return []
    if (
        "market" in data
        and data.get("market") is not None
        and str(data.get("market")) != spec["market"]
    ):
        return []
    klines = data.get("klines")
    if not isinstance(klines, list):
        return []
    out: dict[date, float] = {}
    for row in klines:
        if isinstance(row, str):
            cols = row.split(",")
            if len(cols) < 3:
                continue
            raw_date, raw_close = cols[0].strip(), cols[2].strip()
        elif isinstance(row, dict):
            raw_date = str(row.get("date") or row.get("day") or "").strip()
            raw_close = row.get("close", row.get("c"))
        else:
            continue
        if not raw_date:
            continue
        try:
            trade_date = date.fromisoformat(raw_date[:10])
        except (ValueError, TypeError):
            continue
        close = _finite_float(raw_close)
        if close is None or close <= 0:
            continue
        out[trade_date] = close
    return sorted(out.items())


def _validate_history_for_cutoff(
    bars: list[tuple[date, float]], as_of: date
) -> tuple[list[tuple[date, float]], str]:
    """Trim to cutoff and reject empty, stale or incomplete histories.

    Acceptance is based on the latest completed CN trading session, never on
    bar count: an old 520-row series (e.g. ending in 2016) must fail just as an
    empty response does.  If today's bar is present, the previous trading day
    must also be present; otherwise today's price is not allowed to stand in
    for the missing prior session.
    """
    trimmed = [(d, v) for d, v in bars if d <= as_of]
    if not trimmed:
        return [], "no_bars_at_or_before_as_of"
    dates = {d for d, _ in trimmed}
    latest = trimmed[-1][0]
    prev_session = previous_trading_day("CN", as_of)
    if latest == as_of:
        if not is_trading_day("CN", as_of):
            return [], f"non_trading_latest_date:{latest.isoformat()}"
        if prev_session not in dates:
            return [], f"missing_previous_trading_day:{prev_session.isoformat()}"
    elif latest != prev_session:
        return [], (
            f"stale_latest_date:{latest.isoformat()};"
            f"expected:{prev_session.isoformat()}"
        )
    return trimmed, ""


class SinaFetcher:
    def __init__(self, http: HttpClient | None = None):
        self.http = http or HttpClient()

    def _fetch_eastmoney_fallback(
        self,
        sina_symbol: str,
        datalen: int,
        *,
        as_of: date | None = None,
    ) -> tuple[list[tuple[date, float]], dict[str, Any], str]:
        parts = _index_symbol_parts(sina_symbol)
        if parts is None:
            return [], {}, "no verified eastmoney index mapping"
        spec, code = parts
        url = "https://push2his.eastmoney.com/api/qt/stock/kline/get"
        params = {
            "secid": spec["secid"],
            "fields1": "f1,f2,f3,f4,f5,f6",
            "fields2": "f51,f52,f53,f54,f55,f56",
            "klt": "101",
            "fqt": "0",
            "beg": "0",
            "end": as_of.strftime("%Y%m%d") if as_of else "20500101",
            "lmt": str(max(1, int(datalen))),
        }
        try:
            resp = self.http.get(
                url,
                headers={
                    "Referer": "https://quote.eastmoney.com/",
                    "Accept": "application/json",
                },
                params=params,
            )
            if resp.status != 200:
                return [], {}, f"HTTP{resp.status}"
            payload = resp.json()
            bars = parse_eastmoney_index_kline(payload, sina_symbol)
            if not bars:
                return [], {}, "empty_or_identity_mismatch"
            name = str(((payload or {}).get("data") or {}).get("name") or spec["name"])
            meta = {
                "provider": "eastmoney",
                "index_code": code,
                "index_name": name,
                "url": url,
                "symbol": sina_symbol,
            }
            return bars, meta, ""
        except Exception as exc:  # noqa: BLE001
            return [], {}, type(exc).__name__

    def fetch_history(
        self,
        sina_symbol: str,
        *,
        datalen: int = 520,
        as_of: date | None = None,
    ) -> FetchResult:
        cutoff = as_of or beijing_date()
        headers = {"Referer": "https://finance.sina.com.cn/"}
        urls = [
            "https://money.finance.sina.com.cn/quotes_service/api/json_v2.php/CN_MarketData.getKLineData",
            "https://quotes.sina.cn/cn/api/json_v2.php/CN_MarketDataService.getKLineData",
        ]
        errors: list[str] = []

        def try_eastmoney() -> FetchResult | None:
            bars, meta, fallback_error = self._fetch_eastmoney_fallback(
                sina_symbol, datalen, as_of=cutoff
            )
            if bars:
                valid, reason = _validate_history_for_cutoff(bars, cutoff)
                if valid:
                    meta = {
                        **meta,
                        "as_of_date": cutoff.isoformat(),
                        "latest_date": valid[-1][0].isoformat(),
                    }
                    return FetchResult(
                        bars=valid,
                        source="eastmoney",
                        status="ok",
                        meta=meta,
                    )
                errors.append(f"eastmoney:{reason}")
            elif fallback_error:
                errors.append(f"eastmoney:{fallback_error}")
            return None

        def try_sina() -> FetchResult | None:
            for url in urls:
                try:
                    resp = self.http.get(
                        url,
                        headers=headers,
                        params={
                            "symbol": sina_symbol,
                            "scale": 240,
                            "ma": "no",
                            "datalen": datalen,
                        },
                    )
                    if resp.status != 200:
                        errors.append(f"sina:HTTP{resp.status}")
                        continue
                    bars = parse_sina_kline(resp.text)
                    if not bars:
                        errors.append("sina:empty")
                        continue
                    valid, reason = _validate_history_for_cutoff(bars, cutoff)
                    if not valid:
                        errors.append(f"sina:{reason}")
                        continue
                    return FetchResult(
                        bars=valid,
                        source="sina",
                        status="ok",
                        meta={
                            "symbol": sina_symbol,
                            "url": url,
                            "provider": "sina",
                            "as_of_date": cutoff.isoformat(),
                            "latest_date": valid[-1][0].isoformat(),
                        },
                    )
                except Exception as exc:  # noqa: BLE001
                    errors.append(f"sina:{type(exc).__name__}")
            return None

        parts = _index_symbol_parts(sina_symbol)
        prefer_eastmoney = parts is not None and parts[1] == "000985"
        if prefer_eastmoney:
            result = try_eastmoney()
            if result is None:
                result = try_sina()
        else:
            result = try_sina()
            if result is None:
                result = try_eastmoney()
        if result is not None:
            return result
        return FetchResult(
            bars=[],
            source="sina",
            status="not_available",
            error=";".join(errors),
            meta={"symbol": sina_symbol, "as_of_date": cutoff.isoformat()},
        )


class CsindexFetcher:
    """Best-effort official CSI index cross-check (no API key)."""

    def __init__(self, http: HttpClient | None = None):
        self.http = http or HttpClient()

    def fetch_latest(self, index_code: str) -> float | None:
        urls = [
            f"https://www.csindex.com.cn/csindex-home/perf/index-perf?indexCode={index_code}",
            f"https://www.csindex.com.cn/csindex-home/index-list/query-index-item?indexCode={index_code}",
        ]
        headers = {
            "Referer": "https://www.csindex.com.cn/",
            "Accept": "application/json",
        }
        for url in urls:
            try:
                resp = self.http.get(url, headers=headers)
                if resp.status != 200:
                    continue
                data = resp.json()
                value = _find_close_value(data)
                if value is not None:
                    return value
            except Exception:  # noqa: BLE001
                continue
        return None


def _find_close_value(obj: Any) -> float | None:
    """Recursively search a small JSON payload for a plausible close field."""
    if isinstance(obj, dict):
        for key in ("close", "closeIndex", "indexValue", "last", "current", "latest"):
            if key in obj:
                val = _finite_float(obj[key])
                if val is not None and val > 0:
                    return val
        for v in obj.values():
            found = _find_close_value(v)
            if found is not None:
                return found
    elif isinstance(obj, list):
        for item in obj[:5]:
            found = _find_close_value(item)
            if found is not None:
                return found
    return None


DEFAULT_COMPARE_TOLERANCE_PCT = 0.05
_LEGACY_COMPARE_TOLERANCE_PCT = 0.5


def compare_close(
    primary: float, secondary: float, tolerance_pct: float = DEFAULT_COMPARE_TOLERANCE_PCT
) -> tuple[bool, float]:
    # Existing call sites outside this module used to pass the old 0.5 default
    # explicitly; normalize it so the strict 0.05% index-close policy applies.
    if tolerance_pct == _LEGACY_COMPARE_TOLERANCE_PCT:
        tolerance_pct = DEFAULT_COMPARE_TOLERANCE_PCT
    p = _finite_float(primary)
    s = _finite_float(secondary)
    t = _finite_float(tolerance_pct)
    if p is None or s is None or t is None or p == 0:
        return False, float("inf")
    diff = abs(s / p - 1.0) * 100.0
    if not math.isfinite(diff):
        return False, float("inf")
    return diff <= t + 1e-9, diff
