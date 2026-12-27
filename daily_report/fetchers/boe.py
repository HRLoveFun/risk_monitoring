"""Bank of England UK rates: IADB 10y nominal par yield and OIS spot curve.

Conservative free official sources only. Visibility follows the next London
working-day noon publication schedule with the announced 2026-12-18 to
2027-01-04 suspension; backfills never see observations that would have been
published later. No monthly proxy or other-source substitution.
"""

from __future__ import annotations

import csv
import io
import math
import re
import threading
import zipfile
from datetime import UTC, date, datetime, time, timedelta
from typing import Any
from zoneinfo import ZoneInfo

from daily_report.calendar import is_trading_day, previous_trading_day
from daily_report.fetchers.http import HttpClient
from daily_report.fetchers.yahoo import FetchResult

LONDON = ZoneInfo("Europe/London")
IADB_CODE = "IUDMNPY"
IADB_BASE = "https://www.bankofengland.co.uk/boeapps/database/_iadb-fromshowcolumns.asp"
OIS_URLS = (
    "https://www.bankofengland.co.uk/-/media/boe/files/statistics/yield-curves/latest-yield-curve-data.zip",
    "https://www.bankofengland.co.uk/-/media/boe/files/statistics/yield-curves/oisddata.zip",
)
OIS_TENORS = {
    "uk_sonia_ois_1y": "1Y",
    "uk_sonia_ois_2y": "2Y",
    "uk_sonia_ois_5y": "5Y",
    "uk_sonia_ois_10y": "10Y",
}
OIS_SYMBOLS = {f"UK_SONIA_OIS_{t}": t for t in ("1Y", "2Y", "5Y", "10Y")}
MAX_ZIP_BYTES = 16 * 1024 * 1024
MAX_ZIP_ENTRIES = 120
MAX_ZIP_TOTAL = 60_000_000
MAX_ENTRY_BYTES = 25_000_000
SUSPEND_START = date(2026, 12, 18)
SUSPEND_END = date(2027, 1, 4)

_MONTHS = ("Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec")
_LOCKS_GUARD = threading.Lock()
_FALLBACK_LOCKS: dict[str, threading.RLock] = {}


def _finite(v: Any) -> float | None:
    if v is None or isinstance(v, bool):
        return None
    try:
        n = float(str(v).strip().replace(",", "")) if isinstance(v, str) else float(v)
    except (TypeError, ValueError):
        return None
    return n if math.isfinite(n) else None


def _parse_date(value: Any) -> date | None:
    if value is None or value == "":
        return None
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    s = str(value).strip().strip('"')
    if not s:
        return None
    for fmt in ("%Y-%m-%d", "%d %b %Y", "%d %B %Y", "%d-%b-%Y", "%d/%m/%Y", "%m/%d/%Y"):
        try:
            return datetime.strptime(s, fmt).date()
        except ValueError:
            continue
    num = _finite(s)
    if num is not None and 20000 <= num <= 60000:
        return date(1899, 12, 30) + timedelta(days=int(num))
    return None


def _next_london_working_day(d: date) -> date:
    cur = d + timedelta(days=1)
    for _ in range(15):
        if is_trading_day("UK", cur):
            return cur
        cur += timedelta(days=1)
    return cur


def release_time_utc(obs_date: date) -> datetime:
    """Conservative visibility time: next London working day noon, with the
    2026-12-18-after to 2027-01-04 BoE publication suspension applied."""
    pub_day = _next_london_working_day(obs_date)
    if SUSPEND_START < pub_day < SUSPEND_END:
        pub_day = SUSPEND_END
    return datetime.combine(pub_day, time(12, 0), tzinfo=LONDON).astimezone(UTC)


def _visible_bars(
    bars: list[tuple[date, float]], as_of: date, now_utc: datetime | None
) -> list[tuple[date, float]]:
    # Snapshot/freeze visibility is anchored to the original report session,
    # not to a later backfill wall clock.
    cutoff = datetime.combine(as_of + timedelta(days=1), time(0, 0), tzinfo=UTC)
    if now_utc is not None:
        n = now_utc if now_utc.tzinfo else now_utc.replace(tzinfo=UTC)
        cutoff = min(cutoff, n.astimezone(UTC))
    return [
        (d, v) for d, v in bars
        if d <= as_of and release_time_utc(d) <= cutoff
    ]


def parse_boe_iadb_csv(text: str, series_code: str = IADB_CODE) -> list[tuple[date, float]]:
    rows = list(csv.reader(io.StringIO((text or "").lstrip("\ufeff"))))
    code = series_code.strip().upper()
    header_idx = date_col = val_col = None
    for i, row in enumerate(rows[:30]):
        norm = [str(c).strip().strip('"').lstrip("\ufeff").upper() for c in row]
        if code in norm:
            if "DATE" not in norm:
                return []
            idx_code = norm.index(code)
            if any(
                j not in (norm.index("DATE"), idx_code) and re.fullmatch(r"[A-Z0-9]{3,12}", c)
                and c not in ("", "DATE", "VALUE")
                for j, c in enumerate(norm)
            ):
                return []
            header_idx, date_col, val_col = i, norm.index("DATE"), idx_code
            break
    if header_idx is None:
        return []
    out: dict[date, float] = {}
    for row in rows[header_idx + 1:]:
        if len(row) <= max(date_col, val_col):
            continue
        d = _parse_date(row[date_col])
        if d is None:
            continue
        raw = str(row[val_col]).strip()
        if raw in ("", ".", "NA", "N/A", "NaN", "null", "-", "n/a"):
            continue
        v = _finite(raw)
        if v is None:
            continue
        out[d] = v
    return sorted(out.items())


def _iadb_url(as_of: date) -> str:
    start = as_of - timedelta(days=450)  # at least 400 calendar days
    def fmt(d: date) -> str:
        return f"{d.day:02d}/{_MONTHS[d.month - 1]}/{d.year}"
    return (
        f"{IADB_BASE}?csv.x=yes&Datefrom={fmt(start)}&Dateto={fmt(as_of)}"
        f"&SeriesCodes={IADB_CODE}&CSVF=TN&UsingCodes=Y"
    )


def _norm_year(raw: Any) -> str | None:
    v = _finite(raw)
    if v is not None:
        for years, label in ((1, "1Y"), (2, "2Y"), (5, "5Y"), (10, "10Y")):
            if abs(v - years) < 1e-9:
                return label
        return None
    s = re.sub(r"\s+", "", str(raw or "").lower())
    m = re.fullmatch(r"(1|2|5|10)(y|yr|yrs|year|years)?", s)
    return f"{m.group(1)}Y" if m else None


def _is_standard_ois_sheet(name: str) -> bool:
    norm = re.sub(r"\s+", " ", str(name or "").strip().lower())
    if any(k in norm for k in ("short end", "forward", "fwd")):
        return False
    return bool(re.fullmatch(r"\d+\s*\.\s*(?:ois\s+)?spot\s+curve", norm))


def _convert_cell_date(v: Any) -> date | None:
    if isinstance(v, datetime):
        return v.date()
    if isinstance(v, date):
        return v
    if isinstance(v, (int, float)) and not isinstance(v, bool):
        if 20000 <= float(v) <= 60000:
            return date(1899, 12, 30) + timedelta(days=int(float(v)))
        return None
    return _parse_date(v)


def _parse_standard_ois_rows(rows: list[list[Any]]) -> dict[str, list[tuple[date, float]]]:
    header_idx = None
    tenor_cols: dict[str, int] = {}
    forced_date_col: int | None = None
    # Primary path: a header row containing a Years label.
    for i, row in enumerate(rows[:20]):
        cells = [str(c).strip().lower() if c is not None else "" for c in row]
        joined = " ".join(cells)
        if any(k in joined for k in ("short end", "forward", "fwd")):
            return {}
        label_cols = [j for j, c in enumerate(cells) if c in ("year", "years") or "years" in c]
        if not label_cols:
            continue
        label_col = label_cols[0]
        tcols: dict[str, int] = {}
        for j in range(label_col + 1, len(row)):
            tenor = _norm_year(row[j])
            if tenor and tenor not in tcols:
                tcols[tenor] = j
        if tcols:
            header_idx, tenor_cols = i, tcols
            break
    # Official numeric tenor rows may have no "Years" text (A may be blank).
    # Strictly check rows 3-6: B onward must be a strictly increasing positive
    # year sequence, hit multiple target tenors, and A must carry valid dates.
    if header_idx is None:
        for i in range(2, min(6, len(rows))):
            row = rows[i]
            if not row:
                continue
            joined = " ".join(str(c).strip().lower() for c in row if c is not None)
            if any(k in joined for k in ("short end", "forward", "fwd")):
                return {}
            seq: list[tuple[int, float]] = []
            for j in range(1, len(row)):
                c = row[j]
                if c is None or (isinstance(c, str) and not c.strip()):
                    continue
                v = _finite(c)
                if v is None or v <= 0:
                    seq = []
                    break
                seq.append((j, v))
            if len(seq) < 2:
                continue
            if any(seq[k][1] <= seq[k - 1][1] for k in range(1, len(seq))):
                continue
            tcols = {}
            for j, v in seq:
                tenor = _norm_year(v)
                if tenor and tenor not in tcols:
                    tcols[tenor] = j
            if len(tcols) < 2:
                continue
            # A-column dates must be valid below the header/date-label row.
            if not any(
                len(r) > 0 and _convert_cell_date(r[0]) is not None
                for r in rows[i + 2:]
            ):
                continue
            header_idx, tenor_cols, forced_date_col = i, tcols, 0
            break
    if header_idx is None or not tenor_cols:
        return {}
    data_start = header_idx + 2  # row after header may be Date/blank
    if data_start > len(rows):
        return {}
    date_col = forced_date_col
    if date_col is None:
        date_candidates: dict[int, int] = {}
        max_cols = max((len(r) for r in rows[data_start:data_start + 30]), default=0)
        for col in range(max_cols):
            count = 0
            for row in rows[data_start:data_start + 30]:
                if col < len(row) and _convert_cell_date(row[col]) is not None:
                    count += 1
            if count:
                date_candidates[col] = count
        if not date_candidates:
            return {}
        date_col = max(date_candidates, key=lambda c: (date_candidates[c], -c))
    out: dict[str, list[tuple[date, float]]] = {t: [] for t in tenor_cols}
    for row in rows[data_start:]:
        if date_col >= len(row):
            continue
        d = _convert_cell_date(row[date_col])
        if d is None:
            continue
        for tenor, col in tenor_cols.items():
            if col >= len(row):
                continue
            v = _finite(row[col])
            if v is None:
                continue
            out[tenor].append((d, v))
    return {t: sorted(vals) for t, vals in out.items() if vals}


def _workbook_sheets_xlsx(blob: bytes) -> dict[str, list[list[Any]]]:
    from openpyxl import load_workbook

    wb = load_workbook(io.BytesIO(blob), read_only=True, data_only=True)
    try:
        sheets: dict[str, list[list[Any]]] = {}
        for ws in wb.worksheets:
            if not _is_standard_ois_sheet(ws.title):
                continue
            rows = [list(r) for r in ws.iter_rows(values_only=True)]
            sheets[ws.title] = rows
        return sheets
    finally:
        wb.close()


def _workbook_sheets_xls(blob: bytes) -> dict[str, list[list[Any]]]:
    import xlrd

    book = xlrd.open_workbook(file_contents=blob)
    sheets: dict[str, list[list[Any]]] = {}
    for sheet in book.sheets():
        if not _is_standard_ois_sheet(sheet.name):
            continue
        rows: list[list[Any]] = []
        for r in range(sheet.nrows):
            row: list[Any] = []
            for c in range(sheet.ncols):
                cell = sheet.cell(r, c)
                if cell.ctype == xlrd.XL_CELL_DATE:
                    try:
                        row.append(xlrd.xldate_as_datetime(cell.value, book.datemode))
                    except Exception:
                        row.append(cell.value)
                else:
                    row.append(cell.value)
            rows.append(row)
        sheets[sheet.name] = rows
    return sheets


def _parse_ois_zip_blob(data: bytes | None = None) -> dict[str, list[tuple[date, float]]]:
    if data is None:
        return {}
    if len(data) > MAX_ZIP_BYTES:
        raise ValueError("zip_too_large")
    merged: dict[str, dict[date, float]] = {}
    with zipfile.ZipFile(io.BytesIO(data)) as zf:
        infos = zf.infolist()
        if len(infos) > MAX_ZIP_ENTRIES:
            raise ValueError("too_many_zip_entries")
        if sum(i.file_size for i in infos) > MAX_ZIP_TOTAL or any(i.file_size > MAX_ENTRY_BYTES for i in infos):
            raise ValueError("zip_entry_too_large")
        for info in sorted(infos, key=lambda i: i.filename, reverse=True):
            if info.is_dir():
                continue
            low = info.filename.lower()
            if "ois" not in low:
                continue
            if any(k in low for k in ("short end", "forward", "fwd")):
                continue
            if not low.endswith((".xls", ".xlsx", ".xlsm")):
                continue
            blob = zf.read(info)
            if len(blob) > MAX_ENTRY_BYTES:
                continue
            try:
                sheets = (
                    _workbook_sheets_xls(blob)
                    if low.endswith(".xls")
                    else _workbook_sheets_xlsx(blob)
                )
            except Exception:
                continue
            for _sheet_name, rows in sheets.items():
                parsed = _parse_standard_ois_rows(rows)
                for tenor, bars in parsed.items():
                    bucket = merged.setdefault(tenor, {})
                    for d, v in bars:
                        # Newer zip worksheet/file wins on duplicate dates.
                        bucket.setdefault(d, v)
    return {
        tenor: sorted(bucket.items())
        for tenor, bucket in merged.items()
        if bucket
    }


def parse_ois_spot_zip(data: bytes) -> dict[str, list[tuple[date, float]]]:
    try:
        return _parse_ois_zip_blob(data=data)
    except Exception:
        return {}


class BoeFetcher:
    def __init__(self, http: HttpClient | None = None):
        self.http = http or HttpClient()

    def _cache_bucket(self) -> tuple[dict[Any, Any], dict[str, threading.RLock]]:
        with _LOCKS_GUARD:
            try:
                cache = getattr(self.http, "_boe_cache", None)
                locks = getattr(self.http, "_boe_locks", None)
                if not isinstance(cache, dict):
                    cache = {}
                    setattr(self.http, "_boe_cache", cache)
                if not isinstance(locks, dict):
                    locks = {}
                    setattr(self.http, "_boe_locks", locks)
                return cache, locks
            except Exception:
                return {}, _FALLBACK_LOCKS

    def _key_lock(self, key: Any, locks: dict[str, threading.RLock]) -> threading.RLock:
        name = repr(key)
        with _LOCKS_GUARD:
            lock = locks.get(name)
            if lock is None:
                lock = threading.RLock()
                locks[name] = lock
            return lock

    def fetch_gb10y(self, as_of: date, now_utc: datetime | None = None) -> FetchResult:
        if not hasattr(self.http, "get") or not callable(getattr(self.http, "get")):
            return FetchResult(bars=[], source="boe_iadb", status="not_available", error="http_get_unavailable")
        url = _iadb_url(as_of)
        key = ("iadb", url, as_of.isoformat(), now_utc.isoformat() if now_utc else None)
        cache, locks = self._cache_bucket()
        lock = self._key_lock(key, locks)
        with lock:
            if key in cache:
                return cache[key]
            try:
                resp = self.http.get(url, headers={"Accept": "text/csv"})
                if getattr(resp, "status", 0) != 200:
                    out = FetchResult(bars=[], source="boe_iadb", status="not_available", error=f"HTTP{getattr(resp, 'status', 0)}")
                    cache[key] = out
                    return out
                bars_all = parse_boe_iadb_csv(getattr(resp, "text", ""), IADB_CODE)
                if not bars_all:
                    out = FetchResult(bars=[], source="boe_iadb", status="not_available", error="empty_or_code_mismatch")
                    cache[key] = out
                    return out
                bars = _visible_bars(bars_all, as_of, now_utc)
                if not bars:
                    out = FetchResult(bars=[], source="boe_iadb", status="not_available", error="no_published_observation_at_cutoff")
                    cache[key] = out
                    return out
                cutoff = min(
                    datetime.combine(as_of + timedelta(days=1), time(0, 0), tzinfo=UTC),
                    now_utc.astimezone(UTC) if now_utc is not None else datetime.combine(as_of + timedelta(days=1), time(0, 0), tzinfo=UTC),
                )
                meta = {
                    "source": "boe_iadb",
                    "series": IADB_CODE,
                    "series_code": IADB_CODE,
                    "unit": "percent",
                    "symbol": "GB10Y",
                    "url": url,
                    "release_schedule": "next_london_working_day_noon",
                    "suspension": "2026-12-18_after_to_2027-01-04",
                    "visible_cutoff_utc": cutoff.isoformat(),
                    "latest_published_date": bars[-1][0].isoformat(),
                }
                out = FetchResult(bars=bars, source="boe_iadb", status="ok", meta=meta)
                cache[key] = out
                return out
            except Exception as exc:  # noqa: BLE001
                out = FetchResult(bars=[], source="boe_iadb", status="not_available", error=type(exc).__name__)
                cache[key] = out
                return out

    def _fetch_ois_series(
        self, as_of: date, now_utc: datetime | None, needed_tenor: str | None = None
    ) -> tuple[dict[str, list[tuple[date, float]]], str]:
        if not hasattr(self.http, "get_bytes") or not callable(getattr(self.http, "get_bytes")):
            return {}, "http_get_bytes_unavailable"
        cache, locks = self._cache_bucket()
        key = ("ois", as_of.isoformat(), now_utc.isoformat() if now_utc else None)
        lock = self._key_lock(key, locks)
        with lock:
            entry = cache.get(key)
            if not isinstance(entry, dict):
                entry = {"series": {}, "sources": {}, "tried": {}}
                cache[key] = entry
            series: dict[str, list[tuple[date, float]]] = entry["series"]
            sources: dict[str, str] = entry["sources"]
            tried: dict[str, str] = entry["tried"]
            last_error = "no_ois_spot_source"
            for url in OIS_URLS:
                if needed_tenor is not None and needed_tenor in series:
                    return series, sources.get(needed_tenor, url)
                if url in tried:
                    last_error = tried[url]
                    continue
                try:
                    try:
                        blob = self.http.get_bytes(url, headers={"Accept": "application/zip"})
                    except TypeError:
                        blob = self.http.get_bytes(url)
                    if not isinstance(blob, (bytes, bytearray)):
                        tried[url] = "invalid_zip_bytes"
                        last_error = tried[url]
                        continue
                    if len(blob) > MAX_ZIP_BYTES:
                        tried[url] = "zip_too_large"
                        last_error = tried[url]
                        continue
                    parsed_all = _parse_ois_zip_blob(data=bytes(blob))
                    if not parsed_all:
                        tried[url] = "no_verified_ois_spot_table"
                        last_error = tried[url]
                        continue
                    # URLs are ordered newest/latest first; fill missing dates or
                    # missing tenors from later historical packages on demand.
                    added_any = False
                    for tenor, bars_all in parsed_all.items():
                        bars = _visible_bars(bars_all, as_of, now_utc)
                        if not bars:
                            continue
                        bucket = series.setdefault(tenor, [])
                        by_date = {d: v for d, v in bucket}
                        before = len(by_date)
                        for d, v in bars:
                            if d not in by_date:
                                by_date[d] = v
                        if len(by_date) > before:
                            added_any = True
                        series[tenor] = sorted(by_date.items())
                        sources.setdefault(tenor, url)
                    tried[url] = ""
                    if added_any:
                        last_error = "no_published_ois_observation_at_cutoff"
                    else:
                        last_error = "no_new_visible_ois_data"
                except Exception as exc:  # noqa: BLE001
                    tried[url] = type(exc).__name__
                    last_error = tried[url]
            if needed_tenor is not None and needed_tenor in series:
                return series, sources.get(needed_tenor, OIS_URLS[0])
            if series:
                return series, sources.get(needed_tenor or "", OIS_URLS[-1])
            return {}, last_error

    def fetch_uk_ois(self, inst_id: str, as_of: date, now_utc: datetime | None = None) -> FetchResult:
        tenor = OIS_TENORS.get(inst_id.lower()) or OIS_SYMBOLS.get(inst_id.upper())
        if tenor is None:
            return FetchResult(bars=[], source="boe_ois", status="not_available", error="unknown_ois_tenor")
        series, meta_or_err = self._fetch_ois_series(as_of, now_utc, tenor)
        bars = series.get(tenor, [])
        if not bars:
            return FetchResult(bars=[], source="boe_ois", status="not_available", error=str(meta_or_err))
        cutoff = min(
            datetime.combine(as_of + timedelta(days=1), time(0, 0), tzinfo=UTC),
            now_utc.astimezone(UTC) if now_utc is not None else datetime.combine(as_of + timedelta(days=1), time(0, 0), tzinfo=UTC),
        )
        return FetchResult(
            bars=bars,
            source="boe_ois_spot",
            status="ok",
            meta={
                "source": "boe_ois_spot",
                "series": f"SONIA_OIS_{tenor}",
                "tenor": tenor,
                "unit": "percent",
                "url": meta_or_err,
                "table_identity": "OIS_spot_zero_coupon_percent",
                "release_schedule": "next_london_working_day_noon",
                "suspension": "2026-12-18_after_to_2027-01-04",
                "visible_cutoff_utc": cutoff.isoformat(),
                "latest_published_date": bars[-1][0].isoformat(),
            },
        )

    def fetch_history(
        self, inst_id: str, symbol: str, *, as_of: date, now_utc: datetime | None = None
    ) -> FetchResult:
        if symbol == "GB10Y":
            return self.fetch_gb10y(as_of, now_utc)
        if inst_id.lower() in OIS_TENORS or symbol.upper() in OIS_SYMBOLS:
            return self.fetch_uk_ois(inst_id if inst_id.lower() in OIS_TENORS else symbol, as_of, now_utc)
        return FetchResult(bars=[], source="boe", status="not_available", error="unsupported_uk_series")
