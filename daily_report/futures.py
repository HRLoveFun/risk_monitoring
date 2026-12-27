"""Futures contract handling: settlement/close preference, roll-ratio
continuous series, M1-M2 / M2-M3 spreads, dominant contract and matched
spot-M1 basis.

Unknown contract months are kept as reference only and never enter the
continuous series, spreads, dominant contract or precise returns.
"""

from __future__ import annotations

import math
import re
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from typing import Any

from daily_report.calendar import is_trading_day, previous_trading_day, to_beijing
from daily_report.models import PriceType

MONTH_CODES = {
    "F": 1, "G": 2, "H": 3, "J": 4, "K": 5, "M": 6,
    "N": 7, "Q": 8, "U": 9, "V": 10, "X": 11, "Z": 12,
}
CODE_TO_MONTH = {v: k for k, v in MONTH_CODES.items()}

_DELIVERY_NOTICE_KEYS = {
    "first_notice_date",
    "first_notice_day",
    "notice_date",
    "notice_day",
    "delivery_date",
    "delivery_day",
    "first_delivery_date",
    "last_trade_date",
    "last_trading_day",
    "expiry_date",
    "expiration_date",
}


@dataclass
class FuturesContract:
    family: str
    root: str
    exchange: str
    contract_month: str | None  # YYYY-MM
    trade_date: date
    settlement: float | None = None
    close: float | None = None
    volume: float | None = None
    open_interest: float | None = None
    source: str = ""
    price_type: str = ""
    observation_date: date | None = None
    unknown_month: bool = False
    meta: dict[str, Any] = field(default_factory=dict)

    @property
    def price(self) -> float | None:
        # Same contract/month/type: settlement takes priority over close.
        if self.settlement is not None:
            return self.settlement
        if self.close is not None:
            return self.close
        return None

    @property
    def effective_price_type(self) -> str:
        if self.settlement is not None:
            return "futures_settlement"
        if self.close is not None:
            return "futures_close"
        return self.price_type or "unknown"

    @property
    def effective_date(self) -> date:
        return self.observation_date or self.trade_date

    def to_dict(self) -> dict[str, Any]:
        return {
            "family": self.family,
            "root": self.root,
            "exchange": self.exchange,
            "contract_month": self.contract_month,
            "trade_date": self.trade_date.isoformat(),
            "settlement": self.settlement,
            "close": self.close,
            "volume": self.volume,
            "open_interest": self.open_interest,
            "source": self.source,
            "price_type": self.effective_price_type,
            "observation_date": self.observation_date.isoformat() if self.observation_date else None,
            "unknown_month": self.unknown_month,
            "meta": self.meta,
        }


def parse_contract_month(symbol: str) -> tuple[str | None, bool]:
    """Parse contract month from symbols like ``CLZ26``, ``2026-12``.

    Returns (YYYY-MM or None, unknown_month flag).  A single-digit year is
    ambiguous (``CLZ6`` could be 2006/2016/2026), so it is unknown rather than
    silently assigned to 2006.  A symbol with no explicit month (e.g. ``CL=F``)
    is also unknown/reference-only.
    """
    s = (symbol or "").strip().upper()
    if not s:
        return None, True
    m = re.search(r"(20\d{2})[-/]?(\d{2})(?:[-/]?(\d{2}))?", s)
    if m:
        year, month = int(m.group(1)), int(m.group(2))
        if 1 <= month <= 12:
            return f"{year:04d}-{month:02d}", False
    # Standard futures code: root letters + month code + 2 digit year (+ suffix)
    m = re.search(r"([FGHJKMNQUVXZ])(\d{1,2})(?:\.[A-Z]+)?$", s)
    if m:
        month = MONTH_CODES[m.group(1)]
        year_digits = m.group(2)
        if len(year_digits) < 2:
            return None, True
        year_part = int(year_digits)
        year = 2000 + year_part if year_part < 100 else 1900 + year_part
        return f"{year:04d}-{month:02d}", False
    return None, True


def _month_to_int(contract_month: str) -> int:
    year, month = contract_month.split("-")
    return int(year) * 12 + int(month)


def _effective_date(c: FuturesContract) -> date:
    return c.observation_date or c.trade_date


def _positive(value: Any) -> float | None:
    if value is None:
        return None
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    if not math.isfinite(number) or number <= 0:
        return None
    return number


def _raw_price(c: FuturesContract | None, price_type: str) -> float | None:
    if c is None:
        return None
    if price_type == "futures_settlement":
        return None if c.settlement is None else float(c.settlement)
    if price_type == "futures_close":
        return None if c.close is None else float(c.close)
    return None


def _meta_date(c: FuturesContract, keys: set[str]) -> date | None:
    for key, value in (c.meta or {}).items():
        if str(key).strip().lower() not in keys or value is None or value == "":
            continue
        if isinstance(value, datetime):
            return value.date()
        if isinstance(value, date):
            return value
        try:
            return date.fromisoformat(str(value)[:10])
        except ValueError:
            continue
    return None


def _contract_event_date(c: FuturesContract) -> date | None:
    return _meta_date(c, _DELIVERY_NOTICE_KEYS)


def _contract_expired(c: FuturesContract, as_of: date) -> bool:
    if c.unknown_month or not c.contract_month:
        return True
    cutoff = as_of.year * 12 + as_of.month
    if _month_to_int(c.contract_month) < cutoff:
        return True
    event_date = _contract_event_date(c)
    return event_date is not None and as_of > event_date


def _product_key(c: FuturesContract) -> tuple[str, str, str]:
    return (
        (c.family or "").strip().upper(),
        (c.root or "").strip().upper(),
        (c.exchange or "").strip().upper(),
    )


def _same_observation(a: FuturesContract, b: FuturesContract) -> bool:
    return (
        _product_key(a) == _product_key(b)
        and _effective_date(a) == _effective_date(b)
        and a.effective_price_type == b.effective_price_type
    )


def select_contracts(
    contracts: list[FuturesContract], as_of: date | None = None
) -> dict[str, FuturesContract]:
    """Select one price per contract month, preferring settlement over close.

    Future or expired observations are excluded.  If the same month has both a
    settlement and a close on the same date, settlement wins.  If there are two
    dates (e.g. stat date and trade date), the latest valid date <= as_of wins.
    """
    candidates: list[FuturesContract] = []
    for c in contracts:
        if c.price is None or c.unknown_month or not c.contract_month:
            continue
        if as_of is not None:
            if c.trade_date > as_of:
                continue
            if c.observation_date is not None and c.observation_date > as_of:
                continue
            if _effective_date(c) > as_of or _contract_expired(c, as_of):
                continue
        candidates.append(c)
    grouped: dict[str, list[FuturesContract]] = {}
    for c in candidates:
        grouped.setdefault(c.contract_month, []).append(c)
    selected: dict[str, FuturesContract] = {}
    for month, rows in grouped.items():
        rows.sort(
            key=lambda c: (
                _effective_date(c),
                1 if c.settlement is not None else 0,
                c.trade_date,
            )
        )
        selected[month] = rows[-1]
    return selected


def _ordered_active(selected: dict[str, FuturesContract], as_of: date) -> list[FuturesContract]:
    cutoff = as_of.year * 12 + as_of.month
    rows: list[tuple[int, FuturesContract]] = []
    for month, c in selected.items():
        if c.unknown_month or not c.contract_month or c.price is None:
            continue
        month_int = _month_to_int(c.contract_month or month)
        if month_int < cutoff or _contract_expired(c, as_of):
            continue
        if _positive(c.price) is None:
            continue
        rows.append((month_int, c))
    rows.sort(key=lambda item: item[0])
    return [c for _, c in rows]


def select_term_structure(
    selected: dict[str, FuturesContract], as_of: date
) -> dict[str, Any]:
    """Return M1/M2/M3 from the same product, date and price type only.

    Expired contract months are never restored.  If the next contract month is
    from another product/date/price type (settlement vs close), it is not
    spliced into the term structure.
    """
    active = _ordered_active(selected, as_of)
    if not active:
        return {"m1": None, "m2": None, "m3": None, "excluded": []}
    m1 = active[0]
    consistent: list[FuturesContract] = [m1]
    excluded: list[dict[str, Any]] = []
    for c in active[1:]:
        if not _same_observation(c, m1):
            excluded.append(
                {
                    "contract_month": c.contract_month,
                    "reason": "不同日期/价格类型/品种的跨期不可拼接",
                }
            )
            break
        if len(consistent) >= 3:
            break
        consistent.append(c)
    return {
        "m1": consistent[0] if len(consistent) > 0 else None,
        "m2": consistent[1] if len(consistent) > 1 else None,
        "m3": consistent[2] if len(consistent) > 2 else None,
        "excluded": excluded,
    }


def select_active_months(
    selected: dict[str, FuturesContract], as_of: date
) -> tuple[FuturesContract | None, FuturesContract | None, FuturesContract | None]:
    """M1/M2/M3 as nearest non-expired, same-day/type/product contract months."""
    terms = select_term_structure(selected, as_of)
    return terms["m1"], terms["m2"], terms["m3"]


@dataclass
class _SeriesPoint:
    date: date
    contract_month: str
    settlement: float | None
    close: float | None
    price_type: str
    factor: float = 1.0

    def raw_for(self, price_type: str) -> float | None:
        if price_type == "futures_settlement":
            return self.settlement
        if price_type == "futures_close":
            return self.close
        return None

    @property
    def value(self) -> float:
        raw = self.raw_for(self.price_type)
        return float(raw or 0.0) * self.factor


def _has_missing_trading_day(previous: date, current: date) -> bool:
    cursor = previous + timedelta(days=1)
    while cursor < current:
        if is_trading_day("US", cursor):
            return True
        cursor += timedelta(days=1)
    return False


def _segment_can_use(points: list[_SeriesPoint], start: int, price_type: str) -> bool:
    for point in points[start:]:
        raw = point.raw_for(price_type)
        if raw is None or raw <= 0:
            return False
    return True


def _choose_initial_type(c: FuturesContract) -> str | None:
    if _positive(c.settlement) is not None:
        return "futures_settlement"
    if _positive(c.close) is not None:
        return "futures_close"
    return None


def _make_point(c: FuturesContract, price_type: str) -> _SeriesPoint:
    return _SeriesPoint(
        date=_effective_date(c),
        contract_month=c.contract_month or "",
        settlement=_positive(c.settlement),
        close=_positive(c.close),
        price_type=price_type,
    )


def _roll_transition(
    prev_m1: FuturesContract,
    overlap: FuturesContract | None,
    current_m1: FuturesContract,
) -> tuple[str | None, float | None, float | None, str | None]:
    """Pick same-type overlap prices for a roll.

    Returns (price_type, old_overlap_price, new_overlap_price, break_reason).
    """
    if overlap is None or overlap.unknown_month or not overlap.contract_month:
        return None, None, None, "missing_overlap"
    if (
        _product_key(overlap) != _product_key(prev_m1)
        or _product_key(prev_m1) != _product_key(current_m1)
    ):
        return None, None, None, "product_mismatch"
    if _effective_date(overlap) != _effective_date(prev_m1):
        return None, None, None, "missing_overlap"

    present_by_type: dict[str, tuple[float, float, float]] = {}
    non_positive = False
    for ptype in ("futures_settlement", "futures_close"):
        old_price = _raw_price(prev_m1, ptype)
        new_price = _raw_price(overlap, ptype)
        cur_price = _raw_price(current_m1, ptype)
        if old_price is None or new_price is None or cur_price is None:
            continue
        if old_price <= 0 or new_price <= 0 or cur_price <= 0:
            non_positive = True
            continue
        present_by_type[ptype] = (old_price, new_price, cur_price)

    for ptype in ("futures_settlement", "futures_close"):
        if ptype in present_by_type:
            old_price, new_price, _ = present_by_type[ptype]
            return ptype, old_price, new_price, None
    if non_positive:
        return None, None, None, "non_positive_price"
    return None, None, None, "price_type_mismatch"


def build_continuous_series(
    contracts_by_date: dict[date, list[FuturesContract]],
    *,
    as_of: date | None = None,
    family: str | None = None,
) -> dict[str, Any]:
    """Ratio-adjusted continuous near-month series.

    At each roll, the ratio uses the previous day's overlapping same-type
    new/old contract prices, and is applied to the current segment's history
    (toward-history ratio adjustment).  Missing overlap, non-positive prices,
    date gaps and settlement/close mixing create an explicit break; no ratio
    or return is ever computed across a break.  If both days have closes, a
    same-type close fallback is allowed and noted.
    """
    dates = sorted(d for d in contracts_by_date if as_of is None or d <= as_of)
    points: list[_SeriesPoint] = []
    roll_events: list[dict[str, Any]] = []
    breaks: list[dict[str, Any]] = []
    fallback_events: list[dict[str, Any]] = []
    prev_date: date | None = None
    prev_m1: FuturesContract | None = None
    prev_selected: dict[str, FuturesContract] = {}
    segment_start = 0
    segment_type: str | None = None

    for d in dates:
        rows = contracts_by_date[d]
        if family is not None:
            rows = [
                c for c in rows
                if not (c.family or "").strip() or (c.family or "").strip().lower() == family.lower()
            ]
        selected = select_contracts(rows, as_of=d)
        m1, _, _ = select_active_months(selected, d)
        if m1 is None or m1.price is None or _positive(m1.price) is None:
            continue
        initial_type = _choose_initial_type(m1)
        if initial_type is None:
            continue

        if prev_m1 is None:
            points.append(_make_point(m1, initial_type))
            prev_date, prev_m1, prev_selected = d, m1, selected
            segment_start = 0
            segment_type = initial_type
            continue

        break_reason: str | None = None
        if _product_key(m1) != _product_key(prev_m1):
            break_reason = "product_mismatch"
        elif _has_missing_trading_day(prev_date or _effective_date(prev_m1), d):
            break_reason = "date_gap"

        new_point_type: str | None = None
        if break_reason is None:
            if m1.contract_month == prev_m1.contract_month:
                if segment_type == "futures_settlement":
                    if _positive(m1.settlement) is not None:
                        new_point_type = "futures_settlement"
                    elif (
                        _positive(m1.close) is not None
                        and _segment_can_use(points, segment_start, "futures_close")
                    ):
                        for point in points[segment_start:]:
                            point.price_type = "futures_close"
                        segment_type = "futures_close"
                        new_point_type = "futures_close"
                        fallback_events.append(
                            {
                                "date": d.isoformat(),
                                "from_type": "futures_settlement",
                                "to_type": "futures_close",
                                "reason": "两日均有合法收盘价，按收盘价同类型回退并向历史比例调整",
                            }
                        )
                    else:
                        break_reason = "price_type_mismatch"
                else:
                    if _positive(m1.close) is not None:
                        new_point_type = "futures_close"
                    else:
                        break_reason = "price_type_mismatch"
            else:
                overlap = prev_selected.get(m1.contract_month)
                ptype, old_price, new_price, roll_reason = _roll_transition(
                    prev_m1, overlap, m1
                )
                if roll_reason is not None or ptype is None or old_price is None or new_price is None:
                    break_reason = roll_reason
                elif segment_type is not None and ptype != segment_type:
                    if not _segment_can_use(points, segment_start, ptype):
                        break_reason = "price_type_mismatch"
                    else:
                        for point in points[segment_start:]:
                            point.price_type = ptype
                        segment_type = ptype
                        fallback_events.append(
                            {
                                "date": d.isoformat(),
                                "from_type": "futures_settlement",
                                "to_type": ptype,
                                "reason": "两日均有合法收盘价，按收盘价同类型回退并向历史比例调整",
                            }
                        )
                if break_reason is None:
                    ratio = new_price / old_price
                    for point in points[segment_start:]:
                        point.factor *= ratio
                    new_point_type = ptype
                    roll_events.append(
                        {
                            "date": d.isoformat(),
                            "from_month": prev_m1.contract_month,
                            "to_month": m1.contract_month,
                            "ratio": ratio,
                            "old_price": old_price,
                            "new_price": new_price,
                            "current_price": _positive(_raw_price(m1, ptype)),
                            "price_type": ptype,
                            "overlap_date": (prev_date or _effective_date(prev_m1)).isoformat(),
                            "adjustment_direction": "toward_history",
                            "fallback": ptype == "futures_close",
                            "note": (
                                "使用换月前一日重叠收盘价同类型回退，按新/旧比例向历史比例调整"
                                if ptype == "futures_close"
                                else "使用换月前一日重叠同类型新/旧价比例向历史比例调整"
                            ),
                        }
                    )

        if break_reason is not None:
            breaks.append(
                {
                    "date": d.isoformat(),
                    "prev_date": (prev_date or _effective_date(prev_m1)).isoformat(),
                    "from_month": prev_m1.contract_month,
                    "to_month": m1.contract_month,
                    "reason": break_reason,
                    "message": _break_message(break_reason),
                }
            )
            segment_start = len(points)
            segment_type = initial_type
            new_point_type = initial_type

        points.append(_make_point(m1, new_point_type or initial_type))
        prev_date, prev_m1, prev_selected = d, m1, selected

    adjusted = [(point.date, point.value) for point in points]
    latest_change_pct: float | None = None
    if len(points) - segment_start >= 2:
        prev_val = points[-2].value
        last_val = points[-1].value
        if prev_val:
            latest_change_pct = (last_val / prev_val - 1.0) * 100.0

    return {
        "available": bool(adjusted),
        "series": adjusted,
        "roll_events": roll_events,
        "breaks": breaks,
        "breakpoints": breaks,
        "break_count": len(breaks),
        "fallback_events": fallback_events,
        "latest_date": points[-1].date.isoformat() if points else None,
        "latest_change_pct": latest_change_pct,
        "latest_change_available": latest_change_pct is not None,
        "adjustment_direction": "toward_history",
        "method": (
            "换月比例连续(向历史比例调整/后复权: 使用换月前一日同类型重叠新/旧合约价格比例"
            "调整当前段历史，最新值为实际近月；缺重叠/非正/日期缺口/结算收盘混用时标出断点，"
            "不跨断调整或生成回报；两日均有收盘时可同类型回退并注明向历史比例调整)"
        ),
    }


def _break_message(reason: str) -> str:
    messages = {
        "missing_overlap": "换月前一日缺少同月新合约重叠报价，标记断点",
        "non_positive_price": "换月重叠或当前价格非正，标记断点",
        "date_gap": "存在缺失交易日，标记断点",
        "price_type_mismatch": "结算价与收盘价混用或不完整，标记断点",
        "product_mismatch": "跨品种/交易所数据不可拼接，标记断点",
    }
    return messages.get(reason, "连续性不可验证，标记断点")


def _parse_date_value(value: Any) -> date | None:
    if value is None or value == "":
        return None
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    try:
        return date.fromisoformat(str(value)[:10])
    except ValueError:
        return None


def _parse_datetime_value(value: Any) -> datetime | None:
    if value is None or value == "":
        return None
    if isinstance(value, datetime):
        return value
    try:
        text = str(value)
        if text.endswith("Z"):
            text = text[:-1] + "+00:00"
        return datetime.fromisoformat(text)
    except ValueError:
        return None


def _safe_roll_date(c: FuturesContract) -> date | None:
    event_date = _contract_event_date(c)
    if event_date is None:
        return None
    safe = event_date
    for _ in range(2):
        safe = previous_trading_day("US", safe)
    return safe


def _day_incomplete(c: FuturesContract) -> bool:
    meta = {str(k).strip().lower(): v for k, v in (c.meta or {}).items()}
    for key in ("complete", "is_complete", "session_complete", "full_day"):
        if key in meta and not bool(meta[key]):
            return True
    for key in ("partial", "incomplete"):
        if bool(meta.get(key)):
            return True
    status = str(meta.get("status", "")).lower()
    return status in ("partial", "incomplete", "preliminary")


def _valid_volume(value: Any) -> float | None:
    if value is None:
        return None
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    if not math.isfinite(number) or number < 0:
        return None
    return number


def build_dominant_series(
    contracts_by_date: dict[date, list[FuturesContract]],
    as_of: date,
    *,
    family: str | None = None,
) -> dict[str, Any]:
    """Build the dominant (main) contract series separately from near M1.

    Dominant switches forward on the next trading day after two complete days
    where the next contract month's volume exceeds the current dominant's
    volume.  If a contract has delivery/notice dates in ``meta``, it rolls two
    trading days before the earliest such date; no dates are fabricated when
    metadata is absent.
    """
    dates = sorted(d for d in contracts_by_date if d <= as_of)
    current: FuturesContract | None = None
    pending_candidate: str | None = None
    pending_dates: list[date] = []
    scheduled_month: str | None = None
    scheduled_after: date | None = None
    scheduled_dates: list[date] = []
    roll_events: list[dict[str, Any]] = []

    for d in dates:
        rows = contracts_by_date[d]
        if family is not None:
            rows = [c for c in rows if (c.family or "").strip().lower() == family.lower()]
        selected = select_contracts(rows, as_of=d)
        active = _ordered_active(selected, d)
        if not active:
            continue
        anchor = active[0]
        active = [c for c in active if _same_observation(c, anchor)]
        if not active:
            continue

        if scheduled_month is not None and scheduled_after is not None and d > scheduled_after:
            target = next((c for c in active if c.contract_month == scheduled_month), None)
            if target is None:
                later = [
                    c
                    for c in active
                    if current is not None
                    and c.contract_month is not None
                    and _month_to_int(c.contract_month) > _month_to_int(current.contract_month or "")
                ]
                target = later[0] if later else None
            if target is not None:
                old_month = current.contract_month if current is not None else None
                current = target
                roll_events.append(
                    {
                        "date": d.isoformat(),
                        "from_month": old_month,
                        "to_month": target.contract_month,
                        "reason": "volume_two_complete_days",
                        "confirmed_dates": [x.isoformat() for x in scheduled_dates],
                    }
                )
            scheduled_month = None
            scheduled_after = None
            scheduled_dates = []
            pending_candidate = None
            pending_dates = []

        if current is None:
            current = active[0]
        else:
            cutoff = d.year * 12 + d.month
            current_expired = (
                current.contract_month is None
                or _month_to_int(current.contract_month) < cutoff
                or _contract_expired(current, d)
            )
            if current_expired:
                later = [
                    c
                    for c in active
                    if current.contract_month is None
                    or (c.contract_month is not None and _month_to_int(c.contract_month) > _month_to_int(current.contract_month))
                ]
                if later:
                    old_month = current.contract_month
                    current = later[0]
                    roll_events.append(
                        {
                            "date": d.isoformat(),
                            "from_month": old_month,
                            "to_month": current.contract_month,
                            "reason": "expired_contract",
                        }
                    )

        current_today = next(
            (c for c in active if current is not None and c.contract_month == current.contract_month),
            None,
        )
        if current is not None:
            meta_contract = current_today or current
            event_date = _contract_event_date(meta_contract)
            safe_date = _safe_roll_date(meta_contract)
            if event_date is not None and safe_date is not None and d >= safe_date:
                later = [
                    c
                    for c in active
                    if current.contract_month is None
                    or (c.contract_month is not None and _month_to_int(c.contract_month) > _month_to_int(current.contract_month))
                ]
                if later:
                    old_month = current.contract_month
                    current = later[0]
                    current_today = later[0]
                    roll_events.append(
                        {
                            "date": d.isoformat(),
                            "from_month": old_month,
                            "to_month": current.contract_month,
                            "reason": "delivery_notice_safety",
                            "event_date": event_date.isoformat(),
                            "safe_roll_date": safe_date.isoformat(),
                        }
                    )
                    pending_candidate = None
                    pending_dates = []

        if current is None or current.contract_month is None or current_today is None:
            continue
        later = [
            c
            for c in active
            if c.contract_month is not None
            and _month_to_int(c.contract_month) > _month_to_int(current.contract_month)
        ]
        candidate = later[0] if later else None
        current_vol = _valid_volume(current_today.volume)
        candidate_vol = _valid_volume(candidate.volume) if candidate is not None else None
        day_complete = (
            not _day_incomplete(current_today)
            and candidate is not None
            and not _day_incomplete(candidate)
            and current_vol is not None
            and candidate_vol is not None
        )
        if not day_complete or candidate is None or current_vol is None or candidate_vol is None:
            pending_candidate = None
            pending_dates = []
            continue
        if candidate_vol > current_vol:
            if pending_candidate == candidate.contract_month and pending_dates:
                pending_dates.append(d)
            else:
                pending_candidate = candidate.contract_month
                pending_dates = [d]
            if len(pending_dates) >= 2:
                scheduled_month = candidate.contract_month
                scheduled_after = d
                scheduled_dates = list(pending_dates[-2:])
                pending_candidate = None
                pending_dates = []
        else:
            pending_candidate = None
            pending_dates = []

    if current is not None and (
        current.contract_month is None or _contract_expired(current, as_of)
    ):
        current = None
    return {
        "available": current is not None,
        "contract": current,
        "contract_month": current.contract_month if current is not None else None,
        "roll_events": roll_events,
        "notes": (
            "主力与近月M1分开；后月成交量连续两个完整日超过当前主力后下一交易日向后切换；"
            "若合约元数据提供交割/通知日，则提前2个交易日安全换月，不臆造日期"
        ),
    }


def select_dominant_contract(
    contracts_by_date: dict[date, list[FuturesContract]],
    as_of: date,
    *,
    family: str | None = None,
) -> FuturesContract | None:
    return build_dominant_series(contracts_by_date, as_of, family=family)["contract"]


def _basis_result(
    family: str,
    m1: FuturesContract | None,
    latest_date: date,
    *,
    spot_value: float | None,
    spot_name: str | None,
    spot_trade_date: date | str | None,
    spot_unit: str | None,
    spot_currency: str | None,
    spot_price_type: str | None,
    spot_source: str | None,
    spot_captured_at_utc: datetime | None,
    spot_is_snapshot: bool,
    spot_verified: bool | None,
    spot: dict[str, Any] | None,
) -> dict[str, Any]:
    from daily_report.instruments import FUTURES_FAMILIES, INSTRUMENTS

    data = dict(spot or {})
    value_in = spot_value if spot_value is not None else data.get("value", data.get("price"))
    name_in = spot_name if spot_name is not None else data.get("instrument_id", data.get("name"))
    trade_date_in = (
        spot_trade_date
        if spot_trade_date is not None
        else data.get("trade_date", data.get("local_trade_date"))
    )
    unit_in = spot_unit if spot_unit is not None else data.get("unit")
    ccy_in = spot_currency if spot_currency is not None else data.get("currency")
    ptype_in = spot_price_type if spot_price_type is not None else data.get("price_type")
    source_in = spot_source if spot_source is not None else data.get("source")
    captured_in = (
        spot_captured_at_utc
        if spot_captured_at_utc is not None
        else data.get("captured_at_utc", data.get("observation_time_utc"))
    )
    snapshot_in = spot_is_snapshot or bool(data.get("is_snapshot"))
    verified_in = spot_verified if spot_verified is not None else data.get("verified")

    def _result(status: str, reason: str, parsed_date: date | None = None) -> dict[str, Any]:
        return {
            "available": status == "ok",
            "status": status,
            "reason": reason,
            "spot_name": name_in,
            "spot_value": value_in,
            "spot_trade_date": parsed_date.isoformat() if parsed_date else (
                str(trade_date_in)[:10] if trade_date_in not in (None, "") else None
            ),
            "spot_unit": unit_in,
            "spot_currency": ccy_in,
            "spot_price_type": ptype_in,
            "spot_m1": None,
            "spot_m1_pct": None,
        }

    if value_in is None:
        return _result("not_provided", "未提供现货数据")
    spot_date = _parse_date_value(trade_date_in)
    if spot_date is None:
        return _result("missing_spot_date", "缺少现货交易日，无法确认与前一日基差匹配")

    config = FUTURES_FAMILIES.get(family)
    if config is None:
        return _result("no_verified_spot", "缺少该期货品种的现货配置", spot_date)
    spot_inst_id = str(config.get("spot_instrument", "") or "")
    if not spot_inst_id or spot_inst_id == family or "-=F" in spot_inst_id.upper():
        return _result("no_verified_spot", "未配置经核实的真实现货标的，不生成基差", spot_date)
    if not name_in or str(name_in).strip() != spot_inst_id:
        return _result("spot_not_verified", "现货标的未核实或与配置不匹配", spot_date)
    inst = INSTRUMENTS.get(spot_inst_id)
    if inst is None or inst.price_type != PriceType.SPOT:
        return _result("spot_not_verified", "现货标的不在注册表或不是现货类型", spot_date)
    if ptype_in is not None:
        if str(ptype_in).strip().lower() not in ("spot", "cash", "physical_spot", "physical"):
            return _result("spot_not_verified", "现货价格类型不匹配", spot_date)
    if verified_in is False:
        return _result("spot_not_verified", "现货未标记为已核实", spot_date)
    if snapshot_in:
        return _result("snapshot_forbidden", "禁止使用07:30快照作为前日基差", spot_date)
    source_text = str(source_in or "").lower()
    if "snapshot" in source_text or "07:30" in source_text or "07：30" in source_text:
        return _result("snapshot_forbidden", "禁止使用07:30快照作为前日基差", spot_date)
    captured_dt = _parse_datetime_value(captured_in)
    if captured_dt is not None:
        beijing_dt = to_beijing(captured_dt)
        if beijing_dt.hour == 7 and beijing_dt.minute == 30:
            return _result("snapshot_forbidden", "禁止使用07:30快照作为前日基差", spot_date)

    if m1 is None:
        return _result("no_futures_contract", "无有效近月合约，无法计算基差", spot_date)
    futures_date = _effective_date(m1)
    if spot_date > latest_date or spot_date > futures_date:
        return _result("future_spot", "现货日期晚于截止日或未来记录，不生成基差", spot_date)
    if spot_date != futures_date or futures_date != latest_date:
        return _result("spot_date_mismatch", "现货与期货时点日期不匹配，不生成基差", spot_date)

    expected_unit = str(config.get("unit", "") or "").strip()
    if not unit_in:
        return _result("missing_spot_unit", "缺少现货单位，不生成基差", spot_date)
    if str(unit_in).strip() != expected_unit:
        return _result("spot_unit_mismatch", "现货单位与期货合约单位不匹配，不生成基差", spot_date)
    if inst.unit and inst.unit.strip() != str(unit_in).strip():
        return _result("spot_unit_mismatch", "现货注册单位与提供单位不匹配，不生成基差", spot_date)

    expected_ccy = str(config.get("currency", "USD") or "USD").strip().upper()
    if not ccy_in:
        return _result("missing_spot_currency", "缺少现货币种，不生成基差", spot_date)
    if str(ccy_in).strip().upper() != expected_ccy:
        return _result("spot_currency_mismatch", "现货币种与期货合约币种不匹配，不生成基差", spot_date)
    if inst.currency and inst.currency.strip().upper() != expected_ccy:
        return _result("spot_currency_mismatch", "现货注册币种与期货合约币种不匹配，不生成基差", spot_date)

    spot_price = _positive(value_in)
    if spot_price is None:
        return _result("non_positive_spot", "现货价格非正或无效，不生成基差", spot_date)
    futures_price = _positive(m1.price)
    if futures_price is None:
        return _result("no_futures_contract", "近月期货价格无效，无法计算基差", spot_date)

    result = _result("ok", "")
    result["spot_m1"] = spot_price - futures_price
    result["spot_m1_pct"] = (spot_price / futures_price - 1.0) * 100.0
    return result


def compute_futures_summary(
    family: str,
    contracts_by_date: dict[date, list[FuturesContract]],
    as_of: date,
    *,
    spot_value: float | None = None,
    spot_name: str | None = None,
    spot_trade_date: date | str | None = None,
    spot_unit: str | None = None,
    spot_currency: str | None = None,
    spot_price_type: str | None = None,
    spot_source: str | None = None,
    spot_captured_at_utc: datetime | None = None,
    spot_is_snapshot: bool = False,
    spot_verified: bool | None = None,
    spot: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """M1-M2, M2-M3, dominant contract, continuous series and verified basis."""
    all_contracts: list[FuturesContract] = []
    for d, rows in contracts_by_date.items():
        if d > as_of:
            continue
        for c in rows:
            if c.trade_date > as_of:
                continue
            if c.observation_date is not None and c.observation_date > as_of:
                continue
            all_contracts.append(c)
    reference_only = [
        c.to_dict() for c in all_contracts if c.unknown_month or not c.contract_month
    ]
    if not contracts_by_date:
        return {
            "family": family,
            "available": False,
            "status": "not_available",
            "reason": "未获取到实际合约数据",
            "reference_only": reference_only,
            "as_of": as_of.isoformat(),
        }
    eligible_dates = [d for d in contracts_by_date if d <= as_of]
    latest_date = max(eligible_dates) if eligible_dates else None
    if latest_date is None:
        return {
            "family": family,
            "available": False,
            "status": "missing",
            "reason": "截止日前无合约数据",
            "reference_only": reference_only,
            "as_of": as_of.isoformat(),
        }
    latest_rows = [
        c for c in contracts_by_date[latest_date]
        if not (c.family or "").strip() or (c.family or "").strip().lower() == family.lower()
    ]
    selected = select_contracts(latest_rows, as_of=as_of)
    m1, m2, m3 = select_active_months(selected, as_of)
    continuous = build_continuous_series(contracts_by_date, as_of=as_of, family=family)
    dominant_info = build_dominant_series(contracts_by_date, as_of, family=family)
    dominant_contract = dominant_info.get("contract")
    basis = _basis_result(
        family,
        m1,
        latest_date,
        spot_value=spot_value,
        spot_name=spot_name,
        spot_trade_date=spot_trade_date,
        spot_unit=spot_unit,
        spot_currency=spot_currency,
        spot_price_type=spot_price_type,
        spot_source=spot_source,
        spot_captured_at_utc=spot_captured_at_utc,
        spot_is_snapshot=spot_is_snapshot,
        spot_verified=spot_verified,
        spot=spot,
    )

    def _price(c: FuturesContract | None) -> float | None:
        return float(c.price) if c is not None and c.price is not None and _positive(c.price) is not None else None

    p1, p2, p3 = _price(m1), _price(m2), _price(m3)
    m1_m2 = (p1 - p2) if p1 is not None and p2 is not None else None
    m1_m2_pct = ((p1 / p2) - 1.0) * 100.0 if p1 is not None and p2 not in (None, 0) else None
    m2_m3 = (p2 - p3) if p2 is not None and p3 is not None else None
    m2_m3_pct = ((p2 / p3) - 1.0) * 100.0 if p2 is not None and p3 not in (None, 0) else None

    if m1 is None:
        return {
            "family": family,
            "available": False,
            "status": "no_active_contract",
            "reason": "截止日无有效未过期合约",
            "trade_date": latest_date.isoformat(),
            "as_of": as_of.isoformat(),
            "contracts": [],
            "m1": None,
            "m2": None,
            "m3": None,
            "spreads": {
                "m1_m2": None,
                "m1_m2_pct": None,
                "m2_m3": None,
                "m2_m3_pct": None,
                "spot_m1": None,
                "spot_m1_pct": None,
                "spot_name": basis.get("spot_name"),
                "spot_value": basis.get("spot_value"),
                "spot_m1_status": basis.get("status"),
                "spot_m1_reason": basis.get("reason"),
            },
            "basis": {
                "available": False,
                "status": basis.get("status"),
                "reason": basis.get("reason"),
                "value": None,
                "pct": None,
            },
            "continuous": continuous,
            "dominant_contract": None,
            "dominant_month": None,
            "dominant_roll_events": dominant_info.get("roll_events", []),
            "term_structure": {
                "near_month": None,
                "dominant_month": None,
                "m1": None,
                "m2": None,
                "m3": None,
            },
            "reference_only": reference_only,
            "notes": (
                "未知月份仅作参考，不纳入连续序列与价差，不生成精确回报；"
                "已排除未来与过期记录；基差仅在现货核实且日期/单位/币种匹配时输出"
            ),
        }

    spreads = {
        "m1_m2": m1_m2,
        "m1_m2_pct": m1_m2_pct,
        "m2_m3": m2_m3,
        "m2_m3_pct": m2_m3_pct,
        "spot_m1": basis["spot_m1"],
        "spot_m1_pct": basis["spot_m1_pct"],
        "spot_name": basis.get("spot_name"),
        "spot_value": basis.get("spot_value"),
        "spot_m1_status": basis["status"],
        "spot_m1_reason": basis["reason"],
        "spot_trade_date": basis.get("spot_trade_date"),
        "spot_unit": basis.get("spot_unit"),
        "spot_currency": basis.get("spot_currency"),
        "spot_price_type": basis.get("spot_price_type"),
    }
    return {
        "family": family,
        "available": True,
        "status": "ok",
        "trade_date": latest_date.isoformat(),
        "as_of": as_of.isoformat(),
        "contracts": [c.to_dict() for c in (m1, m2, m3) if c is not None],
        "m1": m1.to_dict() if m1 else None,
        "m2": m2.to_dict() if m2 else None,
        "m3": m3.to_dict() if m3 else None,
        "spreads": spreads,
        "basis": {
            "available": basis["available"],
            "status": basis["status"],
            "reason": basis["reason"],
            "value": basis["spot_m1"],
            "pct": basis["spot_m1_pct"],
            "spot_trade_date": basis.get("spot_trade_date"),
            "unit": basis.get("spot_unit"),
            "currency": basis.get("spot_currency"),
        },
        "continuous": continuous,
        "dominant_contract": dominant_contract.to_dict() if dominant_contract else None,
        "dominant_month": dominant_contract.contract_month if dominant_contract else None,
        "dominant_roll_events": dominant_info.get("roll_events", []),
        "dominant_notes": dominant_info.get("notes"),
        "term_structure": {
            "near_month": m1.contract_month,
            "dominant_month": dominant_contract.contract_month if dominant_contract else None,
            "m1": m1.to_dict(),
            "m2": m2.to_dict() if m2 else None,
            "m3": m3.to_dict() if m3 else None,
        },
        "reference_only": reference_only,
        "notes": (
            "未知月份仅作参考，不纳入连续序列与价差，不生成精确回报；"
            "M1近月与主力分开；同月/同日/同类型/同品种才计算跨期；"
            "基差仅在核实真实现货且日期/单位/币种匹配时输出，07:30快照不用于前日基差"
        ),
    }
