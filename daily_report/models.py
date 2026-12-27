"""Domain data shapes for the daily report.

All times crossing module boundaries are timezone-aware UTC datetimes unless a
field explicitly says ``local_date`` / ``beijing``.  Values are never coerced
to zero when missing; ``None`` + status carries absence.
"""

from __future__ import annotations

from dataclasses import asdict, dataclass, field
from datetime import date, datetime
from enum import StrEnum
from typing import Any


class PriceType(StrEnum):
    INDEX_CLOSE = "index_close"
    ETF_CLOSE = "etf_close"
    STOCK_CLOSE = "stock_close"
    FUTURES_SETTLEMENT = "futures_settlement"
    FUTURES_CLOSE = "futures_close"
    SPOT = "spot"
    FX = "fx"
    YIELD_PCT = "yield_pct"
    CRYPTO = "crypto_spot"
    VOL_INDEX = "vol_index"
    POLICY_RATE = "policy_rate"
    MONEY_MARKET = "money_market"
    IRS = "irs"
    OIS = "ois"
    MACRO = "macro"
    REFERENCE = "reference"


class DataStatus(StrEnum):
    OK = "ok"
    STALE = "stale"
    HOLIDAY = "holiday"
    DELAYED = "delayed"
    CONFLICT = "conflict"
    MISSING = "missing"
    INSUFFICIENT_HISTORY = "insufficient_history"
    REFERENCE_ONLY = "reference_only"
    NOT_AVAILABLE = "not_available"
    NORMAL = "normal"
    DEGRADED = "degraded"
    PAUSED = "paused"


class AssetClass(StrEnum):
    EQUITY = "equity"
    RATES = "rates"
    FX = "fx"
    COMMODITY = "commodity"
    CRYPTO = "crypto"
    VOLATILITY = "volatility"
    MACRO = "macro"


class ReportStatus(StrEnum):
    NORMAL = "normal"
    DEGRADED = "degraded"
    PAUSED = "paused"


@dataclass(frozen=True)
class Instrument:
    id: str
    name_zh: str
    asset_class: AssetClass
    group: str
    market: str
    symbol: str
    price_type: PriceType
    unit: str
    calendar: str
    currency: str = ""
    fallback_symbols: tuple[str, ...] = ()
    source_priority: tuple[str, ...] = ("yahoo",)
    is_p0: bool = False
    is_core: bool = False
    sector: str = ""
    notes: str = ""
    # For computed series (spreads etc.) not directly fetched:
    computed: bool = False
    display_precision: int = 1

    def to_dict(self) -> dict[str, Any]:
        d = asdict(self)
        d["asset_class"] = str(self.asset_class)
        d["price_type"] = str(self.price_type)
        d["fallback_symbols"] = list(self.fallback_symbols)
        d["source_priority"] = list(self.source_priority)
        return d


@dataclass
class Observation:
    instrument_id: str
    trade_date: date | None
    value: float | None
    source: str
    price_type: PriceType
    unit: str
    status: DataStatus = DataStatus.OK
    fetched_at_utc: datetime | None = None
    observation_time_utc: datetime | None = None
    release_time_utc: datetime | None = None
    local_trade_date: date | None = None
    timezone: str = "UTC"
    meta: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "instrument_id": self.instrument_id,
            "trade_date": self.trade_date.isoformat() if self.trade_date else None,
            "value": self.value,
            "source": self.source,
            "price_type": str(self.price_type),
            "unit": self.unit,
            "status": str(self.status),
            "fetched_at_utc": _iso(self.fetched_at_utc),
            "observation_time_utc": _iso(self.observation_time_utc),
            "release_time_utc": _iso(self.release_time_utc),
            "local_trade_date": self.local_trade_date.isoformat() if self.local_trade_date else None,
            "timezone": self.timezone,
            "meta": self.meta,
        }

    @classmethod
    def from_dict(cls, d: dict[str, Any]) -> Observation:
        return cls(
            instrument_id=str(d["instrument_id"]),
            trade_date=_parse_date(d.get("trade_date")),
            value=None if d.get("value") is None else float(d["value"]),
            source=str(d.get("source", "")),
            price_type=PriceType(str(d.get("price_type", "reference"))),
            unit=str(d.get("unit", "")),
            status=DataStatus(str(d.get("status", "ok"))),
            fetched_at_utc=_parse_dt(d.get("fetched_at_utc")),
            observation_time_utc=_parse_dt(d.get("observation_time_utc")),
            release_time_utc=_parse_dt(d.get("release_time_utc")),
            local_trade_date=_parse_date(d.get("local_trade_date")),
            timezone=str(d.get("timezone", "UTC")),
            meta=dict(d.get("meta") or {}),
        )


@dataclass
class QuoteSnapshot:
    instrument_id: str
    captured_at_utc: datetime
    price: float | None
    change_24h_pct: float | None
    source: str
    status: DataStatus
    price_type: PriceType
    previous_price: float | None = None
    meta: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "instrument_id": self.instrument_id,
            "captured_at_utc": _iso(self.captured_at_utc),
            "price": self.price,
            "change_24h_pct": self.change_24h_pct,
            "source": self.source,
            "status": str(self.status),
            "price_type": str(self.price_type),
            "previous_price": self.previous_price,
            "meta": self.meta,
        }

    @classmethod
    def from_dict(cls, d: dict[str, Any]) -> QuoteSnapshot:
        return cls(
            instrument_id=str(d["instrument_id"]),
            captured_at_utc=_parse_dt(d["captured_at_utc"]) or datetime.min,
            price=None if d.get("price") is None else float(d["price"]),
            change_24h_pct=(
                None if d.get("change_24h_pct") is None else float(d["change_24h_pct"])
            ),
            source=str(d.get("source", "")),
            status=DataStatus(str(d.get("status", "missing"))),
            price_type=PriceType(str(d.get("price_type", "spot"))),
            previous_price=None if d.get("previous_price") is None else float(d["previous_price"]),
            meta=dict(d.get("meta") or {}),
        )


@dataclass
class DataQuality:
    expected_count: int
    fresh_count: int
    comparable_count: int
    coverage: float
    status: ReportStatus
    core_complete: bool
    systemic_wrong_date: bool
    issues: list[str] = field(default_factory=list)
    excluded_holidays: list[str] = field(default_factory=list)
    missing_instruments: list[str] = field(default_factory=list)
    stale_instruments: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        d = asdict(self)
        d["status"] = str(self.status)
        return d

    @classmethod
    def from_dict(cls, d: dict[str, Any]) -> DataQuality:
        return cls(
            expected_count=int(d.get("expected_count", 0)),
            fresh_count=int(d.get("fresh_count", 0)),
            comparable_count=int(d.get("comparable_count", 0)),
            coverage=float(d.get("coverage", 0.0)),
            status=ReportStatus(str(d.get("status", "paused"))),
            core_complete=bool(d.get("core_complete", False)),
            systemic_wrong_date=bool(d.get("systemic_wrong_date", False)),
            issues=list(d.get("issues") or []),
            excluded_holidays=list(d.get("excluded_holidays") or []),
            missing_instruments=list(d.get("missing_instruments") or []),
            stale_instruments=list(d.get("stale_instruments") or []),
        )


def _iso(dt: datetime | None) -> str | None:
    if dt is None:
        return None
    if dt.tzinfo is None:
        return dt.isoformat() + "+00:00"
    return dt.isoformat()


def _parse_date(value: Any) -> date | None:
    if value is None or value == "":
        return None
    if isinstance(value, date) and not isinstance(value, datetime):
        return value
    return date.fromisoformat(str(value)[:10])


def _parse_dt(value: Any) -> datetime | None:
    if value is None or value == "":
        return None
    if isinstance(value, datetime):
        return value
    s = str(value)
    if s.endswith("Z"):
        s = s[:-1] + "+00:00"
    return datetime.fromisoformat(s)
