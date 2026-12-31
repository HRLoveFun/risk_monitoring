"""Build the report data model (chapters, metrics, rules summary, charts data).

Rules-only summary is the default; no external AI is called.  Missing data is
reported as missing and limits conclusions rather than being fabricated.
"""

from __future__ import annotations

import math
from datetime import UTC, date, datetime, timedelta
from typing import Any

from daily_report.calendar import (
    is_half_day,
    is_holiday,
    is_trading_day,
    last_trading_day,
    market_close_utc,
    previous_trading_day,
    schedule_times_utc,
    to_beijing,
)
from daily_report.config import Settings
from daily_report.fetchers.news import (
    associate_events_with_close,
    is_excluded_forum_event,
    sanitize_text,
)
from daily_report.instruments import (
    CFTC_MARKETS,
    FUTURES_FAMILIES,
    INSTRUMENTS,
    INSTRUMENT_LIST,
)
from daily_report.metrics import (
    compute_breadth,
    compute_concentration,
    compute_fx_strength,
    compute_index_contribution,
    compute_instrument_metrics,
    detect_extremes,
)
from daily_report.models import (
    AssetClass,
    DataQuality,
    DataStatus,
    Observation,
    PriceType,
    QuoteSnapshot,
    ReportStatus,
)
from daily_report.quality import expected_session_date
from daily_report.render import format_macro_value

CORE_MARKETS_FOR_NEWS = ("US", "EU", "UK", "CN", "HK", "JP")


def _is_removed_mag7_id(value: Any) -> bool:
    return str(value or "").strip().lower().startswith("us_mag7_")


def _finite_number(value: Any) -> bool:
    if value is None or isinstance(value, bool):
        return False
    try:
        return math.isfinite(float(value))
    except (TypeError, ValueError):
        return False


def _parse_date(v: Any) -> date | None:
    if not v:
        return None
    if isinstance(v, datetime):
        return v.date()
    if isinstance(v, date):
        return v
    try:
        return date.fromisoformat(str(v)[:10])
    except ValueError:
        return None


def _parse_dt(v: Any) -> datetime | None:
    if not v:
        return None
    if isinstance(v, datetime):
        dt = v
    else:
        s = str(v)
        if s.endswith("Z"):
            s = s[:-1] + "+00:00"
        try:
            dt = datetime.fromisoformat(s)
        except ValueError:
            return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=UTC)
    return dt.astimezone(UTC)


def _ensure_utc(dt: datetime | None) -> datetime | None:
    if dt is None:
        return None
    if dt.tzinfo is None:
        return dt.replace(tzinfo=UTC)
    return dt.astimezone(UTC)


def _is_yield(price_type: Any) -> bool:
    return str(price_type) in (
        PriceType.YIELD_PCT.value,
        PriceType.MONEY_MARKET.value,
        PriceType.IRS.value,
        PriceType.OIS.value,
        PriceType.POLICY_RATE.value,
    )


def _is_crypto_instrument(inst: Any) -> bool:
    return (
        inst.asset_class == AssetClass.CRYPTO
        or inst.price_type == PriceType.CRYPTO
        or inst.id == "btc"
    )


def _is_snapshot_instrument(inst: Any) -> bool:
    return (
        _is_crypto_instrument(inst)
        or inst.asset_class == AssetClass.FX
        or inst.price_type in (PriceType.FX, PriceType.SPOT, PriceType.CRYPTO)
    )


def _metric_calendar(inst: Any) -> str:
    if _is_snapshot_instrument(inst):
        return "GLOBAL"
    if inst.calendar == "GLOBAL":
        if inst.price_type in (PriceType.FUTURES_CLOSE, PriceType.FUTURES_SETTLEMENT) or inst.group == "commodity":
            return "US"
        return "GLOBAL"
    return inst.calendar


def _freeze_cutoff(report_date: date) -> datetime:
    return schedule_times_utc(report_date)["freeze"]


def _quote_is_valid(quote: QuoteSnapshot | None, inst: Any, report_date: date) -> bool:
    if quote is None:
        return False
    if quote.meta.get("excluded_reason"):
        return False
    if quote.status != DataStatus.OK:
        return False
    if quote.price is None or not _finite_number(quote.price):
        return False
    if not _is_yield(inst.price_type) and float(quote.price) <= 0:
        return False
    captured = _ensure_utc(quote.captured_at_utc)
    if captured is None:
        return False
    if captured > _freeze_cutoff(report_date):
        return False
    if to_beijing(captured).date() != report_date:
        return False
    return True


def _snapshot_previous_date(quote: QuoteSnapshot, inst: Any) -> date | None:
    captured = _ensure_utc(quote.captured_at_utc)
    if captured is None:
        return None
    meta = quote.meta or {}
    prev_time = _parse_dt(
        meta.get("previous_quote_time_utc")
        or meta.get("previous_captured_at_utc")
        or meta.get("baseline_time_utc")
    )
    if prev_time is not None:
        return to_beijing(prev_time).date()
    if quote.previous_price is not None and _finite_number(quote.previous_price):
        # Explicit actual 24h previous Beijing date; never rename Sunday to Friday.
        return to_beijing(captured - timedelta(hours=24)).date()
    return None


def _snapshot_series_from_quote(
    quote: QuoteSnapshot, inst: Any, report_date: date
) -> list[tuple[date, float]]:
    if quote.price is None or not _finite_number(quote.price):
        return []
    price = float(quote.price)
    captured = _ensure_utc(quote.captured_at_utc)
    if captured is None:
        return []
    current_d = to_beijing(captured).date()
    by_date: dict[date, float] = {current_d: price}
    prev = quote.previous_price
    if prev is not None and _finite_number(prev) and float(prev) > 0:
        prev_d = _snapshot_previous_date(quote, inst)
        if prev_d is not None:
            by_date[prev_d] = float(prev)
    return sorted(by_date.items())


def _same_basis_snapshot_history(
    histories: dict[str, list[tuple[date, float]]],
    quote: QuoteSnapshot,
    inst: Any,
    obs: Observation | None,
    report_date: date,
) -> list[tuple[date, float]]:
    raw = histories.get(inst.id) or []
    if not raw:
        return []
    captured = _ensure_utc(quote.captured_at_utc)
    if captured is None:
        return []
    current_d = to_beijing(captured).date()
    meta = quote.meta or {}
    obs_meta = obs.meta if obs is not None and isinstance(obs.meta, dict) else {}
    marked = bool(
        obs_meta.get("is_snapshot")
        or meta.get("is_snapshot")
        or meta.get("snapshot_history_basis")
        or meta.get("snapshot_basis")
        or obs_meta.get("snapshot_history_basis")
        or "snapshot" in str(getattr(obs, "source", "") or "").lower()
        or "snapshot" in str(quote.source or "").lower()
    )
    if not marked:
        return []
    # Stored snapshot-basis history: only strictly earlier Beijing dates; the
    # current snapshot date/value always comes from the live quote (no daily or
    # future bar can overwrite it).
    candidates = {
        d: float(v)
        for d, v in raw
        if d < current_d and d <= report_date and _finite_number(v)
    }
    if not candidates:
        return []
    explicit = bool(
        obs_meta.get("snapshot_history_basis")
        or meta.get("snapshot_history_basis")
    )
    prev_d = _snapshot_previous_date(quote, inst)
    prev_price = quote.previous_price
    if prev_price is not None and _finite_number(prev_price) and float(prev_price) > 0:
        # Verify the stored history actually shares the live quote's explicit
        # 24h baseline date and value before merging multi-period calculations.
        if prev_d is None or prev_d not in candidates:
            return []
        if abs(candidates[prev_d] / float(prev_price) - 1.0) > 0.001:
            return []
    elif not explicit:
        return []
    return sorted(candidates.items())


def _merged_snapshot_series(
    quote: QuoteSnapshot,
    inst: Any,
    report_date: date,
    histories: dict[str, list[tuple[date, float]]] | None = None,
    obs: Observation | None = None,
) -> list[tuple[date, float]]:
    by_date: dict[date, float] = {}
    if histories:
        for d, v in _same_basis_snapshot_history(histories, quote, inst, obs, report_date):
            by_date[d] = float(v)
    for d, v in _snapshot_series_from_quote(quote, inst, report_date):
        by_date[d] = float(v)
    return sorted(by_date.items())


def _snapshot_metrics(
    inst: Any,
    quote: QuoteSnapshot,
    report_date: date,
    *,
    histories: dict[str, list[tuple[date, float]]] | None = None,
    obs: Observation | None = None,
) -> dict[str, Any]:
    captured = _ensure_utc(quote.captured_at_utc)
    meta = quote.meta if isinstance(quote.meta, dict) else {}
    price = (
        float(quote.price)
        if quote.price is not None and _finite_number(quote.price)
        else None
    )
    prev = (
        float(quote.previous_price)
        if quote.previous_price is not None
        and _finite_number(quote.previous_price)
        and float(quote.previous_price) > 0
        else None
    )
    reference_change: float | None = None
    if price is not None and prev is not None and prev != 0:
        candidate = (price / prev - 1.0) * 100.0
        if math.isfinite(candidate):
            reference_change = candidate

    # Real baseline time (never use request completion time as quote time).
    time_keys = (
        "previous_quote_time_utc",
        "previous_captured_at_utc",
        "baseline_time_utc",
    )
    baseline_time_explicit = any(k in meta for k in time_keys)
    baseline_time: datetime | None = None
    if baseline_time_explicit:
        for k in time_keys:
            if meta.get(k):
                baseline_time = _parse_dt(meta.get(k))
                break
    baseline_bj = to_beijing(baseline_time) if baseline_time is not None else None
    is_crypto = _is_crypto_instrument(inst)

    # Classify the baseline against the adjacent expected snapshot:
    # FX/spot -> previous GLOBAL trading day; BTC -> strict 24h clock.
    cross_period = False
    invalid_baseline = False
    adjacent_session = False
    is_24h = False
    basis = "snapshot_unavailable"
    change_label = "—"
    reference_available = False
    baseline_display: datetime | None = None
    one_d_status = "insufficient_history"

    if prev is not None:
        if baseline_time_explicit:
            if (
                baseline_time is None
                or captured is None
                or baseline_time >= captured
            ):
                invalid_baseline = True
                basis = "snapshot_unavailable"
                change_label = "—"
                reference_available = False
                one_d_status = "invalid_baseline_time"
            elif is_crypto:
                delta = captured - baseline_time
                if abs(delta.total_seconds() - 86400.0) <= 1.0:
                    is_24h = True
                    basis = "snapshot_24h"
                    change_label = "24h变化"
                    reference_available = True
                    one_d_status = "ok"
                    baseline_display = baseline_time
                else:
                    cross_period = True
                    basis = "snapshot_cross_period_reference"
                    change_label = "较上次可得快照"
                    reference_available = True
                    one_d_status = "cross_period_snapshot"
                    baseline_display = baseline_time
            else:
                assert captured is not None
                current_bj_date = to_beijing(captured).date()
                expected_prev_date = previous_trading_day("GLOBAL", current_bj_date)
                assert baseline_bj is not None
                if baseline_bj.date() == expected_prev_date:
                    delta = captured - baseline_time
                    if delta <= timedelta(hours=24, minutes=45):
                        is_24h = True
                        basis = "snapshot_24h"
                        change_label = "24h变化"
                    else:
                        adjacent_session = True
                        basis = "snapshot_adjacent_session"
                        change_label = "较上一交易日快照"
                    reference_available = True
                    one_d_status = "ok"
                    baseline_display = baseline_time
                else:
                    cross_period = True
                    basis = "snapshot_cross_period_reference"
                    change_label = "较上次可得快照"
                    reference_available = True
                    one_d_status = "cross_period_snapshot"
                    baseline_display = baseline_time
        else:
            # Compatibility for normal offline fixtures / legacy quotes that
            # carry previous_price but no explicit baseline timestamp.
            is_24h = True
            basis = "snapshot_24h"
            change_label = "24h变化"
            reference_available = True
            one_d_status = "ok"
    else:
        # Missing previous value must never fabricate a zero 1D change.
        basis = "snapshot_unavailable"
        change_label = "—"
        reference_available = False
        one_d_status = "insufficient_history"

    series = _merged_snapshot_series(
        quote, inst, report_date, histories=histories, obs=obs
    )
    # Cross-period / invalid baselines are reference-only: never mix that old
    # point into comparable snapshot metrics (including 1D/WTD/etc).
    if cross_period and baseline_bj is not None:
        series = [(d, v) for d, v in series if d != baseline_bj.date()]
    elif invalid_baseline and captured is not None:
        fallback_prev_date = to_beijing(captured - timedelta(hours=24)).date()
        series = [(d, v) for d, v in series if d != fallback_prev_date]

    metrics = compute_instrument_metrics(
        series, report_date, inst.price_type, instrument=inst
    )
    periods = metrics.setdefault("periods", {})
    periods_container = periods.setdefault("periods", {})

    baseline_iso = baseline_display.isoformat() if baseline_display is not None else None
    baseline_bj_iso = (
        to_beijing(baseline_display).isoformat() if baseline_display is not None else None
    )

    if (
        prev is not None
        and price is not None
        and one_d_status == "ok"
        and reference_change is not None
    ):
        base_date = (
            baseline_bj.date().isoformat()
            if baseline_bj is not None
            else (
                _snapshot_previous_date(quote, inst).isoformat()
                if _snapshot_previous_date(quote, inst) is not None
                else None
            )
        )
        p1: dict[str, Any] = {
            "available": True,
            "status": "ok",
            "value": price - prev,
            "base_date": base_date,
            "base_value": prev,
            "change": price - prev,
            "change_pct": reference_change,
            "change_bp": None,
            "unit": "%",
            "basis": basis,
            "source": "snapshot",
            "change_label": change_label,
            "cross_period": False,
            "reference_change_pct": reference_change,
        }
        if baseline_iso is not None:
            p1["baseline_time_utc"] = baseline_iso
            p1["baseline_time_beijing"] = baseline_bj_iso
        periods_container["1D"] = p1
    else:
        p1 = {
            "available": False,
            "status": one_d_status,
            "value": None,
            "base_date": None,
            "base_value": None,
            "change": None,
            "change_pct": None,
            "change_bp": None,
            "unit": "%",
            "basis": basis,
            "source": "snapshot",
            "change_label": change_label,
            "cross_period": bool(cross_period),
        }
        if reference_available and reference_change is not None:
            p1["reference_change_pct"] = reference_change
        if baseline_iso is not None:
            p1["reference_baseline_time_utc"] = baseline_iso
            p1["reference_baseline_time_beijing"] = baseline_bj_iso
        periods_container["1D"] = p1

    quote_time = (
        captured
        if captured is not None
        and price is not None
        and not bool(meta.get("captured_at_inferred"))
        else None
    )
    completed = _parse_dt(meta.get("completed_at_utc") or meta.get("completed_at"))
    snapshot_change = {
        "price": price,
        "price_available": price is not None,
        "change_pct": reference_change if reference_available else None,
        "change_available": bool(reference_available and reference_change is not None),
        "change_label": change_label,
        "basis": basis,
        "cross_period": bool(cross_period),
        "invalid_baseline": bool(invalid_baseline),
        "adjacent_session": bool(adjacent_session),
        "is_24h": bool(is_24h),
        "baseline_time_utc": baseline_iso,
        "baseline_time_beijing": baseline_bj_iso,
        "quote_time_utc": quote_time.isoformat() if quote_time is not None else None,
        "quote_time_available": quote_time is not None,
        "request_completed_utc": completed.isoformat() if completed is not None else None,
        "target_snapshot_utc": meta.get("target_snapshot_utc") or meta.get("target_time_utc"),
        "captured_at_inferred": bool(meta.get("captured_at_inferred")),
        "status": str(quote.status),
    }
    metrics["snapshot_change"] = snapshot_change
    periods["snapshot_change"] = snapshot_change

    if price is not None:
        periods["latest"] = price
        periods["latest_date"] = (to_beijing(captured).date() if captured else report_date).isoformat()
        periods["source"] = "snapshot"
    if series:
        periods["snapshot_history_points"] = len(series)
    return metrics


def _valid_meta_hl_pair(inst: Any, high: Any, low: Any) -> tuple[float, float] | None:
    try:
        h = float(high)
        l = float(low)
    except (TypeError, ValueError):
        return None
    if not (math.isfinite(h) and math.isfinite(l)) or h < l:
        return None
    if not _is_yield(inst.price_type) and (h <= 0 or l <= 0):
        return None
    return h, l


def _extract_meta_high_low_entries(
    meta: Any, inst: Any, expected: date, window_start: date | None
) -> dict[date, tuple[float, float]]:
    if not isinstance(meta, dict) or not meta:
        return {}
    if (
        meta.get("reliable") is False
        or meta.get("high_low_reliable") is False
        or meta.get("daily_high_low_reliable") is False
        or meta.get("synthetic") is True
        or meta.get("estimated") is True
    ):
        return {}
    entries: dict[date, tuple[float, float]] = {}

    def add_entry(d: date | None, high: Any, low: Any, flags: dict[str, Any] | None = None) -> None:
        if d is None or d > expected:
            return
        if window_start is not None and d < window_start:
            return
        if isinstance(flags, dict):
            if flags.get("high_low_reliable") is False or flags.get("reliable") is False:
                return
            if flags.get("synthetic") is True or flags.get("estimated") is True:
                return
        pair = _valid_meta_hl_pair(inst, high, low)
        if pair is not None:
            entries[d] = pair

    # 1) Direct high/low fields on meta or a nested quote/ohlc/daily_bar dict.
    containers: list[dict[str, Any]] = [meta]
    for key in ("daily_high_low", "high_low", "ohlc", "daily_bar", "bar", "quote"):
        nested = meta.get(key)
        if isinstance(nested, dict):
            # A date-keyed mapping is handled below, not as a direct pair.
            if not any(
                k in nested
                for k in (
                    "daily_high", "day_high", "high", "high_price", "intraday_high",
                    "daily_low", "day_low", "low", "low_price", "intraday_low",
                )
            ):
                continue
            containers.append(nested)
    for c in containers:
        if c.get("high_low_reliable") is False or c.get("reliable") is False:
            continue
        if c.get("synthetic") is True or c.get("estimated") is True:
            continue
        hv = None
        lv = None
        for key in ("daily_high", "day_high", "high", "high_price", "intraday_high", "high_value"):
            if c.get(key) not in (None, ""):
                hv = c.get(key)
                break
        for key in ("daily_low", "day_low", "low", "low_price", "intraday_low", "low_value"):
            if c.get(key) not in (None, ""):
                lv = c.get(key)
                break
        if hv is None or lv is None:
            continue
        date_raw = (
            c.get("date")
            or c.get("trade_date")
            or c.get("as_of_date")
            or c.get("asOfDate")
        )
        hdate_raw = c.get("high_date") or c.get("date_high") or date_raw
        ldate_raw = c.get("low_date") or c.get("date_low") or date_raw
        hdate = _parse_date(hdate_raw) if hdate_raw not in (None, "") else expected
        ldate = _parse_date(ldate_raw) if ldate_raw not in (None, "") else expected
        if hdate is not None and ldate is not None and hdate == ldate:
            add_entry(hdate, hv, lv, c)

    # 2) Date-keyed mapping/list such as yfinance meta:
    #    {"daily_high_low": {"2026-12-21": {"high": 105, "low": 95}}}
    if meta.get("daily_high_low_reliable") is False:
        return entries
    for key in (
        "daily_high_low",
        "high_low_history",
        "daily_high_low_history",
        "high_low_by_date",
    ):
        obj = meta.get(key)
        if isinstance(obj, dict):
            for date_key, val in obj.items():
                d = _parse_date(date_key)
                if d is None:
                    continue
                if isinstance(val, dict):
                    hv = val.get("daily_high", val.get("high"))
                    lv = val.get("daily_low", val.get("low"))
                    add_entry(d, hv, lv, val)
                elif isinstance(val, (list, tuple)) and len(val) >= 2:
                    add_entry(d, val[0], val[1], None)
        elif isinstance(obj, list):
            for item in obj:
                if not isinstance(item, dict):
                    continue
                d = _parse_date(
                    item.get("date") or item.get("trade_date") or item.get("as_of_date")
                )
                add_entry(
                    d,
                    item.get("daily_high", item.get("high")),
                    item.get("daily_low", item.get("low")),
                    item,
                )
    return entries


def _apply_meta_high_low(
    hl: dict[str, Any],
    inst: Any,
    obs: Observation | None,
    expected: date,
    report_date: date,
) -> dict[str, Any]:
    out = dict(hl or {})
    window_start = _parse_date(out.get("window_start"))
    if window_start is None:
        window_start = expected - timedelta(days=366)
    entries = _extract_meta_high_low_entries(
        obs.meta if obs is not None else None, inst, expected, window_start
    )
    if not entries:
        if out:
            out.setdefault("high_low_basis", "close")
            out.setdefault("basis", "close")
            out.setdefault("price_basis", "收盘价序列")
            out.setdefault("high_low_note", "未提供可靠日线高低价meta，采用收盘价序列")
            out.setdefault("high_low_meta_used", False)
            out.setdefault("high_source", "close_series")
            out.setdefault("low_source", "close_series")
        return out
    if not out:
        out = {
            "available": False,
            "status": DataStatus.INSUFFICIENT_HISTORY.value,
            "history_complete": False,
            "latest": obs.value if obs is not None else None,
            "latest_date": expected.isoformat(),
        }
    old_high = out.get("high")
    old_low = out.get("low")
    old_high_date = out.get("high_date")
    old_low_date = out.get("low_date")
    high = float(old_high) if _finite_number(old_high) else None
    low = float(old_low) if _finite_number(old_low) else None
    high_date = old_high_date if high is not None else None
    low_date = old_low_date if low is not None else None
    high_source = "close_series"
    low_source = "close_series"
    for d, (mh, ml) in sorted(entries.items()):
        d_iso = d.isoformat()
        if high is None or mh > high or (mh == high and (not high_date or d_iso > high_date)):
            high = mh
            high_date = d_iso
            high_source = "meta"
        if low is None or ml < low or (ml == low and (not low_date or d_iso > low_date)):
            low = ml
            low_date = d_iso
            low_source = "meta"
    if high is None or low is None:
        return out
    if high_date is None:
        high_date = expected.isoformat()
    if low_date is None:
        low_date = expected.isoformat()
    latest = out.get("latest")
    if not _finite_number(latest):
        latest = obs.value if obs is not None else None
    latest_date = out.get("latest_date") or expected.isoformat()
    is_yield = _is_yield(inst.price_type)
    drawdown_pct = None
    rise_pct = None
    drawdown = None
    rise = None
    if _finite_number(latest):
        latest_f = float(latest)
        if is_yield:
            drawdown = (latest_f - high) * 100.0
            rise = (latest_f - low) * 100.0
        else:
            drawdown_pct = ((latest_f / high) - 1.0) * 100.0 if latest_f > 0 and high > 0 else None
            rise_pct = ((latest_f / low) - 1.0) * 100.0 if latest_f > 0 and low > 0 else None
            drawdown = drawdown_pct
            rise = rise_pct
    range_position = (
        ((float(latest) - low) / (high - low))
        if high > low and _finite_number(latest)
        else None
    )
    hdate_obj = _parse_date(high_date)
    ldate_obj = _parse_date(low_date)
    latest_meta = entries.get(expected)
    out.update(
        {
            "high": high,
            "low": low,
            "high_date": high_date,
            "low_date": low_date,
            "high_days_ago": (report_date - hdate_obj).days if hdate_obj else None,
            "low_days_ago": (report_date - ldate_obj).days if ldate_obj else None,
            "drawdown_from_high": drawdown,
            "drawdown_from_high_pct": drawdown_pct,
            "rise_from_low": rise,
            "rise_from_low_pct": rise_pct,
            "range_position": range_position,
            "new_high": bool(_finite_number(latest) and float(latest) >= high and latest_date == high_date),
            "new_low": bool(_finite_number(latest) and float(latest) <= low and latest_date == low_date),
            "high_low_basis": "meta_daily_high_low",
            "basis": "meta_daily_high_low",
            "price_basis": "日线高低价(来源meta)与收盘价序列合并",
            "high_low_note": "日线最高/最低价来自观察meta；滚动区间其余历史为收盘价",
            "high_low_meta_used": True,
            "high_source": high_source,
            "low_source": low_source,
            "meta_daily_high_low": {
                "high": latest_meta[0] if latest_meta else max(h for h, _ in entries.values()),
                "low": latest_meta[1] if latest_meta else min(l for _, l in entries.values()),
                "date": expected.isoformat(),
                "entries": len(entries),
            },
        }
    )
    return out


def _obs_from_payload(payload: dict[str, Any]) -> dict[str, Observation]:
    out: dict[str, Observation] = {}
    for k, v in (payload.get("observations") or {}).items():
        if _is_removed_mag7_id(k):
            continue
        try:
            out[k] = Observation.from_dict(v)
        except Exception:  # noqa: BLE001
            continue
    return out


def _histories_from_payload(payload: dict[str, Any]) -> dict[str, list[tuple[date, float]]]:
    out: dict[str, list[tuple[date, float]]] = {}
    for inst_id, rows in (payload.get("histories") or {}).items():
        if _is_removed_mag7_id(inst_id):
            continue
        pts: list[tuple[date, float]] = []
        for row in rows:
            if isinstance(row, (list, tuple)) and len(row) >= 2 and row[1] is not None:
                try:
                    pts.append((date.fromisoformat(str(row[0])[:10]), float(row[1])))
                except (ValueError, TypeError):
                    continue
        out[inst_id] = sorted(pts)
    return out


def _quotes_from_payload(payload: dict[str, Any]) -> dict[str, QuoteSnapshot]:
    out: dict[str, QuoteSnapshot] = {}
    for k, v in (payload.get("quotes") or {}).items():
        if _is_removed_mag7_id(k):
            continue
        try:
            out[k] = QuoteSnapshot.from_dict(v)
        except Exception:  # noqa: BLE001
            continue
    return out


def _quality_excluded_ids(quality: DataQuality | None) -> set[str]:
    if quality is None:
        return set()
    return set(quality.missing_instruments) | set(quality.stale_instruments)


def _instrument_validity(
    inst: Any,
    obs: Observation | None,
    report_date: date,
    quality: DataQuality | None,
    quotes: dict[str, QuoteSnapshot],
) -> tuple[str, Any] | None:
    if inst.id in _quality_excluded_ids(quality):
        return None
    if _is_snapshot_instrument(inst):
        quote = quotes.get(inst.id)
        if not _quote_is_valid(quote, inst, report_date):
            return None
        if obs is not None:
            if obs.status != DataStatus.OK:
                return None
            if obs.meta.get("excluded_reason"):
                return None
        return ("snapshot", quote)
    expected = expected_session_date(inst, report_date)
    if obs is None or obs.value is None or not _finite_number(obs.value):
        return None
    if obs.status != DataStatus.OK:
        return None
    obs_date = obs.local_trade_date or obs.trade_date
    if obs_date != expected:
        return None
    return ("history", expected)


def _usable_histories(
    histories: dict[str, list[tuple[date, float]]],
    observations: dict[str, Observation],
    quotes: dict[str, QuoteSnapshot],
    report_date: date,
    quality: DataQuality | None,
) -> dict[str, list[tuple[date, float]]]:
    out: dict[str, list[tuple[date, float]]] = {}
    for inst in INSTRUMENT_LIST:
        if inst.computed:
            continue
        valid = _instrument_validity(
            inst, observations.get(inst.id), report_date, quality, quotes
        )
        if valid is None:
            continue
        kind, extra = valid
        if kind == "snapshot":
            out[inst.id] = _merged_snapshot_series(
                extra,
                inst,
                report_date,
                histories=histories,
                obs=observations.get(inst.id),
            )
        else:
            expected = extra
            obs = observations.get(inst.id)
            by_date = {
                d: float(v)
                for d, v in histories.get(inst.id, [])
                if d <= expected and _finite_number(v)
            }
            if obs is not None and obs.value is not None and _finite_number(obs.value):
                by_date[expected] = float(obs.value)
            out[inst.id] = sorted(by_date.items())
    return out


def compute_metrics_map(
    histories: dict[str, list[tuple[date, float]]],
    observations: dict[str, Observation],
    report_date: date,
    *,
    quality: DataQuality | None = None,
    quotes: dict[str, QuoteSnapshot] | None = None,
) -> dict[str, dict[str, Any]]:
    quote_map = quotes or {}
    out: dict[str, dict[str, Any]] = {}
    legacy_no_obs = not observations
    for inst in INSTRUMENT_LIST:
        if inst.computed or inst.price_type == PriceType.STOCK_CLOSE:
            continue
        if legacy_no_obs:
            if _is_snapshot_instrument(inst):
                quote = quote_map.get(inst.id)
                if _quote_is_valid(quote, inst, report_date):
                    out[inst.id] = _snapshot_metrics(
                        inst,
                        quote,
                        report_date,
                        histories=histories,
                        obs=observations.get(inst.id),
                    )
                continue
            expected = expected_session_date(inst, report_date)
            pts = sorted(
                (d, float(v))
                for d, v in histories.get(inst.id, [])
                if d <= expected and _finite_number(v)
            )
            if not pts:
                continue
            m = compute_instrument_metrics(pts, report_date, inst.price_type, instrument=inst)
            m["high_low"] = _apply_meta_high_low(
                m.get("high_low", {}), inst, observations.get(inst.id), expected, report_date
            )
            out[inst.id] = m
            continue
        obs = observations.get(inst.id)
        valid = _instrument_validity(inst, obs, report_date, quality, quote_map)
        if valid is None:
            continue
        kind, extra = valid
        if kind == "snapshot":
            out[inst.id] = _snapshot_metrics(
                inst,
                extra,
                report_date,
                histories=histories,
                obs=obs,
            )
            continue
        expected = extra
        by_date = {
            d: float(v)
            for d, v in histories.get(inst.id, [])
            if d <= expected and _finite_number(v)
        }
        if obs is not None and obs.value is not None and _finite_number(obs.value):
            obs_date = obs.local_trade_date or obs.trade_date
            if obs_date == expected:
                by_date[expected] = float(obs.value)
        pts = sorted(by_date.items())
        if not pts:
            continue
        m = compute_instrument_metrics(pts, report_date, inst.price_type, instrument=inst)
        m["high_low"] = _apply_meta_high_low(
            m.get("high_low", {}), inst, obs, expected, report_date
        )
        out[inst.id] = m
    return out


def _spread_from_series(
    hist_a: list[tuple[date, float]],
    hist_b: list[tuple[date, float]],
    report_date: date,
    *,
    calendar: str | None = None,
    expected: date | None = None,
) -> dict[str, Any]:
    cutoff = expected or report_date
    a = {d: float(v) for d, v in hist_a if d <= cutoff and _finite_number(v)}
    b = {d: float(v) for d, v in hist_b if d <= cutoff and _finite_number(v)}
    common = sorted(set(a) & set(b))
    if not common:
        return {"available": False, "status": "insufficient_history"}
    if expected is not None:
        if expected not in a or expected not in b:
            return {"available": False, "status": "stale_or_missing_latest"}
        latest_date = expected
    else:
        latest_date = common[-1]
    latest_bp = (a[latest_date] - b[latest_date]) * 100.0
    prev_bp = None
    change_bp = None
    if calendar:
        prev_date = previous_trading_day(calendar, latest_date)
        if prev_date in a and prev_date in b:
            prev_bp = (a[prev_date] - b[prev_date]) * 100.0
            change_bp = latest_bp - prev_bp
    elif len(common) >= 2:
        prev_date = common[-2]
        prev_bp = (a[prev_date] - b[prev_date]) * 100.0
        change_bp = latest_bp - prev_bp
    return {
        "available": True,
        "status": "ok",
        "date": latest_date.isoformat(),
        "spread_bp": latest_bp,
        "previous_bp": prev_bp,
        "change_1d_bp": change_bp,
    }


def compute_term_spreads(
    histories: dict[str, list[tuple[date, float]]],
    report_date: date,
    *,
    observations: dict[str, Observation] | None = None,
    quality: DataQuality | None = None,
    quotes: dict[str, QuoteSnapshot] | None = None,
) -> list[dict[str, Any]]:
    pairs = [
        ("美国 10Y-2Y", "us_y_10y", "us_y_2y"),
        ("美国 10Y-3M", "us_y_10y", "us_y_3m"),
        ("美国 30Y-10Y", "us_y_30y", "us_y_10y"),
        ("中国 10Y-2Y", "cn_y_10y", "cn_y_2y"),
        ("日本 10Y-2Y", "jp_y_10y", "jp_y_2y"),
        ("德国 10Y-2Y", "de_y_10y", "de_y_2y"),
        ("法国 10Y-2Y", "fr_y_10y", "fr_y_2y"),
        ("英国 10Y-2Y", "uk_y_10y", "uk_y_2y"),
    ]
    out = []
    quote_map = quotes or {}
    for label, a_id, b_id in pairs:
        inst_a = INSTRUMENTS.get(a_id)
        inst_b = INSTRUMENTS.get(b_id)
        if inst_a is None or inst_b is None:
            out.append({"label": label, "long_id": a_id, "short_id": b_id, "available": False, "status": "unknown_instrument"})
            continue
        cal = _metric_calendar(inst_a)
        expected_a = expected_session_date(inst_a, report_date)
        expected_b = expected_session_date(inst_b, report_date)
        series_a: list[tuple[date, float]] = []
        series_b: list[tuple[date, float]] = []
        invalid_reason = None
        if observations is not None:
            for inst, dest in ((inst_a, "a"), (inst_b, "b")):
                obs = observations.get(inst.id)
                valid = _instrument_validity(inst, obs, report_date, quality, quote_map)
                if valid is None:
                    invalid_reason = "filtered_quality_or_stale"
                    break
                kind, extra = valid
                if kind != "history":
                    invalid_reason = "unexpected_snapshot_leg"
                    break
                exp = extra
                by_date = {
                    d: float(v)
                    for d, v in histories.get(inst.id, [])
                    if d <= exp and _finite_number(v)
                }
                if obs is not None and obs.value is not None and _finite_number(obs.value):
                    by_date[exp] = float(obs.value)
                if dest == "a":
                    series_a = sorted(by_date.items())
                else:
                    series_b = sorted(by_date.items())
        else:
            if quality is not None:
                excluded = _quality_excluded_ids(quality)
                if a_id in excluded or b_id in excluded:
                    invalid_reason = "filtered_quality_or_stale"
            if invalid_reason is None:
                series_a = sorted(
                    (d, float(v))
                    for d, v in histories.get(a_id, [])
                    if d <= expected_a and _finite_number(v)
                )
                series_b = sorted(
                    (d, float(v))
                    for d, v in histories.get(b_id, [])
                    if d <= expected_b and _finite_number(v)
                )
        if invalid_reason is not None:
            sp = {"available": False, "status": invalid_reason}
        else:
            sp = _spread_from_series(
                series_a, series_b, report_date, calendar=cal, expected=expected_a
            )
        out.append({"label": label, "long_id": a_id, "short_id": b_id, **sp})
    return out


def _index_contribution_from_weights(
    weights: dict[str, float],
    metrics: dict[str, dict[str, Any]],
) -> dict[str, Any]:
    if not weights:
        return {"available": False, "status": "not_available", "reason": "未提供可靠成分权重，不计算一般指数贡献度"}
    returns: dict[str, float | None] = {}
    for key in weights:
        inst_id = key if key in INSTRUMENTS else None
        if inst_id is None:
            cand = f"us_china_adr_{key.lower()}"
            if cand in INSTRUMENTS:
                inst_id = cand
        if inst_id is None:
            returns[key] = None
            continue
        p = metrics.get(inst_id, {}).get("periods", {}).get("periods", {}).get("1D", {})
        returns[key] = p.get("change_pct") if p.get("available") else None
    return compute_index_contribution(weights, returns)


def _sector_1d_metrics_from_histories(
    histories: dict[str, list[tuple[date, float]]], group: str
) -> dict[str, dict[str, Any]]:
    out: dict[str, dict[str, Any]] = {}
    for inst in INSTRUMENT_LIST:
        if inst.group != group:
            continue
        pts = histories.get(inst.id) or []
        if not pts:
            continue
        latest_date, latest = pts[-1]
        cal = _metric_calendar(inst)
        prev_date = previous_trading_day(cal, latest_date)
        base = None
        if is_trading_day(cal, latest_date):
            base = next((v for d, v in reversed(pts) if d == prev_date), None)
        available = base is not None and base > 0 and latest > 0
        pct = ((latest / base) - 1.0) * 100.0 if available else None
        out[inst.id] = {"periods": {
            "latest": latest,
            "latest_date": latest_date.isoformat(),
            "periods": {"1D": {"available": available, "change_pct": pct}},
        }}
    return out


def _sector_block(metrics: dict[str, dict[str, Any]], group: str) -> dict[str, Any]:
    rows = []
    returns = {}
    for inst in INSTRUMENT_LIST:
        if inst.group != group:
            continue
        m = metrics.get(inst.id, {})
        p = m.get("periods", {}).get("periods", {}).get("1D", {})
        hl = m.get("high_low", {})
        ret = p.get("change_pct") if p.get("available") else None
        returns[inst.id] = ret
        rows.append(
            {
                "id": inst.id,
                "name_zh": inst.name_zh,
                "symbol": inst.symbol,
                "return_1d_pct": ret,
                "latest": p.get("value") if False else m.get("periods", {}).get("latest"),
                "latest_date": m.get("periods", {}).get("latest_date"),
                "high_low": hl,
                "excluded_or_reference_only": m == {},
            }
        )
    vals = [r["return_1d_pct"] for r in rows if r["return_1d_pct"] is not None]
    note = "等权平均仅作板块表现参考，不是指数权重贡献"
    return {
        "group": group,
        "rows": rows,
        "equal_weight_return_1d_pct": (sum(vals) / len(vals)) if vals else None,
        "breadth": compute_breadth(returns),
        "note": note,
    }


def _associate_news(
    news: list[dict[str, Any]],
    report_date: date,
    *,
    cutoff: datetime | None = None,
) -> list[dict[str, Any]]:
    closes = {}
    for market in CORE_MARKETS_FOR_NEWS:
        prev = previous_trading_day(market, report_date)
        closes[market] = market_close_utc(market, prev)
    out = []
    for e in news:
        if is_excluded_forum_event(e.get("title")):
            continue
        published = _parse_dt(e.get("published_at_utc"))
        if cutoff is not None and published is not None and published > cutoff:
            continue
        item = dict(e)
        item["title"] = sanitize_text(e.get("title"), 200)
        item["summary"] = sanitize_text(e.get("summary"), 500)
        assoc = {}
        for market, close_dt in closes.items():
            assoc[market] = bool(
                published is not None
                and published <= close_dt
                and (cutoff is None or published <= cutoff)
            )
        item["before_market_close"] = assoc
        out.append(item)
    return out


def _upcoming_holidays(report_date: date, days: int = 7) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    for offset in range(1, days + 1):
        d = report_date + timedelta(days=offset)
        if d.weekday() >= 5:
            continue
        for market in ("CN", "HK", "US", "JP", "KR", "SG", "MY", "VN", "AU", "NZ", "UK", "EU"):
            if is_holiday(market, d):
                out.append({"date": d.isoformat(), "market": market})
            elif is_half_day(market, d):
                out.append({"date": d.isoformat(), "market": market, "partial": True})
    return out


def _rules_summary(
    *,
    quality: DataQuality,
    metrics: dict[str, dict[str, Any]],
    observations: dict[str, Observation],
    extremes: list[dict[str, Any]],
    report_date: date,
    term_spreads: list[dict[str, Any]],
    fx_strength: dict[str, Any],
    news: list[dict[str, Any]] | None = None,
    macro: list[dict[str, Any]] | None = None,
    cutoff: datetime | None = None,
    sectors: dict[str, Any] | None = None,
) -> list[dict[str, str]]:
    lines: list[dict[str, str]] = []
    if quality.status == ReportStatus.PAUSED:
        return [
            {
                "text": f"数据质量未达发布门槛(可比覆盖率 {quality.coverage:.1%})，暂停发布并保留上一版；仅发送告警。",
                "evidence": "; ".join(quality.issues[:3]) or "quality gate",
            }
        ]

    def add(text: str, evidence: str) -> None:
        lines.append({"text": text, "evidence": evidence})

    # 1) Largest core equity 1D move (only if data is fresh enough).
    eq_moves = []
    for inst in INSTRUMENT_LIST:
        if inst.asset_class != AssetClass.EQUITY or not inst.is_core:
            continue
        p = metrics.get(inst.id, {}).get("periods", {}).get("periods", {}).get("1D", {})
        if p.get("available") and p.get("change_pct") is not None:
            obs = observations.get(inst.id)
            if obs and obs.status == DataStatus.OK:
                eq_moves.append((inst.name_zh, float(p["change_pct"]), obs.source, obs.trade_date))
    if eq_moves:
        eq_moves.sort(key=lambda x: abs(x[1]), reverse=True)
        name, pct, src, d = eq_moves[0]
        direction = "上涨" if pct >= 0 else "下跌"
        add(
            f"核心股指中{name}1D{direction}{abs(float(pct)):z.1f}%，为当日波动最大核心市场。",
            f"{name} 1D {float(pct):+z.1f}% | 交易日 {d} | 来源 {src}",
        )

    # 2) Rates: largest US Treasury 1D bp move + term spread.
    rate_moves = []
    for inst in INSTRUMENT_LIST:
        if inst.group != "rates_govt":
            continue
        if inst.id == "uk_y_10y":
            # Supplementary non-P0/non-core UK reference; never compete for the
            # main "largest Treasury move" summary line (and lagged values are
            # already excluded by status/1D filters elsewhere).
            continue
        p = metrics.get(inst.id, {}).get("periods", {}).get("periods", {}).get("1D", {})
        if p.get("available") and p.get("change_bp") is not None:
            obs = observations.get(inst.id)
            if obs and obs.status == DataStatus.OK:
                rate_moves.append((inst.name_zh, float(p["change_bp"]), obs.source, obs.trade_date))
    if rate_moves:
        rate_moves.sort(key=lambda x: abs(x[1]), reverse=True)
        name, bp, src, d = rate_moves[0]
        add(
            f"{name}1D变动{float(bp):+z.1f}bp，为当日主要国债收益率最大变动。",
            f"{name} 1D {float(bp):+z.1f}bp | 交易日 {d} | 来源 {src}",
        )

    # 3) FX / commodities / crypto / extreme move.
    if extremes:
        top = extremes[0]
        unit = top["unit"]
        is_mad = str(top.get("kind") or top.get("signal") or "").lower() == "mad"
        if is_mad:
            move = top.get("move")
            median = top.get("mad_median")
            mad_value = top.get("mad_value")
            mad_dev = top.get("mad_deviation", top.get("mad_score"))
            abs_txt = ""
            if _finite_number(move) and _finite_number(median):
                abs_txt = (
                    f"；中位数 {float(median):+z.1f}{unit}，"
                    f"绝对偏差 {abs(float(move) - float(median)):z.1f}{unit}"
                )
            if (
                _finite_number(mad_value)
                and float(mad_value) > 0
                and _finite_number(mad_dev)
            ):
                criterion = (
                    f"偏离中位数 {float(mad_dev):z.1f} 倍 MAD"
                    f"（判定阈值 6倍MAD{abs_txt}）"
                )
            else:
                criterion = (
                    f"MAD=0（无法计算偏离倍数；判定规则为 6倍MAD{abs_txt}），"
                    "非绝对阈值比较"
                )
            add(
                f"极端行情复核：{top['name_zh']} 1D {float(move):+z.1f}{unit}，{criterion}，保留复核。",
                f"{top['name_zh']} 1D {float(move):+z.1f}{unit} | 报告日 {report_date} | {criterion}",
            )
        else:
            add(
                f"极端行情复核：{top['name_zh']} 1D {float(top['move']):+z.1f}{unit}，超过阈值 {float(top['threshold']):z.1f}{unit}，保留复核。",
                f"{top['name_zh']} 1D {float(top['move']):+z.1f}{unit} | 报告日 {report_date}",
            )
    elif fx_strength.get("available"):
        ranked = fx_strength.get("ranked") or []
        if ranked:
            strong, weak = ranked[0], ranked[-1]
            add(
                f"外汇相对强弱：{strong[0]}偏强({float(strong[1]):+z.1f}%)，{weak[0]}偏弱({float(weak[1]):+z.1f}%)。",
                f"由美元货币对1D变化换算 | {fx_strength.get('method')}",
            )

    # 4) Divergence candidate: mixed-sign core equity moves (descriptive only).
    positives = [m for m in eq_moves if m[1] > 0]
    negatives = [m for m in eq_moves if m[1] < 0]
    if positives and negatives:
        up = max(positives, key=lambda x: x[1])
        down = min(negatives, key=lambda x: x[1])
        add(
            f"核心股指表现分化：{up[0]} 1D {float(up[1]):+z.1f}%，{down[0]} 1D {float(down[1]):+z.1f}%（并列展示，不推断传导）。",
            f"{up[0]} {float(up[1]):+z.1f}% 交易日 {up[3]} 来源 {up[2]} | {down[0]} {float(down[1]):+z.1f}% 交易日 {down[3]} 来源 {down[2]}",
        )
    else:
        divergence_added = False
        if sectors:
            sector_rows = []
            for block in sectors.values():
                for row in (block or {}).get("rows") or []:
                    ret = row.get("return_1d_pct")
                    if ret is not None and _finite_number(ret):
                        sector_rows.append((row.get("name_zh") or row.get("id"), float(ret), row.get("id")))
            s_pos = [r for r in sector_rows if r[1] > 0]
            s_neg = [r for r in sector_rows if r[1] < 0]
            if s_pos and s_neg:
                up_s = max(s_pos, key=lambda x: x[1])
                down_s = min(s_neg, key=lambda x: x[1])
                add(
                    f"板块表现分化：{up_s[0]} 1D {float(up_s[1]):+z.1f}%，{down_s[0]} 1D {float(down_s[1]):+z.1f}%（并列展示，不推断传导）。",
                    f"{up_s[0]} {float(up_s[1]):+z.1f}% 来源指标 | {down_s[0]} {float(down_s[1]):+z.1f}% 来源指标",
                )
                divergence_added = True
        if not divergence_added:
            cross_asset = []
            for inst in INSTRUMENT_LIST:
                if inst.asset_class not in (
                    AssetClass.EQUITY,
                    AssetClass.FX,
                    AssetClass.COMMODITY,
                    AssetClass.CRYPTO,
                ):
                    continue
                p = metrics.get(inst.id, {}).get("periods", {}).get("periods", {}).get("1D", {})
                if p.get("available") and p.get("change_pct") is not None:
                    obs = observations.get(inst.id)
                    if obs and obs.status == DataStatus.OK:
                        cross_asset.append(
                            (inst.name_zh, float(p["change_pct"]), str(inst.asset_class), obs.source, obs.trade_date)
                        )
            c_pos = [r for r in cross_asset if r[1] > 0]
            c_neg = [r for r in cross_asset if r[1] < 0]
            if c_pos and c_neg and len({r[2] for r in c_pos + c_neg}) >= 2:
                up_c = max(c_pos, key=lambda x: x[1])
                down_c = min(c_neg, key=lambda x: x[1])
                add(
                    f"跨资产表现分化：{up_c[0]} 1D {float(up_c[1]):+z.1f}%，{down_c[0]} 1D {float(down_c[1]):+z.1f}%（并列展示，不推断传导）。",
                    f"{up_c[0]} {float(up_c[1]):+z.1f}% 交易日 {up_c[4]} 来源 {up_c[3]} | {down_c[0]} {float(down_c[1]):+z.1f}% 交易日 {down_c[4]} 来源 {down_c[3]}",
                )

    # 5) Temporal macro/news candidates: only timestamped, pre-cutoff and
    # pre-close evidence; never infer causality from timing alone.
    news_list = list(news or [])
    timestamped_news = []
    for item in news_list:
        pub = _parse_dt(item.get("published_at_utc"))
        if pub is None:
            continue
        if cutoff is not None and pub > cutoff:
            continue
        before = item.get("before_market_close") or {}
        before_markets = [m for m, ok in before.items() if ok]
        if not before_markets:
            continue
        timestamped_news.append((pub, item, before_markets))
    if timestamped_news:
        timestamped_news.sort(key=lambda x: x[0], reverse=True)
        pub, item, before_markets = timestamped_news[0]
        title = sanitize_text(item.get("title"), 120)
        source = sanitize_text(item.get("source"), 40)
        add(
            f"时序信息（仅时间关联，不推断因果）：{pub.isoformat()} {source}《{title}》，早于{'、'.join(before_markets)}收盘。",
            f"published_at_utc={pub.isoformat()} | before_close={','.join(before_markets)} | url={item.get('url', '')}",
        )
    macro_list = []
    for ev in list(macro or []):
        t = _parse_dt(ev.get("event_time_utc") or ev.get("release_time_utc"))
        if t is None:
            continue
        if cutoff is not None and t > cutoff:
            continue
        actual = str(ev.get("actual") or "").strip()
        if not actual:
            continue
        macro_list.append((t, ev))
    if macro_list:
        macro_list.sort(key=lambda x: x[0], reverse=True)
        t, ev = macro_list[0]
        country = sanitize_text(ev.get("country"), 20)
        name = sanitize_text(ev.get("name"), 80)
        forecast = sanitize_text(ev.get("forecast"), 30) or "—"
        previous = sanitize_text(ev.get("previous"), 30) or "—"
        actual = sanitize_text(ev.get("actual"), 30)
        add(
            f"宏观发布（已发布数据，不推断因果）：{t.isoformat()} {country} {name} 实际{format_macro_value(actual)}（预期{format_macro_value(forecast)}，前值{format_macro_value(previous)}）。",
            f"time={t.isoformat()} | source={ev.get('source', '')} | url={ev.get('url', '')}",
        )

    if not lines:
        add(
            "暂无足够合格数据生成主线，请查看数据来源与质量章节。",
            f"质量状态 {quality.status} | 覆盖率 {quality.coverage:.1%}",
        )
    lines = lines[:6]
    if quality.status == ReportStatus.DEGRADED:
        lines.append(
            {
                "text": "数据质量降级：部分核心或P0数据缺失/异常，以上结论仅基于可用数据，不完整外推。",
                "evidence": "; ".join(quality.issues[:3]),
            }
        )
    return lines


def _charts_data(
    metrics: dict[str, dict[str, Any]],
    histories: dict[str, list[tuple[date, float]]],
    cftc: list[dict[str, Any]],
    *,
    observations: dict[str, Observation] | None = None,
    report_date: date | None = None,
    quotes: dict[str, QuoteSnapshot] | None = None,
) -> dict[str, Any]:
    ranking = []
    for inst in INSTRUMENT_LIST:
        if inst.asset_class == AssetClass.EQUITY and inst.price_type == PriceType.INDEX_CLOSE:
            p = metrics.get(inst.id, {}).get("periods", {}).get("periods", {}).get("1D", {})
            if p.get("available") and p.get("change_pct") is not None:
                ranking.append({"id": inst.id, "name": inst.name_zh, "value": p["change_pct"]})
    ranking.sort(key=lambda x: x["value"])
    positions = []
    for inst_id, m in metrics.items():
        hl = m.get("high_low", {})
        if hl.get("available") and hl.get("range_position") is not None:
            inst = INSTRUMENTS.get(inst_id)
            if inst:
                positions.append(
                    {
                        "id": inst_id,
                        "name": inst.name_zh,
                        "position": hl["range_position"],
                        "complete": hl.get("history_complete"),
                        "basis": hl.get("high_low_basis") or hl.get("basis"),
                    }
                )
    trend_ids = ["us_spx", "cn_csi300"]
    for inst in INSTRUMENT_LIST:
        if (
            inst.asset_class == AssetClass.EQUITY
            and inst.price_type == PriceType.INDEX_CLOSE
            and inst.id not in trend_ids
        ):
            trend_ids.append(inst.id)
    trends = {}
    gaps_summary: dict[str, list[dict[str, Any]]] = {}
    for tid in trend_ids:
        pts = list(histories.get(tid, []))
        inst = INSTRUMENTS.get(tid)
        if report_date is not None and inst is not None:
            expected = expected_session_date(inst, report_date)
            pts = [(d, v) for d, v in pts if d <= expected]
        pts = pts[-120:]
        if pts:
            gaps: list[dict[str, Any]] = []
            if inst is not None and len(pts) >= 2:
                cal = _metric_calendar(inst)
                for (d1, _), (d2, _) in zip(pts, pts[1:]):
                    if d2 <= d1:
                        continue
                    missing = []
                    cur = d1 + timedelta(days=1)
                    while cur < d2:
                        if is_trading_day(cal, cur):
                            missing.append(cur.isoformat())
                        cur += timedelta(days=1)
                    if missing:
                        gaps.append(
                            {
                                "from": d1.isoformat(),
                                "to": d2.isoformat(),
                                "missing_sessions": missing,
                            }
                        )
            trends[tid] = {
                "name": INSTRUMENTS[tid].name_zh,
                "points": [[d.isoformat(), v] for d, v in pts],
                "has_gaps": bool(gaps),
                "gaps": gaps,
                "gap_count": len(gaps),
                "complete": not gaps,
            }
            if gaps:
                gaps_summary[tid] = gaps
    cftc_chart = []
    for c in cftc:
        if c.get("available") and c.get("percentile_52w") is not None:
            cftc_chart.append(
                {
                    "id": c["id"],
                    "name": c["name_zh"],
                    "net": c.get("primary_net"),
                    "percentile": c.get("percentile_52w"),
                    "report_date": c.get("report_date"),
                }
            )
    return {
        "ranking": ranking,
        "positions": positions,
        "trends": trends,
        "cftc": cftc_chart,
        "gaps": gaps_summary,
        "has_gaps": bool(gaps_summary),
        "gap_checks": {
            tid: {"has_gaps": bool(info.get("gaps")), "gaps": info.get("gaps") or []}
            for tid, info in trends.items()
        },
    }


def build_report_data(
    payload: dict[str, Any],
    report_date: date,
    *,
    now_utc: datetime,
    version: int | None = None,
    is_backfill: bool = False,
    supersedes_version: int | None = None,
    settings: Settings | None = None,
) -> dict[str, Any]:
    observations = _obs_from_payload(payload)
    histories = _histories_from_payload(payload)
    quotes = _quotes_from_payload(payload)
    # Snapshot instruments use the Beijing snapshot date consistently; never
    # expose the UTC previous-day date as the observation's trade date.
    for inst in INSTRUMENT_LIST:
        if inst.computed or not _is_snapshot_instrument(inst):
            continue
        obs = observations.get(inst.id)
        quote = quotes.get(inst.id)
        if obs is None or quote is None or quote.price is None:
            continue
        if quote.meta.get("captured_at_inferred"):
            continue
        captured = _ensure_utc(quote.captured_at_utc)
        if captured is None:
            continue
        bj_date = to_beijing(captured).date()
        obs.trade_date = bj_date
        obs.local_trade_date = bj_date
        obs.meta = {**obs.meta, "baseline_date": bj_date.isoformat()}
        if obs.observation_time_utc is None:
            obs.observation_time_utc = captured
    quality_raw = payload.get("quality") or {}
    quality = DataQuality.from_dict(quality_raw) if quality_raw else DataQuality(
        expected_count=0, fresh_count=0, comparable_count=0, coverage=0.0,
        status=ReportStatus.PAUSED, core_complete=False, systemic_wrong_date=False,
        issues=["缺少质量评估"],
    )
    usable_histories = _usable_histories(
        histories, observations, quotes, report_date, quality
    )
    metrics = compute_metrics_map(
        histories, observations, report_date, quality=quality, quotes=quotes
    )
    term_spreads = compute_term_spreads(
        usable_histories,
        report_date,
        observations=observations,
        quality=quality,
        quotes=quotes,
    )

    fx_returns: dict[str, float] = {}
    for inst in INSTRUMENT_LIST:
        if inst.asset_class == AssetClass.FX:
            p = metrics.get(inst.id, {}).get("periods", {}).get("periods", {}).get("1D", {})
            if p.get("available") and p.get("change_pct") is not None:
                fx_returns[inst.id] = p["change_pct"]
    fx_strength = compute_fx_strength(fx_returns)

    extremes = detect_extremes(metrics, INSTRUMENTS, histories=usable_histories)
    adr_metrics = _sector_1d_metrics_from_histories(
        usable_histories, "us_sector_china_adr"
    )
    sectors = {
        "china_adr": _sector_block(adr_metrics, "us_sector_china_adr"),
    }
    raw_weights = {
        str(k): float(v)
        for k, v in (payload.get("weights") or {}).items()
        if v is not None
    }
    weights: dict[str, float] = (
        {} if any(_is_removed_mag7_id(k) for k in raw_weights) else raw_weights
    )
    concentration = compute_concentration(weights)
    index_contribution = _index_contribution_from_weights(
        weights, {**metrics, **adr_metrics}
    )

    # News association: only events visible at the report's historical cutoff
    # (min(actual collection, report_date 07:40 Beijing)) may be shown; late
    # historical reports generated on a later wall-clock day must not leak
    # later news/macro releases.
    report_freeze = _freeze_cutoff(report_date)
    actual_collection = _parse_dt(payload.get("actual_collection_time_utc"))
    cutoff = min(actual_collection or now_utc, report_freeze)
    news = _associate_news(list(payload.get("news") or []), report_date, cutoff=cutoff)
    raw_macro = [
        ev for ev in payload.get("macro") or []
        if not is_excluded_forum_event(ev.get("name") or ev.get("title"))
    ]
    macro = []
    for ev in raw_macro:
        t = _parse_dt(ev.get("event_time_utc") or ev.get("release_time_utc"))
        if t is None or t <= cutoff:
            macro.append(ev)
    # Upcoming calendar is judged from the historical report's planned 08:00
    # Beijing delivery perspective, not the real generation wall clock.  Events
    # still pending after planned delivery remain listed, with future actual
    # values masked (fetched later on another day must not leak backwards).
    perspective_delivery = schedule_times_utc(report_date)["deliver"]
    upcoming_macro = []
    for ev in raw_macro:
        t = _parse_dt(ev.get("event_time_utc") or ev.get("release_time_utc"))
        if t is not None and t > perspective_delivery:
            masked = dict(ev)
            masked["actual"] = ""
            upcoming_macro.append(masked)

    # Workflow runs Beijing Tue-Sat; next scheduled report day skips Sun/Mon
    # (Saturday report -> next Tuesday; Friday -> Saturday; Tue-Fri -> next day).
    next_report_date = report_date + timedelta(days=1)
    while next_report_date.weekday() not in (1, 2, 3, 4, 5):
        next_report_date += timedelta(days=1)
    follow_up = {
        "upcoming_macro": upcoming_macro[:20],
        "upcoming_holidays": _upcoming_holidays(report_date, days=7),
        "next_schedule_beijing": {
            k: v.isoformat() for k, v in schedule_times_utc(next_report_date).items()
        },
    }

    summary_lines = _rules_summary(
        quality=quality,
        metrics=metrics,
        observations=observations,
        extremes=extremes,
        report_date=report_date,
        term_spreads=term_spreads,
        fx_strength=fx_strength,
        news=news,
        macro=macro,
        cutoff=cutoff,
        sectors=sectors,
    )

    # Data source quality rows
    source_rows = []
    for inst in INSTRUMENT_LIST:
        obs = observations.get(inst.id)
        p = metrics.get(inst.id, {}).get("periods", {})
        source_rows.append(
            {
                "id": inst.id,
                "name_zh": inst.name_zh,
                "asset_class": str(inst.asset_class),
                "group": inst.group,
                "is_p0": inst.is_p0,
                "source": obs.source if obs else "-",
                "price_type": str(obs.price_type) if obs else str(inst.price_type),
                "status": str(obs.status) if obs else "missing",
                "trade_date": obs.trade_date.isoformat() if obs and obs.trade_date else None,
                "fetched_at_utc": obs.fetched_at_utc.isoformat() if obs and obs.fetched_at_utc else None,
                "has_history": bool(histories.get(inst.id)),
                "meta": obs.meta if obs else {},
            }
        )

    # Snapshot instruments (FX / gold / silver / BTC) must never mix daily or
    # future bars into their returned series; stale/conflict reference data for
    # other instruments remains in histories/observations but metrics/charts/
    # spreads only use usable_histories.
    report_histories: dict[str, list[tuple[date, float]]] = {}
    for inst in INSTRUMENT_LIST:
        if inst.computed:
            continue
        if _is_snapshot_instrument(inst):
            quote = quotes.get(inst.id)
            if _quote_is_valid(quote, inst, report_date):
                report_histories[inst.id] = _merged_snapshot_series(
                    quote,
                    inst,
                    report_date,
                    histories=histories,
                    obs=observations.get(inst.id),
                )
            else:
                report_histories[inst.id] = []
        else:
            expected = expected_session_date(inst, report_date)
            report_histories[inst.id] = [
                (d, float(v))
                for d, v in histories.get(inst.id, [])
                if d <= expected and _finite_number(v)
            ]

    return {
        "report_date": report_date.isoformat(),
        "generated_at_utc": now_utc.isoformat(),
        "version": version or 1,
        "is_backfill": is_backfill,
        "supersedes_version": supersedes_version,
        "snapshot": {
            "planned_snapshot_time_utc": payload.get("planned_snapshot_time_utc"),
            "actual_collection_time_utc": payload.get("actual_collection_time_utc"),
            "frozen_at_utc": payload.get("frozen_at_utc"),
            "is_late_catchup": bool(payload.get("is_late_catchup")),
            "cutoff_utc": cutoff.isoformat(),
        },
        "quality": quality,
        "summary": summary_lines,
        "metrics": metrics,
        "observations": observations,
        "histories": report_histories,
        "usable_histories": usable_histories,
        "quotes": quotes,
        "term_spreads": term_spreads,
        "fx_strength": fx_strength,
        "extremes": extremes,
        "sectors": sectors,
        "concentration": concentration,
        "index_contribution": index_contribution,
        "cn_index_weights": (
            (payload.get("constituents") or {}).get("cn_index_weights")
            if isinstance(payload.get("constituents"), dict)
            else None
        ) or {},
        "futures": payload.get("futures") or {},
        "cftc": payload.get("cftc") or [],
        "news": news,
        "macro": macro,
        "follow_up": follow_up,
        "source_rows": source_rows,
        "charts": _charts_data(
            metrics,
            usable_histories,
            payload.get("cftc") or [],
            observations=observations,
            report_date=report_date,
            quotes=quotes,
        ),
        "fetch_meta": payload.get("fetch_meta") or {},
        "instruments": INSTRUMENTS,
        "instrument_list": INSTRUMENT_LIST,
    }
