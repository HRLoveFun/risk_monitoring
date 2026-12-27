"""StakTrakr 15-minute public JSON fallback for gold/silver spot snapshots.

The endpoint is a static public JSON per UTC 15-minute slot:
https://api.staktrakr.com/data/15min/YYYY/MM/DD/HHMM.json

Only positive spot prices with a real UTC timestamp inside the requested slot
tolerance (and not future/frozen) are accepted.  The previous GLOBAL trading
day's identical slot is used as the comparable baseline; when the target slot
is unpublished, the immediately previous 15-minute slot may be used with an
explicit deviation flag.  No futures/continuous proxy is ever substituted.
"""

from __future__ import annotations

import math
import threading
import time
from datetime import UTC, datetime, timedelta
from typing import Any, Callable

from daily_report.calendar import BEIJING, previous_trading_day, to_beijing
from daily_report.fetchers.http import HttpClient

STAKTRAKR_BASE = "https://api.staktrakr.com/data/15min"
SPOT_SYMBOL_METALS = {
    "XAUUSD=X": "Gold",
    "XAGUSD=X": "Silver",
    "GOLD_SPOT": "Gold",
    "SILVER_SPOT": "Silver",
}
SNAPSHOT_TOLERANCE_SECONDS = 60.0
SLOT_SECONDS = 15 * 60


def staktrakr_slot_url(slot_utc: datetime) -> str:
    dt = slot_utc.astimezone(UTC)
    return f"{STAKTRAKR_BASE}/{dt:%Y/%m/%d/%H%M}.json"


def spot_metal_for_symbol(symbol: str | None) -> str | None:
    return SPOT_SYMBOL_METALS.get((symbol or "").strip().upper())


def _as_utc(value: datetime) -> datetime:
    if value.tzinfo is None:
        return value.replace(tzinfo=UTC)
    return value.astimezone(UTC)


def _floor_15m(value: datetime) -> datetime:
    dt = value.astimezone(UTC)
    return dt.replace(minute=(dt.minute // 15) * 15, second=0, microsecond=0)


def _parse_utc_timestamp(value: Any) -> datetime | None:
    if isinstance(value, datetime):
        return _as_utc(value)
    if not isinstance(value, str):
        return None
    text = value.strip()
    if not text:
        return None
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    for fmt in (None, "%Y-%m-%d %H:%M:%S"):
        try:
            if fmt is None:
                dt = datetime.fromisoformat(text)
            else:
                dt = datetime.strptime(text, fmt).replace(tzinfo=UTC)
            return _as_utc(dt)
        except ValueError:
            continue
    return None


def parse_staktrakr_slot(
    payload: Any,
    metal: str,
    slot_utc: datetime,
    *,
    visible_cutoff: datetime | None = None,
    tolerance_seconds: float = SNAPSHOT_TOLERANCE_SECONDS,
) -> tuple[dict[str, Any] | None, str]:
    """Return (entry, reason).  Only exact UTC slot timestamps within tolerance."""
    if not isinstance(payload, list):
        return None, "invalid_payload"
    slot = _floor_15m(slot_utc)
    cutoff = _as_utc(visible_cutoff) if visible_cutoff is not None else None
    tolerance = timedelta(seconds=max(0.0, float(tolerance_seconds)))
    metal_lower = (metal or "").strip().lower()
    matching_seen = False
    last_reason = "metal_missing"
    for item in payload:
        if not isinstance(item, dict):
            continue
        if str(item.get("metal", "")).strip().lower() != metal_lower:
            continue
        matching_seen = True
        try:
            spot = float(item.get("spot"))
        except (TypeError, ValueError):
            last_reason = "invalid_spot"
            continue
        if not math.isfinite(spot) or spot <= 0:
            last_reason = "invalid_spot"
            continue
        ts = _parse_utc_timestamp(item.get("timestamp"))
        if ts is None:
            last_reason = "invalid_timestamp"
            continue
        if ts < slot or ts > slot + tolerance:
            last_reason = "timestamp_outside_slot"
            continue
        if cutoff is not None and ts > cutoff:
            last_reason = "future_or_unpublished_timestamp"
            continue
        return (
            {
                "metal": metal,
                "price": spot,
                "timestamp_utc": ts,
                "provider": str(item.get("provider", "StakTrakr")),
                "source": str(item.get("source", "")),
            },
            "",
        )
    return None, last_reason if matching_seen else "metal_missing"


def _previous_global_session_same_slot(slot_utc: datetime) -> datetime:
    slot_bj = to_beijing(slot_utc)
    prev_session = previous_trading_day("GLOBAL", slot_bj.date())
    prev_bj = slot_bj.replace(
        year=prev_session.year, month=prev_session.month, day=prev_session.day
    )
    return prev_bj.astimezone(UTC)


class _CacheEntry:
    def __init__(self) -> None:
        self.event = threading.Event()
        self.status: int | None = None
        self.payload: Any = None
        self.error: str = ""
        self.done = False


class StakTrakrSpotFetcher:
    def __init__(
        self,
        http: HttpClient,
        *,
        sleep: Callable[[float], None] = time.sleep,
        max_wait_seconds: float = 2.0,
        poll_seconds: float = 0.25,
        tolerance_seconds: float = SNAPSHOT_TOLERANCE_SECONDS,
    ) -> None:
        self.http = http
        self.sleep = sleep
        self.max_wait_seconds = max(0.0, float(max_wait_seconds))
        self.poll_seconds = max(0.01, float(poll_seconds))
        self.tolerance_seconds = max(0.0, float(tolerance_seconds))
        self._cache: dict[str, _CacheEntry] = {}
        self._cache_lock = threading.Lock()

    def _get_url(self, url: str, *, retry_seconds: float = 0.0) -> tuple[int | None, Any, str]:
        with self._cache_lock:
            entry = self._cache.get(url)
            owner = entry is None
            if entry is None:
                entry = _CacheEntry()
                self._cache[url] = entry
        if not owner:
            wait_limit = max(2.0, retry_seconds + 1.0)
            if not entry.event.wait(timeout=wait_limit):
                return None, None, "spot_cache_wait_timeout"
            return entry.status, entry.payload, entry.error
        status: int | None = None
        payload: Any = None
        error = ""
        attempts = max(1, int(math.ceil(retry_seconds / self.poll_seconds)) + 1)
        try:
            for attempt in range(attempts):
                try:
                    resp = self.http.get(url, headers={"Accept": "application/json"})
                    status = int(getattr(resp, "status", 0) or 0)
                    if status == 404 and attempt < attempts - 1:
                        self.sleep(self.poll_seconds)
                        continue
                    if status == 200:
                        try:
                            payload = resp.json()
                        except Exception as exc:  # noqa: BLE001 - untrusted payload
                            error = f"invalid_json:{type(exc).__name__}"
                    else:
                        error = f"HTTP{status}"
                    break
                except Exception as exc:  # noqa: BLE001 - bounded source failure
                    status = None
                    error = f"exception:{type(exc).__name__}"
                    break
        finally:
            entry.status, entry.payload, entry.error = status, payload, error
            entry.done = True
            entry.event.set()
        return status, payload, error

    def fetch_snapshot(
        self,
        symbol: str,
        target_utc: datetime,
        *,
        request_started_utc: datetime | None = None,
    ) -> dict[str, Any]:
        metal = spot_metal_for_symbol(symbol)
        if metal is None:
            return self._error("unsupported_spot_symbol")
        target = _as_utc(target_utc)
        target_slot = _floor_15m(target)
        request_time = _as_utc(request_started_utc) if request_started_utc is not None else target_slot
        if request_time < target_slot:
            # A request initiated before the cutoff must not see future slots.
            visible_limit = request_time
            can_try_target = False
        else:
            visible_limit = max(request_time, target_slot) + timedelta(seconds=self.tolerance_seconds)
            can_try_target = True

        candidates: list[tuple[datetime, bool]] = []
        if can_try_target:
            candidates.append((target_slot, True))
        candidates.append((target_slot - timedelta(minutes=15), False))

        used_slot: datetime | None = None
        used: dict[str, Any] | None = None
        used_url = ""
        last_reason = "target_slot_unavailable"
        target_payload_invalid = False
        for slot, is_target in candidates:
            url = staktrakr_slot_url(slot)
            retry = self.max_wait_seconds if (is_target and can_try_target) else 0.0
            status, payload, err = self._get_url(url, retry_seconds=retry)
            if status is None:
                return self._error(err or "request_failed")
            if status != 200:
                if is_target and status == 404:
                    last_reason = "target_slot_http404"
                    continue
                if not is_target:
                    last_reason = err or f"HTTP{status}"
                    continue
                return self._error(err or f"HTTP{status}")
            entry, reason = parse_staktrakr_slot(
                payload,
                metal,
                slot,
                visible_cutoff=visible_limit,
                tolerance_seconds=self.tolerance_seconds,
            )
            if entry is not None:
                used_slot = slot
                used = entry
                used_url = url
                break
            if reason in ("invalid_payload", "invalid_spot", "invalid_timestamp", "future_or_unpublished_timestamp", "timestamp_outside_slot"):
                target_payload_invalid = True
                last_reason = reason
                if is_target:
                    # Explicitly invalid/future target data must not be silently
                    # replaced by an older slot.
                    return self._error(reason)
            else:
                last_reason = reason
        if used is None or used_slot is None:
            return self._error(last_reason)
        if target_payload_invalid and used is None:
            return self._error(last_reason)

        captured = _as_utc(used["timestamp_utc"])
        deviation_minutes = int((target_slot - used_slot).total_seconds() // 60)
        is_target_slot = deviation_minutes == 0
        baseline_slot = _previous_global_session_same_slot(used_slot)
        baseline_url = staktrakr_slot_url(baseline_slot)
        previous_price: float | None = None
        previous_ts: datetime | None = None
        baseline_reason = ""
        b_status, b_payload, b_err = self._get_url(baseline_url, retry_seconds=0.0)
        if b_status == 200:
            b_entry, b_reason = parse_staktrakr_slot(
                b_payload,
                metal,
                baseline_slot,
                visible_cutoff=None,
                tolerance_seconds=self.tolerance_seconds,
            )
            if b_entry is not None:
                previous_price = float(b_entry["price"])
                previous_ts = _as_utc(b_entry["timestamp_utc"])
                if previous_ts >= captured:
                    previous_price = None
                    previous_ts = None
                    baseline_reason = "baseline_not_earlier"
            else:
                baseline_reason = b_reason
        else:
            baseline_reason = b_err or f"baseline_HTTP{b_status}"

        change = None
        if previous_price is not None and previous_price > 0:
            candidate = (float(used["price"]) / previous_price - 1.0) * 100.0
            if math.isfinite(candidate):
                change = candidate
        basis = (
            "staktrakr_0730_target_slot"
            if is_target_slot
            else "staktrakr_previous_15min_slot"
        )
        meta: dict[str, Any] = {
            "quote_time_utc": captured.isoformat(),
            "observed_at_utc": captured.isoformat(),
            "available_at_utc": captured.isoformat(),
            "captured_at_utc": captured.isoformat(),
            "target_time_utc": target.isoformat(),
            "requested_slot_utc": target_slot.isoformat(),
            "used_slot_utc": used_slot.isoformat(),
            "slot_deviation_minutes": deviation_minutes,
            "slot_fallback": not is_target_slot,
            "snapshot_basis": basis,
            "target_slot_utc": target_slot.isoformat(),
            "baseline_date": to_beijing(captured).date().isoformat(),
            "provider": used["provider"],
            "source": used["source"],
            "staktrakr_provider": used["provider"],
            "staktrakr_source": used["source"],
            "staktrakr_url": used_url,
            "baseline_slot_utc": baseline_slot.isoformat(),
            "baseline_slot_url": baseline_url,
        }
        if previous_ts is not None and previous_price is not None:
            meta.update(
                {
                    "previous_quote_time_utc": previous_ts.isoformat(),
                    "previous_quote_date_beijing": to_beijing(previous_ts).date().isoformat(),
                    "previous_baseline_slot_utc": baseline_slot.isoformat(),
                    "previous_slot_deviation_minutes": deviation_minutes,
                }
            )
        else:
            meta["baseline_unavailable_reason"] = baseline_reason or "baseline_missing"
        return {
            "status": "ok",
            "price": float(used["price"]),
            "previous_price": previous_price,
            "change_24h_pct": change,
            "captured_at_utc": captured,
            "observed_at_utc": captured,
            "available_at_utc": captured,
            "source": "staktrakr",
            "meta": meta,
        }

    @staticmethod
    def _error(reason: str) -> dict[str, Any]:
        return {
            "status": "not_available",
            "error": reason,
            "price": None,
            "previous_price": None,
            "change_24h_pct": None,
            "captured_at_utc": None,
            "source": "staktrakr",
        }
