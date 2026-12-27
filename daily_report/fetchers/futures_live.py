"""Best-effort live futures contract fetchers.

Free Yahoo data only provides continuous front-month quotes; those are marked
unknown-month/reference-only and never silently used as actual contracts.
CME's public settlements JSON is attempted for actual contract months; the
latest formal US trading session and its previous session are requested and
verified against the payload date when available.  Unknown or missing months
remain reference-only, and a bare ``last`` quote is never promoted to a close.
"""

from __future__ import annotations

import math
import re
import urllib.parse
from datetime import date, datetime, timedelta
from typing import Any
from zoneinfo import ZoneInfo

from daily_report.calendar import is_trading_day, previous_trading_day
from daily_report.fetchers.http import HttpClient
from daily_report.futures import FuturesContract, parse_contract_month

# CME public settlement product ids.  Copper (466) and silver (458) are
# distinct products; Brent (429) must be included rather than omitted.
CME_PRODUCT_IDS: dict[str, int] = {
    "wti": 425,
    "brent": 429,
    "gold": 437,
    "silver": 458,
    "copper": 466,
    "natgas": 444,
    "corn": 403,
    "wheat": 401,
    "soybeans": 404,
}

# Yahoo concrete contract symbols verified for free daily bars.  Only listed
# contract months for each exchange/product are considered; the nearest
# unexpired month must be present before any later month is used.
YAHOO_CONTRACT_SPECS: dict[str, dict[str, Any]] = {
    "wti": {
        "root": "CL", "exchange": "NYMEX", "suffix": ".NYM",
        "months": (1, 2, 3, 4, 5, 6, 7, 8, 9, 10, 11, 12), "expiry": "wti",
    },
    "brent": {
        "root": "BZ", "exchange": "NYMEX", "suffix": ".NYM",
        "months": (1, 2, 3, 4, 5, 6, 7, 8, 9, 10, 11, 12), "expiry": "brent",
    },
    "natgas": {
        "root": "NG", "exchange": "NYMEX", "suffix": ".NYM",
        "months": (1, 2, 3, 4, 5, 6, 7, 8, 9, 10, 11, 12), "expiry": "natgas",
    },
    "copper": {
        "root": "HG", "exchange": "COMEX", "suffix": ".CMX",
        "months": (1, 2, 3, 4, 5, 6, 7, 8, 9, 10, 11, 12), "expiry": "copper",
    },
    "corn": {
        "root": "ZC", "exchange": "CBOT", "suffix": ".CBT",
        "months": (3, 5, 7, 9, 12), "expiry": "grain",
    },
    "wheat": {
        "root": "ZW", "exchange": "CBOT", "suffix": ".CBT",
        "months": (3, 5, 7, 9, 12), "expiry": "grain",
    },
    "soybeans": {
        "root": "ZS", "exchange": "CBOT", "suffix": ".CBT",
        "months": (1, 3, 5, 7, 8, 9, 11), "expiry": "grain",
    },
}

_MONTH_CODES_BY_NUM = {
    1: "F", 2: "G", 3: "H", 4: "J", 5: "K", 6: "M",
    7: "N", 8: "Q", 9: "U", 10: "V", 11: "X", 12: "Z",
}
_EXCHANGE_TIMEZONES = {
    "NYMEX": "America/New_York",
    "COMEX": "America/New_York",
    "CBOT": "America/Chicago",
}


_MONTH_NAMES = {
    "JAN": 1,
    "FEB": 2,
    "MAR": 3,
    "APR": 4,
    "MAY": 5,
    "JUN": 6,
    "JUL": 7,
    "AUG": 8,
    "SEP": 9,
    "OCT": 10,
    "NOV": 11,
    "DEC": 12,
}


def _num(v: Any) -> float | None:
    if v is None or v == "" or isinstance(v, bool):
        return None
    try:
        number = float(str(v).replace(",", "")) if isinstance(v, str) else float(v)
    except (TypeError, ValueError):
        return None
    return number if math.isfinite(number) else None


def _parse_date_value(value: Any) -> date | None:
    if value is None or value == "":
        return None
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    s = str(value).strip()
    if not s:
        return None
    # ISO date/datetime
    try:
        return date.fromisoformat(s[:10])
    except ValueError:
        pass
    # MM/DD/YYYY or M/D/YY
    m = re.match(r"^(\d{1,2})/(\d{1,2})/(\d{2,4})$", s)
    if m:
        month, day, year = int(m.group(1)), int(m.group(2)), int(m.group(3))
        if year < 100:
            year += 2000
        try:
            return date(year, month, day)
        except ValueError:
            return None
    digits = "".join(ch for ch in s if ch.isdigit())
    if len(digits) >= 8:
        try:
            return date(int(digits[:4]), int(digits[4:6]), int(digits[6:8]))
        except ValueError:
            return None
    return None


def _parse_cme_month(raw: str) -> tuple[str | None, bool]:
    """Parse CME settlement month strings including ``JAN 27``/``JAN 2027``."""
    text = (raw or "").strip().upper()
    if not text:
        return None, True
    month, unknown = parse_contract_month(text)
    if not unknown and month:
        return month, False
    # Month name + 2/4-digit year: "JAN 27", "JAN27", "JAN-2027", "JAN '27".
    m = re.search(
        r"\b(JAN|FEB|MAR|APR|MAY|JUN|JUL|AUG|SEP|OCT|NOV|DEC)[A-Z]*[\s\-/'\.]*(\d{2}|\d{4})\b",
        text,
    )
    if not m:
        m = re.search(
            r"\b(\d{2}|\d{4})[\s\-/'\.]*(JAN|FEB|MAR|APR|MAY|JUN|JUL|AUG|SEP|OCT|NOV|DEC)[A-Z]*\b",
            text,
        )
        if m:
            year_raw, month_raw = m.group(1), m.group(2)
        else:
            return None, True
    else:
        month_raw, year_raw = m.group(1), m.group(2)
    month_num = _MONTH_NAMES[month_raw]
    year = int(year_raw)
    if len(year_raw) == 2:
        year += 2000
    if not (1990 <= year <= 2100):
        return None, True
    return f"{year:04d}-{month_num:02d}", False


def _extract_payload_date(payload: dict[str, Any]) -> date | None:
    if not isinstance(payload, dict):
        return None
    for key in (
        "tradeDate",
        "trade_date",
        "date",
        "asOfDate",
        "as_of_date",
        "businessDate",
        "settlementDate",
    ):
        if payload.get(key) not in (None, ""):
            parsed = _parse_date_value(payload.get(key))
            if parsed is not None:
                return parsed
    meta = payload.get("meta")
    if isinstance(meta, dict):
        for key in ("tradeDate", "trade_date", "date", "asOfDate"):
            if meta.get(key) not in (None, ""):
                parsed = _parse_date_value(meta.get(key))
                if parsed is not None:
                    return parsed
    rows = payload.get("settlements") or payload.get("rows") or []
    if isinstance(rows, list):
        for row in rows[:5]:
            if not isinstance(row, dict):
                continue
            for key in ("tradeDate", "trade_date", "date", "asOfDate"):
                if row.get(key) not in (None, ""):
                    parsed = _parse_date_value(row.get(key))
                    if parsed is not None:
                        return parsed
    return None


def parse_cme_settlements(
    payload: dict[str, Any],
    family: str,
    root: str,
    exchange: str,
    trade_date: date,
) -> list[FuturesContract]:
    if isinstance(payload, list):
        payload = {"settlements": payload}
    if not isinstance(payload, dict):
        return []
    rows = payload.get("settlements") or payload.get("rows") or []
    payload_date = _extract_payload_date(payload)
    effective_date = trade_date
    date_verified = False
    if payload_date is not None:
        if payload_date > trade_date:
            # Payload claims a future settlement date relative to the request.
            return []
        effective_date = payload_date
        date_verified = True
    out: list[FuturesContract] = []
    for row in rows:
        if not isinstance(row, dict):
            continue
        month_raw = (
            row.get("month")
            or row.get("contract")
            or row.get("code")
            or row.get("contractMonth")
            or row.get("symbol")
            or ""
        )
        contract_month, unknown = _parse_cme_month(str(month_raw))
        settle = None
        if row.get("settle") not in (None, ""):
            settle = _num(row.get("settle"))
        elif row.get("settlement") not in (None, ""):
            settle = _num(row.get("settlement"))
        # A bare ``last`` trade is NOT a settlement or an official close.
        close = _num(row.get("close"))
        if settle is None and close is None:
            continue
        meta: dict[str, Any] = {
            "raw_month": month_raw,
            "requested_trade_date": trade_date.isoformat(),
            "payload_trade_date": payload_date.isoformat() if payload_date else None,
            "date_verified": date_verified,
        }
        if row.get("last") not in (None, ""):
            meta["raw_last_not_close"] = row.get("last")
        out.append(
            FuturesContract(
                family=family,
                root=root,
                exchange=exchange,
                contract_month=contract_month,
                trade_date=effective_date,
                settlement=settle,
                close=close,
                volume=_num(row.get("volume")),
                open_interest=_num(row.get("openInterest") or row.get("open_interest")),
                source="cme_public",
                price_type="futures_settlement" if settle is not None else "futures_close",
                unknown_month=unknown,
                meta=meta,
            )
        )
    return out


def _shift_month(year: int, month: int, delta: int) -> tuple[int, int]:
    total = year * 12 + (month - 1) + delta
    new_year, month0 = divmod(total, 12)
    return new_year, month0 + 1


def _previous_trading_days(day: date, count: int) -> date:
    current = day
    for _ in range(count):
        current = previous_trading_day("US", current)
    return current


def _last_calendar_day(year: int, month: int) -> date:
    next_year, next_month = _shift_month(year, month, 1)
    return date(next_year, next_month, 1) - timedelta(days=1)


def _last_trading_day_of_month(year: int, month: int) -> date:
    day = _last_calendar_day(year, month)
    while not is_trading_day("US", day):
        day -= timedelta(days=1)
    return day


def _last_trade_date(year: int, month: int, expiry_rule: str) -> date:
    if expiry_rule == "wti":
        prev_year, prev_month = _shift_month(year, month, -1)
        target = date(prev_year, prev_month, 25)
        if not is_trading_day("US", target):
            target = previous_trading_day("US", target)
        return _previous_trading_days(target, 3)
    if expiry_rule == "brent":
        prev_year, prev_month = _shift_month(year, month, -2)
        day = _last_calendar_day(prev_year, prev_month)
        while not is_trading_day("UK", day):
            day -= timedelta(days=1)
        if month == 2:
            day = previous_trading_day("UK", day)
        return day
    if expiry_rule == "natgas":
        first = date(year, month, 1)
        return _previous_trading_days(first, 3)
    if expiry_rule == "grain":
        return previous_trading_day("US", date(year, month, 15))
    if expiry_rule == "copper":
        last = _last_trading_day_of_month(year, month)
        return _previous_trading_days(last, 2)
    raise ValueError(f"unknown expiry rule: {expiry_rule}")


def nearest_yahoo_contract_months(
    family: str, trade_date: date, *, count: int = 3
) -> list[tuple[str, str]]:
    """Return nearest unexpired listed ``(YYYY-MM, yahoo_symbol)`` pairs."""
    spec = YAHOO_CONTRACT_SPECS.get(family)
    if spec is None:
        return []
    listed_months = set(spec["months"])
    base = trade_date.year * 12 + (trade_date.month - 1)
    out: list[tuple[str, str]] = []
    for offset in range(-2, 49):
        year, month0 = divmod(base + offset, 12)
        month = month0 + 1
        if month not in listed_months:
            continue
        expiry = _last_trade_date(year, month, str(spec["expiry"]))
        # Treat the last trading day itself as expired for a new report/roll;
        # never roll back into an expiring near month.
        if trade_date >= expiry:
            continue
        contract_month = f"{year:04d}-{month:02d}"
        symbol = (
            f"{spec['root']}{_MONTH_CODES_BY_NUM[month]}"
            f"{year % 100:02d}{spec['suffix']}"
        )
        out.append((contract_month, symbol))
        if len(out) >= count:
            break
    return out


def _payload_timezone_name(payload: dict[str, Any], exchange: str) -> str:
    try:
        first = (payload.get("chart") or {}).get("result")[0]
        meta = first.get("meta") or {}
        tz_name = meta.get("exchangeTimezoneName") if isinstance(meta, dict) else None
        if tz_name:
            ZoneInfo(str(tz_name))
            return str(tz_name)
    except Exception:  # noqa: BLE001 - fall back to exchange default
        pass
    return _EXCHANGE_TIMEZONES.get(exchange.upper(), "America/New_York")


def parse_yahoo_contract_daily_bars(
    payload: dict[str, Any], exchange: str
) -> list[tuple[date, float]]:
    """Parse formal daily close bars using the payload/exchange local date."""
    if not isinstance(payload, dict):
        return []
    chart = payload.get("chart") or {}
    if not isinstance(chart, dict):
        return []
    error = chart.get("error")
    if error not in (None, {}, [], ""):
        return []
    result = chart.get("result") or []
    if not isinstance(result, list) or not result or not isinstance(result[0], dict):
        return []
    first = result[0]
    meta = first.get("meta") or {}
    if isinstance(meta, dict):
        granularity = meta.get("dataGranularity")
        if granularity not in (None, "") and str(granularity).lower() not in ("1d", "1day"):
            return []
    timestamps = first.get("timestamp") or []
    quotes = ((first.get("indicators") or {}).get("quote") or [])
    if not isinstance(quotes, list) or not quotes or not isinstance(quotes[0], dict):
        return []
    closes = quotes[0].get("close") or []
    tz_name = _payload_timezone_name(payload, exchange)
    tz = ZoneInfo(tz_name)
    by_date: dict[date, float] = {}
    for ts_raw, close_raw in zip(timestamps, closes, strict=False):
        ts_val = _num(ts_raw)
        close = _num(close_raw)
        if ts_val is None or close is None or close <= 0:
            continue
        if ts_val > 1e12:
            ts_val /= 1000.0
        try:
            local_date = datetime.fromtimestamp(ts_val, tz=tz).date()
        except (OverflowError, OSError, ValueError):
            continue
        by_date[local_date] = close
    return sorted(by_date.items())


class CmeFuturesFetcher:
    def __init__(self, http: HttpClient | None = None, *, max_lookback_sessions: int = 10):
        self.http = http or HttpClient()
        self.max_lookback_sessions = max(1, int(max_lookback_sessions))
        self._last_http_status: int | None = None
        self._last_http_hard_failure = False

    def _request_payload(self, product_id: int, trade_date: date) -> dict[str, Any] | None:
        url = f"https://www.cmegroup.com/CmeWS/mvc/Settlements/Futures/Settlements/{product_id}"
        self._last_http_status = None
        self._last_http_hard_failure = False
        try:
            resp = self.http.get(
                url,
                params={"tradeDate": trade_date.strftime("%Y%m%d"), "pageSize": 100},
                headers={"Accept": "application/json", "Referer": "https://www.cmegroup.com/"},
            )
            try:
                self._last_http_status = int(getattr(resp, "status", 0) or 0)
            except (TypeError, ValueError):
                self._last_http_status = None
            if resp.status != 200:
                return None
            payload = resp.json()
            if isinstance(payload, list):
                return {"settlements": payload}
            if not isinstance(payload, dict):
                return None
            return payload
        except Exception:  # noqa: BLE001 - best effort source
            self._last_http_hard_failure = True
            return None

    def _request_yahoo_contract_chart(self, symbol: str) -> dict[str, Any] | None:
        encoded = urllib.parse.quote(symbol, safe="")
        url = (
            f"https://query1.finance.yahoo.com/v8/finance/chart/{encoded}"
            "?range=10d&interval=1d&includePrePost=false&events=div%2Csplit"
        )
        try:
            resp = self.http.get(url, headers={"Accept": "application/json"})
            if resp.status != 200:
                return None
            payload = resp.json()
            if not isinstance(payload, dict):
                return None
            result = ((payload.get("chart") or {}).get("result") or [None])[0]
            if not isinstance(result, dict):
                return None
            meta = result.get("meta") or {}
            if isinstance(meta, dict) and meta.get("symbol"):
                if str(meta.get("symbol")).upper() != symbol.upper():
                    return None
            return payload
        except Exception:  # noqa: BLE001 - best effort source
            return None

    def _fetch_yahoo_contracts(
        self,
        family: str,
        root: str,
        exchange: str,
        trade_date: date,
    ) -> list[FuturesContract]:
        spec = YAHOO_CONTRACT_SPECS.get(family)
        if spec is None:
            return []
        if (root or "").strip().upper() != str(spec["root"]).upper():
            return []
        if (exchange or "").strip().upper() != str(spec["exchange"]).upper():
            return []
        if not is_trading_day("US", trade_date):
            return []
        contracts = nearest_yahoo_contract_months(family, trade_date, count=3)
        if not contracts:
            return []
        prev_date = previous_trading_day("US", trade_date)
        latest_rows: list[FuturesContract] = []
        prev_rows: list[FuturesContract] = []
        for contract_month, symbol in contracts:
            payload = self._request_yahoo_contract_chart(symbol)
            if payload is None:
                break
            bars = dict(parse_yahoo_contract_daily_bars(payload, exchange))
            current_close = bars.get(trade_date)
            previous_close = bars.get(prev_date)
            if current_close is None or previous_close is None:
                break
            if current_close <= 0 or previous_close <= 0:
                break
            tz_name = _payload_timezone_name(payload, exchange)
            common_meta: dict[str, Any] = {
                "yahoo_symbol": symbol,
                "exchange_timezone": tz_name,
                "requested_trade_date": trade_date.isoformat(),
                "previous_trade_date": prev_date.isoformat(),
                "interval": "1d",
                "include_prepost": False,
                "close_not_settlement": True,
            }
            latest_rows.append(
                FuturesContract(
                    family=family,
                    root=root,
                    exchange=exchange,
                    contract_month=contract_month,
                    trade_date=trade_date,
                    settlement=None,
                    close=current_close,
                    source="yahoo_specific_contract_close",
                    price_type="futures_close",
                    unknown_month=False,
                    meta={
                        **common_meta,
                        "local_trade_date": trade_date.isoformat(),
                        "previous_close": previous_close,
                    },
                )
            )
            prev_rows.append(
                FuturesContract(
                    family=family,
                    root=root,
                    exchange=exchange,
                    contract_month=contract_month,
                    trade_date=prev_date,
                    settlement=None,
                    close=previous_close,
                    source="yahoo_specific_contract_close",
                    price_type="futures_close",
                    unknown_month=False,
                    meta={
                        **common_meta,
                        "local_trade_date": prev_date.isoformat(),
                        "next_close": current_close,
                    },
                )
            )
        return latest_rows + prev_rows

    def fetch_family(
        self,
        family: str,
        root: str,
        exchange: str,
        trade_date: date,
    ) -> list[FuturesContract]:
        product_id = CME_PRODUCT_IDS.get(family)
        if product_id is None:
            return []
        candidate = trade_date
        latest_date: date | None = None
        latest_contracts: list[FuturesContract] = []
        seen: set[date] = set()
        for _ in range(self.max_lookback_sessions):
            if candidate in seen:
                break
            seen.add(candidate)
            payload = self._request_payload(product_id, candidate)
            if payload is not None:
                parsed = parse_cme_settlements(payload, family, root, exchange, candidate)
                if parsed:
                    latest_date = parsed[0].trade_date
                    latest_contracts = parsed
                    break
            status = self._last_http_status
            if (
                self._last_http_hard_failure
                or (status is not None and status >= 400)
            ):
                # Official endpoint rejected/unreachable: stop burning requests
                # on ten lookback dates per family and fall back immediately.
                break
            candidate = previous_trading_day("US", candidate)
        if not latest_contracts or latest_date is None:
            return self._fetch_yahoo_contracts(family, root, exchange, trade_date)
        # Fetch the previous formal US trading session for same-month/type
        # prior values; never assume the report date itself is a trade date.
        prev_date = previous_trading_day("US", latest_date)
        prev_contracts: list[FuturesContract] = []
        payload = self._request_payload(product_id, prev_date)
        if payload is not None:
            parsed_prev = parse_cme_settlements(payload, family, root, exchange, prev_date)
            # Only accept records whose verified/requested date is the previous
            # session; this rejects endpoints that ignore tradeDate and repeat
            # the latest session.
            prev_contracts = [c for c in parsed_prev if c.trade_date == prev_date]
        return latest_contracts + prev_contracts
