"""Verified primary/fallback collectors for four stock indices.

Only the four explicitly scoped equity indices are handled here:
A-share CSI all-share / STAR-ChiNext 50, Hang Seng TECH, and Vietnam VN-Index.
Every source is identity- and date-checked; histories must have a fresh latest
session plus its adjacent previous trading session before they are accepted.
"""

from __future__ import annotations

import math
from datetime import date, datetime, timedelta
from typing import Any

from daily_report.calendar import beijing_date, is_trading_day, previous_trading_day
from daily_report.fetchers.asia_indices import AsiaIndexFetcher
from daily_report.fetchers.http import HttpClient
from daily_report.fetchers.sina import SinaFetcher, compare_close
from daily_report.fetchers.yahoo import FetchResult, YahooFetcher

_STOCK_INDEX_SPECS: dict[str, dict[str, Any]] = {
    "cn_csi_all": {
        "kind": "cn",
        "market": "CN",
        "code": "000985",
        "sina_symbol": "sh000985",
        "symbol": "000985.SS",
        "names": ("中证全指",),
    },
    "cn_star_chinext50": {
        "kind": "cn",
        "market": "CN",
        "code": "931643",
        "sina_symbol": "sh931643",
        "symbol": "931643.SS",
        "names": ("科创创业50",),
    },
    "hk_hstech": {
        "kind": "hstech",
        "market": "HK",
        "symbol": "^HSTECH",
        "yahoo_symbol": "^HSTECH",
        "tencent_key": "hkHSTECH",
        "code": "HSTECH",
        "names": ("恒生科技指数",),
    },
    "vn_vnindex": {
        "kind": "vn",
        "market": "VN",
        "symbol": "^VNINDEX",
        "yahoo_symbol": "^VNINDEX",
        "yahoo_fallbacks": ("^VN",),
        "vndirect_code": "VNINDEX",
        "vndirect_floor": "HOSE",
    },
}

_SOURCE_LABELS = {
    "csindex": "中证官网",
    "sina": "新浪",
    "yahoo": "Yahoo",
    "yahoo_http": "Yahoo",
    "yfinance": "Yahoo",
    "tencent": "腾讯",
    "vndirect": "VNDIRECT",
    "eastmoney": "东方财富",
}


def _finite_float(value: Any) -> float | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return number if math.isfinite(number) else None


def _clean_bars(
    bars: list[tuple[date, float]], *, market: str, as_of: date
) -> list[tuple[date, float]]:
    out: dict[date, float] = {}
    for item in bars or []:
        if not isinstance(item, (tuple, list)) or len(item) < 2:
            continue
        day, raw_value = item[0], item[1]
        if isinstance(day, datetime):
            day = day.date()
        if not isinstance(day, date) or day > as_of:
            continue
        if not is_trading_day(market, day):
            continue
        value = _finite_float(raw_value)
        if value is None or value <= 0:
            continue
        out[day] = value
    return sorted(out.items())


def _validate_adjacent(
    bars: list[tuple[date, float]], *, market: str, as_of: date
) -> tuple[list[tuple[date, float]], str]:
    trimmed = _clean_bars(bars, market=market, as_of=as_of)
    if not trimmed:
        return [], "empty_or_invalid"
    latest = trimmed[-1][0]
    dates = {d for d, _ in trimmed}
    prev_as_of = previous_trading_day(market, as_of)
    if latest == as_of:
        if not is_trading_day(market, as_of):
            return [], "non_trading_latest"
        if previous_trading_day(market, latest) not in dates:
            return [], "missing_adjacent_previous"
    elif latest == prev_as_of:
        if previous_trading_day(market, latest) not in dates:
            return [], "missing_adjacent_previous"
    else:
        return [], f"stale_latest:{latest.isoformat()}"
    return trimmed, ""


def _normalize_result(
    raw: FetchResult,
    *,
    market: str,
    as_of: date,
    extra_meta: dict[str, Any] | None = None,
) -> tuple[FetchResult | None, str]:
    if raw.status != "ok" or not raw.bars:
        return None, raw.error or raw.status or "not_available"
    bars, reason = _validate_adjacent(raw.bars, market=market, as_of=as_of)
    if not bars:
        return None, reason
    meta = {
        **raw.meta,
        **(extra_meta or {}),
        "as_of_date": as_of.isoformat(),
        "latest_date": bars[-1][0].isoformat(),
        "bars_count": len(bars),
    }
    return (
        FetchResult(
            bars=bars,
            source=raw.source,
            status="ok",
            error="",
            meta=meta,
        ),
        "",
    )


def _source_label(source: str) -> str:
    return _SOURCE_LABELS.get(source, source)


def _cross_check_pair(
    primary: FetchResult, secondary: FetchResult
) -> tuple[dict[str, Any] | None, dict[str, Any] | None]:
    if not primary.bars or not secondary.bars:
        return None, None
    d1, v1 = primary.bars[-1]
    d2, v2 = secondary.bars[-1]
    if d1 != d2:
        return None, {
            "reason": "trade_date_mismatch",
            "primary_date": d1.isoformat(),
            "secondary_date": d2.isoformat(),
            "secondary_source": secondary.source,
        }
    p, s = _finite_float(v1), _finite_float(v2)
    if p is None or s is None or p == 0:
        return None, {
            "reason": "invalid_value",
            "trade_date": d1.isoformat(),
            "secondary_source": secondary.source,
        }
    ok, diff = compare_close(p, s, 0.05)
    return {
        "close": float(s),
        "diff_pct": diff,
        "ok": ok,
        "trade_date": d1.isoformat(),
        "tolerance_pct": 0.05,
        "unit": "点",
        "source": secondary.source,
    }, None


def _merge_cross_check(
    primary: FetchResult, secondary: FetchResult, *, key: str | None = None
) -> FetchResult:
    meta = dict(primary.meta)
    comp, skipped = _cross_check_pair(primary, secondary)
    label = key or str(secondary.source or "secondary").lower()
    if comp is not None:
        meta[f"cross_check_{label}"] = comp
        if not comp["ok"]:
            return FetchResult(
                bars=primary.bars,
                source=primary.source,
                status="conflict",
                error=(
                    f"{_source_label(primary.source)}与"
                    f"{_source_label(secondary.source)}收盘差异{comp['diff_pct']:.2f}%"
                ),
                meta=meta,
            )
    elif skipped is not None:
        meta[f"cross_check_{label}_skipped"] = skipped
    return FetchResult(
        bars=primary.bars,
        source=primary.source,
        status=primary.status,
        error=primary.error,
        meta=meta,
    )


def parse_csindex_history_payload(
    payload: Any,
    *,
    code: str,
    names: tuple[str, ...],
    as_of: date | None = None,
) -> list[tuple[date, float]]:
    """Parse the official csindex perf response, filtering bad identity/rows."""
    if not isinstance(payload, dict):
        return []
    if payload.get("success") is False:
        return []
    status_code = payload.get("code")
    if status_code not in (None, 0, "0", 200, "200"):
        return []
    data = payload.get("data")
    if not isinstance(data, list):
        return []
    cutoff = as_of or beijing_date()
    out: dict[date, float] = {}
    for row in data:
        if not isinstance(row, dict):
            continue
        if str(row.get("indexCode", "")).strip() != code:
            continue
        row_name = str(row.get("indexNameCn") or "").strip()
        if row_name not in names:
            continue
        raw_date = str(row.get("tradeDate", "")).strip()
        try:
            trade_date = datetime.strptime(raw_date, "%Y%m%d").date()
        except ValueError:
            continue
        if trade_date > cutoff or not is_trading_day("CN", trade_date):
            continue
        close = _finite_float(row.get("close"))
        if close is None or close <= 0:
            continue
        out[trade_date] = close
    return sorted(out.items())


def _fetch_csindex_direct(
    inst_id: str, spec: dict[str, Any], http: HttpClient, as_of: date
) -> FetchResult:
    start = (as_of - timedelta(days=365 * 3)).strftime("%Y%m%d")
    end = as_of.strftime("%Y%m%d")
    url = "https://www.csindex.com.cn/csindex-home/perf/index-perf"
    try:
        resp = http.get(
            url,
            params={"indexCode": spec["code"], "startDate": start, "endDate": end},
            headers={
                "Referer": "https://www.csindex.com.cn/",
                "Accept": "application/json",
            },
        )
        if resp.status != 200:
            return FetchResult(
                bars=[], source="csindex", status="not_available",
                error=f"HTTP{resp.status}",
                meta={"instrument_id": inst_id, "index_code": spec["code"]},
            )
        payload = resp.json()
    except Exception as exc:  # noqa: BLE001
        return FetchResult(
            bars=[], source="csindex", status="not_available",
            error=type(exc).__name__,
            meta={"instrument_id": inst_id, "index_code": spec["code"]},
        )
    bars = parse_csindex_history_payload(
        payload, code=spec["code"], names=spec["names"], as_of=as_of
    )
    if not bars:
        return FetchResult(
            bars=[], source="csindex", status="not_available",
            error="empty_or_identity_mismatch",
            meta={"instrument_id": inst_id, "index_code": spec["code"]},
        )
    return FetchResult(
        bars=bars,
        source="csindex",
        status="ok",
        meta={
            "instrument_id": inst_id,
            "provider": "csindex_official_direct",
            "index_code": spec["code"],
            "index_name": spec["names"][0],
            "url": url,
            "requested_start": start,
            "requested_end": end,
        },
    )


def _try_sina(
    spec: dict[str, Any], http: HttpClient, as_of: date
) -> tuple[FetchResult | None, str]:
    try:
        raw = SinaFetcher(http).fetch_history(spec["sina_symbol"], as_of=as_of)
    except Exception as exc:  # noqa: BLE001
        return None, type(exc).__name__
    valid, reason = _normalize_result(raw, market="CN", as_of=as_of)
    return valid, reason


def _try_yahoo(
    http: HttpClient, symbol: str, market: str, as_of: date, use_yfinance: bool
) -> tuple[FetchResult | None, FetchResult | None, str]:
    try:
        raw = YahooFetcher(http, use_yfinance=use_yfinance).fetch_history(
            symbol, market
        )
    except Exception as exc:  # noqa: BLE001
        err = FetchResult(bars=[], source="yahoo", status="not_available", error=type(exc).__name__)
        return err, None, type(exc).__name__
    valid, reason = _normalize_result(raw, market=market, as_of=as_of)
    return raw, valid, reason


def parse_tencent_hstech_payload(
    payload: Any,
    *,
    key: str,
    code: str,
    names: tuple[str, ...],
    qt_market: str | None = None,
) -> list[tuple[date, float]]:
    if not isinstance(payload, dict):
        return []
    data = payload.get("data")
    if not isinstance(data, dict):
        return []
    node = data.get(key)
    if not isinstance(node, dict):
        return []
    qt = node.get("qt")
    qt_row: Any = None
    if isinstance(qt, dict):
        qt_row = qt.get(key)
    elif isinstance(qt, list):
        qt_row = qt
    if isinstance(qt_row, list) and len(qt_row) >= 3:
        if qt_market is not None and str(qt_row[0]).strip() != str(qt_market):
            return []
        qt_name = str(qt_row[1]).strip()
        qt_code = str(qt_row[2]).strip()
        if qt_name not in names or qt_code != code:
            return []
    else:
        return []
    day_rows = node.get("day")
    if not isinstance(day_rows, list):
        return []
    out: dict[date, float] = {}
    for row in day_rows:
        if not isinstance(row, list) or len(row) < 3:
            continue
        try:
            trade_date = date.fromisoformat(str(row[0]).strip()[:10])
        except ValueError:
            continue
        close = _finite_float(row[2])
        if close is None or close <= 0:
            continue
        out[trade_date] = close
    return sorted(out.items())


def _fetch_tencent(
    spec: dict[str, Any], http: HttpClient, as_of: date
) -> FetchResult:
    key = str(spec["tencent_key"])
    url = f"https://web.ifzq.gtimg.cn/appstock/app/kline/kline?param={key},day,,,320,"
    try:
        resp = http.get(url, headers={"Accept": "application/json"})
        if resp.status != 200:
            return FetchResult(
                bars=[], source="tencent", status="not_available",
                error=f"HTTP{resp.status}",
                meta={"provider": "tencent_kline", "symbol": spec["symbol"]},
            )
        payload = resp.json()
    except Exception as exc:  # noqa: BLE001
        return FetchResult(
            bars=[], source="tencent", status="not_available",
            error=type(exc).__name__,
            meta={"provider": "tencent_kline", "symbol": spec["symbol"]},
        )
    bars = parse_tencent_hstech_payload(
        payload,
        key=key,
        code=str(spec["code"]),
        names=tuple(spec["names"]),
        qt_market=spec.get("qt_market"),
    )
    if not bars:
        return FetchResult(
            bars=[], source="tencent", status="not_available",
            error="empty_or_identity_mismatch",
            meta={"provider": "tencent_kline", "symbol": spec["symbol"]},
        )
    return FetchResult(
        bars=bars,
        source="tencent",
        status="ok",
        meta={
            "provider": "tencent_kline",
            "symbol": spec["symbol"],
            "index_code": spec["code"],
            "index_name": spec["names"][0],
            "url": url,
        },
    )


def parse_vndirect_vnindex_payload(
    payload: Any, *, code: str, floor: str
) -> list[tuple[date, float]]:
    if not isinstance(payload, dict):
        return []
    items = payload.get("data")
    if not isinstance(items, list):
        return []
    out: dict[date, float] = {}
    for row in items:
        if not isinstance(row, dict):
            continue
        if str(row.get("code", "")).strip() != code:
            continue
        if str(row.get("floor", "")).strip() != floor:
            continue
        try:
            trade_date = date.fromisoformat(str(row.get("date", "")).strip()[:10])
        except ValueError:
            continue
        close = _finite_float(row.get("close"))
        if close is None or close <= 0:
            continue
        out[trade_date] = close
    return sorted(out.items())


def _fetch_vndirect(
    spec: dict[str, Any], http: HttpClient, as_of: date
) -> FetchResult:
    start = (as_of - timedelta(days=480)).strftime("%Y-%m-%d")
    url = (
        "https://api-finfo.vndirect.com.vn/v4/vnmarket_prices"
        f"?q=code:{spec['vndirect_code']}~date:gte:{start}"
        "&size=320&sort=date:desc"
    )
    try:
        resp = http.get(url, headers={"Accept": "application/json"})
        if resp.status != 200:
            return FetchResult(
                bars=[], source="vndirect", status="not_available",
                error=f"HTTP{resp.status}",
                meta={"provider": "vndirect_public", "symbol": spec["symbol"]},
            )
        payload = resp.json()
    except Exception as exc:  # noqa: BLE001
        return FetchResult(
            bars=[], source="vndirect", status="not_available",
            error=type(exc).__name__,
            meta={"provider": "vndirect_public", "symbol": spec["symbol"]},
        )
    bars = parse_vndirect_vnindex_payload(
        payload,
        code=str(spec["vndirect_code"]),
        floor=str(spec["vndirect_floor"]),
    )
    if not bars:
        return FetchResult(
            bars=[], source="vndirect", status="not_available",
            error="empty_or_identity_mismatch",
            meta={"provider": "vndirect_public", "symbol": spec["symbol"]},
        )
    return FetchResult(
        bars=bars,
        source="vndirect",
        status="ok",
        meta={
            "provider": "vndirect_public",
            "symbol": spec["symbol"],
            "index_code": spec["vndirect_code"],
            "index_name": spec["symbol"],
            "requested_start": start,
            "url": url,
        },
    )


def _fetch_eastmoney_index(
    inst_id: str, http: HttpClient, as_of: date
) -> tuple[FetchResult | None, str]:
    try:
        raw = AsiaIndexFetcher(http).fetch_history(inst_id, as_of=as_of)
    except Exception as exc:  # noqa: BLE001
        return None, type(exc).__name__
    market = _STOCK_INDEX_SPECS[inst_id]["market"]
    valid, reason = _normalize_result(raw, market=market, as_of=as_of)
    return valid, reason


def _fetch_cn_index(
    inst_id: str,
    spec: dict[str, Any],
    http: HttpClient,
    as_of: date,
    use_yfinance: bool,
) -> FetchResult:
    errors: list[str] = []
    cs_raw = _fetch_csindex_direct(inst_id, spec, http, as_of)
    cs_valid, cs_reason = _normalize_result(
        cs_raw, market="CN", as_of=as_of
    )
    if cs_valid is not None:
        result = cs_valid
        sina_valid, _ = _try_sina(spec, http, as_of)
        if sina_valid is not None:
            result = _merge_cross_check(result, sina_valid)
        return result
    errors.append(f"csindex:{cs_reason or cs_raw.error}")

    sina_valid, sina_reason = _try_sina(spec, http, as_of)
    if sina_valid is not None:
        result = sina_valid
        _, yahoo_valid, _ = _try_yahoo(
            http, spec["symbol"], "CN", as_of, use_yfinance
        )
        if yahoo_valid is not None:
            result = _merge_cross_check(result, yahoo_valid)
        return result
    errors.append(f"sina:{sina_reason}")

    _, yahoo_valid, yahoo_reason = _try_yahoo(
        http, spec["symbol"], "CN", as_of, use_yfinance
    )
    if yahoo_valid is not None:
        return yahoo_valid
    errors.append(f"yahoo:{yahoo_reason}")
    return FetchResult(
        bars=[], source="csindex", status="not_available",
        error=";".join(errors), meta={"instrument_id": inst_id},
    )


def _fetch_hstech_index(
    inst_id: str,
    spec: dict[str, Any],
    http: HttpClient,
    as_of: date,
    use_yfinance: bool,
) -> FetchResult:
    errors: list[str] = []
    yahoo_raw, yahoo_valid, yahoo_reason = _try_yahoo(
        http, spec["yahoo_symbol"], "HK", as_of, use_yfinance
    )
    if yahoo_valid is not None:
        return yahoo_valid
    errors.append(f"yahoo:{yahoo_reason}")

    tencent_raw = _fetch_tencent(spec, http, as_of)
    tencent_valid, tencent_reason = _normalize_result(
        tencent_raw, market="HK", as_of=as_of
    )
    if tencent_valid is not None:
        result = tencent_valid
        yahoo_clean = _clean_bars(
            yahoo_raw.bars if yahoo_raw is not None and yahoo_raw.status == "ok" else [],
            market="HK", as_of=as_of,
        )
        if yahoo_clean:
            pseudo = FetchResult(
                bars=yahoo_clean,
                source=yahoo_raw.source if yahoo_raw else "yahoo",
                status="ok",
                meta=yahoo_raw.meta if yahoo_raw else {},
            )
            result = _merge_cross_check(result, pseudo)
        else:
            em_valid, _ = _fetch_eastmoney_index(inst_id, http, as_of)
            if em_valid is not None:
                result = _merge_cross_check(result, em_valid)
        return result
    errors.append(f"tencent:{tencent_reason}")

    if (
        yahoo_raw is not None
        and yahoo_raw.status == "ok"
        and yahoo_raw.bars
        and yahoo_reason == "missing_adjacent_previous"
    ):
        return yahoo_raw

    em_valid, em_reason = _fetch_eastmoney_index(inst_id, http, as_of)
    if em_valid is not None:
        yahoo_clean = _clean_bars(
            yahoo_raw.bars if yahoo_raw is not None and yahoo_raw.status == "ok" else [],
            market="HK", as_of=as_of,
        )
        if yahoo_clean:
            pseudo = FetchResult(
                bars=yahoo_clean,
                source=yahoo_raw.source if yahoo_raw else "yahoo",
                status="ok",
                meta=yahoo_raw.meta if yahoo_raw else {},
            )
            return _merge_cross_check(em_valid, pseudo)
        return em_valid
    errors.append(f"eastmoney:{em_reason}")
    if yahoo_raw is not None and yahoo_raw.status == "ok" and yahoo_raw.bars:
        return yahoo_raw
    return FetchResult(
        bars=[], source="stock_indices", status="not_available",
        error=";".join(errors), meta={"instrument_id": inst_id},
    )


def _fetch_vnindex(
    inst_id: str,
    spec: dict[str, Any],
    http: HttpClient,
    as_of: date,
    use_yfinance: bool,
) -> FetchResult:
    errors: list[str] = []
    yahoo_raw, yahoo_valid, yahoo_reason = _try_yahoo(
        http, spec["yahoo_symbol"], "VN", as_of, use_yfinance
    )
    if yahoo_valid is None and (yahoo_raw is None or yahoo_raw.status != "ok"):
        for fallback_symbol in spec.get("yahoo_fallbacks", ()):
            if fallback_symbol == spec["yahoo_symbol"]:
                continue
            alt_raw, alt_valid, alt_reason = _try_yahoo(
                http, fallback_symbol, "VN", as_of, use_yfinance
            )
            if alt_valid is not None:
                return alt_valid
            errors.append(f"yahoo_fallback:{alt_reason}")
    if yahoo_valid is not None:
        return yahoo_valid
    errors.append(f"yahoo:{yahoo_reason}")

    vnd_raw = _fetch_vndirect(spec, http, as_of)
    vnd_valid, vnd_reason = _normalize_result(
        vnd_raw, market="VN", as_of=as_of
    )
    if vnd_valid is not None:
        result = vnd_valid
        yahoo_clean = _clean_bars(
            yahoo_raw.bars if yahoo_raw is not None and yahoo_raw.status == "ok" else [],
            market="VN", as_of=as_of,
        )
        if yahoo_clean:
            pseudo = FetchResult(
                bars=yahoo_clean,
                source=yahoo_raw.source if yahoo_raw else "yahoo",
                status="ok",
                meta=yahoo_raw.meta if yahoo_raw else {},
            )
            result = _merge_cross_check(result, pseudo)
        else:
            em_valid, _ = _fetch_eastmoney_index(inst_id, http, as_of)
            if em_valid is not None:
                result = _merge_cross_check(result, em_valid)
        return result
    errors.append(f"vndirect:{vnd_reason}")

    em_valid, em_reason = _fetch_eastmoney_index(inst_id, http, as_of)
    if em_valid is not None:
        yahoo_clean = _clean_bars(
            yahoo_raw.bars if yahoo_raw is not None and yahoo_raw.status == "ok" else [],
            market="VN", as_of=as_of,
        )
        if yahoo_clean:
            pseudo = FetchResult(
                bars=yahoo_clean,
                source=yahoo_raw.source if yahoo_raw else "yahoo",
                status="ok",
                meta=yahoo_raw.meta if yahoo_raw else {},
            )
            return _merge_cross_check(em_valid, pseudo)
        return em_valid
    errors.append(f"eastmoney:{em_reason}")
    if yahoo_raw is not None and yahoo_raw.status == "ok" and yahoo_raw.bars:
        return yahoo_raw
    return FetchResult(
        bars=[], source="stock_indices", status="not_available",
        error=";".join(errors), meta={"instrument_id": inst_id},
    )


_TENCENT_MISSING_INDEX_SPECS: dict[str, dict[str, Any]] = {
    "hk_hsi": {
        "tencent_key": "hkHSI",
        "market": "HK",
        "code": "HSI",
        "names": ("恒生指数",),
        "qt_market": "100",
        "symbol": "^HSI",
    },
    "hk_hscei": {
        "tencent_key": "hkHSCEI",
        "market": "HK",
        "code": "HSCEI",
        "names": ("国企指数",),
        "qt_market": "100",
        "symbol": "^HSCE",
    },
    "us_spx": {
        "tencent_key": "us.INX",
        "market": "US",
        "code": ".INX",
        "names": ("标普500",),
        "qt_market": "200",
        "symbol": "^SPX",
    },
    "us_dji": {
        "tencent_key": "us.DJI",
        "market": "US",
        "code": ".DJI",
        "names": ("道琼斯",),
        "qt_market": "200",
        "symbol": "^DJI",
    },
    "us_ixic": {
        "tencent_key": "us.IXIC",
        "market": "US",
        "code": ".IXIC",
        "names": ("纳斯达克",),
        "qt_market": "200",
        "symbol": "^IXIC",
    },
}


def _tencent_overlap_diff_pct(
    primary_bars: list[tuple[date, float]],
    fallback_bars: list[tuple[date, float]],
) -> tuple[date, float] | None:
    if not primary_bars or not fallback_bars:
        return None
    fallback_map = {d: v for d, v in fallback_bars}
    common = [(d, v) for d, v in primary_bars if d in fallback_map]
    if not common:
        return None
    d, p_val = common[-1]
    s_val = fallback_map[d]
    p = _finite_float(p_val)
    s = _finite_float(s_val)
    if p is None or s is None or p <= 0 or s <= 0:
        return d, float("inf")
    return d, abs(s / p - 1.0) * 100.0


def apply_tencent_missing_index_fallback(
    instrument_id: str,
    primary: FetchResult | None,
    *,
    http: HttpClient,
    as_of: date,
) -> FetchResult | None:
    """Use verified Tencent 320-day kline only for five scoped indices.

    Runs only when the primary source failed or lacks the expected completed
    session, and never when the primary result is a conflict.  The fallback
    must contain the exact target session and its adjacent previous session
    (no future rows), and any latest same-day overlap with the primary source
    must agree within 1%; otherwise the original primary result is preserved.
    """
    spec = _TENCENT_MISSING_INDEX_SPECS.get(instrument_id)
    if spec is None:
        return primary
    if primary is not None and primary.status == "conflict":
        return primary
    market = str(spec["market"])
    primary_clean = _clean_bars(
        primary.bars if primary is not None and primary.status == "ok" else [],
        market=market,
        as_of=as_of,
    )
    primary_dates = {d for d, _ in primary_clean}
    if primary is not None and primary.status == "ok" and as_of in primary_dates:
        return primary
    try:
        raw = _fetch_tencent(spec, http, as_of)
        valid, _ = _normalize_result(raw, market=market, as_of=as_of)
    except Exception:  # noqa: BLE001
        return primary
    if valid is None:
        return primary
    bars = valid.bars
    dates = {d for d, _ in bars}
    if (
        not bars
        or bars[-1][0] > as_of
        or bars[-1][0] != as_of
        or not is_trading_day(market, as_of)
        or previous_trading_day(market, as_of) not in dates
    ):
        return primary
    overlap = _tencent_overlap_diff_pct(primary_clean, bars)
    if overlap is not None:
        overlap_date, overlap_diff = overlap
        if overlap_diff > 1.0 + 1e-9:
            return primary
    meta = dict(valid.meta)
    meta["fallback_reason"] = "primary_failed_or_missing_expected_session"
    meta["expected_session_date"] = as_of.isoformat()
    if overlap is not None:
        meta["overlap_check"] = {
            "trade_date": overlap[0].isoformat(),
            "diff_pct": overlap[1],
            "ok": overlap[1] <= 1.0 + 1e-9,
            "tolerance_pct": 1.0,
        }
    return FetchResult(
        bars=bars,
        source="tencent",
        status="ok",
        error="",
        meta=meta,
    )


def fetch_stock_index_history(
    instrument_id: str,
    *,
    http: HttpClient | None = None,
    as_of: date | None = None,
    use_yfinance: bool = True,
) -> FetchResult | None:
    """Return verified history for a supported index, otherwise keep the vendor chain."""
    if instrument_id == "jp_topx":
        from daily_report.fetchers.topix import fetch_topix

        return fetch_topix(http or HttpClient(), as_of or beijing_date())
    spec = _STOCK_INDEX_SPECS.get(instrument_id)
    if spec is None:
        return None
    client = http or HttpClient()
    cutoff = as_of or beijing_date()
    if spec["kind"] == "cn":
        return _fetch_cn_index(instrument_id, spec, client, cutoff, use_yfinance)
    if spec["kind"] == "hstech":
        return _fetch_hstech_index(instrument_id, spec, client, cutoff, use_yfinance)
    return _fetch_vnindex(instrument_id, spec, client, cutoff, use_yfinance)
