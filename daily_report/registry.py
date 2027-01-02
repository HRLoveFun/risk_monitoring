"""Collection orchestration across free public sources and offline fixtures."""

from __future__ import annotations

import logging
import math
import os
import time
from concurrent.futures import FIRST_COMPLETED, Future, ThreadPoolExecutor, wait
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import Any, Callable

from daily_report.calendar import (
    JGB_INSTRUMENT_IDS,
    is_trading_day,
    jgb_available_session,
    jgb_report_cutoff,
    last_trading_day,
    market_close_utc,
    previous_trading_day,
    schedule_times_utc,
    to_beijing,
)
from daily_report.config import Settings
from daily_report.fetchers.cftc import CftcFetcher, summarize_cftc_market
from daily_report.fetchers.fixtures import load_fixture_bundle
from daily_report.fetchers.fred import FRED_API_TREASURY_SERIES, FredFetcher
from daily_report.fetchers.futures_live import CmeFuturesFetcher
from daily_report.fetchers.http import HttpClient
from daily_report.fetchers.news import MacroFetcher, NewsFetcher
from daily_report.fetchers.rates import ChinaMoneyFetcher, GlobalRatesFetcher
from daily_report.fetchers.sina import CsindexFetcher, SinaFetcher, compare_close
from daily_report.fetchers.stooq import StooqFetcher
from daily_report.fetchers.yahoo import FetchResult, YahooFetcher
from daily_report.futures import FuturesContract, compute_futures_summary
from daily_report.instruments import (
    CFTC_MARKETS,
    DAILY_CLOSE_IDS,
    FUTURES_FAMILIES,
    INSTRUMENTS,
    INSTRUMENT_LIST,
)
from daily_report.models import AssetClass, DataStatus, Observation, PriceType, QuoteSnapshot

logger = logging.getLogger("daily_report")

CROSS_CHECK_STOOQ = {"us_spx", "hk_hsi", "jp_n225", "uk_ftse100"}
DAILY_CLOSE_ID_SET = frozenset(DAILY_CLOSE_IDS)
HISTORY_MAX_WORKERS = 8


@dataclass
class CollectionBundle:
    observations: dict[str, Observation] = field(default_factory=dict)
    histories: dict[str, list[tuple[date, float]]] = field(default_factory=dict)
    quotes: dict[str, QuoteSnapshot] = field(default_factory=dict)
    futures: dict[str, dict[str, Any]] = field(default_factory=dict)
    cftc: list[dict[str, Any]] = field(default_factory=list)
    news: list[dict[str, Any]] = field(default_factory=list)
    macro: list[dict[str, Any]] = field(default_factory=list)
    source_status: dict[str, dict[str, Any]] = field(default_factory=dict)
    weights: dict[str, float] = field(default_factory=dict)
    constituents: dict[str, Any] = field(default_factory=dict)
    fetch_meta: dict[str, Any] = field(default_factory=dict)


def _finite(v: Any) -> bool:
    if v is None or isinstance(v, bool):
        return False
    try:
        return math.isfinite(float(v))
    except (TypeError, ValueError):
        return False


def _num(v: Any) -> float | None:
    if v is None or v == "" or isinstance(v, bool):
        return None
    try:
        n = float(str(v).replace(",", "")) if isinstance(v, str) else float(v)
    except (TypeError, ValueError):
        return None
    return n if math.isfinite(n) else None


def _parse_date_any(value: Any) -> date | None:
    if value is None or value == "":
        return None
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    s = str(value).strip()
    try:
        return date.fromisoformat(s[:10])
    except ValueError:
        pass
    digits = "".join(ch for ch in s if ch.isdigit())
    if len(digits) >= 8:
        try:
            return date(int(digits[:4]), int(digits[4:6]), int(digits[6:8]))
        except ValueError:
            pass
    return None


def _parse_dt_any(value: Any) -> datetime | None:
    if value is None or value == "":
        return None
    if isinstance(value, datetime):
        dt = value
    else:
        s = str(value).strip()
        if s.endswith("Z"):
            s = s[:-1] + "+00:00"
        try:
            dt = datetime.fromisoformat(s)
        except ValueError:
            return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=UTC)
    return dt.astimezone(UTC)


def _is_crypto(inst: Any) -> bool:
    return inst.asset_class == AssetClass.CRYPTO or inst.price_type == PriceType.CRYPTO or inst.id == "btc"


def _expected_history_session(inst: Any, report_date: date, now_utc: datetime) -> date:
    """Latest completed local session strictly before the Beijing report date."""
    if inst.id in JGB_INSTRUMENT_IDS:
        return jgb_available_session(jgb_report_cutoff(report_date, now_utc))
    if _is_crypto(inst):
        # A UTC candle becomes available at midnight, including on weekends.
        return min(report_date, now_utc.astimezone(UTC).date()) - timedelta(days=1)
    cal = inst.calendar
    if cal == "GLOBAL":
        # Only futures contracts follow the US exchange calendar; spot metals
        # and FX have a separate calendar.
        if inst.price_type in (PriceType.FUTURES_CLOSE, PriceType.FUTURES_SETTLEMENT):
            cal = "US"
    anchor = report_date - timedelta(days=1)
    if cal in ("GLOBAL", "FX"):
        d = last_trading_day(cal, anchor)
        return d
    d = last_trading_day(cal, anchor)
    # A session that has not closed yet at collection time is not complete.
    for _ in range(15):
        if market_close_utc(cal, d) <= now_utc:
            break
        d = previous_trading_day(cal, d)
    return d


def _status_from_result(res: FetchResult, last_date: date, expected: date) -> DataStatus:
    raw = str(res.status or "").lower()
    if raw in ("ok", "normal", "success"):
        base = DataStatus.OK
    elif raw == "holiday":
        base = DataStatus.HOLIDAY
    elif raw in DataStatus._value2member_map_:
        base = DataStatus(raw)
    else:
        base = DataStatus.CONFLICT
    if base == DataStatus.OK and last_date != expected:
        return DataStatus.STALE
    return base


def _obs_from_result(
    instrument_id: str,
    res: FetchResult,
    report_date: date,
    now_utc: datetime,
) -> tuple[Observation, list[tuple[date, float]]]:
    inst = INSTRUMENTS[instrument_id]
    expected = _expected_history_session(inst, report_date, now_utc)
    raw_bars = sorted(
        (d, float(v))
        for d, v in res.bars
        if d is not None and _finite(v)
    )
    bars = [(d, v) for d, v in raw_bars if d <= expected]
    meta: dict[str, Any] = dict(res.meta or {})
    if res.error:
        meta["error"] = res.error
    if instrument_id in DAILY_CLOSE_ID_SET:
        meta["daily_close"] = True
    meta["expected_session_date"] = expected.isoformat()
    future_count = len(raw_bars) - len(bars)
    if future_count:
        meta["filtered_future_bars"] = future_count

    continuous_futures = (
        inst.price_type in (PriceType.FUTURES_CLOSE, PriceType.FUTURES_SETTLEMENT)
        and (inst.symbol.endswith("=F") or not inst.symbol)
        and not meta.get("contract_month")
    )

    if bars:
        last_d, last_v = bars[-1]
        status = _status_from_result(res, last_d, expected)
        if continuous_futures:
            status = DataStatus.REFERENCE_ONLY
            meta["reference_only"] = True
            meta["reference_reason"] = "continuous_unknown_month"
        elif status != DataStatus.OK:
            meta["reference_only"] = True
            if status == DataStatus.STALE:
                meta["reference_reason"] = "stale_not_expected_session"
            elif status == DataStatus.CONFLICT:
                meta["reference_reason"] = "source_conflict"
            elif status == DataStatus.HOLIDAY:
                meta["reference_reason"] = "market_holiday"
            else:
                meta["reference_reason"] = f"status_{status.value}"
        obs = Observation(
            instrument_id=instrument_id,
            trade_date=last_d,
            local_trade_date=last_d,
            value=last_v,
            source=res.source,
            price_type=inst.price_type,
            unit=inst.unit,
            status=status,
            fetched_at_utc=now_utc,
            observation_time_utc=market_close_utc(inst.calendar, last_d),
            timezone=inst.calendar,
            meta=meta,
        )
    else:
        status = DataStatus.NOT_AVAILABLE if res.status != "missing" else DataStatus.MISSING
        if raw_bars:
            meta["reference_only"] = True
            meta["reference_reason"] = "only_future_bars_filtered"
        obs = Observation(
            instrument_id=instrument_id,
            trade_date=None,
            local_trade_date=None,
            value=None,
            source=res.source,
            price_type=inst.price_type,
            unit=inst.unit,
            status=status,
            fetched_at_utc=now_utc,
            timezone=inst.calendar,
            meta=meta,
        )
    return obs, bars


def _unit_of(inst: Any, res: FetchResult) -> str:
    meta = res.meta or {}
    return str(meta.get("unit") or meta.get("price_unit") or inst.unit or "")


def _cross_check(
    inst: Any,
    primary: FetchResult,
    secondary: FetchResult,
    default_tolerance: float,
) -> tuple[dict[str, Any] | None, dict[str, Any] | None]:
    """Compare only same trade date / same instrument / same unit.

    Returns (comparison, skipped_info).  Exactly one is non-None when both
    sides have bars.
    """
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
    u1, u2 = _unit_of(inst, primary), _unit_of(inst, secondary)
    if u1 and u2 and u1 != u2:
        return None, {
            "reason": "unit_mismatch",
            "primary_unit": u1,
            "secondary_unit": u2,
            "trade_date": d1.isoformat(),
            "secondary_source": secondary.source,
        }
    if not (_finite(v1) and _finite(v2)) or float(v1) == 0.0:
        return None, {
            "reason": "invalid_value",
            "trade_date": d1.isoformat(),
            "secondary_source": secondary.source,
        }
    tol = default_tolerance
    if inst.asset_class == AssetClass.EQUITY and inst.price_type == PriceType.INDEX_CLOSE:
        tol = 0.05
    ok, diff = compare_close(float(v1), float(v2), tol)
    return {
        "close": float(v2),
        "diff_pct": diff,
        "ok": ok,
        "trade_date": d1.isoformat(),
        "tolerance_pct": tol,
        "unit": u1 or u2,
        "source": secondary.source,
    }, None


def _official_value_and_date(official: Any) -> tuple[float | None, date | None]:
    if isinstance(official, dict):
        value = None
        for key in ("value", "close", "indexValue", "latest", "price"):
            if key in official:
                value = _num(official.get(key))
                if value is not None:
                    break
        d_raw = (
            official.get("trade_date")
            or official.get("date")
            or official.get("as_of_date")
            or official.get("asOfDate")
        )
        return value, _parse_date_any(d_raw)
    if isinstance(official, (tuple, list)) and len(official) >= 2:
        return _num(official[0]), _parse_date_any(official[1])
    # The legacy CsindexFetcher.fetch_latest() returns a bare float with no date.
    # Without a verified date it must not be compared against a dated close.
    return _num(official), None


def _restrict_result(res: FetchResult, as_of: date) -> FetchResult:
    bars = [(d, v) for d, v in res.bars if d <= as_of]
    meta = dict(res.meta or {})
    hl = meta.get("daily_high_low")
    if isinstance(hl, dict):
        filtered_hl = {
            k: v
            for k, v in hl.items()
            if (day := _parse_date_any(k)) is not None and day <= as_of
        }
        if len(filtered_hl) != len(hl):
            meta["daily_high_low"] = filtered_hl
    if (
        len(bars) == len(res.bars)
        and not (res.status == "ok" and not bars)
        and meta == (res.meta or {})
    ):
        return res
    if len(res.bars) > len(bars):
        meta["filtered_after_as_of"] = len(res.bars) - len(bars)
    status = res.status
    error = res.error
    if status == "ok" and not bars:
        status = "not_available"
        error = error or "no_bars_at_or_before_as_of"
    return FetchResult(
        bars=bars,
        source=res.source,
        status=status,
        error=error,
        meta=meta,
    )


def _has_valid_daily_close(result: FetchResult | None, as_of: date) -> bool:
    if result is None or str(result.status or "").lower() not in ("ok", "normal", "success"):
        return False
    dates = {d for d, v in result.bars if _finite(v) and float(v) > 0}
    return as_of in dates and previous_trading_day("FX", as_of) in dates


def _fetch_one(
    inst_id: str,
    *,
    now_utc: datetime,
    http: HttpClient,
    use_yfinance: bool,
    as_of: date | None = None,
) -> tuple[str, FetchResult, dict[str, Any]]:
    inst = INSTRUMENTS[inst_id]
    if as_of is None:
        report_bj = to_beijing(now_utc).date()
        as_of = _expected_history_session(inst, report_bj, now_utc)
    meta_extra: dict[str, Any] = {}
    sources = list(inst.source_priority)
    result: FetchResult | None = None
    from daily_report.fetchers.stock_indices import fetch_stock_index_history

    stock_res = fetch_stock_index_history(
        inst_id,
        http=http,
        as_of=as_of,
        use_yfinance=use_yfinance,
    )
    if stock_res is not None:
        result = stock_res
        sources = []
    for source in sources:
        if source == "sina":
            sina_sym = inst.fallback_symbols[0] if inst.fallback_symbols else inst.symbol
            res = _restrict_result(SinaFetcher(http).fetch_history(sina_sym, as_of=as_of), as_of)
            if res.status == "ok":
                result = res
                # Cross-check with Yahoo backup and official CSIndex when possible.
                yahoo = _restrict_result(
                    YahooFetcher(http, use_yfinance=False).fetch_history(inst.symbol, inst.market),
                    as_of,
                )
                if yahoo.status == "ok" and yahoo.bars and res.bars:
                    comp, skipped = _cross_check(inst, res, yahoo, 0.5)
                    if comp is not None:
                        meta_extra["cross_check_yahoo"] = comp
                        if not comp["ok"]:
                            result = FetchResult(
                                bars=res.bars,
                                source="sina",
                                status="conflict",
                                error=f"Sina与Yahoo收盘差异{comp['diff_pct']:.2f}%",
                                meta={**res.meta, **meta_extra},
                            )
                    elif skipped is not None:
                        meta_extra["cross_check_yahoo_skipped"] = skipped
                official = CsindexFetcher(http).fetch_latest(inst.symbol.split(".")[0])
                if official is not None and res.bars:
                    official_value, official_date = _official_value_and_date(official)
                    if official_value is not None and official_date is None:
                        meta_extra["cross_check_csindex_skipped"] = {
                            "reason": "official_missing_date",
                        }
                    elif official_value is not None and official_date is not None:
                        official_res = FetchResult(
                            bars=[(official_date, official_value)],
                            source="csindex",
                            status="ok",
                            meta={"unit": inst.unit},
                        )
                        comp, skipped = _cross_check(inst, res, official_res, 0.5)
                        if comp is not None:
                            meta_extra["cross_check_csindex"] = comp
                            if not comp["ok"] and result.status == "ok":
                                result = FetchResult(
                                    bars=res.bars,
                                    source="sina",
                                    status="conflict",
                                    error=f"Sina与中证官网收盘差异{comp['diff_pct']:.2f}%",
                                    meta={**res.meta, **meta_extra},
                                )
                        elif skipped is not None:
                            meta_extra["cross_check_csindex_skipped"] = skipped
                result.meta = {**result.meta, **meta_extra}
                break
        elif source == "fred":
            if inst.symbol == "ACMTP10" or inst.symbol in FRED_API_TREASURY_SERIES:
                raw_res = FredFetcher(http).fetch_history(inst.symbol, as_of=as_of)
            else:
                raw_res = FredFetcher(http).fetch_history(inst.symbol)
            res = _restrict_result(raw_res, as_of)
            if res.status == "ok":
                result = res
                break
        elif source == "chinamoney":
            res = _restrict_result(
                ChinaMoneyFetcher(http).fetch_history(inst.symbol, as_of=as_of), as_of
            )
            if res.status == "ok":
                result = res
                break
        elif source == "global_rates":
            if inst.symbol == "GB10Y" or inst.symbol.startswith("UK_SONIA_OIS_"):
                from daily_report.fetchers.boe import BoeFetcher
                res = _restrict_result(
                    BoeFetcher(http).fetch_history(
                        inst.id, inst.symbol, as_of=as_of, now_utc=now_utc
                    ),
                    as_of,
                )
                result = res
                break
            global_rates = GlobalRatesFetcher(http, use_yfinance=use_yfinance)
            if inst.symbol in ("JP2Y", "JP10Y", "JP30Y"):
                raw_res = global_rates.fetch_history(inst.symbol, as_of=as_of, cutoff_utc=now_utc)
            else:
                raw_res = global_rates.fetch_history(inst.symbol)
            res = _restrict_result(raw_res, as_of)
            if res.status == "ok":
                result = res
                break
        elif source in ("yahoo", "csindex"):
            if source == "csindex":
                continue
            res = _restrict_result(
                YahooFetcher(http, use_yfinance=use_yfinance).fetch_history(inst.symbol, inst.market),
                as_of,
            )
            if res.status != "ok":
                for fb in inst.fallback_symbols:
                    res2 = _restrict_result(
                        YahooFetcher(http, use_yfinance=use_yfinance).fetch_history(fb, inst.market),
                        as_of,
                    )
                    if res2.status == "ok":
                        res = res2
                        break
            if res.status == "ok":
                result = res
                # Backup/cross-check with Stooq for selected core indices.
                if inst_id in CROSS_CHECK_STOOQ:
                    backup = _restrict_result(StooqFetcher(http).fetch_history(inst.symbol), as_of)
                    if backup.status == "ok" and backup.bars and res.bars:
                        comp, skipped = _cross_check(inst, res, backup, 1.0)
                        if comp is not None:
                            meta_extra["cross_check_stooq"] = comp
                            if not comp["ok"]:
                                result = FetchResult(
                                    bars=res.bars,
                                    source=res.source,
                                    status="conflict",
                                    error=f"Yahoo与Stooq收盘差异{comp['diff_pct']:.2f}%",
                                    meta={**res.meta, **meta_extra},
                                )
                        elif skipped is not None:
                            meta_extra["cross_check_stooq_skipped"] = skipped
                result.meta = {**result.meta, **meta_extra}
                break
            # Backup fallback on failure
            if inst_id in CROSS_CHECK_STOOQ or inst.symbol in ("^SPX", "^GSPC", "^HSI", "^N225", "^FTSE"):
                backup = _restrict_result(StooqFetcher(http).fetch_history(inst.symbol), as_of)
                if backup.status == "ok":
                    result = backup
                    break
    if inst.price_type in (PriceType.FX, PriceType.SPOT) and not _has_valid_daily_close(result, as_of):
        from daily_report.fetchers.spot import fetch_spot_history

        spot_res = fetch_spot_history(inst_id, http=http, as_of=as_of)
        if _has_valid_daily_close(spot_res, as_of) and (result is None or result.status != "conflict"):
            result = _restrict_result(spot_res, as_of)
    if result is None:
        # Try backup symbols through Yahoo before giving up.
        for fb in inst.fallback_symbols:
            res = _restrict_result(
                YahooFetcher(http, use_yfinance=False).fetch_history(fb, inst.market),
                as_of,
            )
            if res.status == "ok":
                result = res
                break
    if result is None:
        from daily_report.fetchers.asia_indices import AsiaIndexFetcher

        asia = AsiaIndexFetcher(http).fetch_history(inst_id, as_of=as_of)
        if asia.status == "ok" and asia.bars:
            result = asia
    if result is None:
        result = FetchResult(
            bars=[], source=",".join(sources) or "unknown", status="not_available",
            error="all configured free sources unavailable",
        )
    from daily_report.fetchers.stock_indices import apply_tencent_missing_index_fallback

    result = apply_tencent_missing_index_fallback(
        inst_id,
        result,
        http=http,
        as_of=as_of,
    )
    result = _restrict_result(result, as_of)
    if inst_id == "eu_stoxx600":
        from daily_report.fetchers.stoxx import apply_stoxx_official_backfill

        result = apply_stoxx_official_backfill(inst_id, result, http=http, as_of=as_of)
    if inst.price_type in (PriceType.FX, PriceType.SPOT):
        result.bars = [(d, v) for d, v in result.bars if is_trading_day("FX", d) and v > 0]
    if inst_id == "dxy":
        from daily_report.fetchers.spot import apply_dxy_history_backfill

        result = apply_dxy_history_backfill(result, http=http, as_of=as_of)
    if inst.asset_class == AssetClass.VOLATILITY:
        from daily_report.fetchers.volatility import volatility_fallback

        result = volatility_fallback(inst_id, result, http=http, as_of=as_of)
    return inst_id, result, meta_extra


def _timed_call(
    fn: Callable[..., Any],
    args: tuple[Any, ...],
    kwargs: dict[str, Any],
    *,
    now_utc: datetime,
    base_mono: float,
) -> dict[str, Any]:
    t0 = time.monotonic()
    error: Exception | None = None
    result: Any = None
    try:
        result = fn(*args, **kwargs)
    except Exception as exc:  # noqa: BLE001
        error = exc
    t1 = time.monotonic()
    return {
        "result": result,
        "error": error,
        "started_at_utc": now_utc + timedelta(seconds=max(0.0, t0 - base_mono)),
        "completed_at_utc": now_utc + timedelta(seconds=max(0.0, t1 - base_mono)),
        "elapsed_seconds": max(0.0, t1 - t0),
    }


def _wait_with_deadline(
    futures: dict[Future[Any], Any], deadline_mono: float
) -> tuple[dict[Future[Any], Any], set[Future[Any]]]:
    done_out: dict[Future[Any], Any] = {}
    pending: set[Future[Any]] = set(futures)
    while pending:
        remaining = deadline_mono - time.monotonic()
        timeout = max(0.0, remaining)
        done_now, pending = wait(pending, timeout=timeout, return_when=FIRST_COMPLETED)
        if not done_now:
            break
        for fut in done_now:
            try:
                done_out[fut] = fut.result()
            except Exception as exc:  # noqa: BLE001
                done_out[fut] = exc
    return done_out, pending


def _completion_past_deadline(completed: Any, deadline: datetime) -> bool:
    if isinstance(completed, str):
        completed = _parse_dt_any(completed)
    if not isinstance(completed, datetime):
        return False
    c = completed if completed.tzinfo else completed.replace(tzinfo=UTC)
    d = deadline if deadline.tzinfo else deadline.replace(tzinfo=UTC)
    return c > d


def _latest_completed_us_session(report_date: date, now_utc: datetime) -> date:
    """Latest completed US exchange session before the Beijing report date."""
    d = last_trading_day("US", report_date - timedelta(days=1))
    for _ in range(15):
        if market_close_utc("US", d) <= now_utc:
            break
        d = previous_trading_day("US", d)
    return d


def _spot_context(
    spot_id: str,
    observations: dict[str, Observation],
    quotes: dict[str, QuoteSnapshot],
    report_date: date,
) -> dict[str, Any]:
    inst = INSTRUMENTS.get(spot_id)
    obs = observations.get(spot_id)
    if inst is None or obs is None or obs.value is None:
        return {}
    quote = quotes.get(spot_id)
    captured = obs.observation_time_utc
    if quote is not None and quote.captured_at_utc is not None:
        captured = quote.captured_at_utc
    is_snapshot = bool(
        obs.meta.get("is_snapshot")
        or (obs.source and "snapshot" in obs.source.lower())
        or quote is not None
    )
    if captured is not None:
        dt = captured if captured.tzinfo else captured.replace(tzinfo=UTC)
        bj = to_beijing(dt)
        if bj.hour == 7 and bj.minute == 30:
            is_snapshot = True
    currency = inst.currency
    if not currency and inst.unit.startswith("美元"):
        currency = "USD"
    return {
        "spot_value": obs.value,
        "spot_name": spot_id,
        "spot_trade_date": obs.local_trade_date or obs.trade_date,
        "spot_unit": obs.unit or inst.unit,
        "spot_currency": currency,
        "spot_price_type": str(obs.price_type),
        "spot_source": obs.source,
        "spot_captured_at_utc": captured,
        "spot_is_snapshot": is_snapshot,
        "spot_verified": obs.status == DataStatus.OK,
    }


def _futures_previous_contract(
    family: str,
    spec: dict[str, str],
    by_date: dict[date, list[FuturesContract]],
    latest_date: date,
    m1: dict[str, Any],
) -> FuturesContract | None:
    prev_date = previous_trading_day("US", latest_date)
    month = str(m1.get("contract_month") or "")
    ptype = str(m1.get("price_type") or "")
    if not month:
        return None
    for c in by_date.get(prev_date, []):
        if c.unknown_month or c.contract_month != month:
            continue
        if c.trade_date != prev_date or (c.observation_date and c.observation_date != prev_date):
            continue
        if (c.family or "").lower() != family.lower():
            continue
        if (c.root or "").upper() != str(spec.get("root", c.root)).upper():
            continue
        if c.effective_price_type != ptype:
            continue
        if c.price is None or not _finite(c.price) or float(c.price) <= 0:
            continue
        return c
    return None


def _enrich_futures_summary(
    summary: dict[str, Any],
    family: str,
    spec: dict[str, str],
    by_date: dict[date, list[FuturesContract]],
    as_of: date,
) -> dict[str, Any]:
    out = dict(summary)
    m1 = out.get("m1")
    if not out.get("available") or not isinstance(m1, dict):
        out["same_contract_change"] = {
            "available": False,
            "reason": out.get("reason") or "no_active_contract",
        }
        out["latest_change_pct"] = None
        return out
    try:
        latest_date = date.fromisoformat(str(out.get("trade_date") or m1.get("trade_date"))[:10])
    except ValueError:
        out["same_contract_change"] = {"available": False, "reason": "missing_trade_date"}
        out["latest_change_pct"] = None
        return out
    prev_c = _futures_previous_contract(family, spec, by_date, latest_date, m1)
    latest_price = _num(m1.get("settlement")) if m1.get("settlement") is not None else _num(m1.get("close"))
    if prev_c is None or latest_price is None or latest_price <= 0:
        out["same_contract_change"] = {
            "available": False,
            "reason": "missing_previous_same_month_same_type",
            "trade_date": latest_date.isoformat(),
            "contract_month": m1.get("contract_month"),
            "price_type": m1.get("price_type"),
        }
        out["previous_trade_date"] = None
        out["previous_m1"] = None
        out["latest_change_pct"] = None
        return out
    prev_price = float(prev_c.price)  # type: ignore[arg-type]
    change_pct = (float(latest_price) / prev_price - 1.0) * 100.0
    out["previous_trade_date"] = prev_c.trade_date.isoformat()
    out["previous_m1"] = prev_c.to_dict()
    out["latest_change_pct"] = change_pct
    out["same_contract_change"] = {
        "available": True,
        "status": "ok",
        "trade_date": latest_date.isoformat(),
        "previous_trade_date": prev_c.trade_date.isoformat(),
        "contract_month": m1.get("contract_month"),
        "price_type": m1.get("price_type"),
        "latest": float(latest_price),
        "previous": prev_price,
        "change": float(latest_price) - prev_price,
        "change_pct": change_pct,
    }
    return out


def _futures_instrument_data(
    family: str,
    spec: dict[str, str],
    summary: dict[str, Any],
    by_date: dict[date, list[FuturesContract]],
    *,
    report_date: date,
    now_utc: datetime,
) -> tuple[Observation | None, list[tuple[date, float]]]:
    inst = INSTRUMENTS.get(family)
    if inst is None or inst.price_type not in (
        PriceType.FUTURES_CLOSE,
        PriceType.FUTURES_SETTLEMENT,
    ):
        return None, []
    if not summary.get("available"):
        return None, []
    m1 = summary.get("m1")
    if not isinstance(m1, dict) or m1.get("unknown_month") or not m1.get("contract_month"):
        return None, []
    price = _num(m1.get("settlement")) if m1.get("settlement") is not None else _num(m1.get("close"))
    if price is None or price <= 0:
        return None, []
    try:
        latest_date = date.fromisoformat(str(m1.get("trade_date") or summary.get("trade_date"))[:10])
    except ValueError:
        return None, []
    if latest_date > report_date:
        return None, []
    ptype = str(m1.get("price_type") or "")
    prev_c = _futures_previous_contract(family, spec, by_date, latest_date, m1)
    points: dict[date, float] = {latest_date: float(price)}
    meta: dict[str, Any] = {
        "contract_month": m1.get("contract_month"),
        "contract_price_type": ptype,
        "trade_date": latest_date.isoformat(),
        "source": m1.get("source") or "cme_public",
        "snapshot_not_used_for_basis": True,
        "expected_session_date": _expected_history_session(inst, report_date, now_utc).isoformat(),
    }
    if prev_c is not None:
        prev_price = float(prev_c.price)  # type: ignore[arg-type]
        points[prev_c.trade_date] = prev_price
        meta["previous_trade_date"] = prev_c.trade_date.isoformat()
        meta["previous_value"] = prev_price
        meta["same_contract_change_pct"] = (float(price) / prev_price - 1.0) * 100.0
    else:
        meta["previous_trade_date"] = None
        meta["same_contract_change_pct"] = None
        meta["reference_note"] = "缺少同月同类型前值，不生成精确1D涨跌"
    obs = Observation(
        instrument_id=family,
        trade_date=latest_date,
        local_trade_date=latest_date,
        value=float(price),
        source=str(m1.get("source") or "cme_public"),
        price_type=(
            PriceType.FUTURES_SETTLEMENT
            if ptype == "futures_settlement"
            else PriceType.FUTURES_CLOSE
        ),
        unit=inst.unit,
        status=DataStatus.OK,
        fetched_at_utc=now_utc,
        observation_time_utc=market_close_utc("US", latest_date),
        timezone=inst.calendar,
        meta=meta,
    )
    return obs, sorted(points.items())


def _fixture_futures(
    futures_contracts: dict[str, dict[date, list[FuturesContract]]],
    observations: dict[str, Observation],
    report_date: date,
    *,
    quotes: dict[str, QuoteSnapshot] | None = None,
) -> dict[str, dict[str, Any]]:
    out: dict[str, dict[str, Any]] = {}
    quote_map = quotes or {}
    for family, spec in FUTURES_FAMILIES.items():
        contracts_by_date = futures_contracts.get(family) or {}
        spot_id = spec["spot_instrument"]
        spot_ctx = _spot_context(spot_id, observations, quote_map, report_date)
        summary = compute_futures_summary(
            family,
            contracts_by_date,
            report_date,
            **spot_ctx,
        )
        out[family] = _enrich_futures_summary(
            summary, family, spec, contracts_by_date, report_date
        )
    return out


def collect_bundle(
    settings: Settings,
    report_date: date,
    now_utc: datetime,
    *,
    fixture_dir: str | Path | None = None,
    http_client: HttpClient | None = None,
    use_yfinance: bool | None = None,
) -> CollectionBundle:
    fixture_path = Path(fixture_dir).expanduser() if fixture_dir else settings.fixture_dir
    if fixture_path:
        raw = load_fixture_bundle(fixture_path, report_date, now_utc)
        observations: dict[str, Observation] = raw["observations"]
        histories: dict[str, list[tuple[date, float]]] = raw["histories"]
        quotes: dict[str, QuoteSnapshot] = raw["quotes"]
        futures = _fixture_futures(
            raw["futures_contracts"], observations, report_date, quotes=quotes
        )
        # CFTC fixture can be raw records or mapping market_id -> records.
        cftc_raw = raw["cftc"]
        cftc_summaries: list[dict[str, Any]] = []
        if isinstance(cftc_raw, dict):
            for market in CFTC_MARKETS:
                recs = cftc_raw.get(market["id"]) or []
                cftc_summaries.append(
                    summarize_cftc_market(market, recs, report_date=report_date, now_utc=now_utc)
                )
        else:
            for market in CFTC_MARKETS:
                cftc_summaries.append(
                    summarize_cftc_market(market, cftc_raw if isinstance(cftc_raw, list) else [], report_date=report_date, now_utc=now_utc)
                )
        return CollectionBundle(
            observations=observations,
            histories=histories,
            quotes=quotes,
            futures=futures,
            cftc=cftc_summaries,
            news=list(raw["news"]),
            macro=list(raw["macro"]),
            source_status=raw["source_status"],
            weights={k: float(v) for k, v in (raw["weights"] or {}).items()},
            constituents=dict(raw["constituents"] or {}),
            fetch_meta={"mode": "fixture", "fixture_dir": str(fixture_path), "fetched_at_utc": now_utc.isoformat()},
        )

    http = http_client or HttpClient(timeout=settings.http_timeout, retries=settings.http_retries)
    if use_yfinance is None:
        use_yfinance = os.environ.get("DAILY_REPORT_USE_YFINANCE", "1").lower() not in ("0", "false", "no")

    times = schedule_times_utc(report_date)
    target_snapshot = times["snapshot"]
    freeze_cutoff = times["freeze"]
    normal_window = now_utc <= freeze_cutoff
    base_mono = time.monotonic()
    if normal_window:
        budget_seconds = max(0.0, (freeze_cutoff - now_utc).total_seconds())
    else:
        # Bound late collection independently of the original freeze deadline.
        budget_seconds = max(1.0, float(getattr(settings, "http_timeout", 20.0)) * 2.0)
    deadline_mono = base_mono + budget_seconds
    deadline_logical = now_utc + timedelta(seconds=budget_seconds)

    macro_url = os.environ.get("DAILY_REPORT_MACRO_FEED_URL")
    cftc_summaries: list[dict[str, Any]] = []
    news: list[dict[str, Any]] = []
    macro: list[dict[str, Any]] = []
    cftc_meta: dict[str, Any] = {
        "status": "not_available",
        "source": "cftc",
        "count": 0,
        "error": "not_collected",
        "timed_out": False,
    }
    news_meta: dict[str, Any] = {
        "status": "not_available",
        "source": "wallstreetcn",
        "error": "not_collected",
        "timed_out": False,
    }
    macro_meta: dict[str, Any] = {
        "status": "not_available",
        "source": "macro_feed",
        "error": "not_collected",
        "timed_out": False,
    }

    observations: dict[str, Observation] = {}
    histories: dict[str, list[tuple[date, float]]] = {}
    source_status: dict[str, dict[str, Any]] = {}
    quotes: dict[str, QuoteSnapshot] = {}
    constituents: dict[str, Any] = {}

    try:
        # Futures settlement tasks also start early; they use the latest
        # completed US session, never blindly the Beijing report date.
        futures_as_of = _latest_completed_us_session(report_date, now_utc)
        futures_pool = ThreadPoolExecutor(max_workers=min(6, max(1, len(FUTURES_FAMILIES))))
        fut_futures: dict[Future[Any], str] = {}
        for family, spec in FUTURES_FAMILIES.items():
            # One fetcher instance per family: CmeFuturesFetcher keeps
            # per-request HTTP failure state that must not be shared across
            # concurrent product tasks.
            cme = CmeFuturesFetcher(http)
            fut_futures[
                futures_pool.submit(
                    _timed_call,
                    cme.fetch_family,
                    (family, spec["root"], spec["exchange"], futures_as_of),
                    {},
                    now_utc=now_utc,
                    base_mono=base_mono,
                )
            ] = family

        live_instruments = [i for i in INSTRUMENT_LIST if not i.computed]
        history_pool = ThreadPoolExecutor(
            max_workers=min(HISTORY_MAX_WORKERS, max(1, len(live_instruments)))
        )
        hist_futures: dict[Future[Any], str] = {}
        for inst in live_instruments:
            inst_as_of = _expected_history_session(inst, report_date, now_utc)
            hist_futures[
                history_pool.submit(
                    _timed_call,
                    _fetch_one,
                    (inst.id,),
                    {
                        "now_utc": min(now_utc, freeze_cutoff) if inst.id in JGB_INSTRUMENT_IDS else now_utc,
                        "http": http,
                        "use_yfinance": use_yfinance,
                        "as_of": inst_as_of,
                    },
                    now_utc=now_utc,
                    base_mono=base_mono,
                )
            ] = inst.id

        # Auxiliary sources (CFTC, news, macro) start with history collection
        # and share the same freeze deadline; late results are never mixed in.
        # A late rerun of an old report date must only see data visible by that
        # report's freeze cutoff, while timing still uses the real run time.
        aux_visible_cutoff = min(now_utc, freeze_cutoff)
        aux_pool = ThreadPoolExecutor(max_workers=3)
        aux_futures: dict[Future[Any], str] = {}
        cftc_fetcher = CftcFetcher(http)
        news_fetcher = NewsFetcher(http)
        macro_fetcher = MacroFetcher(http)
        aux_futures[
            aux_pool.submit(
                _timed_call,
                cftc_fetcher.fetch_summaries,
                (CFTC_MARKETS,),
                {"report_date": report_date, "now_utc": aux_visible_cutoff},
                now_utc=now_utc,
                base_mono=base_mono,
            )
        ] = "cftc"
        aux_futures[
            aux_pool.submit(
                _timed_call,
                news_fetcher.fetch,
                (),
                {"now_utc": aux_visible_cutoff},
                now_utc=now_utc,
                base_mono=base_mono,
            )
        ] = "news"
        aux_futures[
            aux_pool.submit(
                _timed_call,
                macro_fetcher.fetch,
                (),
                {"now_utc": aux_visible_cutoff, "feed_url": macro_url},
                now_utc=now_utc,
                base_mono=base_mono,
            )
        ] = "macro"

        # Optional CN index month-end weights: isolated short parallel tasks,
        # same deadline, never part of P0 scoring or S&P ex-Mag7 inputs.
        from daily_report.fetchers.index_weights import (
            INDEX_WEIGHT_SPECS,
            fetch_index_weight,
        )
        index_weights_pool = ThreadPoolExecutor(
            max_workers=max(1, min(4, len(INDEX_WEIGHT_SPECS)))
        )
        index_weight_futures: dict[Future[Any], str] = {}
        cn_weights_as_of = _expected_history_session(
            INSTRUMENTS["cn_csi300"], report_date, now_utc
        )
        for index_code in INDEX_WEIGHT_SPECS:
            index_weight_futures[
                index_weights_pool.submit(
                    _timed_call,
                    fetch_index_weight,
                    (http, index_code),
                    {"as_of": cn_weights_as_of},
                    now_utc=now_utc,
                    base_mono=base_mono,
                )
            ] = index_code

        hist_done, hist_pending = _wait_with_deadline(hist_futures, deadline_mono)
        for fut in hist_futures:
            inst_id = hist_futures[fut]
            if fut in hist_done:
                wrapped = hist_done[fut]
                if (
                    isinstance(wrapped, dict)
                    and _completion_past_deadline(
                        wrapped.get("completed_at_utc"), deadline_logical
                    )
                ):
                    res = FetchResult(
                        bars=[], source="timeout", status="not_available",
                        error="collection_deadline_timeout",
                    )
                    extra: dict[str, Any] = {"timed_out": True}
                elif isinstance(wrapped, Exception) or not isinstance(wrapped, dict):
                    res = FetchResult(
                        bars=[], source="error", status="not_available",
                        error=type(wrapped).__name__,
                    )
                    extra = {}
                elif wrapped.get("error") is not None:
                    err = wrapped["error"]
                    res = FetchResult(
                        bars=[], source="error", status="not_available",
                        error=type(err).__name__,
                    )
                    extra = {}
                else:
                    _, res, extra = wrapped["result"]
            else:
                res = FetchResult(
                    bars=[], source="timeout", status="not_available",
                    error="collection_deadline_timeout",
                )
                extra = {"timed_out": True}
            obs, bars = _obs_from_result(inst_id, res, report_date, now_utc)
            observations[inst_id] = obs
            histories[inst_id] = bars
            source_status[inst_id] = {
                "status": str(obs.status),
                "source": res.source,
                "error": res.error,
                "extra": extra,
            }
        history_pool.shutdown(wait=False, cancel_futures=True)

        fut_done, fut_pending = _wait_with_deadline(fut_futures, deadline_mono)
        contracts_by_family: dict[str, list[FuturesContract]] = {}
        futures_meta: dict[str, Any] = {}
        for fut in fut_futures:
            family = fut_futures[fut]
            contracts: list[FuturesContract] = []
            completed_at = deadline_logical
            error_text = ""
            timed_out = fut not in fut_done
            if fut in fut_done:
                wrapped = fut_done[fut]
                if (
                    isinstance(wrapped, dict)
                    and _completion_past_deadline(
                        wrapped.get("completed_at_utc"), deadline_logical
                    )
                ):
                    completed_at = _parse_dt_any(wrapped.get("completed_at_utc")) or deadline_logical
                    error_text = "collection_deadline_timeout"
                    timed_out = True
                elif isinstance(wrapped, Exception) or not isinstance(wrapped, dict):
                    error_text = type(wrapped).__name__
                    completed_at = now_utc
                else:
                    completed_at = _parse_dt_any(wrapped.get("completed_at_utc")) or now_utc
                    if wrapped.get("error") is not None:
                        error_text = type(wrapped["error"]).__name__
                    else:
                        raw_contracts = wrapped.get("result") or []
                        contracts = [
                            c for c in raw_contracts
                            if isinstance(c, FuturesContract) and c.trade_date <= futures_as_of
                        ]
            else:
                error_text = "collection_deadline_timeout"
            contracts_by_family[family] = contracts
            futures_meta[family] = {
                "contracts": len(contracts),
                "completed_at_utc": completed_at.isoformat(),
                "error": error_text,
                "timed_out": timed_out,
            }
        futures_pool.shutdown(wait=False, cancel_futures=True)

        futures_out: dict[str, dict[str, Any]] = {}
        for family, spec in FUTURES_FAMILIES.items():
            contracts = contracts_by_family.get(family) or []
            by_date: dict[date, list[FuturesContract]] = {}
            for c in contracts:
                by_date.setdefault(c.trade_date, []).append(c)
            spot_id = spec["spot_instrument"]
            spot_ctx = _spot_context(spot_id, observations, quotes, report_date)
            summary = compute_futures_summary(
                family,
                by_date,
                futures_as_of,
                **spot_ctx,
            )
            summary = _enrich_futures_summary(
                summary, family, spec, by_date, futures_as_of
            )
            summary["source_meta"] = futures_meta.get(family, {})
            futures_out[family] = summary
            # Integrate verified actual contracts into instrument metrics only
            # when a real same-month/same-type contract exists.  Unknown-month
            # continuous quotes remain reference-only.
            inst_obs, inst_series = _futures_instrument_data(
                family,
                spec,
                summary,
                by_date,
                report_date=report_date,
                now_utc=now_utc,
            )
            if inst_obs is not None:
                observations[family] = inst_obs
                histories[family] = inst_series
                source_status[family] = {
                    "status": str(inst_obs.status),
                    "source": inst_obs.source,
                    "error": "",
                    "extra": {"futures": summary.get("same_contract_change", {})},
                }
            elif family in INSTRUMENTS:
                existing = observations.get(family)
                if existing is None:
                    inst = INSTRUMENTS[family]
                    observations[family] = Observation(
                        instrument_id=family,
                        trade_date=None,
                        local_trade_date=None,
                        value=None,
                        source="cme_public",
                        price_type=inst.price_type,
                        unit=inst.unit,
                        status=DataStatus.NOT_AVAILABLE,
                        fetched_at_utc=now_utc,
                        timezone=inst.calendar,
                        meta={
                            "reference_only": True,
                            "reference_reason": "no_actual_contract",
                            "futures": summary.get("same_contract_change", {}),
                        },
                    )
                    histories[family] = []
                else:
                    existing.status = DataStatus.REFERENCE_ONLY
                    existing.meta = {
                        **existing.meta,
                        "reference_only": True,
                        "reference_reason": "no_actual_contract",
                        "futures": summary.get("same_contract_change", {}),
                    }
                    histories[family] = []
                source_status[family] = {
                    "status": str(observations[family].status),
                    "source": observations[family].source,
                    "error": "",
                    "extra": {"futures": summary.get("same_contract_change", {})},
                }

        aux_done, aux_pending = _wait_with_deadline(aux_futures, deadline_mono)
        _ = aux_pending
        for fut, aux_name in aux_futures.items():
            wrapped = aux_done.get(fut)
            completed_at = deadline_logical
            elapsed_seconds = max(0.0, deadline_mono - base_mono)
            timed_out = fut not in aux_done
            error_text = "collection_deadline_timeout" if timed_out else ""
            result: Any = None
            if not timed_out:
                if isinstance(wrapped, Exception) or not isinstance(wrapped, dict):
                    error_text = (
                        type(wrapped).__name__
                        if isinstance(wrapped, Exception)
                        else "invalid_aux_outcome"
                    )
                else:
                    completed_value = wrapped.get("completed_at_utc")
                    if isinstance(completed_value, datetime):
                        completed_at = completed_value
                        if completed_at > deadline_logical:
                            timed_out = True
                            error_text = "collection_deadline_timeout"
                    elapsed_value = wrapped.get("elapsed_seconds")
                    if isinstance(elapsed_value, (int, float)):
                        elapsed_seconds = max(0.0, float(elapsed_value))
                    if not timed_out:
                        if wrapped.get("error") is not None:
                            err = wrapped["error"]
                            error_text = (
                                type(err).__name__
                                if isinstance(err, Exception)
                                else str(err)
                            )
                        else:
                            result = wrapped.get("result")
            if timed_out:
                result = None
                error_text = "collection_deadline_timeout"

            if aux_name == "cftc":
                summaries = result if isinstance(result, list) else []
                if error_text or timed_out:
                    summaries = []
                    if not error_text:
                        error_text = "invalid_aux_result"
                cftc_summaries = summaries
                cftc_meta = {
                    "status": "ok" if not error_text else "not_available",
                    "source": "cftc",
                    "count": len(cftc_summaries),
                    "error": error_text,
                    "error_result": "" if not error_text else error_text,
                    "timed_out": timed_out,
                    "outcome": "timeout" if timed_out else ("ok" if not error_text else "error"),
                    "visible_cutoff_utc": aux_visible_cutoff.isoformat(),
                    "actual_now_utc": now_utc.isoformat(),
                    "completed_at_utc": completed_at.isoformat(),
                    "elapsed_seconds": elapsed_seconds,
                }
                source_status[aux_name] = {
                    "status": "timeout" if timed_out else ("ok" if not error_text else "not_available"),
                    "source": "cftc",
                    "error": error_text,
                    "extra": {
                        "timed_out": timed_out,
                        "visible_cutoff_utc": aux_visible_cutoff.isoformat(),
                        "actual_now_utc": now_utc.isoformat(),
                        "completed_at_utc": completed_at.isoformat(),
                        "elapsed_seconds": elapsed_seconds,
                    },
                }
                continue

            events: list[dict[str, Any]] = []
            meta: dict[str, Any] = {}
            if not error_text and isinstance(result, tuple) and len(result) >= 2:
                if isinstance(result[0], list):
                    events = result[0]
                if isinstance(result[1], dict):
                    meta = dict(result[1])
                else:
                    error_text = "invalid_aux_result"
            elif not error_text:
                error_text = "invalid_aux_result"
            if error_text:
                events = []
                meta.setdefault("status", "not_available")
                if timed_out:
                    meta["status"] = "not_available"
                meta.setdefault("source", "wallstreetcn" if aux_name == "news" else "macro_feed")
                meta["error"] = error_text
            meta["timed_out"] = bool(timed_out or meta.get("timed_out"))
            meta["outcome"] = "timeout" if timed_out else ("ok" if not error_text else "error")
            meta["visible_cutoff_utc"] = aux_visible_cutoff.isoformat()
            meta["actual_now_utc"] = now_utc.isoformat()
            meta["completed_at_utc"] = completed_at.isoformat()
            meta["elapsed_seconds"] = elapsed_seconds
            if aux_name == "news":
                news = events
                news_meta = meta
            else:
                macro = events
                macro_meta = meta
            source_status[aux_name] = {
                "status": "timeout" if timed_out else str(meta.get("status") or "not_available"),
                "source": str(meta.get("source") or ("wallstreetcn" if aux_name == "news" else "macro_feed")),
                "error": error_text,
                "extra": {
                    "timed_out": timed_out,
                    "visible_cutoff_utc": aux_visible_cutoff.isoformat(),
                    "actual_now_utc": now_utc.isoformat(),
                    "completed_at_utc": completed_at.isoformat(),
                    "elapsed_seconds": elapsed_seconds,
                },
            }
        aux_pool.shutdown(wait=False, cancel_futures=True)

        iw_done, iw_pending = _wait_with_deadline(index_weight_futures, deadline_mono)
        _ = iw_pending
        cn_indices: dict[str, Any] = {}
        for fut, index_code in index_weight_futures.items():
            wrapped = iw_done.get(fut)
            item: dict[str, Any] | None = None
            reason = "invalid_index_weight_result"
            if fut not in iw_done:
                reason = "collection_deadline_timeout"
            elif isinstance(wrapped, Exception):
                reason = type(wrapped).__name__
            elif isinstance(wrapped, dict):
                completed_value = wrapped.get("completed_at_utc")
                if isinstance(completed_value, datetime) and completed_value > deadline_logical:
                    reason = "collection_deadline_timeout"
                elif wrapped.get("error") is not None:
                    err = wrapped["error"]
                    reason = type(err).__name__ if isinstance(err, Exception) else str(err)
                elif isinstance(wrapped.get("result"), dict):
                    item = dict(wrapped["result"])
            if item is None:
                item = {
                    "available": False,
                    "index_code": index_code,
                    "source": "csindex",
                    "status": "not_available",
                    "reason": reason,
                }
            cn_indices[index_code] = item
        constituents["cn_index_weights"] = {
            "available": any(bool(v.get("available")) for v in cn_indices.values()),
            "basis": "month_end_sample_weight",
            "note": (
                "中证指数官方月末样本权重（仅按指数分别保存摘要）；"
                "非精准当日实时权重，不可用于精准当日指数贡献度，"
                "不得跨指数混合"
            ),
            "indices": cn_indices,
        }
        index_weights_pool.shutdown(wait=False, cancel_futures=True)
    finally:
        # Ensure pools are not left waiting on slow requests if an unexpected
        # exception occurs.
        for pool in (
            "history_pool",
            "futures_pool",
            "aux_pool",
            "index_weights_pool",
        ):
            obj = locals().get(pool)
            if obj is not None:
                try:
                    obj.shutdown(wait=False, cancel_futures=True)
                except Exception:  # noqa: BLE001
                    pass

    finished_mono = time.monotonic()
    completed_logical = now_utc + timedelta(seconds=max(0.0, finished_mono - base_mono))
    return CollectionBundle(
        observations=observations,
        histories=histories,
        quotes=quotes,
        futures=futures_out,
        cftc=cftc_summaries,
        news=news,
        macro=macro,
        source_status=source_status,
        constituents=constituents,
        fetch_meta={
            "mode": "live",
            "fetched_at_utc": now_utc.isoformat(),
            "started_at_utc": now_utc.isoformat(),
            "completed_at_utc": completed_logical.isoformat(),
            "elapsed_seconds": max(0.0, finished_mono - base_mono),
            "planned_snapshot_time_utc": target_snapshot.isoformat(),
            "freeze_deadline_utc": freeze_cutoff.isoformat(),
            "deadline_utc": deadline_logical.isoformat(),
            "snapshot": {
                "target_snapshot_utc": target_snapshot.isoformat(),
                "started_at_utc": now_utc.isoformat(),
                "completed_at_utc": completed_logical.isoformat(),
                "deadline_utc": freeze_cutoff.isoformat(),
                "elapsed_seconds": max(0.0, finished_mono - base_mono),
                "timed_out": False,
                "instruments": {},
            },
            "futures_as_of_date": futures_as_of.isoformat(),
            "futures": futures_meta,
            "cftc": cftc_meta,
            "news": news_meta,
            "macro": macro_meta,
            "aux": {
                "cftc": cftc_meta,
                "news": news_meta,
                "macro": macro_meta,
            },
            "use_yfinance": use_yfinance,
        },
    )
