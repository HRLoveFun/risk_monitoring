"""Data quality gate.

Rules (approved design):
* P0 instruments are expected to have a fresh observation for their latest
  completed local trading session and a comparable adjacent previous value.
* Missing instruments stay in the denominator; genuine holidays (confirmed by
  the real market calendar, not merely a HOLIDAY status) are excluded.
* coverage >= 90% AND core complete/normal -> normal.
* coverage >= 60% but not normal -> degraded.
* coverage < 60% OR systemic wrong-date (including a large share of old values)
  -> paused (alert only, keep last good report version).
"""

from __future__ import annotations

import math
from datetime import date, timedelta
from typing import Any, Iterable

from daily_report.calendar import (
    is_holiday,
    last_trading_day,
    previous_trading_day,
    to_beijing,
)
from daily_report.instruments import core_instruments, p0_instruments
from daily_report.models import (
    AssetClass,
    DataQuality,
    DataStatus,
    Instrument,
    Observation,
    PriceType,
    QuoteSnapshot,
    ReportStatus,
)


def _finite_number(value: Any) -> bool:
    if value is None or isinstance(value, bool):
        return False
    try:
        return math.isfinite(float(value))
    except (TypeError, ValueError):
        return False


def _is_crypto_instrument(instrument: Instrument) -> bool:
    return (
        instrument.asset_class == AssetClass.CRYPTO
        or instrument.price_type == PriceType.CRYPTO
        or instrument.id == "btc"
    )


def _is_fx_or_spot_instrument(instrument: Instrument) -> bool:
    return instrument.price_type in (PriceType.FX, PriceType.SPOT)


def _is_snapshot_instrument(instrument: Instrument) -> bool:
    return _is_crypto_instrument(instrument) or _is_fx_or_spot_instrument(instrument)


def _exchange_calendar(instrument: Instrument) -> str | None:
    """Real exchange calendar for non-snapshot instruments."""
    if _is_snapshot_instrument(instrument):
        return None
    cal = instrument.calendar
    if cal == "GLOBAL":
        # GLOBAL futures in the registry are CME/NYMEX/COMEX/CBOT contracts;
        # they follow the US exchange calendar, not a generic "last Friday".
        if instrument.price_type in (
            PriceType.FUTURES_CLOSE,
            PriceType.FUTURES_SETTLEMENT,
        ) or instrument.group == "commodity":
            return "US"
        # Unknown GLOBAL contracts are not silently treated as US/Friday.
        return None
    return cal


def expected_session_date(instrument: Instrument, report_date: date) -> date:
    """Latest completed local session as of 08:00 Beijing report time.

    * BTC/crypto trades through weekends: the 07:30 Beijing snapshot belongs
      to ``report_date`` itself.
    * FX and spot quotes use the actual 07:30 snapshot, not an exchange close:
      on a weekday the snapshot belongs to ``report_date``; on a weekend the
      latest snapshot session is the preceding trading weekday.
    * Exchange instruments use the real exchange calendar and roll back over
      local weekends/holidays before ``report_date``.
    """
    if _is_crypto_instrument(instrument):
        return report_date
    if _is_fx_or_spot_instrument(instrument):
        return last_trading_day("GLOBAL", report_date)
    cal = _exchange_calendar(instrument)
    if cal is None:
        # Unknown contract/calendar: fall back to the actual local calendar
        # day before the report, still rolling over weekends.
        return last_trading_day("GLOBAL", report_date - timedelta(days=1))
    anchor = report_date - timedelta(days=1)
    return last_trading_day(cal, anchor)


def _previous_expected_session(instrument: Instrument, expected: date) -> date:
    if _is_crypto_instrument(instrument):
        return expected - timedelta(days=1)
    if _is_fx_or_spot_instrument(instrument):
        return previous_trading_day("GLOBAL", expected)
    cal = _exchange_calendar(instrument)
    if cal is None:
        return previous_trading_day("GLOBAL", expected)
    return previous_trading_day(cal, expected)


def _obs_timestamp(obs: Observation):
    return obs.observation_time_utc or obs.fetched_at_utc


def _snapshot_freshness(
    instrument: Instrument,
    obs: Observation,
    expected: date,
    report_date: date,
) -> tuple[bool, date | None]:
    """Return (is_fresh_date, effective_date) for FX/spot/BTC snapshots."""
    obs_date = obs.local_trade_date or obs.trade_date
    ts = _obs_timestamp(obs)
    if _is_crypto_instrument(instrument):
        if ts is not None:
            bj_date = to_beijing(ts).date()
            if bj_date == report_date:
                return True, report_date
            return False, obs_date or bj_date
        return obs_date == report_date, obs_date

    # FX / spot: actual snapshot time is authoritative, not an exchange close.
    if ts is not None:
        bj_date = to_beijing(ts).date()
        if bj_date != report_date:
            return False, obs_date or bj_date
        if obs_date is None:
            return True, expected
        # Local/UTC trade dates may be one day behind the Beijing snapshot date.
        if abs((obs_date - expected).days) <= 1:
            return True, expected
        return False, obs_date
    return obs_date == expected, obs_date


def _weekday_market_holiday(cal: str, day: date) -> bool:
    """True only for a weekday exchange holiday (weekends are normal closures)."""
    return day.weekday() < 5 and is_holiday(cal, day)


def _is_genuine_holiday(
    instrument: Instrument,
    obs: Observation | None,
    anchor_day: date,
    report_date: date,
) -> bool:
    """Validate a missing/HOLIDAY marker against the real exchange calendar."""
    cal = _exchange_calendar(instrument)
    if cal is None:
        # BTC/FX/spot and unknown GLOBAL contracts have no exchange HOLIDAY.
        return False
    if _is_snapshot_instrument(instrument):
        return False
    if obs is None:
        return _weekday_market_holiday(cal, anchor_day)
    if obs.status != DataStatus.HOLIDAY:
        return False
    claimed = obs.local_trade_date or obs.trade_date
    if claimed is None:
        return _weekday_market_holiday(cal, anchor_day)
    return _weekday_market_holiday(cal, claimed)


def _select_p0_instruments(
    instruments: Iterable[Instrument] | None,
    p0_ids: set[str] | None,
) -> list[Instrument]:
    preset = p0_instruments()
    if instruments is None:
        base_list = preset
    else:
        base_list = list(instruments)
    selected: list[Instrument] = []
    seen: set[str] = set()
    allowed = set(p0_ids) if p0_ids is not None else None
    for inst in base_list:
        if inst.id in seen or inst.computed:
            continue
        if allowed is not None:
            if inst.id not in allowed:
                continue
        else:
            # When a full registry is supplied, score only instruments marked
            # as scheduled P0; never mix other assets into the denominator.
            if not inst.is_p0:
                continue
        seen.add(inst.id)
        selected.append(inst)
    return selected


def _snapshot_quote_comparable(
    instrument: Instrument,
    quote: QuoteSnapshot | None,
    report_date: date,
    obs: Observation | None,
) -> bool:
    """Use the report's exact snapshot 1D classification when quotes exist."""
    if quote is None:
        return False
    try:
        from daily_report.report import _quote_is_valid, _snapshot_metrics
    except Exception:  # noqa: BLE001 - no circular import at module load
        return False
    if not _quote_is_valid(quote, instrument, report_date):
        return False
    try:
        metrics = _snapshot_metrics(
            instrument, quote, report_date, histories=None, obs=obs
        )
    except Exception:  # noqa: BLE001 - defensive boundary
        return False
    p1 = ((metrics.get("periods") or {}).get("periods") or {}).get("1D") or {}
    return bool(p1.get("available")) and p1.get("status") == "ok"


def evaluate_quality(
    report_date: date,
    observations: dict[str, Observation],
    histories: dict[str, list[tuple[date, float]]],
    instruments: Iterable[Instrument] | None = None,
    *,
    p0_ids: set[str] | None = None,
    quotes: dict[str, QuoteSnapshot] | None = None,
) -> DataQuality:
    inst_list = list(instruments) if instruments is not None else p0_instruments()
    p0 = _select_p0_instruments(inst_list, p0_ids)
    core_ids = {i.id for i in core_instruments()}

    expected_count = 0
    fresh_count = 0
    comparable_count = 0
    missing: list[str] = []
    stale: list[str] = []
    excluded_holidays: list[str] = []
    issues: list[str] = []
    wrong_date_count = 0
    core_wrong_date = 0
    core_total = 0
    core_complete = True

    anchor_day = report_date - timedelta(days=1)

    for inst in p0:
        is_core = inst.id in core_ids
        obs = observations.get(inst.id)
        exp = expected_session_date(inst, report_date)

        # Holiday exclusion must be confirmed by the real calendar.  A missing
        # observation on a normal weekday remains in the denominator, and a
        # HOLIDAY status on a trading day is not trusted.
        if obs is None or obs.status == DataStatus.HOLIDAY:
            if _is_genuine_holiday(inst, obs, anchor_day, report_date):
                excluded_holidays.append(inst.id)
                continue

        core_total += 1
        expected_count += 1
        hist = histories.get(inst.id) or []
        prev_expected = _previous_expected_session(inst, exp)
        if quotes is not None and _is_snapshot_instrument(inst):
            # Report builds snapshot 1D from the quote's explicit previous
            # baseline, never from a merely matching archive date.
            prev_available = _snapshot_quote_comparable(
                inst, quotes.get(inst.id), report_date, obs
            )
        else:
            prev_available = any(
                d == prev_expected and _finite_number(v)
                for d, v in hist
            )

        if (
            obs is None
            or obs.value is None
            or not _finite_number(obs.value)
            or obs.status in (
                DataStatus.MISSING,
                DataStatus.NOT_AVAILABLE,
                DataStatus.HOLIDAY,
            )
        ):
            missing.append(inst.id)
            if is_core:
                core_complete = False
            continue

        raw_obs_date = obs.local_trade_date or obs.trade_date
        effective_date = raw_obs_date
        if _is_snapshot_instrument(inst):
            fresh_date, effective_date = _snapshot_freshness(
                inst, obs, exp, report_date
            )
            is_fresh = (
                fresh_date
                and obs.status == DataStatus.OK
                and obs.value is not None
            )
        else:
            is_fresh = (
                raw_obs_date == exp
                and obs.status == DataStatus.OK
                and obs.value is not None
            )

        if effective_date is not None and effective_date != exp:
            # Includes both future dates and large-scale stale/old values.
            wrong_date_count += 1
            if is_core:
                core_wrong_date += 1

        if not is_fresh:
            stale.append(inst.id)
            if is_core:
                core_complete = False
            continue

        fresh_count += 1
        if prev_available:
            comparable_count += 1
        else:
            stale.append(inst.id)
            if is_core:
                core_complete = False

    # Also check core instruments not present in the P0 list (should not happen,
    # but keeps the gate safe if P0 scope is overridden in tests).
    if p0_ids is not None:
        core_complete = core_complete and all(
            cid in {i.id for i in p0} for cid in core_ids
        )
        if not core_complete and not any("核心" in x for x in issues):
            issues.append("核心市场标的未完整纳入P0检查")

    coverage = (comparable_count / expected_count) if expected_count > 0 else 0.0
    systemic_wrong_date = expected_count > 0 and (
        wrong_date_count / expected_count >= 0.5
        or (core_total > 0 and core_wrong_date / core_total >= 0.5)
    )

    if expected_count == 0:
        status = ReportStatus.PAUSED
        issues.append("P0分母为0(全部缺失或全部误判休市)，暂停发布")
    elif systemic_wrong_date:
        status = ReportStatus.PAUSED
        issues.append(
            f"系统性错日: {wrong_date_count}/{expected_count} 个P0观测日期偏离应有交易日"
        )
    elif coverage < 0.60:
        status = ReportStatus.PAUSED
        issues.append(f"P0可比覆盖率 {coverage:.1%} < 60%，暂停发布并告警")
    elif coverage < 0.90 or not core_complete:
        status = ReportStatus.DEGRADED
        if coverage < 0.90:
            issues.append(f"P0可比覆盖率 {coverage:.1%} < 90%，降级发布")
        if not core_complete:
            issues.append("核心市场不完整或异常，降级发布并限制结论")
    else:
        status = ReportStatus.NORMAL

    if missing:
        issues.append(f"缺失P0 {len(missing)} 个(保留在分母)")
    if stale:
        issues.append(f"过期/不可比/错日P0 {len(stale)} 个")
    if excluded_holidays:
        issues.append(f"真实休市排除 {len(excluded_holidays)} 个")

    return DataQuality(
        expected_count=expected_count,
        fresh_count=fresh_count,
        comparable_count=comparable_count,
        coverage=coverage,
        status=status,
        core_complete=core_complete,
        systemic_wrong_date=systemic_wrong_date,
        issues=issues,
        excluded_holidays=excluded_holidays,
        missing_instruments=missing,
        stale_instruments=stale,
    )


def quality_summary(quality: DataQuality) -> dict[str, Any]:
    return {
        "status": str(quality.status),
        "coverage": quality.coverage,
        "expected": quality.expected_count,
        "fresh": quality.fresh_count,
        "comparable": quality.comparable_count,
        "core_complete": quality.core_complete,
        "systemic_wrong_date": quality.systemic_wrong_date,
        "missing": len(quality.missing_instruments),
        "stale": len(quality.stale_instruments),
        "holiday_excluded": len(quality.excluded_holidays),
    }
