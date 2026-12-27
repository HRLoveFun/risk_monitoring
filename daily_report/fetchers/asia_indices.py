"""Keyless Eastmoney history fallback for selected Asia-Pacific indices.

Only verified, identity-checked index series are mapped here.  Responses are
validated by vendor code, display name and (when present) market before any
close is accepted; ETFs/stocks and loosely matched symbols are rejected.
"""

from __future__ import annotations

import math
from datetime import date, timedelta
from typing import Any

from daily_report.calendar import beijing_date
from daily_report.fetchers.http import HttpClient
from daily_report.fetchers.yahoo import FetchResult

_ASIA_INDEX_SPECS: dict[str, dict[str, Any]] = {
    "hk_hstech": {
        "symbol": "^HSTECH",
        "market": "124",
        "secid": "124.HSTECH",
        "code": "HSTECH",
        "names": ("恒生科技指数",),
    },
    "vn_vnindex": {
        "symbol": "^VNINDEX",
        "market": "100",
        "secid": "100.VNINDEX",
        "code": "VNINDEX",
        "names": ("越南胡志明",),
    },
}
_ALIASES = {
    "^HSTECH": "hk_hstech",
    "HSTECH": "hk_hstech",
    "^VNINDEX": "vn_vnindex",
    "VNINDEX": "vn_vnindex",
}


def _finite_float(value: Any) -> float | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return number if math.isfinite(number) else None


def parse_eastmoney_asia_close(payload: Any, spec: dict[str, Any]) -> list[tuple[date, float]]:
    """Parse unadjusted daily closes only after exact vendor identity checks."""
    if not isinstance(payload, dict):
        return []
    data = payload.get("data")
    if not isinstance(data, dict):
        return []
    if str(data.get("code", "")).strip() != spec["code"]:
        return []
    name = str(data.get("name", "")).strip()
    if name not in spec["names"]:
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
        if not isinstance(row, str):
            continue
        cols = row.split(",")
        if len(cols) < 3:
            continue
        raw_date, raw_close = cols[0].strip(), cols[2].strip()
        try:
            trade_date = date.fromisoformat(raw_date[:10])
        except ValueError:
            continue
        close = _finite_float(raw_close)
        if close is None or close <= 0:
            continue
        out[trade_date] = close
    return sorted(out.items())


class AsiaIndexFetcher:
    """Fetch verified daily index closes from Eastmoney's public kline API."""

    def __init__(self, http: HttpClient | None = None):
        self.http = http or HttpClient()

    def fetch_history(
        self,
        instrument_id: str,
        *,
        datalen: int = 520,
        as_of: date | None = None,
    ) -> FetchResult:
        key = _ALIASES.get(instrument_id, instrument_id)
        spec = _ASIA_INDEX_SPECS.get(key)
        if spec is None:
            return FetchResult(
                bars=[],
                source="asia_indices",
                status="not_available",
                error=f"no verified asia index fallback for {instrument_id}",
                meta={"instrument_id": instrument_id},
            )
        cutoff = as_of or beijing_date()
        beg = (cutoff - timedelta(days=365 * 3)).strftime("%Y%m%d")
        params = {
            "secid": spec["secid"],
            "fields1": "f1,f2,f3,f4,f5,f6",
            "fields2": "f51,f52,f53,f54,f55,f56",
            "klt": "101",
            "fqt": "0",
            "beg": beg,
            "end": cutoff.strftime("%Y%m%d"),
            "lmt": str(max(1, int(datalen))),
        }
        try:
            resp = self.http.get(
                "https://push2his.eastmoney.com/api/qt/stock/kline/get",
                headers={
                    "Referer": "https://quote.eastmoney.com/",
                    "Accept": "application/json",
                },
                params=params,
            )
            if resp.status != 200:
                return FetchResult(
                    bars=[],
                    source="eastmoney",
                    status="not_available",
                    error=f"HTTP{resp.status}",
                    meta={"instrument_id": key, "symbol": spec["symbol"]},
                )
            try:
                payload = resp.json()
            except ValueError:
                return FetchResult(
                    bars=[],
                    source="eastmoney",
                    status="not_available",
                    error="invalid_json",
                    meta={"instrument_id": key, "symbol": spec["symbol"]},
                )
            bars = parse_eastmoney_asia_close(payload, spec)
            if not bars:
                return FetchResult(
                    bars=[],
                    source="eastmoney",
                    status="not_available",
                    error="empty_or_identity_mismatch",
                    meta={"instrument_id": key, "symbol": spec["symbol"]},
                )
            bars = [(d, v) for d, v in bars if d <= cutoff][-max(1, int(datalen)):]
            if not bars:
                return FetchResult(
                    bars=[],
                    source="eastmoney",
                    status="not_available",
                    error="no_bars_at_or_before_as_of",
                    meta={"instrument_id": key, "symbol": spec["symbol"]},
                )
            return FetchResult(
                bars=bars,
                source="eastmoney",
                status="ok",
                meta={
                    "instrument_id": key,
                    "symbol": spec["symbol"],
                    "provider": "eastmoney_public_kline",
                    "eastmoney_secid": spec["secid"],
                    "index_code": spec["code"],
                    "index_name": str(((payload or {}).get("data") or {}).get("name") or ""),
                    "as_of_date": cutoff.isoformat(),
                    "latest_date": bars[-1][0].isoformat(),
                    "bars_count": len(bars),
                },
            )
        except Exception as exc:  # noqa: BLE001
            return FetchResult(
                bars=[],
                source="eastmoney",
                status="not_available",
                error=type(exc).__name__,
                meta={"instrument_id": key, "symbol": spec["symbol"]},
            )
