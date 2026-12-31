"""Rates fetchers: ChinaMoney (FR007/Shibor/IRS/NCD/policy) and global rates.

Free public endpoints only.  Endpoints that are unavailable or change format
are reported as ``not_available`` rather than fabricated.  OIS/meeting pricing
is never derived from OIS spreads; meeting probabilities require explicit
futures/forward inputs.
"""

from __future__ import annotations

import csv
import io
import math
import re
import threading
import weakref
from datetime import date, datetime, time, timedelta, timezone
from typing import Any

from daily_report.calendar import is_trading_day, market_timezone, previous_trading_day
from daily_report.fetchers.fred import FredFetcher
from daily_report.fetchers.http import HttpClient
from daily_report.fetchers.yahoo import FetchResult, YahooFetcher


def _parse_date(value: Any) -> date | None:
    if not value:
        return None
    m = re.search(r"(\d{4})[-/](\d{1,2})[-/](\d{1,2})", str(value))
    if not m:
        return None
    try:
        return date(int(m.group(1)), int(m.group(2)), int(m.group(3)))
    except ValueError:
        return None


def _parse_float(value: Any) -> float | None:
    if value is None or value == "":
        return None
    try:
        return float(str(value).replace(",", ""))
    except ValueError:
        return None


def parse_chinamoney_payload(
    payload: Any, value_keys: tuple[str, ...]
) -> list[tuple[date, float]]:
    """Flexible parser for ChinaMoney JSON responses.

    Only explicitly requested tenor/value keys are accepted; generic ``rate``
    fields or other tenors (for example FDR007 for FR007) are never substituted.
    """
    records: list[dict[str, Any]] = []

    def walk(obj: Any) -> None:
        if isinstance(obj, list):
            for item in obj:
                walk(item)
        elif isinstance(obj, dict):
            if any(
                k in obj
                for k in ("date", "showDate", "showDateCN", "publishDate", "termDate")
            ):
                records.append(obj)
            else:
                for v in obj.values():
                    if isinstance(v, (list, dict)):
                        walk(v)

    walk(payload)
    out: dict[date, float] = {}
    for rec in records:
        d = None
        for dk in ("date", "showDate", "showDateCN", "publishDate", "termDate", "tradeDate"):
            if rec.get(dk):
                d = _parse_date(rec[dk])
                if d:
                    break
        if d is None:
            continue
        val = None
        for vk in value_keys:
            if vk in rec:
                val = _parse_float(rec[vk])
                if val is not None:
                    break
        if val is not None:
            out[d] = val
    return sorted(out.items())


def parse_shibor_history(payload: Any) -> list[tuple[date, float]]:
    """SHIBOR 3M history: records[].showDateCN + records[]['3M'] only."""
    records = payload.get("records") if isinstance(payload, dict) else None
    if not isinstance(records, list):
        return []
    out: dict[date, float] = {}
    for rec in records:
        if not isinstance(rec, dict):
            continue
        d = _parse_date(rec.get("showDateCN"))
        v = _parse_float(rec.get("3M"))
        if d is not None and v is not None:
            out[d] = v
    return sorted(out.items())


def parse_fr007_history(payload: Any) -> list[tuple[date, float]]:
    """FR007 history: records[].frValueMap.date + frValueMap.FR007 only.

    FDR007 is a different fixing and is deliberately not used as a fallback.
    """
    records = payload.get("records") if isinstance(payload, dict) else None
    if not isinstance(records, list):
        return []
    out: dict[date, float] = {}
    for rec in records:
        if not isinstance(rec, dict):
            continue
        value_map = rec.get("frValueMap")
        if not isinstance(value_map, dict):
            continue
        d = _parse_date(value_map.get("date"))
        v = _parse_float(value_map.get("FR007"))
        if d is not None and v is not None:
            out[d] = v
    return sorted(out.items())


_HTTP_CACHE_LOCK = threading.Lock()
_HTTP_CACHE: "weakref.WeakKeyDictionary[Any, dict[Any, Any]]" = weakref.WeakKeyDictionary()


def _cached_http_get(http: Any, key: Any, url: str, **kwargs: Any) -> Any:
    """Thread-safe per-http-instance single-flight GET cache (one run only)."""
    with _HTTP_CACHE_LOCK:
        try:
            state = _HTTP_CACHE.get(http)
        except TypeError:
            state = None
        if state is None:
            state = {}
            try:
                _HTTP_CACHE[http] = state
            except TypeError:
                state = {}
        if key in state:
            value = state[key]
            if isinstance(value, BaseException):
                raise value
            return value
        waiter_key = ("__wait__", key)
        if waiter_key in state:
            owner = False
            waiter = state[waiter_key]
        else:
            owner = True
            waiter = threading.Event()
            state[waiter_key] = waiter
    if owner:
        try:
            value = http.get(url, **kwargs)
            with _HTTP_CACHE_LOCK:
                state[key] = value
            return value
        except BaseException as exc:
            with _HTTP_CACHE_LOCK:
                state[key] = exc
            raise
        finally:
            with _HTTP_CACHE_LOCK:
                state.pop(("__wait__", key), None)
                waiter.set()
    waiter.wait(timeout=30)
    with _HTTP_CACHE_LOCK:
        if key in state:
            value = state[key]
            if isinstance(value, BaseException):
                raise value
            return value
    return http.get(url, **kwargs)


def parse_chinamoney_irs_history_payload(
    payload: Any,
    *,
    cfg_item_type: str,
    curve_code: str,
    tenor: str,
) -> list[tuple[date, float]]:
    """Parse IfccHis closing curve weighted-average history for one tenor."""
    if not isinstance(payload, dict):
        return []
    data = payload.get("data")
    if not isinstance(data, dict):
        return []
    if str(data.get("cfgItemType")) != str(cfg_item_type):
        return []
    if str(data.get("curveid")) != "16":
        return []
    if str(data.get("quoteTime")) != "16:30":
        return []
    names = data.get("bigthRowName")
    if not isinstance(names, list) or tenor not in names:
        return []
    tenor_idx = names.index(tenor)
    records = payload.get("records")
    if not isinstance(records, list):
        return []
    out: dict[date, float] = {}
    for rec in records:
        if not isinstance(rec, dict):
            continue
        if str(rec.get("curveType")) != "收盘":
            continue
        if str(rec.get("askBid")) != "均值":
            continue
        if str(rec.get("quoteTime")) != "16:30":
            continue
        curve_id = str(rec.get("id") or rec.get("bigthType") or "")
        if curve_id != curve_code:
            continue
        d = _parse_date(rec.get("date"))
        if d is None:
            continue
        prices = rec.get("configPrice")
        if not isinstance(prices, list) or tenor_idx >= len(prices):
            continue
        v = _parse_float(prices[tenor_idx])
        if v is not None:
            out[d] = v
    return sorted(out.items())


def parse_chinamoney_irs_payload(
    payload: Any,
    *,
    cfg_item_type: str,
    curve_type: str,
    tenor: str,
) -> list[tuple[date, float]]:
    """Parse ChinaMoney Ifcc closing curve for an exact group/date/tenor.

    The endpoint returns a single quote date (data.showDateCN); only the
    closing curve (curveId='16') at quoteTime 16:30 is accepted.  This yields
    at most one dated point and never treats the latest quote as history.
    """
    if not isinstance(payload, dict):
        return []
    data = payload.get("data")
    if not isinstance(data, dict):
        return []
    if str(data.get("curveId")) != "16":
        return []
    if str(data.get("cfgItemType")) != str(cfg_item_type):
        return []
    if str(data.get("curveType")) != curve_type:
        return []
    if str(data.get("quoteTime")) != "16:30":
        return []
    d = _parse_date(data.get("showDateCN"))
    if d is None:
        return []
    records = payload.get("records")
    if not isinstance(records, list):
        return []
    for rec in records:
        if not isinstance(rec, dict):
            continue
        if str(rec.get("tl")) != tenor:
            continue
        v = _parse_float(rec.get("optimalAvg"))
        if v is not None:
            return [(d, v)]
    return []


def parse_bis_cbpol_csv(text: str) -> list[tuple[date, float]]:
    """Parse BIS WS_CBPOL CSV (daily central bank policy rates)."""
    out: dict[date, float] = {}
    rows = csv.reader(io.StringIO((text or "").lstrip("\ufeff")))
    period_idx: int | None = None
    value_idx: int | None = None
    for row in rows:
        if period_idx is None or value_idx is None:
            if "TIME_PERIOD" in row and "OBS_VALUE" in row:
                period_idx = row.index("TIME_PERIOD")
                value_idx = row.index("OBS_VALUE")
            continue
        if len(row) <= max(period_idx, value_idx):
            continue
        d = _parse_date(row[period_idx])
        v = _parse_float(row[value_idx])
        if d is not None and v is not None:
            out[d] = v
    return sorted(out.items())


def _mof_jgb_release_utc(trading_day: date) -> datetime:
    """MOF publishes a JGB trading day's rates at 09:30 Tokyo next JP business day."""
    release_day = trading_day + timedelta(days=1)
    while not is_trading_day("JP", release_day):
        release_day += timedelta(days=1)
    release_local = datetime.combine(
        release_day, time(9, 30), tzinfo=market_timezone("JP")
    )
    return release_local.astimezone(timezone.utc)


def parse_mof_jgb_csv(text: str, tenor: str) -> list[tuple[date, float]]:
    """Parse Japan MOF JGB interest-rate CSV for one exact tenor column."""
    rows = csv.reader(io.StringIO((text or "").lstrip("\ufeff")))
    header: list[str] | None = None
    tenor_idx: int | None = None
    date_idx: int | None = None
    out: dict[date, float] = {}
    for row in rows:
        cleaned = [c.strip() for c in row]
        if header is None:
            if tenor in cleaned and any(c.lower() == "date" for c in cleaned):
                header = cleaned
                tenor_idx = cleaned.index(tenor)
                date_idx = next(i for i, c in enumerate(cleaned) if c.lower() == "date")
            continue
        if tenor_idx is None or date_idx is None or len(cleaned) <= max(tenor_idx, date_idx):
            continue
        d = _parse_date(cleaned[date_idx])
        v = _parse_float(cleaned[tenor_idx])
        if d is not None and v is not None:
            out[d] = v
    return sorted(out.items())


def parse_bundesbank_yield_csv(text: str) -> list[tuple[date, float]]:
    """Parse Bundesbank BBSSY daily CSV (semicolon, comma decimal, BOM)."""
    out: dict[date, float] = {}
    rows = csv.reader(io.StringIO((text or "").lstrip("\ufeff")), delimiter=";")
    for row in rows:
        if len(row) < 2:
            continue
        ds = row[0].strip()
        if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", ds):
            continue
        try:
            d = date.fromisoformat(ds)
        except ValueError:
            continue
        if d.weekday() >= 5:
            continue
        raw = row[1].strip()
        if raw in ("", ".", "NA", "NaN"):
            continue
        try:
            v = float(raw.replace(",", "."))
        except ValueError:
            continue
        out[d] = v
    return sorted(out.items())


def parse_eastmoney_treasury_yield(
    payload: Any, series_code: str
) -> list[tuple[date, float]]:
    """Parse Eastmoney China treasury yield history for one exact series code."""
    result = payload.get("result") if isinstance(payload, dict) else None
    data = result.get("data") if isinstance(result, dict) else None
    if not isinstance(data, list):
        return []
    out: dict[date, float] = {}
    for rec in data:
        if not isinstance(rec, dict):
            continue
        d = _parse_date(rec.get("SOLAR_DATE"))
        v = _parse_float(rec.get(series_code))
        if d is not None and v is not None:
            out[d] = v
    return sorted(out.items())


def parse_bdf_tec_yield_csv(text: str, code_marker: str) -> list[tuple[date, float]]:
    """Parse Banque de France constant-maturity TEC CSV by series code marker."""
    reader = csv.reader(io.StringIO((text or "").lstrip("\ufeff")), delimiter=";")
    idx: int | None = None
    for row in reader:
        cleaned = [c.strip() for c in row]
        for i, cell in enumerate(cleaned):
            if code_marker in cell:
                idx = i
                break
        if idx is not None:
            break
    if idx is None:
        return []
    out: dict[date, float] = {}
    for row in reader:
        if len(row) <= idx:
            continue
        ds = row[0].strip()
        if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", ds):
            continue
        try:
            d = date.fromisoformat(ds)
        except ValueError:
            continue
        raw = row[idx].strip()
        if raw in ("", "-", "NA", "NaN"):
            continue
        try:
            v = float(raw.replace(",", "."))
        except ValueError:
            continue
        out[d] = v
    return sorted(out.items())


class ChinaMoneyFetcher:
    ENDPOINTS = {
        "SHIBOR3M": "https://www.chinamoney.com.cn/ags/ms/cm-u-bk-shibor/ShiborHis",
        "FR007": "https://www.chinamoney.com.cn/ags/ms/cm-u-bk-currency/FrrHis",
        "FR007IRS1Y": "https://www.chinamoney.com.cn/ags/ms/cm-u-bk-shibor/Ifcc",
        "FR007IRS2Y": "https://www.chinamoney.com.cn/ags/ms/cm-u-bk-shibor/Ifcc",
        "FR007IRS5Y": "https://www.chinamoney.com.cn/ags/ms/cm-u-bk-shibor/Ifcc",
        "FR007IRS10Y": "https://www.chinamoney.com.cn/ags/ms/cm-u-bk-shibor/Ifcc",
        "SHIBOR3MIRS1Y": "https://www.chinamoney.com.cn/ags/ms/cm-u-bk-shibor/Ifcc",
        "SHIBOR3MIRS2Y": "https://www.chinamoney.com.cn/ags/ms/cm-u-bk-shibor/Ifcc",
        "SHIBOR3MIRS5Y": "https://www.chinamoney.com.cn/ags/ms/cm-u-bk-shibor/Ifcc",
        "SHIBOR3MIRS10Y": "https://www.chinamoney.com.cn/ags/ms/cm-u-bk-shibor/Ifcc",
        "NCD1YAAA": "https://www.chinamoney.com.cn/ags/ms/cm-u-bk-ncd/NcdHis",
        "LPR1Y": "https://www.chinamoney.com.cn/ags/ms/cm-u-bk-lpr/LprHis",
        "REPO7D": "https://www.chinamoney.com.cn/ags/ms/cm-u-bk-currency/Currency",
    }
    IRS_HISTORY_URL = "https://www.chinamoney.com.cn/ags/ms/cm-u-bk-shibor/IfccHis"
    IRS_HISTORY_WEEKS = 4
    IRS_CURVE_SPECS = {
        **{
            f"FR007IRS{tenor}": {
                "cfg_item_type": "72",
                "curve_type": "FR007",
                "curve_code": "CISCF07",
                "tenor": tenor,
            }
            for tenor in ("1Y", "2Y", "5Y", "10Y")
        },
        **{
            f"SHIBOR3MIRS{tenor}": {
                "cfg_item_type": "71",
                "curve_type": "Shibor3M",
                "curve_code": "CISCS3M",
                "tenor": tenor,
            }
            for tenor in ("1Y", "2Y", "5Y", "10Y")
        },
    }
    VALUE_KEYS = {
        "SHIBOR3M": ("3M",),
        "FR007": ("FR007",),
        "LPR1Y": ("1Y", "LPR1Y", "lpr1y"),
        "REPO7D": ("7D", "REPO7D", "reverseRepo7d"),
        "NCD1YAAA": ("1YAAA", "AAA1Y", "ncd1y"),
    }

    def __init__(self, http: HttpClient | None = None):
        self.http = http or HttpClient()

    def _fetch_irs_history(
        self, series_id: str, spec: dict[str, str], as_of: date
    ) -> tuple[list[tuple[date, float]], dict[str, Any]]:
        start = as_of - timedelta(days=7 * self.IRS_HISTORY_WEEKS)
        params: dict[str, Any] = {
            "cfgItemType": spec["cfg_item_type"],
            "lang": "CN",
            "interestRateType": "16",
            "quoteTime": "16:30",
            "startDate": start.isoformat(),
            "endDate": as_of.isoformat(),
            "pageSize": 15,
            "pageNum": 1,
        }
        headers = {
            "Referer": "https://www.chinamoney.com.cn/",
            "Accept": "application/json",
        }
        key = (self.IRS_HISTORY_URL, tuple(sorted(params.items())))
        resp = _cached_http_get(
            self.http, key, self.IRS_HISTORY_URL, headers=headers, params=params
        )
        if resp.status != 200:
            return [], {"error": f"HTTP{resp.status}"}
        bars = parse_chinamoney_irs_history_payload(
            resp.json(),
            cfg_item_type=spec["cfg_item_type"],
            curve_code=spec["curve_code"],
            tenor=spec["tenor"],
        )
        bars = [(d, v) for d, v in bars if start <= d <= as_of]
        meta = {
            "series": series_id,
            "url": self.IRS_HISTORY_URL,
            "curve_type": "收盘",
            "quote_time": "16:30",
            "publish_time": "16:40",
            "as_of": as_of.isoformat(),
            "window_start": start.isoformat(),
            "curve_code": spec["curve_code"],
        }
        return bars, meta

    def fetch_history(
        self, series_id: str, *, as_of: date | None = None
    ) -> FetchResult:
        url = self.ENDPOINTS.get(series_id)
        if not url:
            return FetchResult(
                bars=[], source="chinamoney", status="not_available",
                error="no verified free endpoint configured",
            )
        irs_spec = self.IRS_CURVE_SPECS.get(series_id)
        if irs_spec:
            try:
                bars, meta = self._fetch_irs_history(
                    series_id, irs_spec, as_of or date.today()
                )
                if bars:
                    return FetchResult(
                        bars=bars, source="chinamoney", status="ok", meta=meta
                    )
            except Exception:  # noqa: BLE001 - history falls back to single-day Ifcc
                pass
        try:
            params: dict[str, Any] = {"lang": "CN"}
            if irs_spec:
                params["cfgItemType"] = irs_spec["cfg_item_type"]
            headers = {
                "Referer": "https://www.chinamoney.com.cn/",
                "Accept": "application/json",
            }
            if irs_spec:
                key = (url, tuple(sorted(params.items())))
                resp = _cached_http_get(
                    self.http, key, url, headers=headers, params=params
                )
            else:
                resp = self.http.get(url, headers=headers, params=params)
            if resp.status != 200:
                return FetchResult(bars=[], source="chinamoney", status="not_available", error=f"HTTP{resp.status}")
            payload = resp.json()
            if series_id == "SHIBOR3M":
                bars = parse_shibor_history(payload)
            elif series_id == "FR007":
                bars = parse_fr007_history(payload)
            elif irs_spec:
                bars = parse_chinamoney_irs_payload(
                    payload,
                    cfg_item_type=irs_spec["cfg_item_type"],
                    curve_type=irs_spec["curve_type"],
                    tenor=irs_spec["tenor"],
                )
            else:
                keys = self.VALUE_KEYS.get(series_id)
                if not keys:
                    return FetchResult(
                        bars=[], source="chinamoney", status="not_available",
                        error="no verified tenor mapping configured",
                    )
                bars = parse_chinamoney_payload(payload, keys)
            meta: dict[str, Any] = {"series": series_id, "url": url}
            if irs_spec:
                effective_as_of = as_of or date.today()
                bars = [(d, v) for d, v in bars if d <= effective_as_of]
                meta.update({
                    "curve_type": "收盘",
                    "quote_time": "16:30",
                    "publish_time": "16:40",
                    "fallback": "single_day_ifcc",
                    "as_of": effective_as_of.isoformat(),
                })
            if not bars:
                return FetchResult(bars=[], source="chinamoney", status="not_available", error="empty/unrecognized payload")
            return FetchResult(bars=bars, source="chinamoney", status="ok", meta=meta)
        except Exception as exc:  # noqa: BLE001
            return FetchResult(bars=[], source="chinamoney", status="not_available", error=type(exc).__name__)


class GlobalRatesFetcher:
    # No verified free daily symbol source for these markets; do not use
    # unrelated Yahoo symbols or monthly series as substitutes.
    YAHOO_SYMBOLS: dict[str, str] = {}
    FRED_SYMBOLS = {
        "ECB_DFR": "ECBDFR",
    }
    BIS_SYMBOLS = {
        "BOJ_POLICY": "JP",
        "BOE_BANK_RATE": "GB",
    }
    BIS_URL = "https://stats.bis.org/api/v1/data/WS_CBPOL/D.{area}?format=csv&lastNObservations=2"
    MOF_JGB_URL = "https://www.mof.go.jp/english/policy/jgbs/reference/interest_rate/jgbcme.csv"
    MOF_JGB_HISTORY_URL = (
        "https://www.mof.go.jp/english/policy/jgbs/reference/interest_rate/"
        "historical/jgbcme_all.csv"
    )
    PIPEWORX_JGB_URL = "https://gateway.pipeworx.io/v1/tools/jgb_yield_history"
    JGB_LOOKBACK_DAYS = 400
    MOF_SERIES = {
        "JP2Y": "2Y",
        "JP10Y": "10Y",
        "JP30Y": "30Y",
    }
    BUNDESBANK_URL = (
        "https://api.statistiken.bundesbank.de/rest/data/BBSSY/{series}.A"
        "?format=csv&lastNObservations=500"
    )
    BUNDESBANK_SERIES = {
        "DE2Y": "D.REN.EUR.A610.000000WT0202",
        "DE10Y": "D.REN.EUR.A630.000000WT1010",
        "DE30Y": "D.REN.EUR.A640.000000WT3030",
    }
    EASTMONEY_TREASURY_URL = (
        "https://datacenter-web.eastmoney.com/api/data/v1/get?"
        "reportName=RPTA_WEB_TREASURYYIELD&columns=ALL&sortColumns=SOLAR_DATE"
        "&sortTypes=-1&pageSize=500&pageNumber=1"
    )
    EASTMONEY_SERIES = {
        "CN2Y": "EMM00588704",
        "CN5Y": "EMM00166462",
        "CN10Y": "EMM00166466",
        "CN30Y": "EMM00166469",
    }
    BDF_TEC_URL = "https://webstat.banque-france.fr/export/csv-columns/fr/selection/5385693"
    BDF_TEC_SERIES = {
        "FR2Y": "FRMOYTEC2.HSTA",
        "FR10Y": "FRMOYTEC10.HSTA",
    }
    SERIES_ALIASES = {
        "ECB_DFR": "ECB_DFR",
        "EU_POLICY": "ECB_DFR",
        "ECB_DEPO": "ECB_DFR",
        "BOJ_POLICY": "BOJ_POLICY",
        "JP_POLICY": "BOJ_POLICY",
        "BOE_BANK_RATE": "BOE_BANK_RATE",
        "BOE_POLICY": "BOE_BANK_RATE",
        "UK_POLICY": "BOE_BANK_RATE",
    }
    UNAVAILABLE_SERIES = {
        "GB2Y": "no verified daily official close: BoE blocked/delayed; not substituted",
        "GB10Y": (
            "no verified daily official close: BoE blocked/delayed; "
            "FT summary is latest/intraday only, not two-day official closes"
        ),
        "US_OIS_2Y": "unverified OIS source; meeting pricing requires explicit futures/forwards",
        "SOFR_OIS_2Y": "unverified OIS source; meeting pricing requires explicit futures/forwards",
    }

    def __init__(self, http: HttpClient | None = None, *, use_yfinance: bool = True):
        self.http = http or HttpClient()
        self.yahoo = YahooFetcher(self.http, use_yfinance=use_yfinance)
        self.fred = FredFetcher(self.http)

    def _fetch_bis(self, series_id: str) -> FetchResult:
        area = self.BIS_SYMBOLS[series_id]
        url = self.BIS_URL.format(area=area)
        try:
            resp = self.http.get(url, headers={"Accept": "text/csv"})
            if resp.status != 200:
                return FetchResult(bars=[], source="bis", status="not_available", error=f"HTTP{resp.status}")
            bars = parse_bis_cbpol_csv(resp.text)
            if not bars:
                return FetchResult(bars=[], source="bis", status="not_available", error="empty/unrecognized payload")
            return FetchResult(
                bars=bars, source="bis", status="ok",
                meta={"series": series_id, "area": area, "url": url},
            )
        except Exception as exc:  # noqa: BLE001
            return FetchResult(bars=[], source="bis", status="not_available", error=type(exc).__name__)

    def _fetch_mof(self, series_id: str) -> FetchResult:
        tenor = self.MOF_SERIES[series_id]
        try:
            resp = self.http.get(self.MOF_JGB_URL, headers={"Accept": "text/csv"})
            if resp.status != 200:
                return FetchResult(bars=[], source="mof", status="not_available", error=f"HTTP{resp.status}")
            bars = parse_mof_jgb_csv(resp.text, tenor)
            if not bars:
                return FetchResult(bars=[], source="mof", status="not_available", error="empty/unrecognized payload")
            return FetchResult(
                bars=bars, source="mof", status="ok",
                meta={"series": series_id, "tenor": tenor, "url": self.MOF_JGB_URL},
            )
        except Exception as exc:  # noqa: BLE001
            return FetchResult(bars=[], source="mof", status="not_available", error=type(exc).__name__)

    def _mof_csv_bars(
        self, url: str, tenor: str
    ) -> tuple[list[tuple[date, float]], str | None]:
        try:
            resp = _cached_http_get(
                self.http, ("jgb_mof_csv", url), url, headers={"Accept": "text/csv"}
            )
            if resp.status != 200:
                return [], f"HTTP{resp.status}"
            bars = parse_mof_jgb_csv(resp.text, tenor)
            if not bars:
                return [], "empty/unrecognized payload"
            return bars, None
        except Exception as exc:  # noqa: BLE001
            return [], type(exc).__name__

    def _fetch_jgb(
        self,
        series_id: str,
        as_of: date,
        *,
        cutoff_utc: datetime | None = None,
    ) -> FetchResult:
        tenor = self.MOF_SERIES[series_id]
        # MOF releases a JP trading day's rates at 09:30 Tokyo (08:30 Beijing)
        # on the next Japanese business day. Include as_of only when that
        # release has passed by the report's 09:10 Beijing freeze cutoff;
        # without a cutoff keep the conservative legacy lag.
        prev = previous_trading_day("JP", as_of)
        if cutoff_utc is None:
            cap = prev
        else:
            cutoff = (
                cutoff_utc.replace(tzinfo=timezone.utc)
                if cutoff_utc.tzinfo is None
                else cutoff_utc.astimezone(timezone.utc)
            )
            if is_trading_day("JP", as_of) and _mof_jgb_release_utc(as_of) <= cutoff:
                cap = as_of
            else:
                cap = prev
        start = cap - timedelta(days=self.JGB_LOOKBACK_DAYS)
        base = {
            "series": series_id, "tenor": tenor,
            "from": start.isoformat(), "to": cap.isoformat(),
        }
        pipe_bars: list[tuple[date, float]] = []
        reason = ""
        try:
            resp = self.http.post_json(
                self.PIPEWORX_JGB_URL,
                {"tenor": tenor, "from": start.isoformat(), "to": cap.isoformat(), "limit": 500},
            )
            payload = resp.json() if resp.status == 200 else None
            if not (
                isinstance(payload, dict) and payload.get("found") is True
                and payload.get("tenor") == tenor and payload.get("unit") == "percent"
                and payload.get("truncated") is False and isinstance(payload.get("rows"), list)
            ):
                raise ValueError("invalid JGB response")
            data_date = _parse_date(payload.get("data_as_of"))
            if data_date is None:
                raise ValueError("missing JGB date")
            vals = {}
            for rec in payload["rows"]:
                if not isinstance(rec, dict) or isinstance(rec.get("yield_pct"), bool):
                    continue
                d = _parse_date(rec.get("date"))
                value = _parse_float(rec.get("yield_pct"))
                if d and start <= d <= min(cap, data_date) and value is not None and math.isfinite(value):
                    vals[d] = value
            pipe_bars = sorted(vals.items())
            if cap in vals and len(vals) >= 220 and pipe_bars[0][0] <= cap - timedelta(days=365):
                return FetchResult(
                    bars=pipe_bars, source="pipeworx", status="ok",
                    meta={**base, "unit": "percent", "url": self.PIPEWORX_JGB_URL,
                          "primary_source": "pipeworx", "data_as_of": data_date.isoformat()},
                )
            reason = "lagging" if cap not in vals else "insufficient_history"
        except Exception as exc:  # noqa: BLE001
            reason = type(exc).__name__

        official: dict[date, float] = {}
        errors: list[str] = []
        for url in (self.MOF_JGB_HISTORY_URL, self.MOF_JGB_URL):
            rows, err = self._mof_csv_bars(url, tenor)
            if err:
                errors.append(err)
            for d, v in rows:
                if math.isfinite(v) and start <= d <= cap:
                    official[d] = v
        if not official:
            if pipe_bars:
                return FetchResult(
                    bars=pipe_bars, source="pipeworx", status="ok",
                    meta={
                        **base, "unit": "percent",
                        "url": self.PIPEWORX_JGB_URL,
                        "primary_source": "pipeworx",
                        "fallback_failed": True, "fallback_reason": reason,
                    },
                )
            return FetchResult(
                bars=[], source="mof", status="not_available",
                error=f"pipeworx:{reason};mof:{','.join(errors) or 'empty'}",
                meta={**base, "primary_source": "mof"},
            )
        merged = dict(pipe_bars)
        merged.update(official)
        provider = "mof" if max(merged) in official else "pipeworx"
        return FetchResult(
            bars=sorted(merged.items()), source=provider, status="ok",
            meta={
                **base, "url": self.MOF_JGB_URL if provider == "mof" else self.PIPEWORX_JGB_URL,
                "urls": [self.MOF_JGB_HISTORY_URL, self.MOF_JGB_URL],
                "primary_source": provider, "fallback": "mof", "unit": "percent",
                "fallback_reason": reason,
            },
        )

    def _fetch_bundesbank(self, series_id: str) -> FetchResult:
        series = self.BUNDESBANK_SERIES[series_id]
        url = self.BUNDESBANK_URL.format(series=series)
        try:
            resp = self.http.get(url, headers={"Accept": "text/csv"})
            if resp.status != 200:
                return FetchResult(bars=[], source="bundesbank", status="not_available", error=f"HTTP{resp.status}")
            bars = parse_bundesbank_yield_csv(resp.text)
            if not bars:
                return FetchResult(bars=[], source="bundesbank", status="not_available", error="empty/unrecognized payload")
            return FetchResult(
                bars=bars, source="bundesbank", status="ok",
                meta={"series": series_id, "source_series": series, "url": url},
            )
        except Exception as exc:  # noqa: BLE001
            return FetchResult(bars=[], source="bundesbank", status="not_available", error=type(exc).__name__)

    def _fetch_eastmoney(self, series_id: str) -> FetchResult:
        code = self.EASTMONEY_SERIES[series_id]
        url = self.EASTMONEY_TREASURY_URL
        try:
            resp = self.http.get(
                url,
                headers={
                    "Accept": "application/json",
                    "Referer": "https://data.eastmoney.com/",
                },
            )
            if resp.status != 200:
                return FetchResult(bars=[], source="eastmoney", status="not_available", error=f"HTTP{resp.status}")
            bars = parse_eastmoney_treasury_yield(resp.json(), code)
            if not bars:
                return FetchResult(bars=[], source="eastmoney", status="not_available", error="empty/unrecognized payload")
            return FetchResult(
                bars=bars, source="eastmoney", status="ok",
                meta={"series": series_id, "source_series": code, "url": url},
            )
        except Exception as exc:  # noqa: BLE001
            return FetchResult(bars=[], source="eastmoney", status="not_available", error=type(exc).__name__)

    def _fetch_bdf_tec(self, series_id: str) -> FetchResult:
        marker = self.BDF_TEC_SERIES[series_id]
        url = self.BDF_TEC_URL
        try:
            resp = self.http.get(url, headers={"Accept": "text/csv"})
            if resp.status != 200:
                return FetchResult(bars=[], source="banque_de_france", status="not_available", error=f"HTTP{resp.status}")
            bars = parse_bdf_tec_yield_csv(resp.text, marker)
            if not bars:
                return FetchResult(bars=[], source="banque_de_france", status="not_available", error="empty/unrecognized payload")
            return FetchResult(
                bars=bars, source="banque_de_france", status="ok",
                meta={
                    "series": series_id,
                    "source_series": marker,
                    "curve": "TEC",
                    "url": url,
                },
            )
        except Exception as exc:  # noqa: BLE001
            return FetchResult(bars=[], source="banque_de_france", status="not_available", error=type(exc).__name__)

    def fetch_history(
        self, series_id: str, *, as_of: date | None = None,
        cutoff_utc: datetime | None = None,
    ) -> FetchResult:
        key = self.SERIES_ALIASES.get(series_id, series_id)
        if key in self.BIS_SYMBOLS:
            return self._fetch_bis(key)
        if key in self.MOF_SERIES:
            if as_of is not None:
                return self._fetch_jgb(key, as_of, cutoff_utc=cutoff_utc)
            return self._fetch_mof(key)
        if key in self.BUNDESBANK_SERIES:
            return self._fetch_bundesbank(key)
        if key in self.EASTMONEY_SERIES:
            return self._fetch_eastmoney(key)
        if key in self.BDF_TEC_SERIES:
            return self._fetch_bdf_tec(key)
        if key in self.FRED_SYMBOLS:
            return self.fred.fetch_history(self.FRED_SYMBOLS[key])
        symbol = self.YAHOO_SYMBOLS.get(key)
        if symbol:
            res = self.yahoo.fetch_history(symbol, "US", range_="2y")
            if res.status == "ok":
                res.source = "yahoo_rates"
                return res
            return FetchResult(bars=[], source="global_rates", status="not_available", error=res.error or "unavailable")
        reason = self.UNAVAILABLE_SERIES.get(key, "no verified free endpoint configured")
        return FetchResult(
            bars=[], source="global_rates", status="not_available",
            error=reason,
        )
