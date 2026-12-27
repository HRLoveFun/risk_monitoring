"""CFTC Commitments of Traders fetcher and normalizer.

Uses the free CFTC public reporting Socrata API:
* Disaggregated Futures-Only: dataset ``72hh-3qpy``
* Traders in Financial Futures (TFF) Futures-Only: dataset ``gpe5-46if``

Only futures-only reports are used (no combined futures+options).  The
statistical report date and release date are stored separately.  Release dates
follow the official CFTC schedule (15:30 US Eastern); records are not visible
before their release time, and unknown historical schedules are marked rather
than guessed.  Changes are computed vs the previous report and vs the
same-weekday report 7 days earlier, plus a 52-calendar-week series/percentile
with missing weeks left missing.
"""

from __future__ import annotations

import re
from datetime import date, datetime, time, timedelta, timezone
from typing import Any
from zoneinfo import ZoneInfo

from daily_report.calendar import is_holiday
from daily_report.fetchers.http import HttpClient

DATASETS = {
    "disaggregated": "72hh-3qpy",
    "tff": "gpe5-46if",
}
CFTC_URL = "https://publicreporting.cftc.gov/resource/{dataset}.json"

EASTERN = ZoneInfo("America/New_York")
RELEASE_TIME_ET = time(15, 30)
# New CFTC release cadence: Wednesday report covers previous Monday; Friday
# report covers previous Wednesday.  First new-cadence Wednesday release was
# 2026-12-16 (data date Monday 2026-12-14).
SCHEDULE_CUTOVER = date(2026, 12, 16)
FIRST_NEW_REPORT_DATE = date(2026, 12, 14)

# Official release dates from the CFTC Release Schedule page (remaining 2026
# and 2027, including * delayed dates around federal holidays).
OFFICIAL_RELEASE_DATES = frozenset(
    {
        date(2026, 12, 4),
        date(2026, 12, 11),
        date(2026, 12, 16),
        date(2026, 12, 18),
        date(2026, 12, 23),
        date(2026, 12, 30),
        date(2027, 1, 4),
        date(2027, 1, 6),
        date(2027, 1, 8),
        date(2027, 1, 13),
        date(2027, 1, 15),
        date(2027, 1, 20),
        date(2027, 1, 22),
        date(2027, 1, 27),
        date(2027, 1, 29),
        date(2027, 2, 3),
        date(2027, 2, 5),
        date(2027, 2, 10),
        date(2027, 2, 12),
        date(2027, 2, 17),
        date(2027, 2, 19),
        date(2027, 2, 24),
        date(2027, 2, 26),
        date(2027, 3, 3),
        date(2027, 3, 5),
        date(2027, 3, 10),
        date(2027, 3, 12),
        date(2027, 3, 17),
        date(2027, 3, 19),
        date(2027, 3, 24),
        date(2027, 3, 26),
        date(2027, 3, 31),
        date(2027, 4, 2),
        date(2027, 4, 7),
        date(2027, 4, 9),
        date(2027, 4, 14),
        date(2027, 4, 16),
        date(2027, 4, 21),
        date(2027, 4, 23),
        date(2027, 4, 28),
        date(2027, 4, 30),
        date(2027, 5, 5),
        date(2027, 5, 7),
        date(2027, 5, 12),
        date(2027, 5, 14),
        date(2027, 5, 19),
        date(2027, 5, 21),
        date(2027, 5, 26),
        date(2027, 5, 28),
        date(2027, 6, 2),
        date(2027, 6, 4),
        date(2027, 6, 9),
        date(2027, 6, 11),
        date(2027, 6, 16),
        date(2027, 6, 21),
        date(2027, 6, 23),
        date(2027, 6, 25),
        date(2027, 6, 30),
        date(2027, 7, 2),
        date(2027, 7, 7),
        date(2027, 7, 9),
        date(2027, 7, 14),
        date(2027, 7, 16),
        date(2027, 7, 21),
        date(2027, 7, 23),
        date(2027, 7, 28),
        date(2027, 7, 30),
        date(2027, 8, 4),
        date(2027, 8, 6),
        date(2027, 8, 11),
        date(2027, 8, 13),
        date(2027, 8, 18),
        date(2027, 8, 20),
        date(2027, 8, 25),
        date(2027, 8, 27),
        date(2027, 9, 1),
        date(2027, 9, 3),
        date(2027, 9, 8),
        date(2027, 9, 10),
        date(2027, 9, 15),
        date(2027, 9, 17),
        date(2027, 9, 22),
        date(2027, 9, 24),
        date(2027, 9, 29),
        date(2027, 10, 1),
        date(2027, 10, 6),
        date(2027, 10, 8),
        date(2027, 10, 13),
        date(2027, 10, 15),
        date(2027, 10, 20),
        date(2027, 10, 22),
        date(2027, 10, 27),
        date(2027, 10, 29),
        date(2027, 11, 3),
        date(2027, 11, 5),
        date(2027, 11, 10),
        date(2027, 11, 15),
        date(2027, 11, 17),
        date(2027, 11, 19),
        date(2027, 11, 24),
        date(2027, 11, 29),
        date(2027, 12, 1),
        date(2027, 12, 3),
        date(2027, 12, 8),
        date(2027, 12, 10),
        date(2027, 12, 15),
        date(2027, 12, 17),
        date(2027, 12, 22),
        date(2027, 12, 27),
        date(2027, 12, 29),
    }
)
_OFFICIAL_RELEASE_LIST = sorted(OFFICIAL_RELEASE_DATES)

# Exact official CFTC contract market codes, keyed by internal market ID.
MARKET_CODES: dict[str, str] = {
    "cftc_wti": "067651",
    "cftc_gold": "088691",
    "cftc_silver": "084691",
    "cftc_copper": "085692",
    "cftc_natgas": "023651",
    "cftc_corn": "002602",
    "cftc_wheat": "001602",
    "cftc_soybeans": "005602",
    "cftc_spx": "13874A",
    "cftc_ndx": "209742",
    "cftc_ust10y": "043602",
    "cftc_usd": "098662",
    "cftc_vix": "1170E1",
    "cftc_eur": "099741",
    "cftc_euro": "099741",
    "cftc_eur_fx": "099741",
    "cftc_jpy": "097741",
    "cftc_jpy_fx": "097741",
    "cftc_japanese_yen": "097741",
}
_CODE_RE = re.compile(r"^\d{3,}[A-Z0-9]*$", re.IGNORECASE)


def _num(v: Any) -> float | None:
    if v is None or v == "":
        return None
    try:
        return float(str(v).replace(",", ""))
    except ValueError:
        return None


def _parse_date(v: Any) -> date | None:
    if not v:
        return None
    try:
        return date.fromisoformat(str(v)[:10])
    except ValueError:
        return None


def _net(rec: dict[str, Any], long_keys: tuple[str, ...], short_keys: tuple[str, ...]) -> float | None:
    long_v = next((_num(rec.get(k)) for k in long_keys if rec.get(k) is not None), None)
    short_v = next((_num(rec.get(k)) for k in short_keys if rec.get(k) is not None), None)
    if long_v is None or short_v is None:
        return None
    return long_v - short_v


def _is_contract_code(value: str) -> bool:
    return value in MARKET_CODES.values() or bool(_CODE_RE.match(value))


def resolve_market_code(market: dict[str, str]) -> str | None:
    """Resolve an internal market ID to an exact CFTC contract code."""
    explicit = str(market.get("cftc_contract_market_code") or market.get("code") or "").strip()
    if explicit and _is_contract_code(explicit):
        return explicit.upper()
    market_id = str(market.get("id") or "").strip()
    if market_id in MARKET_CODES:
        return MARKET_CODES[market_id]
    match = str(market.get("match") or "").strip()
    if match and _is_contract_code(match):
        return match.upper()
    return None


def _schedule_release(report_date: date) -> tuple[date | None, str]:
    wd = report_date.weekday()
    if wd == 1 and report_date < SCHEDULE_CUTOVER:  # Tuesday -> Friday
        nominal = report_date + timedelta(days=3)
        rule = "weekly_tuesday_friday"
    elif wd == 0 and report_date >= FIRST_NEW_REPORT_DATE:  # Monday -> Wednesday
        nominal = report_date + timedelta(days=2)
        rule = "weekly_monday_wednesday"
    elif wd == 2 and report_date >= SCHEDULE_CUTOVER:  # Wednesday -> Friday
        nominal = report_date + timedelta(days=2)
        rule = "weekly_wednesday_friday"
    else:
        return None, "unknown_weekday"

    if date(2026, 12, 1) <= nominal <= date(2027, 12, 31):
        for d in _OFFICIAL_RELEASE_LIST:
            if d >= nominal:
                if (d - nominal).days <= 7:
                    return d, (
                        "official_schedule" if d == nominal else "official_holiday_delayed"
                    )
                break
        return None, "unknown_beyond_schedule"

    if nominal.weekday() >= 5 or is_holiday("US", nominal):
        return None, "unknown_holiday"
    return nominal, rule


def release_schedule_for(report_date: date) -> dict[str, Any]:
    """Derived release schedule details for one statistical report date."""
    release_date, basis = _schedule_release(report_date)
    release_at_utc: datetime | None = None
    if release_date is not None:
        local_dt = datetime.combine(release_date, RELEASE_TIME_ET, tzinfo=EASTERN)
        release_at_utc = local_dt.astimezone(timezone.utc)
    return {
        "release_date": release_date,
        "release_time_et": "15:30",
        "release_at_utc": release_at_utc,
        "basis": basis,
        "release_date_status": "scheduled" if release_date is not None else "unknown",
    }


def _parse_explicit_release(raw: Any) -> tuple[datetime | None, date | None]:
    if not raw:
        return None, None
    if isinstance(raw, datetime):
        dt = raw if raw.tzinfo is not None else raw.replace(tzinfo=timezone.utc)
        dt_utc = dt.astimezone(timezone.utc)
        return dt_utc, dt_utc.astimezone(EASTERN).date()
    s = str(raw).strip()
    if s.endswith("Z"):
        s = s[:-1] + "+00:00"
    if "T" in s or (":" in s and " " in s):
        try:
            dt = datetime.fromisoformat(s)
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=timezone.utc)
            dt_utc = dt.astimezone(timezone.utc)
            return dt_utc, dt_utc.astimezone(EASTERN).date()
        except ValueError:
            pass
    d = _parse_date(s)
    if d is None:
        return None, None
    local_dt = datetime.combine(d, RELEASE_TIME_ET, tzinfo=EASTERN)
    return local_dt.astimezone(timezone.utc), d


def normalize_record(report_type: str, rec: dict[str, Any]) -> dict[str, Any]:
    stat_date = _parse_date(
        rec.get("report_date_as_yyyy_mm_dd")
        or rec.get("report_date")
        or rec.get("stat_date")
    )
    explicit_raw = (
        rec.get("release_date")
        or rec.get("as_of_date")
        or rec.get("published_date")
        or rec.get("release_time_utc")
    )
    explicit_dt, explicit_date = _parse_explicit_release(explicit_raw)
    if explicit_dt is not None:
        release_at_utc = explicit_dt
        release_date = explicit_date
        release_date_status = "reported"
        release_basis = "record"
    elif stat_date is not None:
        schedule = release_schedule_for(stat_date)
        release_at_utc = schedule["release_at_utc"]
        release_date = schedule["release_date"]
        release_date_status = schedule["release_date_status"]
        release_basis = schedule["basis"]
    else:
        release_at_utc = None
        release_date = None
        release_date_status = "unknown"
        release_basis = "unknown_date"

    oi = _num(rec.get("open_interest_all"))
    if oi is None:
        oi = _num(rec.get("open_interest"))
    out: dict[str, Any] = {
        "report_type": report_type,
        "market_name": rec.get("market_and_exchange_names") or rec.get("market_name") or "",
        "contract_market_code": rec.get("cftc_contract_market_code")
        or rec.get("contract_market_code")
        or "",
        "report_date": stat_date,
        "release_date": release_date,
        "release_at_utc": release_at_utc,
        "release_date_status": release_date_status,
        "release_schedule_basis": release_basis,
        "release_raw": explicit_raw,
        "open_interest": oi,
        "source": rec.get("source") or "cftc",
    }
    if report_type == "disaggregated":
        out["managed_money_net"] = _net(
            rec,
            ("m_money_positions_long_all", "managed_money_long", "mm_long"),
            ("m_money_positions_short_all", "managed_money_short", "mm_short"),
        )
        out["producer_net"] = _net(
            rec,
            ("prod_merc_positions_long", "prod_merc_positions_long_all", "producer_long"),
            ("prod_merc_positions_short", "prod_merc_positions_short_all", "producer_short"),
        )
        out["swap_net"] = _net(
            rec,
            ("swap_positions_long_all", "swap_long"),
            ("swap__positions_short_all", "swap_positions_short_all", "swap_short"),
        )
        out["other_net"] = _net(
            rec,
            ("other_rept_positions_long", "other_rept_positions_long_all", "other_long"),
            ("other_rept_positions_short", "other_rept_positions_short_all", "other_short"),
        )
    else:
        out["dealer_net"] = _net(
            rec,
            ("dealer_positions_long_all", "dealer_positions_long", "dealer_long"),
            ("dealer_positions_short_all", "dealer_positions_short", "dealer_short"),
        )
        out["asset_manager_net"] = _net(
            rec,
            ("asset_mgr_positions_long", "asset_mgr_positions_long_all", "asset_manager_long"),
            ("asset_mgr_positions_short", "asset_mgr_positions_short_all", "asset_manager_short"),
        )
        out["leveraged_money_net"] = _net(
            rec,
            ("lev_money_positions_long", "lev_money_positions_long_all", "leveraged_money_long"),
            ("lev_money_positions_short", "lev_money_positions_short_all", "leveraged_money_short"),
        )
        out["other_net"] = _net(
            rec,
            ("other_rept_positions_long", "other_rept_positions_long_all", "other_long"),
            ("other_rept_positions_short", "other_rept_positions_short_all", "other_short"),
        )
    return out


def _matches_market(
    market: dict[str, str], report_type: str, rec: dict[str, Any], code: str | None
) -> bool:
    if str(report_type) != str(market.get("report_type", report_type)):
        return False
    fut = str(rec.get("futonly_or_combined") or "").strip()
    if fut and fut.lower() != "futonly":
        return False
    rec_code = str(
        rec.get("cftc_contract_market_code") or rec.get("contract_market_code") or ""
    ).strip().upper()
    if code:
        if rec_code:
            return rec_code == code.upper()
        match = str(market.get("match") or "").upper()
        name = str(
            rec.get("market_and_exchange_names") or rec.get("market_name") or ""
        ).upper()
        return bool(match) and match in name
    match = str(market.get("match") or "").upper()
    name = str(rec.get("market_and_exchange_names") or rec.get("market_name") or "").upper()
    return bool(match) and match in name


def _primary_net(report_type: str, rec: dict[str, Any]) -> float | None:
    if report_type == "disaggregated":
        return rec.get("managed_money_net")
    return rec.get("asset_manager_net")


def _percentile(values: list[float], latest: float) -> float | None:
    if not values:
        return None
    below_or_equal = sum(1 for v in values if v <= latest)
    return below_or_equal / len(values) * 100.0


def summarize_cftc_market(
    market: dict[str, str],
    records: list[dict[str, Any]],
    *,
    report_date: date,
    now_utc: datetime,
) -> dict[str, Any]:
    """Build latest-visible CFTC summary for one market."""
    report_type = market["report_type"]
    match = str(market.get("match") or "").upper()
    code = resolve_market_code(market)
    if now_utc.tzinfo is None:
        now_utc = now_utc.replace(tzinfo=timezone.utc)
    normalized = [
        normalize_record(report_type, r)
        for r in records
        if _matches_market(market, report_type, r, code)
    ]
    matched = [r for r in normalized if r.get("report_date") is not None]
    # Only latest visible release as of report cutoff/now.  Unknown release
    # schedules are excluded rather than assumed visible.
    by_date: dict[date, dict[str, Any]] = {}
    skipped_unknown = 0
    for r in matched:
        stat_date: date = r["report_date"]
        if stat_date > report_date:
            continue
        release_at = r.get("release_at_utc")
        if release_at is None:
            skipped_unknown += 1
            continue
        if release_at > now_utc:
            continue
        by_date[stat_date] = r
    visible = [by_date[d] for d in sorted(by_date)]
    if not visible:
        return {
            "id": market["id"],
            "name_zh": market["name_zh"],
            "report_type": report_type,
            "available": False,
            "status": "not_available",
            "reason": "无可见的Futures-Only报告记录",
            "skipped_unknown_schedule": skipped_unknown,
        }
    latest = visible[-1]
    prev = visible[-2] if len(visible) >= 2 else None
    latest_date = latest["report_date"]
    week_ago = by_date.get(latest_date - timedelta(days=7))
    primary_key = "managed_money_net" if report_type == "disaggregated" else "asset_manager_net"
    latest_net = latest.get(primary_key)

    # 52 complete calendar-week slots ending at the latest report date.  Missing
    # weeks are not forward-filled and the window is not stretched beyond 52.
    weekly_series: list[dict[str, Any]] = []
    history_vals: list[float] = []
    for weeks_back in range(51, -1, -1):
        slot = latest_date - timedelta(weeks=weeks_back)
        r = by_date.get(slot)
        val = r.get(primary_key) if r else None
        if val is not None:
            history_vals.append(val)
            weekly_series.append({"report_date": slot.isoformat(), "net": val})
    missing_weeks = 52 - len(history_vals)

    def _diff(cur: float | None, other: float | None) -> float | None:
        return (cur - other) if cur is not None and other is not None else None

    release_at = latest.get("release_at_utc")
    return {
        "id": market["id"],
        "name_zh": market["name_zh"],
        "report_type": report_type,
        "available": True,
        "status": "ok",
        "contract_market_code": code or latest.get("contract_market_code") or None,
        "market_name": latest.get("market_name"),
        "report_date": latest_date.isoformat(),
        "release_date": latest["release_date"].isoformat() if latest.get("release_date") else None,
        "release_time_utc": release_at.isoformat() if release_at else None,
        "release_raw": latest.get("release_raw"),
        "release_date_status": latest.get("release_date_status") or "unknown",
        "release_schedule_basis": latest.get("release_schedule_basis"),
        "open_interest": latest.get("open_interest"),
        "positions": {
            k: latest.get(k)
            for k in (
                "managed_money_net", "producer_net", "swap_net", "other_net",
                "dealer_net", "asset_manager_net", "leveraged_money_net",
            )
            if latest.get(k) is not None
        },
        "primary_net": latest_net,
        "change_vs_previous": _diff(latest_net, prev.get(primary_key) if prev else None),
        "previous_report_date": prev["report_date"].isoformat() if prev else None,
        "week_change_same_weekday": _diff(latest_net, week_ago.get(primary_key) if week_ago else None),
        "week_ago_report_date": week_ago["report_date"].isoformat() if week_ago else None,
        "week_change_status": "ok" if week_ago is not None else "missing_same_weekday",
        "percentile_52w": _percentile(history_vals, latest_net) if latest_net is not None and history_vals else None,
        "observations_52w": len(history_vals),
        "missing_weeks_52w": missing_weeks,
        "complete_52w": missing_weeks == 0,
        "series": weekly_series,
        "source": "CFTC public reporting API",
        "source_url": "https://publicreporting.cftc.gov/",
    }


class CftcFetcher:
    def __init__(self, http: HttpClient | None = None):
        self.http = http or HttpClient()

    def fetch_raw(self, report_type: str, match: str, *, limit: int = 300) -> list[dict[str, Any]]:
        dataset = DATASETS.get(report_type)
        if not dataset:
            return []
        url = CFTC_URL.format(dataset=dataset)
        resolved = MARKET_CODES.get(match, match)
        if _is_contract_code(resolved):
            safe_code = resolved.replace("'", "''")
            where = f"cftc_contract_market_code='{safe_code}'"
        else:
            safe_match = match.replace("'", "''")
            where = f"upper(market_and_exchange_names) like '%{safe_match.upper()}%'"
        try:
            resp = self.http.get(
                url,
                params={
                    "$limit": limit,
                    "$order": "report_date_as_yyyy_mm_dd DESC",
                    "$where": where,
                },
                headers={"Accept": "application/json"},
            )
            if resp.status != 200:
                return []
            data = resp.json()
            return data if isinstance(data, list) else []
        except Exception:  # noqa: BLE001
            return []

    def fetch_summaries(
        self, markets: list[dict[str, str]], *, report_date: date, now_utc: datetime
    ) -> list[dict[str, Any]]:
        cache: dict[tuple[str, str], list[dict[str, Any]]] = {}
        out: list[dict[str, Any]] = []
        for market in markets:
            code = resolve_market_code(market)
            query = code or str(market.get("match") or "")
            key = (market["report_type"], query)
            if key not in cache:
                cache[key] = self.fetch_raw(market["report_type"], query)
            out.append(
                summarize_cftc_market(market, cache[key], report_date=report_date, now_utc=now_utc)
            )
        return out
