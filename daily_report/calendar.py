"""Exchange calendars, Beijing business date, session close times and DST.

Holiday tables cover 2025-2027 for the markets in scope.  They are deliberately
data-only and easy to update; a wrong holiday never fabricates prices because
freshness checks still require a matching local trading date.  US/UK/EU
holidays are rule-based (including Easter computus and weekend observance).
Session closes account for exchange early closes and documented hours changes.
"""

from __future__ import annotations

from datetime import date, datetime, time, timedelta, timezone
from zoneinfo import ZoneInfo

BEIJING = ZoneInfo("Asia/Shanghai")
UTC = timezone.utc

MARKET_TIMEZONES: dict[str, str] = {
    "CN": "Asia/Shanghai",
    "HK": "Asia/Hong_Kong",
    "US": "America/New_York",
    "US_TREASURY": "America/New_York",
    "US_MOVE": "America/New_York",
    "JP": "Asia/Tokyo",
    "KR": "Asia/Seoul",
    "SG": "Asia/Singapore",
    "MY": "Asia/Kuala_Lumpur",
    "VN": "Asia/Ho_Chi_Minh",
    "AU": "Australia/Sydney",
    "NZ": "Pacific/Auckland",
    "UK": "Europe/London",
    "EU": "Europe/Brussels",
    "SXXP": "Europe/Brussels",
    "EUREX": "Europe/Brussels",
    "DE": "Europe/Berlin",
    "FR": "Europe/Paris",
    "GLOBAL": "UTC",
}

MARKET_CLOSE_LOCAL: dict[str, time] = {
    "CN": time(15, 0),
    "HK": time(16, 0),
    "US": time(16, 0),
    "US_TREASURY": time(16, 0),
    "US_MOVE": time(16, 0),
    "JP": time(15, 30),
    "KR": time(15, 30),
    "SG": time(17, 0),
    "MY": time(17, 0),
    "VN": time(14, 45),
    "AU": time(16, 0),
    "NZ": time(17, 0),
    "UK": time(16, 30),
    "EU": time(17, 30),
    "SXXP": time(17, 30),
    "EUREX": time(17, 30),
    "DE": time(17, 30),
    "FR": time(17, 30),
}

# TSE extended its cash session close from 15:00 to 15:30 on 2024-11-05.
_JP_EXTENDED_CLOSE_START = date(2024, 11, 5)

# HKEX half-day dates for Lunar New Year's Eve (Christmas/New Year's Eve are rule-based).
_HK_LUNAR_NEW_YEAR_EVE = {
    date(2025, 1, 28),
    date(2026, 2, 16),
    date(2027, 2, 5),
}

# Fixed-date / table-driven holidays.  Weekend handling is implicit.
# Sources: official exchange notices (maintained manually, no runtime fetch).
_HOLIDAYS: dict[str, set[date]] = {
    "CN": {
        # 2025
        date(2025, 1, 1), date(2025, 1, 28), date(2025, 1, 29), date(2025, 1, 30),
        date(2025, 1, 31), date(2025, 2, 3), date(2025, 2, 4), date(2025, 4, 4),
        date(2025, 5, 1), date(2025, 5, 2), date(2025, 5, 5), date(2025, 6, 2),
        date(2025, 10, 1), date(2025, 10, 2), date(2025, 10, 3), date(2025, 10, 6),
        date(2025, 10, 7), date(2025, 10, 8),
        # 2026
        date(2026, 1, 1), date(2026, 1, 2), date(2026, 2, 16), date(2026, 2, 17),
        date(2026, 2, 18), date(2026, 2, 19), date(2026, 2, 20), date(2026, 2, 23),
        date(2026, 4, 6), date(2026, 5, 1), date(2026, 5, 4), date(2026, 5, 5),
        date(2026, 6, 19), date(2026, 9, 25), date(2026, 10, 1), date(2026, 10, 2),
        date(2026, 10, 5), date(2026, 10, 6), date(2026, 10, 7),
        # 2027 (tentative, verified annually)
        date(2027, 1, 1), date(2027, 2, 5), date(2027, 2, 8), date(2027, 2, 9),
        date(2027, 2, 10), date(2027, 2, 11), date(2027, 4, 5), date(2027, 5, 3),
        date(2027, 5, 4), date(2027, 6, 9), date(2027, 9, 15), date(2027, 10, 1),
        date(2027, 10, 4), date(2027, 10, 5), date(2027, 10, 6), date(2027, 10, 7),
    },
    "HK": {
        date(2025, 1, 1), date(2025, 1, 29), date(2025, 1, 30), date(2025, 1, 31),
        date(2025, 4, 4), date(2025, 4, 18), date(2025, 4, 21), date(2025, 5, 1),
        date(2025, 5, 5), date(2025, 7, 1), date(2025, 10, 1), date(2025, 10, 7),
        date(2025, 10, 29), date(2025, 12, 25), date(2025, 12, 26),
        date(2026, 1, 1), date(2026, 2, 17), date(2026, 2, 18), date(2026, 2, 19),
        date(2026, 4, 3), date(2026, 4, 6), date(2026, 4, 7), date(2026, 5, 1),
        date(2026, 5, 25), date(2026, 6, 19), date(2026, 7, 1), date(2026, 9, 26),
        date(2026, 10, 1), date(2026, 10, 19), date(2026, 12, 25),
        date(2027, 1, 1), date(2027, 2, 6), date(2027, 2, 8), date(2027, 2, 9),
        date(2027, 3, 26), date(2027, 3, 29), date(2027, 4, 5), date(2027, 5, 1),
        date(2027, 5, 13), date(2027, 6, 9), date(2027, 7, 1), date(2027, 9, 16),
        date(2027, 10, 1), date(2027, 10, 8), date(2027, 12, 25),
    },
    "JP": {
        date(2025, 1, 1), date(2025, 1, 2), date(2025, 1, 3), date(2025, 1, 13),
        date(2025, 2, 11), date(2025, 2, 24), date(2025, 3, 20), date(2025, 4, 29),
        date(2025, 5, 5), date(2025, 5, 6), date(2025, 7, 21), date(2025, 8, 11),
        date(2025, 9, 15), date(2025, 9, 23), date(2025, 10, 13), date(2025, 11, 3),
        date(2025, 11, 24), date(2025, 12, 31),
        date(2026, 1, 1), date(2026, 1, 2), date(2026, 1, 12), date(2026, 2, 11),
        date(2026, 2, 23), date(2026, 3, 20), date(2026, 4, 29), date(2026, 5, 4),
        date(2026, 5, 5), date(2026, 5, 6), date(2026, 7, 20), date(2026, 8, 11),
        date(2026, 9, 21), date(2026, 9, 22), date(2026, 9, 23), date(2026, 10, 12),
        date(2026, 11, 3), date(2026, 11, 23), date(2026, 12, 31),
        date(2027, 1, 1), date(2027, 1, 11), date(2027, 2, 11), date(2027, 2, 23),
        date(2027, 3, 22), date(2027, 4, 29), date(2027, 5, 3), date(2027, 5, 4),
        date(2027, 5, 5), date(2027, 7, 19), date(2027, 8, 11), date(2027, 9, 20),
        date(2027, 9, 23), date(2027, 10, 11), date(2027, 11, 3), date(2027, 11, 23),
        date(2027, 12, 31),
    },
    "KR": {
        date(2025, 1, 1), date(2025, 1, 28), date(2025, 1, 29), date(2025, 1, 30),
        date(2025, 3, 3), date(2025, 5, 1), date(2025, 5, 5), date(2025, 6, 6),
        date(2025, 8, 15), date(2025, 10, 3), date(2025, 10, 6), date(2025, 10, 7),
        date(2025, 10, 8), date(2025, 10, 9), date(2025, 12, 25), date(2025, 12, 31),
        date(2026, 1, 1), date(2026, 2, 16), date(2026, 2, 17), date(2026, 2, 18),
        date(2026, 3, 2), date(2026, 5, 1), date(2026, 5, 5), date(2026, 5, 25),
        date(2026, 6, 3), date(2026, 6, 6), date(2026, 7, 17), date(2026, 8, 17),
        date(2026, 9, 24), date(2026, 9, 25), date(2026, 10, 5), date(2026, 10, 9),
        date(2026, 12, 25), date(2026, 12, 31),
        date(2027, 1, 1), date(2027, 2, 5), date(2027, 2, 8), date(2027, 3, 1),
        date(2027, 5, 3), date(2027, 5, 5), date(2027, 6, 6), date(2027, 8, 16),
        date(2027, 9, 14), date(2027, 9, 15), date(2027, 10, 4), date(2027, 10, 8),
        date(2027, 12, 25),
    },
    "SG": {
        date(2025, 1, 1), date(2025, 1, 29), date(2025, 1, 30), date(2025, 4, 18),
        date(2025, 5, 1), date(2025, 5, 12), date(2025, 6, 7), date(2025, 8, 9),
        date(2025, 10, 20), date(2025, 12, 25),
        date(2026, 1, 1), date(2026, 2, 17), date(2026, 2, 18), date(2026, 4, 3),
        date(2026, 5, 1), date(2026, 5, 27), date(2026, 5, 31), date(2026, 6, 1),
        date(2026, 8, 9), date(2026, 8, 10), date(2026, 11, 8), date(2026, 11, 9),
        date(2026, 12, 25),
        date(2027, 1, 1), date(2027, 2, 6), date(2027, 2, 8), date(2027, 3, 26),
        date(2027, 5, 1), date(2027, 5, 17), date(2027, 8, 9), date(2027, 10, 28),
        date(2027, 12, 25),
    },
    "MY": {
        date(2025, 1, 1), date(2025, 1, 29), date(2025, 1, 30), date(2025, 3, 31),
        date(2025, 4, 1), date(2025, 5, 1), date(2025, 5, 12), date(2025, 6, 2),
        date(2025, 8, 31), date(2025, 9, 5), date(2025, 9, 16), date(2025, 10, 20),
        date(2025, 12, 25),
        date(2026, 1, 1), date(2026, 2, 2), date(2026, 2, 17), date(2026, 2, 18),
        date(2026, 3, 20), date(2026, 3, 21), date(2026, 3, 23), date(2026, 5, 1),
        date(2026, 5, 27), date(2026, 6, 1), date(2026, 6, 2), date(2026, 6, 17),
        date(2026, 8, 25), date(2026, 8, 31), date(2026, 9, 16), date(2026, 11, 8),
        date(2026, 11, 9), date(2026, 12, 25),
        date(2027, 1, 1), date(2027, 2, 6), date(2027, 2, 8), date(2027, 3, 10),
        date(2027, 5, 1), date(2027, 5, 17), date(2027, 8, 31), date(2027, 9, 16),
        date(2027, 10, 28), date(2027, 12, 25),
    },
    "VN": {
        date(2025, 1, 1), date(2025, 1, 27), date(2025, 1, 28), date(2025, 1, 29),
        date(2025, 1, 30), date(2025, 1, 31), date(2025, 4, 30), date(2025, 5, 1),
        date(2025, 5, 2), date(2025, 9, 1), date(2025, 9, 2),
        date(2026, 1, 1), date(2026, 1, 2), date(2026, 2, 16), date(2026, 2, 17),
        date(2026, 2, 18), date(2026, 2, 19), date(2026, 2, 20), date(2026, 4, 27),
        date(2026, 4, 30), date(2026, 5, 1), date(2026, 8, 31), date(2026, 9, 1),
        date(2026, 9, 2), date(2026, 11, 24),
        date(2027, 1, 1), date(2027, 2, 5), date(2027, 2, 8), date(2027, 2, 9),
        date(2027, 2, 10), date(2027, 2, 11), date(2027, 4, 30), date(2027, 5, 3),
        date(2027, 9, 2),
    },
    "AU": {
        date(2025, 1, 1), date(2025, 1, 27), date(2025, 4, 18), date(2025, 4, 21),
        date(2025, 4, 25), date(2025, 6, 9), date(2025, 12, 25), date(2025, 12, 26),
        date(2026, 1, 1), date(2026, 1, 26), date(2026, 4, 3), date(2026, 4, 6),
        date(2026, 4, 25), date(2026, 6, 8), date(2026, 12, 25), date(2026, 12, 28),
        date(2027, 1, 1), date(2027, 1, 26), date(2027, 3, 26), date(2027, 3, 29),
        date(2027, 4, 25), date(2027, 6, 14), date(2027, 12, 27), date(2027, 12, 28),
    },
    "NZ": {
        date(2025, 1, 1), date(2025, 1, 2), date(2025, 2, 6), date(2025, 4, 18),
        date(2025, 4, 21), date(2025, 4, 25), date(2025, 6, 2), date(2025, 10, 27),
        date(2025, 12, 25), date(2025, 12, 26),
        date(2026, 1, 1), date(2026, 1, 2), date(2026, 2, 6), date(2026, 4, 3),
        date(2026, 4, 6), date(2026, 4, 25), date(2026, 4, 27), date(2026, 6, 1),
        date(2026, 7, 10), date(2026, 10, 26), date(2026, 12, 25), date(2026, 12, 28),
        date(2027, 1, 1), date(2027, 1, 4), date(2027, 2, 6), date(2027, 3, 26),
        date(2027, 3, 29), date(2027, 4, 25), date(2027, 6, 7), date(2027, 10, 25),
        date(2027, 12, 27), date(2027, 12, 28),
    },
}


def easter_sunday(year: int) -> date:
    """Anonymous Gregorian algorithm."""
    a = year % 19
    b = year // 100
    c = year % 100
    d = b // 4
    e = b % 4
    f = (b + 8) // 25
    g = (b - f + 1) // 3
    h = (19 * a + b - d - g + 15) % 30
    i = c // 4
    k = c % 4
    ell = (32 + 2 * e + 2 * i - h - k) % 7
    m = (a + 11 * h + 22 * ell) // 451
    month = (h + ell - 7 * m + 114) // 31
    day = ((h + ell - 7 * m + 114) % 31) + 1
    return date(year, month, day)


def _nth_weekday(year: int, month: int, weekday: int, n: int) -> date:
    first = date(year, month, 1)
    offset = (weekday - first.weekday()) % 7
    return first + timedelta(days=offset + 7 * (n - 1))


def _last_weekday(year: int, month: int, weekday: int) -> date:
    if month == 12:
        last = date(year, 12, 31)
    else:
        last = date(year, month + 1, 1) - timedelta(days=1)
    return last - timedelta(days=(last.weekday() - weekday) % 7)


def _observed(d: date) -> date:
    if d.weekday() == 5:
        return d - timedelta(days=1)
    if d.weekday() == 6:
        return d + timedelta(days=1)
    return d


def _next_weekday(d: date) -> date:
    """UK bank-holiday substitute day: following Monday, never the prior Friday."""
    if d.weekday() == 5:
        return d + timedelta(days=2)
    if d.weekday() == 6:
        return d + timedelta(days=1)
    return d


def _us_holidays(year: int) -> set[date]:
    e = easter_sunday(year)
    return {
        _observed(date(year, 1, 1)),
        _nth_weekday(year, 1, 0, 3),  # MLK
        _nth_weekday(year, 2, 0, 3),  # Presidents
        e - timedelta(days=2),  # Good Friday
        _last_weekday(year, 5, 0),  # Memorial
        _observed(date(year, 6, 19)),
        _observed(date(year, 7, 4)),
        _nth_weekday(year, 9, 0, 1),  # Labor
        _nth_weekday(year, 11, 3, 4),  # Thanksgiving
        _observed(date(year, 12, 25)),
    }


def _us_treasury_holidays(year: int) -> set[date]:
    """Full closures for DGS observations, per the SIFMA US schedule."""
    holidays = _us_holidays(year)
    holidays.add(_nth_weekday(year, 10, 0, 2))  # Columbus Day
    veterans = date(year, 11, 11)
    if veterans.weekday() != 5:  # No Friday substitute for a Saturday.
        holidays.add(_observed(veterans))
    # Good Friday was a shortened Treasury session only in 2026 within
    # the supported 2025-27 calendar. The Treasury published all five rates.
    if year == 2026:
        holidays.discard(date(2026, 4, 3))
    return holidays


def _us_move_holidays(year: int) -> set[date]:
    """Observed Yahoo ^MOVE sessions follow joint US equity and bond openings."""
    closed = _us_holidays(year) | _us_treasury_holidays(year)
    if year == 2025:
        closed.add(date(2025, 1, 9))  # National Day of Mourning
    return closed


def _uk_holidays(year: int) -> set[date]:
    e = easter_sunday(year)
    xmas = _next_weekday(date(year, 12, 25))
    boxing = _next_weekday(date(year, 12, 26))
    if xmas == boxing:
        boxing = xmas + timedelta(days=1)
    return {
        _next_weekday(date(year, 1, 1)),
        e - timedelta(days=2),
        e + timedelta(days=1),
        _nth_weekday(year, 5, 0, 1),
        _last_weekday(year, 5, 0),
        _last_weekday(year, 8, 0),
        xmas,
        boxing,
    }


def _eu_holidays(year: int) -> set[date]:
    e = easter_sunday(year)
    return {
        date(year, 1, 1),
        e - timedelta(days=2),
        e + timedelta(days=1),
        date(year, 5, 1),
        date(year, 12, 25),
        date(year, 12, 26),
    }


def _sxxp_holidays(year: int) -> set[date]:
    """STOXX Europe 600 publishes on 1 May; other EU closures stay observed."""
    return _eu_holidays(year) - {date(year, 5, 1)}


def _eurex_holidays(year: int) -> set[date]:
    """Eurex is closed on EU holidays plus Christmas Eve and New Year's Eve."""
    return _eu_holidays(year) | {date(year, 12, 24), date(year, 12, 31)}


def _govt_yield_holiday(market: str, day: date) -> bool:
    """Observation dates for German BBSSY and French TEC yields only."""
    if day in _eu_holidays(day.year):
        return True
    # Frankfurt does not trade on either eve. CNO TEC adopted the same
    # exclusions on 2026-07-26 (Euronext CNO TEC rulebook, pp. 6 and 10).
    if market == "DE" or day >= date(2026, 7, 26):
        return day.month == 12 and day.day in (24, 31)
    # Banque de France's 2025-12-29 bulletin reports no 24 Dec fixing.
    # The 31 Dec 2025 fixing is valid and is needed for YTD.
    return day == date(2025, 12, 24)


def is_holiday(market: str, day: date) -> bool:
    m = market.upper()
    if day.weekday() >= 5:
        return True
    if m == "US":
        return day in _us_holidays(day.year)
    if m == "US_TREASURY":
        return day in _us_treasury_holidays(day.year)
    if m == "US_MOVE":
        return day in _us_move_holidays(day.year)
    if m == "UK":
        return day in _uk_holidays(day.year)
    if m == "FX":
        return (day.month, day.day) in {(1, 1), (12, 25)}
    if m in ("EU", "GLOBAL"):
        return day in _eu_holidays(day.year) if m == "EU" else False
    if m == "SXXP":
        return day in _sxxp_holidays(day.year)
    if m == "EUREX":
        return day in _eurex_holidays(day.year)
    if m in ("DE", "FR"):
        return _govt_yield_holiday(m, day)
    table = _HOLIDAYS.get(m)
    if table is not None:
        return day in table
    return False


def is_trading_day(market: str, day: date) -> bool:
    return not is_holiday(market, day)


def last_trading_day(market: str, on_or_before: date, max_lookback: int = 20) -> date:
    d = on_or_before
    for _ in range(max_lookback):
        if is_trading_day(market, d):
            return d
        d -= timedelta(days=1)
    return d


def previous_trading_day(market: str, day: date) -> date:
    return last_trading_day(market, day - timedelta(days=1))


# JGB benchmark yields for these instruments follow the MOF release calendar.
JGB_INSTRUMENT_IDS: frozenset[str] = frozenset({"jp_y_2y", "jp_y_10y", "jp_y_30y"})
_JGB_RELEASE_LOCAL_TIME = time(9, 30)


def _jgb_publication_day(day: date) -> bool:
    # Japan's government offices close Dec 29–Jan 3. Dec 29/30 can still
    # be bond trading days, so never remove them from the observation calendar.
    return is_trading_day("JP", day) and not (
        (day.month == 12 and day.day >= 29) or (day.month == 1 and day.day <= 3)
    )


def jgb_release_utc(trading_day: date) -> datetime:
    """Nominal MoF release, 09:30 Tokyo on the next government business day."""
    day = trading_day + timedelta(days=1)
    while not _jgb_publication_day(day):
        day += timedelta(days=1)
    return datetime.combine(day, _JGB_RELEASE_LOCAL_TIME, market_timezone("JP")).astimezone(UTC)


def jgb_report_cutoff(report_date: date, collected_utc: datetime | None = None) -> datetime:
    """Use the earlier of the actual collection and the original report freeze."""
    freeze = schedule_times_utc(report_date)["freeze"]
    if collected_utc is None:
        return freeze
    if collected_utc.tzinfo is None:
        collected_utc = collected_utc.replace(tzinfo=UTC)
    return min(collected_utc.astimezone(UTC), freeze)


def jgb_available_session(cutoff_utc: datetime) -> date:
    """Latest benchmark date due at cutoff. The source must still supply it."""
    if cutoff_utc.tzinfo is None:
        cutoff_utc = cutoff_utc.replace(tzinfo=UTC)
    local = cutoff_utc.astimezone(market_timezone("JP"))
    day = local.date() - timedelta(days=int(local.time() < _JGB_RELEASE_LOCAL_TIME))
    while not _jgb_publication_day(day):
        day -= timedelta(days=1)
    return previous_trading_day("JP", day)


def market_date_for_report(report_date: date) -> date:
    """Previous GLOBAL business day for a Beijing delivery business date."""
    return previous_trading_day("GLOBAL", report_date)


def _is_us_early_close(day: date) -> bool:
    if day.weekday() >= 5 or day in _us_holidays(day.year):
        return False
    thanksgiving = _nth_weekday(day.year, 11, 3, 4)
    if day == thanksgiving + timedelta(days=1):
        return True
    return day.month == 12 and day.day == 24


def _is_uk_early_close(day: date) -> bool:
    if day.weekday() >= 5 or day in _uk_holidays(day.year):
        return False
    return (day.month, day.day) in ((12, 24), (12, 31))


def _is_hk_half_day(day: date) -> bool:
    if day.weekday() >= 5 or day in _HOLIDAYS["HK"]:
        return False
    return (day.month, day.day) in ((12, 24), (12, 31)) or day in _HK_LUNAR_NEW_YEAR_EVE


_SG_HALF_DAYS = {
    date(2026, 2, 16),
    date(2026, 12, 24),
    date(2026, 12, 31),
    date(2027, 2, 5),
    date(2027, 12, 24),
    date(2027, 12, 31),
}
_ASX_NZX_SHORTENED_DAYS = {
    date(2026, 12, 24),
    date(2026, 12, 31),
    date(2027, 12, 24),
    date(2027, 12, 31),
}


def is_half_day(market: str, day: date) -> bool:
    m = market.upper()
    if m in ("US", "US_MOVE"):
        return _is_us_early_close(day)
    if m == "UK":
        return _is_uk_early_close(day)
    if m == "HK":
        return _is_hk_half_day(day)
    if m == "SG":
        return day in _SG_HALF_DAYS
    if m in ("AU", "NZ"):
        return day in _ASX_NZX_SHORTENED_DAYS
    return False


def _market_close_local(market: str, local_day: date) -> time:
    if market == "JP" and local_day < _JP_EXTENDED_CLOSE_START:
        return time(15, 0)
    if market in ("US", "US_MOVE") and _is_us_early_close(local_day):
        return time(13, 0)
    if market == "UK" and _is_uk_early_close(local_day):
        return time(12, 30)
    if market == "HK" and _is_hk_half_day(local_day):
        return time(12, 0)
    return MARKET_CLOSE_LOCAL.get(market, time(23, 59))


def market_close_utc(market: str, local_day: date) -> datetime:
    """Session close in UTC, correctly handling daylight saving time."""
    m = market.upper()
    tz = ZoneInfo(MARKET_TIMEZONES.get(m, "UTC"))
    close_time = _market_close_local(m, local_day)
    local_dt = datetime.combine(local_day, close_time, tzinfo=tz)
    return local_dt.astimezone(UTC)


def market_timezone(market: str) -> ZoneInfo:
    return ZoneInfo(MARKET_TIMEZONES.get(market.upper(), "UTC"))


def to_beijing(dt: datetime) -> datetime:
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=UTC)
    return dt.astimezone(BEIJING)


def to_utc(dt: datetime) -> datetime:
    if dt.tzinfo is None:
        return dt.replace(tzinfo=BEIJING).astimezone(UTC)
    return dt.astimezone(UTC)


def beijing_now(now_utc: datetime | None = None) -> datetime:
    base = now_utc or datetime.now(UTC)
    return to_beijing(base)


def beijing_date(now_utc: datetime | None = None) -> date:
    return beijing_now(now_utc).date()


def parse_now(value: str | None) -> datetime:
    if not value:
        return datetime.now(UTC)
    s = value.strip()
    if s.endswith("Z"):
        s = s[:-1] + "+00:00"
    dt = datetime.fromisoformat(s)
    if dt.tzinfo is None:
        # Naive CLI timestamps are interpreted as Beijing time.
        dt = dt.replace(tzinfo=BEIJING)
    return dt.astimezone(UTC)


def schedule_times_utc(report_date: date) -> dict[str, datetime]:
    """09:00 snapshot, 09:10 freeze, 09:30 delivery in Beijing time."""
    def bj(hour: int, minute: int) -> datetime:
        return datetime(report_date.year, report_date.month, report_date.day, hour, minute, tzinfo=BEIJING).astimezone(UTC)

    return {
        "snapshot": bj(9, 0),
        "freeze": bj(9, 10),
        "deliver": bj(9, 30),
    }


def local_trade_date_for(market: str, dt_utc: datetime) -> date:
    return dt_utc.astimezone(market_timezone(market)).date()
