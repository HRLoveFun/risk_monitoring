"""FRED fetcher with optional keyed official observations API.

For US Treasury yield series, a configured FRED_API_KEY tries the official
FRED observations API first, then falls back to the keyless fredgraph.csv and
the official U.S. Treasury daily yield-curve CSV. Percent units are preserved
(e.g. DGS10 4.86 means 4.86%, not 0.0486).
"""

from __future__ import annotations

import csv
import io
import json
import math
import os
from datetime import UTC, date, datetime, timedelta
from typing import Any

from daily_report.fetchers.http import HttpClient
from daily_report.fetchers.yahoo import FetchResult

_FRED_URL = "https://fred.stlouisfed.org/graph/fredgraph.csv"
_FRED_API_URL = "https://api.stlouisfed.org/fred/series/observations"
_FRED_API_LOOKBACK_DAYS = 800
FRED_API_TREASURY_SERIES = frozenset(
    {"DGS3MO", "DGS2", "DGS5", "DGS10", "DGS30"}
)
_TREASURY_URL = (
    "https://home.treasury.gov/resource-center/data-chart-center/"
    "interest-rates/daily-treasury-rates.csv/{year}/all"
)
_ACM_URL = (
    "https://www.newyorkfed.org/medialibrary/media/research/"
    "data_indicators/ACMTermPremium.xls"
)
_ACM_MAX_BYTES = 12_000_000
_ACM_MIN_HISTORY_YEARS = 2

TREASURY_SERIES_COLUMNS: dict[str, str] = {
    "DGS1MO": "1 Mo",
    "DGS3MO": "3 Mo",
    "DGS6MO": "6 Mo",
    "DGS1": "1 Yr",
    "DGS2": "2 Yr",
    "DGS3": "3 Yr",
    "DGS5": "5 Yr",
    "DGS7": "7 Yr",
    "DGS10": "10 Yr",
    "DGS20": "20 Yr",
    "DGS30": "30 Yr",
}


def _finite_float(value: Any) -> float | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        num = float(str(value).strip().replace(",", ""))
    except (TypeError, ValueError):
        return None
    return num if math.isfinite(num) else None


def parse_fred_csv(text: str) -> list[tuple[date, float]]:
    out: dict[date, float] = {}
    reader = csv.reader(io.StringIO(text or ""))
    rows = list(reader)
    for row in rows[1:]:
        if len(row) < 2:
            continue
        d, v = row[0].strip(), row[1].strip()
        if not d or v in ("", ".", "NA", "N/A", "NaN"):
            continue
        value = _finite_float(v)
        if value is None:
            continue
        try:
            out[date.fromisoformat(d[:10])] = value
        except ValueError:
            continue
    return sorted(out.items())


def parse_fred_api_json(
    text: str, *, as_of: date | None = None
) -> list[tuple[date, float]]:
    try:
        payload = json.loads(text or "")
    except (TypeError, ValueError):
        return []
    if not isinstance(payload, dict):
        return []
    rows = payload.get("observations")
    if not isinstance(rows, list):
        return []
    out: dict[date, float] = {}
    for row in rows:
        if not isinstance(row, dict):
            continue
        raw_date = row.get("date")
        if not isinstance(raw_date, str):
            continue
        try:
            d = date.fromisoformat(raw_date.strip()[:10])
        except ValueError:
            continue
        if as_of is not None and d > as_of:
            continue
        value = _finite_float(row.get("value"))
        if value is None:
            continue
        out[d] = value
    return sorted(out.items())


def _parse_treasury_date(raw: str) -> date | None:
    s = (raw or "").strip().strip('"')
    if not s:
        return None
    for fmt in ("%m/%d/%Y", "%Y-%m-%d", "%m/%d/%y"):
        try:
            return datetime.strptime(s, fmt).date()
        except ValueError:
            continue
    return None


def parse_treasury_yield_csv(text: str, series_id: str) -> list[tuple[date, float]]:
    """Parse Treasury daily yield curve CSV for a series id or column name."""
    column = TREASURY_SERIES_COLUMNS.get(series_id, series_id)
    rows = list(csv.reader(io.StringIO(text or "")))
    if not rows:
        return []
    header = [h.strip().lstrip("\ufeff") for h in rows[0]]
    lowered = [h.casefold() for h in header]
    if "date" not in lowered:
        return []
    date_idx = lowered.index("date")
    wanted = column.strip().casefold()
    if wanted not in lowered:
        return []
    value_idx = lowered.index(wanted)
    out: dict[date, float] = {}
    for row in rows[1:]:
        if len(row) <= max(date_idx, value_idx):
            continue
        trade_date = _parse_treasury_date(row[date_idx])
        if trade_date is None:
            continue
        raw = row[value_idx].strip()
        if raw in ("", ".", "NA", "N/A", "NaN", "null", "-"):
            continue
        value = _finite_float(raw)
        if value is None:
            continue
        out[trade_date] = value
    return sorted(out.items())


def _parse_acm_date(value: Any) -> date | None:
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    s = str(value or "").strip()
    if not s:
        return None
    for fmt in ("%d-%b-%Y", "%Y-%m-%d", "%m/%d/%Y", "%m/%d/%y"):
        try:
            return datetime.strptime(s, fmt).date()
        except ValueError:
            continue
    return None


def parse_acm_term_premium_xls(
    data: bytes, *, today: date | None = None
) -> list[tuple[date, float]]:
    """Read ACM Daily ACMTP10 from the NY Fed xls in memory, preserving %."""
    import xlrd  # type: ignore

    today = today or datetime.now(UTC).date()
    book = xlrd.open_workbook(file_contents=data, on_demand=True)
    sheet = None
    names = book.sheet_names() if hasattr(book, "sheet_names") else []
    for name in names:
        if str(name).strip().lower() == "acm daily":
            sheet = book.sheet_by_name(name)
            break
    if sheet is None:
        return []
    header_row = None
    date_col = value_col = None
    for r in range(min(int(sheet.nrows), 25)):
        cells = [str(sheet.cell_value(r, c) or "").strip() for c in range(int(sheet.ncols))]
        lowered = [c.casefold() for c in cells]
        if "date" in lowered and "acmtp10" in lowered:
            header_row = r
            date_col = lowered.index("date")
            value_col = lowered.index("acmtp10")
            break
    if header_row is None or date_col is None or value_col is None:
        return []
    out: dict[date, float] = {}
    for r in range(header_row + 1, int(sheet.nrows)):
        d = _parse_acm_date(sheet.cell_value(r, date_col))
        if d is None or d > today:
            continue
        raw = sheet.cell_value(r, value_col)
        if isinstance(raw, bool):
            continue
        value = _finite_float(raw)
        if value is None or abs(value) > 100:
            continue
        out[d] = value
    return sorted(out.items())


class FredFetcher:
    def __init__(self, http: HttpClient | None = None):
        self.http = http or HttpClient()

    def _fetch_treasury_history(
        self,
        series_id: str,
        errors: list[str],
        *,
        as_of: date | None = None,
    ) -> FetchResult | None:
        column = TREASURY_SERIES_COLUMNS.get(series_id)
        if column is None:
            return None
        anchor_year = (as_of or datetime.now(UTC).date()).year
        merged: dict[date, float] = {}
        urls: list[str] = []
        for year in (anchor_year, anchor_year - 1):
            url = _TREASURY_URL.format(year=year)
            params = {
                "type": "daily_treasury_yield_curve",
                "field_tdr_date_value": str(year),
                "page": "",
                "_format": "csv",
            }
            try:
                resp = self.http.get(
                    url, headers={"Accept": "text/csv"}, params=params
                )
                if resp.status != 200:
                    errors.append(f"treasury{year}:HTTP{resp.status}")
                    continue
                bars = parse_treasury_yield_csv(resp.text, series_id)
                if not bars:
                    errors.append(f"treasury{year}:empty")
                    continue
                for trade_date, value in bars:
                    if as_of is not None and trade_date > as_of:
                        continue
                    merged[trade_date] = value
                urls.append(url)
            except Exception as exc:  # noqa: BLE001
                errors.append(f"treasury{year}:{type(exc).__name__}")
        if not merged:
            return None
        return FetchResult(
            bars=sorted(merged.items()),
            source="treasury",
            status="ok",
            meta={
                "series": series_id,
                "provider": "us_treasury",
                "column": column,
                "unit": "percent",
                "scale": 1,
                "url": urls[-1] if urls else "",
                "urls": urls,
            },
        )

    def _fetch_acm_term_premium(
        self, series_id: str, errors: list[str], *, as_of: date | None = None
    ) -> FetchResult | None:
        get_bytes = getattr(self.http, "get_bytes", None)
        if not callable(get_bytes):
            errors.append("acm:get_bytes_unavailable")
            return None
        try:
            raw = get_bytes(_ACM_URL, headers={"Accept": "application/vnd.ms-excel"})
            if not isinstance(raw, (bytes, bytearray)):
                errors.append("acm:non_bytes")
                return None
            if not raw:
                errors.append("acm:empty")
                return None
            if len(raw) > _ACM_MAX_BYTES:
                errors.append("acm:too_large")
                return None
            target_date = as_of or datetime.now(UTC).date()
            bars = parse_acm_term_premium_xls(bytes(raw), today=target_date)
            bars = [(d, v) for d, v in bars if d <= target_date]
            if not bars:
                errors.append("acm:empty_after_parse")
                return None
            latest = bars[-1][0]
            lag_days = max(0, (target_date - latest).days)
            history_start = bars[0][0]
            at_least_two_years = (
                latest.year - history_start.year > _ACM_MIN_HISTORY_YEARS
                or (
                    latest.year - history_start.year == _ACM_MIN_HISTORY_YEARS
                    and (latest.month, latest.day) >= (history_start.month, history_start.day)
                )
            )
            return FetchResult(
                bars=bars,
                source="nyfed_acm",
                status="ok",
                meta={
                    "series": series_id,
                    "provider": "nyfed_acm",
                    "url": _ACM_URL,
                    "unit": "percent",
                    "scale": 1,
                    "latest_date": latest.isoformat(),
                    "lag_days": lag_days,
                    "stale": lag_days > 7,
                    "as_of": target_date.isoformat(),
                    "history_start": history_start.isoformat(),
                    "at_least_two_years": at_least_two_years,
                },
            )
        except Exception as exc:  # noqa: BLE001
            errors.append(f"acm:{type(exc).__name__}")
            return None

    def _fetch_free_fred_csv(
        self, series_id: str, errors: list[str], *, as_of: date | None = None
    ) -> FetchResult | None:
        try:
            resp = self.http.get(_FRED_URL, params={"id": series_id})
            if resp.status != 200:
                errors.append(f"fred:HTTP{resp.status}")
            else:
                bars = parse_fred_csv(resp.text)
                if as_of is not None and series_id in FRED_API_TREASURY_SERIES:
                    bars = [(d, v) for d, v in bars if d <= as_of]
                if bars:
                    return FetchResult(
                        bars=bars,
                        source="fred",
                        status="ok",
                        meta={"series": series_id},
                    )
                errors.append("fred:empty")
        except Exception as exc:  # noqa: BLE001
            errors.append(f"fred:{type(exc).__name__}")
        return None

    def _fetch_fred_api(
        self, series_id: str, errors: list[str], *, as_of: date | None = None
    ) -> FetchResult | None:
        api_key = os.environ.get("FRED_API_KEY", "").strip()
        if not api_key:
            return None
        end = as_of or datetime.now(UTC).date()
        start = end - timedelta(days=_FRED_API_LOOKBACK_DAYS)
        params = {
            "series_id": series_id,
            "api_key": api_key,
            "file_type": "json",
            "observation_start": start.isoformat(),
            "observation_end": end.isoformat(),
            "sort_order": "asc",
        }
        try:
            resp = self.http.get(_FRED_API_URL, params=params)
            if resp.status != 200:
                errors.append(f"fred_api:HTTP{resp.status}")
                return None
            bars = parse_fred_api_json(resp.text, as_of=end)
            if not bars:
                errors.append("fred_api:empty")
                return None
        except Exception as exc:  # noqa: BLE001
            errors.append(f"fred_api:{type(exc).__name__}")
            return None
        return FetchResult(
            bars=bars,
            source="fred_api",
            status="ok",
            meta={
                "series": series_id,
                "provider": "fred_api",
                "unit": "percent",
                "scale": 1,
                "as_of": end.isoformat(),
            },
        )

    def _refresh_lagging_fred_result(
        self,
        primary: FetchResult,
        series_id: str,
        as_of: date,
    ) -> FetchResult:
        """Append only newer observations, preserving gaps and earlier values."""
        bars = list(primary.bars)
        latest_source = primary
        fallbacks = [self._fetch_treasury_history]
        if primary.source == "fred_api":
            fallbacks.append(self._fetch_free_fred_csv)
        for fetch in fallbacks:
            latest = bars[-1][0]
            if latest >= as_of:
                break
            result = fetch(series_id, [], as_of=as_of)
            if result is None:
                continue
            new_bars = [(d, v) for d, v in result.bars if latest < d <= as_of]
            if new_bars:
                bars.extend(new_bars)
                latest_source = result
        if latest_source is primary:
            return primary
        meta = dict(primary.meta or {})
        meta["provider"] = (latest_source.meta or {}).get("provider") or latest_source.source
        meta["lag_filled_from"] = latest_source.source
        meta["history_source"] = primary.source
        return FetchResult(bars=bars, source=latest_source.source, status="ok", meta=meta)

    def fetch_history(
        self, series_id: str, *, as_of: date | None = None
    ) -> FetchResult:
        errors: list[str] = []
        if series_id == "ACMTP10":
            acm = self._fetch_acm_term_premium(series_id, errors, as_of=as_of)
            if acm is not None:
                return acm
            return FetchResult(
                bars=[],
                source="nyfed_acm",
                status="not_available",
                error=";".join(errors),
                meta={"series": series_id, "url": _ACM_URL},
            )
        if series_id in FRED_API_TREASURY_SERIES:
            api = self._fetch_fred_api(series_id, errors, as_of=as_of)
            if api is not None:
                if as_of is not None and api.bars and api.bars[-1][0] < as_of:
                    api = self._refresh_lagging_fred_result(api, series_id, as_of)
                return api
        free = self._fetch_free_fred_csv(series_id, errors, as_of=as_of)
        if free is not None:
            if (
                series_id in FRED_API_TREASURY_SERIES
                and as_of is not None
                and free.bars
                and free.bars[-1][0] < as_of
            ):
                return self._refresh_lagging_fred_result(free, series_id, as_of)
            return free
        if series_id in TREASURY_SERIES_COLUMNS:
            fallback = self._fetch_treasury_history(series_id, errors, as_of=as_of)
            if fallback is not None:
                return fallback
        return FetchResult(
            bars=[],
            source="fred",
            status="not_available",
            error=";".join(errors),
            meta={"series": series_id},
        )
