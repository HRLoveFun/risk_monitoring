"""Pure calculations: period changes, rolling 12-month highs/lows, breadth,
concentration, contribution, FX strength and extreme-move detection.

Missing/insufficient history returns ``None`` (or ``available=False``); it is
never converted to zero.
"""

from __future__ import annotations

import calendar as _calendar
import math
import statistics
from datetime import date, timedelta
from typing import Any, Iterable

from daily_report.calendar import is_trading_day, previous_trading_day
from daily_report.models import AssetClass, DataStatus, PriceType

Series = list[tuple[date, float]]

PERIODS = ("1D", "WTD", "MTD", "QTD", "YTD", "5D", "20D", "1Y")

def _finite_number(value: Any) -> bool:
    if value is None or isinstance(value, bool):
        return False
    try:
        return math.isfinite(float(value))
    except (TypeError, ValueError):
        return False


def normalize_series(points: Iterable[tuple[date, float | None]]) -> Series:
    by_date: dict[date, float] = {}
    for d, v in points:
        if d is None or not _finite_number(v):
            continue
        by_date[d] = float(v)
    return sorted(by_date.items(), key=lambda x: x[0])


def shift_months(d: date, months: int) -> date:
    total = d.year * 12 + (d.month - 1) + months
    year, month0 = divmod(total, 12)
    month = month0 + 1
    day = min(d.day, _calendar.monthrange(year, month)[1])
    return date(year, month, day)


def shift_years(d: date, years: int) -> date:
    try:
        return d.replace(year=d.year + years)
    except ValueError:  # Feb 29
        return d.replace(year=d.year + years, day=28)


def _is_yield(price_type: PriceType | str) -> bool:
    return str(price_type) in (
        PriceType.YIELD_PCT.value,
        PriceType.MONEY_MARKET.value,
        PriceType.IRS.value,
        PriceType.OIS.value,
        PriceType.POLICY_RATE.value,
    )


def _is_valid_price(price_type: PriceType | str, value: float) -> bool:
    return _is_yield(price_type) or value > 0


def _change(latest: float, base: float, price_type: PriceType | str) -> dict[str, Any]:
    if _is_yield(price_type):
        diff = latest - base
        return {
            "change": diff,
            "change_bp": diff * 100.0,
            "change_pct": None,
            "unit": "bp",
        }
    pct = (
        ((latest / base) - 1.0) * 100.0
        if latest > 0 and base > 0
        else None
    )
    return {
        "change": latest - base,
        "change_bp": None,
        "change_pct": pct,
        "unit": "%",
    }


def _unavailable_period() -> dict[str, Any]:
    return {
        "available": False,
        "status": DataStatus.INSUFFICIENT_HISTORY.value,
        "value": None,
        "base_date": None,
        "base_value": None,
        "change": None,
        "change_pct": None,
        "change_bp": None,
    }


def _base_before(series: Series, boundary: date) -> tuple[date, float] | None:
    candidates = [p for p in series if p[0] < boundary]
    return candidates[-1] if candidates else None


def _base_ago(series: Series, n: int) -> tuple[date, float] | None:
    if len(series) <= n:
        return None
    return series[-1 - n]


def _base_one_year(series: Series, t: date) -> tuple[date, float] | None:
    """Earliest observation strictly inside the rolling (t-12 months, t] window."""
    boundary = shift_months(t, -12)
    candidates = [p for p in series if boundary < p[0] < t]
    if not candidates:
        return None
    first = candidates[0]
    if first[0] > boundary + timedelta(days=10):
        return None
    return first


def _calendar_from_object(obj: Any) -> str | None:
    maybe = getattr(obj, "calendar", None)
    if not isinstance(maybe, str) or not maybe:
        return None
    if maybe == "GLOBAL":
        ptype = str(getattr(obj, "price_type", "") or "")
        group = str(getattr(obj, "group", "") or "")
        if ptype == PriceType.CRYPTO.value:
            return "CRYPTO"
        if ptype in (PriceType.FX.value, PriceType.SPOT.value):
            return "FX"
        if ptype in (
            PriceType.FUTURES_CLOSE.value,
            PriceType.FUTURES_SETTLEMENT.value,
        ) or group == "commodity":
            return "US"
    return maybe


def _resolve_calendar(
    calendar: Any = None,
    instrument: Any = None,
) -> str | None:
    """Resolve an optional market calendar from a code or an Instrument."""
    if calendar is not None:
        if isinstance(calendar, str):
            return calendar or None
        mapped = _calendar_from_object(calendar)
        if mapped:
            return mapped
    if instrument is not None:
        if isinstance(instrument, str):
            return instrument or None
        mapped = _calendar_from_object(instrument)
        if mapped:
            return mapped
    return None


def _calendar_for_price_type(cal: str | None, price_type: PriceType | str) -> str | None:
    if cal != "GLOBAL":
        return cal
    ptype = str(price_type)
    if ptype == PriceType.CRYPTO.value:
        return "CRYPTO"
    if ptype in (PriceType.FX.value, PriceType.SPOT.value):
        return "FX"
    if ptype in (
        PriceType.FUTURES_CLOSE.value,
        PriceType.FUTURES_SETTLEMENT.value,
    ):
        return "US"
    return cal


def _is_session_day(cal: str, day: date) -> bool:
    if cal == "CRYPTO":
        return True
    return is_trading_day(cal, day)


def _prev_session_day(cal: str, day: date) -> date:
    if cal == "CRYPTO":
        return day - timedelta(days=1)
    return previous_trading_day(cal, day)


def _point_on(series: Series, day: date) -> tuple[date, float] | None:
    for d, v in reversed(series):
        if d == day:
            return d, v
        if d < day:
            break
    return None


def _iter_trading_days(cal: str, start_exclusive: date, end_inclusive: date):
    d = start_exclusive + timedelta(days=1)
    while d <= end_inclusive:
        if _is_session_day(cal, d):
            yield d
        d += timedelta(days=1)


def _first_trading_day_after(cal: str, day: date) -> date:
    d = day + timedelta(days=1)
    for _ in range(40):
        if _is_session_day(cal, d):
            return d
        d += timedelta(days=1)
    return d


def _nth_previous_trading_day(cal: str, day: date, n: int) -> date:
    d = day
    for _ in range(n):
        d = _prev_session_day(cal, d)
    return d


def _complete_sessions(
    series_dates: set[date],
    cal: str,
    base_date: date,
    latest_date: date,
) -> bool:
    if not _is_session_day(cal, latest_date):
        return False
    for d in _iter_trading_days(cal, base_date, latest_date):
        if d not in series_dates:
            return False
    return True


def compute_period_changes(
    points: Iterable[tuple[date, float | None]],
    report_date: date,
    price_type: PriceType | str,
    calendar: Any = None,
    instrument: Any = None,
) -> dict[str, Any]:
    series = [p for p in normalize_series(points) if p[0] <= report_date]
    if not series:
        return {"available": False, "status": DataStatus.MISSING.value, "latest": None, "periods": {}}
    latest_date, latest_value = series[-1]
    series_dates = {d for d, _ in series}
    cal = _calendar_for_price_type(_resolve_calendar(calendar, instrument), price_type)

    # Period boundaries are anchored to the latest market data date, not to
    # the Beijing report date.  On a Monday report the last observation is
    # Friday, so WTD compares against the prior week; a first-of-month review
    # uses the previous month's close rather than returning zero.
    week_start = latest_date - timedelta(days=latest_date.weekday())
    month_start = latest_date.replace(day=1)
    quarter_start = date(
        latest_date.year, ((latest_date.month - 1) // 3) * 3 + 1, 1
    )
    year_start = date(latest_date.year, 1, 1)

    boundary_starts = {
        "WTD": week_start,
        "MTD": month_start,
        "QTD": quarter_start,
        "YTD": year_start,
    }
    bases: dict[str, tuple[date, float] | None] = {}
    if cal is None:
        bases["1D"] = _base_ago(series, 1)
        for name, boundary in boundary_starts.items():
            bases[name] = _base_before(series, boundary)
        bases["5D"] = _base_ago(series, 5)
        bases["20D"] = _base_ago(series, 20)
        bases["1Y"] = _base_one_year(series, latest_date)
    else:
        latest_is_session = _is_session_day(cal, latest_date)
        # 1D: exactly the immediately preceding trading session, no gap.
        prev_day = _prev_session_day(cal, latest_date)
        one_day = _point_on(series, prev_day) if latest_is_session else None
        if one_day is not None and not _complete_sessions(
            series_dates, cal, prev_day, latest_date
        ):
            one_day = None
        bases["1D"] = one_day

        for name, boundary in boundary_starts.items():
            expected_base = _prev_session_day(cal, boundary)
            base = _point_on(series, expected_base) if latest_is_session else None
            if base is not None and not _complete_sessions(
                series_dates, cal, expected_base, latest_date
            ):
                base = None
            bases[name] = base

        for name, n in (("5D", 5), ("20D", 20)):
            expected_base = _nth_previous_trading_day(cal, latest_date, n)
            base = _point_on(series, expected_base) if latest_is_session else None
            if base is not None and not _complete_sessions(
                series_dates, cal, expected_base, latest_date
            ):
                base = None
            bases[name] = base

        window_start = shift_months(latest_date, -12)
        first_expected = _first_trading_day_after(cal, window_start)
        one_year = _point_on(series, first_expected) if latest_is_session else None
        if one_year is not None and not _complete_sessions(
            series_dates, cal, window_start, latest_date
        ):
            one_year = None
        bases["1Y"] = one_year

    periods: dict[str, Any] = {}
    for name in PERIODS:
        base = bases[name]
        if base is None:
            periods[name] = _unavailable_period()
            continue
        base_date, base_value = base
        if not _is_valid_price(price_type, latest_value) or not _is_valid_price(
            price_type, base_value
        ):
            periods[name] = {
                "available": False,
                "status": DataStatus.NOT_AVAILABLE.value,
                "value": None,
                "base_date": base_date.isoformat(),
                "base_value": base_value,
                "change": None,
                "change_pct": None,
                "change_bp": None,
                "unit": "bp" if _is_yield(price_type) else "%",
            }
            continue
        ch = _change(latest_value, base_value, price_type)
        periods[name] = {
            "available": True,
            "status": DataStatus.OK.value,
            "value": ch["change"],
            "base_date": base_date.isoformat(),
            "base_value": base_value,
            "change": ch["change"],
            "change_pct": ch["change_pct"],
            "change_bp": ch["change_bp"],
            "unit": ch["unit"],
        }
    return {
        "available": True,
        "status": DataStatus.OK.value,
        "latest": latest_value,
        "latest_date": latest_date.isoformat(),
        "periods": periods,
        "observations": len(series),
    }


def compute_rolling_high_low(
    points: Iterable[tuple[date, float | None]],
    report_date: date,
    price_type: PriceType | str,
    *,
    min_observations: int = 120,
    min_span_days: int = 330,
    calendar: Any = None,
    instrument: Any = None,
) -> dict[str, Any]:
    """Rolling 12 calendar months high/low with dates, distances and position.

    The window is strictly ``(latest_date - 12 calendar months, latest_date]``.
    Days-ago fields are still measured from ``report_date`` (the Beijing report
    day).  An incomplete year or a window with missing trading sessions is
    never reported as an available full-year metric.
    """
    all_points = [p for p in normalize_series(points) if p[0] <= report_date]
    if not all_points:
        return {
            "available": False,
            "status": DataStatus.MISSING.value,
            "history_complete": False,
        }
    latest_date = all_points[-1][0]
    window_start = shift_months(latest_date, -12)
    window = [p for p in all_points if window_start < p[0] <= latest_date]
    if not window:
        return {
            "available": False,
            "status": DataStatus.INSUFFICIENT_HISTORY.value,
            "history_complete": False,
        }
    latest_date, latest = window[-1]
    window_dates = {d for d, _ in window}

    high_date, high = window[0]
    low_date, low = window[0]
    for d, v in window[1:]:
        if v > high or (v == high and d > high_date):
            high_date, high = d, v
        if v < low or (v == low and d > low_date):
            low_date, low = d, v

    span_days = (latest_date - window[0][0]).days
    cal = _calendar_for_price_type(_resolve_calendar(calendar, instrument), price_type)
    if cal is None:
        history_complete = (
            len(window) >= min_observations
            and span_days >= min_span_days
            and window[0][0] <= window_start + timedelta(days=10)
        )
    else:
        expected_sessions = list(_iter_trading_days(cal, window_start, latest_date))
        history_complete = (
            bool(expected_sessions)
            and _is_session_day(cal, latest_date)
            and len(window) >= min_observations
            and span_days >= min_span_days
            and all(d in window_dates for d in expected_sessions)
        )

    is_yield = _is_yield(price_type)
    if is_yield:
        drawdown = (latest - high) * 100.0  # bp
        rise_from_low = (latest - low) * 100.0  # bp
        drawdown_pct = None
        rise_from_low_pct = None
    else:
        drawdown_pct = (
            ((latest / high) - 1.0) * 100.0
            if latest > 0 and high > 0
            else None
        )
        rise_from_low_pct = (
            ((latest / low) - 1.0) * 100.0
            if latest > 0 and low > 0
            else None
        )
        drawdown = drawdown_pct
        rise_from_low = rise_from_low_pct
    range_position = (
        ((latest - low) / (high - low))
        if high > low and _is_valid_price(price_type, latest)
        else None
    )
    return {
        "available": history_complete,
        "status": (
            DataStatus.OK.value if history_complete else DataStatus.INSUFFICIENT_HISTORY.value
        ),
        "history_complete": history_complete,
        "window_start": window_start.isoformat(),
        "window_end": report_date.isoformat(),
        "observations": len(window),
        "span_days": span_days,
        "latest": latest,
        "latest_date": latest_date.isoformat(),
        "high": high,
        "high_date": high_date.isoformat(),
        "high_days_ago": (report_date - high_date).days,
        "low": low,
        "low_date": low_date.isoformat(),
        "low_days_ago": (report_date - low_date).days,
        "drawdown_from_high": drawdown,
        "drawdown_from_high_pct": drawdown_pct,
        "rise_from_low": rise_from_low,
        "rise_from_low_pct": rise_from_low_pct,
        "range_position": range_position,
        "unit": "bp" if is_yield else "%",
        "new_high": latest >= high and latest_date == high_date,
        "new_low": latest <= low and latest_date == low_date,
    }


def compute_instrument_metrics(
    points: Iterable[tuple[date, float | None]],
    report_date: date,
    price_type: PriceType | str,
    calendar: Any = None,
    instrument: Any = None,
) -> dict[str, Any]:
    pts = list(points)
    return {
        "periods": compute_period_changes(
            pts, report_date, price_type, calendar=calendar, instrument=instrument
        ),
        "high_low": compute_rolling_high_low(
            pts, report_date, price_type, calendar=calendar, instrument=instrument
        ),
    }


def _inverse_return_pct(return_pct: float | None) -> float | None:
    if return_pct is None or not _finite_number(return_pct):
        return None
    denom = 1.0 + float(return_pct) / 100.0
    if denom <= 0:
        return None
    return (1.0 / denom - 1.0) * 100.0


def compute_fx_strength(returns_1d_pct: dict[str, float]) -> dict[str, Any]:
    """Currency strength derived from USD pairs' 1D changes.

    Quote convention: pairs like EURUSD have USD as quote currency, so a rise
    in EURUSD means USD weakened; pairs like USDJPY have USD as base currency.
    Returns are separated from raw quotes and are not a trading signal.
    Inverse legs use reciprocal returns, not linear negation (e.g. USDJPY
    +10% means JPY is -9.0909% versus USD).
    """
    usd_vs: dict[str, float] = {}
    quote_ccy_pairs = {"EUR": "eurusd", "GBP": "gbpusd", "AUD": "audusd", "NZD": "nzdusd"}
    base_ccy_pairs = {
        "JPY": "usdjpy", "CHF": "usdchf", "CAD": "usdcad", "NOK": "usdnok",
        "SEK": "usdsek", "CNY": "usdcny", "CNH": "usdcnh", "KRW": "usdkrw",
        "SGD": "usdsgd",
    }
    normalized_returns = {
        str(k).lower(): v for k, v in returns_1d_pct.items()
    }
    for ccy, pair in quote_ccy_pairs.items():
        if pair in normalized_returns:
            r = normalized_returns[pair]
            if r is not None and _finite_number(r):
                inverse = _inverse_return_pct(float(r))
                if inverse is not None:
                    usd_vs[ccy] = inverse
    for ccy, pair in base_ccy_pairs.items():
        if pair in normalized_returns:
            r = normalized_returns[pair]
            if r is not None and _finite_number(r) and float(r) > -100.0:
                usd_vs[ccy] = float(r)
    strength: dict[str, float] = {}
    for ccy, usd_change in usd_vs.items():
        ccy_strength = _inverse_return_pct(usd_change)
        if ccy_strength is not None:
            strength[ccy] = ccy_strength
    ranked = sorted(strength.items(), key=lambda kv: kv[1], reverse=True)
    return {
        "available": bool(strength),
        "usd_vs": usd_vs,
        "strength_pct": strength,
        "ranked": ranked,
        "method": "由美元货币对1D变化换算的相对强弱(%)，反向货币对取倒数收益，与即期报价分开展示",
    }


def compute_concentration(weights: dict[str, float], top_n: tuple[int, ...] = (5, 10)) -> dict[str, Any]:
    clean = {
        k: float(v)
        for k, v in weights.items()
        if _finite_number(v)
    }
    if not clean:
        return {"available": False, "status": "not_available", "reason": "缺少可靠权重"}
    total = sum(clean.values())
    if total <= 0:
        return {"available": False, "status": "not_available", "reason": "权重合计非正"}
    ranked = sorted(clean.items(), key=lambda kv: kv[1], reverse=True)
    out: dict[str, Any] = {
        "available": True,
        "status": "ok",
        "total_weight": total,
        "top": {},
    }
    for n in top_n:
        out["top"][str(n)] = {
            "weight_pct": sum(v for _, v in ranked[:n]) / total * 100.0,
            "names": [k for k, _ in ranked[:n]],
        }
    return out


def compute_breadth(returns_pct: dict[str, float | None]) -> dict[str, Any]:
    vals = [
        float(v)
        for v in returns_pct.values()
        if _finite_number(v)
    ]
    if not vals:
        return {"available": False, "status": "not_available", "reason": "缺少成分涨跌数据"}
    up = sum(1 for v in vals if v > 0)
    down = sum(1 for v in vals if v < 0)
    flat = len(vals) - up - down
    return {
        "available": True,
        "status": "ok",
        "total": len(vals),
        "advancers": up,
        "decliners": down,
        "unchanged": flat,
        "advance_ratio": up / len(vals),
        "median_pct": sorted(vals)[len(vals) // 2],
    }


def compute_index_contribution(
    weights: dict[str, float],
    returns_pct: dict[str, float | None],
) -> dict[str, Any]:
    """Weight-based index contribution. Requires reliable weights for all names."""
    if not weights:
        return {"available": False, "status": "not_available", "reason": "缺少可靠成分权重，不计算贡献度"}
    missing = [
        k
        for k in weights
        if not _finite_number(returns_pct.get(k))
    ]
    if missing:
        return {
            "available": False,
            "status": "not_available",
            "reason": f"缺少成分收益({len(missing)}只)，不计算贡献度",
        }
    if any(not _finite_number(v) for v in weights.values()):
        return {"available": False, "status": "not_available", "reason": "成分权重含无效值"}
    total_w = sum(float(v) for v in weights.values())
    if total_w <= 0:
        return {"available": False, "status": "not_available", "reason": "权重合计非正"}
    contrib = {
        k: (float(weights[k]) / total_w) * float(returns_pct[k])
        for k in weights
    }
    positive = sorted(
        ((k, v) for k, v in contrib.items() if v > 0),
        key=lambda kv: kv[1],
        reverse=True,
    )[:5]
    negative = sorted(
        ((k, v) for k, v in contrib.items() if v < 0),
        key=lambda kv: kv[1],
    )[:5]
    return {
        "available": True,
        "status": "ok",
        "contribution_pct_points": contrib,
        "top_positive": positive,
        "top_negative": negative,
        "sum_contribution_pct_points": sum(contrib.values()),
    }


def _extreme_threshold(inst: Any, asset: str, thresholds: dict[str, float] | None) -> tuple[float, str]:
    """Return (threshold, unit) for an instrument.

    Units are ``bp`` for rate instruments and ``%`` for price instruments.
    """
    inst_id = str(getattr(inst, "id", "") or "").lower()
    name = str(getattr(inst, "name_zh", "") or "")
    symbol = str(getattr(inst, "symbol", "") or "").upper()
    group = str(getattr(inst, "group", "") or "").lower()
    price_type = str(getattr(inst, "price_type", "") or "")
    is_rate = asset == AssetClass.RATES.value or _is_yield(price_type)
    if is_rate:
        if (
            price_type == PriceType.YIELD_PCT.value
            or group == "rates_govt"
            or "y_" in inst_id
            or "国债" in name
            or "收益率" in name
        ):
            default_threshold = 20.0
        else:
            default_threshold = 15.0  # OIS / money-market / policy / IRS
        unit = "bp"
    else:
        unit = "%"
        if asset == AssetClass.EQUITY.value:
            if price_type == PriceType.STOCK_CLOSE.value or "sector" in group:
                default_threshold = 15.0
            else:
                default_threshold = 5.0
        elif asset == AssetClass.FX.value:
            default_threshold = 2.0
        elif asset == AssetClass.CRYPTO.value or price_type == PriceType.CRYPTO.value or inst_id == "btc":
            default_threshold = 12.0
        elif asset == AssetClass.VOLATILITY.value:
            default_threshold = 30.0
        else:  # commodity
            combined = f"{inst_id} {name} {symbol}".lower()
            if "silver" in combined or "白银" in name:
                default_threshold = 8.0
            elif "gold" in combined or "黄金" in name:
                default_threshold = 5.0
            elif (
                "natgas" in combined
                or "天然气" in name
                or symbol.startswith("NG")
            ):
                default_threshold = 15.0
            elif (
                "wti" in combined
                or "brent" in combined
                or "原油" in name
                or symbol.startswith("CL")
                or symbol.startswith("BZ")
            ):
                default_threshold = 10.0
            elif (
                "copper" in combined
                or "铜" in name
                or "corn" in combined
                or "wheat" in combined
                or "soybean" in combined
                or "玉米" in name
                or "小麦" in name
                or "大豆" in name
            ):
                default_threshold = 8.0
            else:
                default_threshold = 8.0

    if thresholds:
        override = thresholds.get(inst_id)
        if override is None:
            override = thresholds.get(group)
        if override is None:
            override = thresholds.get(asset)
        if override is not None and _finite_number(override):
            return float(override), unit
    return default_threshold, unit


def _series_changes(
    series: Series,
    price_type: PriceType | str,
    max_changes: int = 60,
) -> list[float]:
    """Recent valid daily changes (pct for prices, bp for yields)."""
    changes: list[float] = []
    for (d_prev, prev), (d_cur, cur) in zip(series, series[1:]):
        _ = d_prev, d_cur
        if _is_yield(price_type):
            value = (cur - prev) * 100.0
        else:
            if prev <= 0 or cur <= 0:
                continue
            value = ((cur / prev) - 1.0) * 100.0
        if _finite_number(value):
            changes.append(float(value))
    return changes[-max_changes:]


def detect_extremes(
    metrics: dict[str, dict[str, Any]],
    instruments: dict[str, Any],
    *,
    thresholds: dict[str, float] | None = None,
    histories: dict[str, Iterable[tuple[date, float | None]]] | None = None,
) -> list[dict[str, Any]]:
    """Flag extreme 1D moves and MAD outliers for manual review.

    Thresholds follow the approved 5.6 table (index 5%, single stock 15%,
    government bond 20bp, OIS 15bp, FX 2%, gold 5%, silver 8%, oil 10%, gas
    15%, copper/ags 8%, BTC 12%, VIX 30%).  Additionally, when recent changes
    (up to 60, at least 30 required) are supplied, a latest change deviating
    from the median by more than 6 MADs is flagged as a statistical hint.
    """
    out: list[dict[str, Any]] = []
    for inst_id, m in metrics.items():
        inst = instruments.get(inst_id)
        if inst is None:
            continue
        asset = str(inst.asset_class)
        period_container = m.get("periods", {}) if isinstance(m, dict) else {}
        p = (
            period_container.get("periods", {}).get("1D", {})
            if isinstance(period_container, dict)
            else {}
        )
        if not p and isinstance(period_container, dict):
            p = period_container.get("1D", {})
        if not p and isinstance(m, dict):
            p = m.get("1D", {})
        limit, unit = _extreme_threshold(inst, asset, thresholds)

        if p.get("available"):
            if unit == "bp":
                move = p.get("change_bp")
            else:
                move = p.get("change_pct")
            if (
                move is not None
                and _finite_number(move)
                and abs(float(move)) >= limit
            ):
                out.append(
                    {
                        "instrument_id": inst_id,
                        "name_zh": inst.name_zh,
                        "move": float(move),
                        "unit": unit,
                        "threshold": limit,
                    }
                )

        raw_series: Any = None
        vals: list[float] = []
        if histories is not None and inst_id in histories:
            raw_series = histories[inst_id]
        elif isinstance(m, dict):
            for key in (
                "recent_changes",
                "recent_60_changes",
                "changes_60",
                "daily_changes",
                "changes",
            ):
                candidate = m.get(key)
                if isinstance(candidate, (list, tuple)) and candidate:
                    vals = [
                        float(x)
                        for x in candidate
                        if _finite_number(x)
                    ][-60:]
                    break
            if not vals:
                for key in ("series", "history", "prices"):
                    candidate = m.get(key)
                    if isinstance(candidate, (list, tuple)) and candidate:
                        raw_series = candidate
                        break

        if raw_series is not None:
            series_pts = normalize_series(raw_series)
            price_type = getattr(inst, "price_type", "")
            vals = _series_changes(series_pts, price_type, max_changes=60)

        if len(vals) >= 30 and _finite_number(vals[-1]):
            latest_change = float(vals[-1])
            median = float(statistics.median(vals))
            mad = float(statistics.median(abs(x - median) for x in vals))
            deviation = abs(latest_change - median)
            if mad == 0.0:
                mad_outlier = deviation > 0.0
                mad_score = math.inf if mad_outlier else 0.0
            else:
                mad_score = deviation / mad
                mad_outlier = mad_score > 6.0
            if mad_outlier:
                out.append(
                    {
                        "instrument_id": inst_id,
                        "name_zh": inst.name_zh,
                        "move": latest_change,
                        "unit": unit,
                        "threshold": 6.0,
                        "signal": "mad",
                        "kind": "mad",
                        "mad_threshold": 6.0,
                        "mad_deviation": mad_score,
                        "mad_score": mad_score,
                        "mad_median": median,
                        "mad_value": mad,
                        "samples": len(vals),
                    }
                )
    return sorted(out, key=lambda x: abs(x["move"]), reverse=True)
