"""Official CSIndex month-end sample weights for selected CN indices.

Only a small summary per index is kept (date, count, top-5/top-10
concentration and top names).  Weights are month-end samples, not precise
same-day live weights and must never be mixed across indices or used to
compute exact same-day index contribution / S&P ex-Mag7 returns.
"""

from __future__ import annotations

import calendar as _calendar
import math
import re
from datetime import date, timedelta
from typing import Any

from daily_report.calendar import last_trading_day

INDEX_WEIGHT_SPECS: dict[str, dict[str, Any]] = {
    "000300": {
        "url": "https://oss-ch.csindex.com.cn/static/html/csindex/public/uploads/file/autofile/closeweight/000300closeweight.xls",
        "count": 300,
    },
    "000985": {
        "url": "https://oss-ch.csindex.com.cn/static/html/csindex/public/uploads/file/autofile/closeweight/000985closeweight.xls",
        "min_count": 4000,
        "max_count": 6500,
    },
    "000688": {
        "url": "https://oss-ch.csindex.com.cn/static/html/csindex/public/uploads/file/autofile/closeweight/000688closeweight.xls",
        "count": 50,
    },
    "931643": {
        "url": "https://oss-ch.csindex.com.cn/static/html/csindex/public/uploads/file/autofile/closeweight/931643closeweight.xls",
        "count": 50,
    },
}


def _is_end_of_month_trading_day(day: date) -> bool:
    last_calendar = date(
        day.year, day.month, _calendar.monthrange(day.year, day.month)[1]
    )
    return day == last_trading_day("CN", last_calendar)

_NOTE = (
    "中证指数官方月末样本权重（仅按指数分别保存摘要）；"
    "非精准当日实时权重，不可用于精准当日指数贡献度，"
    "不得跨指数混合"
)


def _unavailable(index_code: str, reason: str, url: str | None = None) -> dict[str, Any]:
    return {
        "available": False,
        "index_code": index_code,
        "source": "csindex",
        "source_url": url,
        "status": "not_available",
        "reason": reason,
    }


def _parse_date_cell(value: Any) -> date | None:
    if value is None:
        return None
    if isinstance(value, date):
        return value
    if isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        if not math.isfinite(float(value)):
            return None
        num = int(float(value))
        text = str(num)
    else:
        text = str(value).strip()
        if text.endswith(".0"):
            text = text[:-2]
    text = text.replace("-", "").replace("/", "").replace(".", "")[:8]
    if re.fullmatch(r"\d{8}", text):
        try:
            return date(int(text[:4]), int(text[4:6]), int(text[6:8]))
        except ValueError:
            return None
    return None


def _parse_code_cell(value: Any) -> str | None:
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        if not math.isfinite(float(value)) or float(value) < 0:
            return None
        text = str(int(float(value)))
    else:
        text = str(value).strip()
        if text.endswith(".0"):
            text = text[:-2]
    if not text or not text.isdigit() or len(text) > 6:
        return None
    return text.zfill(6)


def _parse_weight_cell(value: Any) -> float | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        text = str(value).strip().rstrip("%").replace(",", "")
        if not text:
            return None
        num = float(text)
    except (TypeError, ValueError):
        return None
    if not math.isfinite(num) or num < 0:
        return None
    return num


def _norm_header(value: Any) -> str:
    return re.sub(r"\s+", "", str(value or "").strip().lower())


def _find_columns(rows: list[list[Any]]) -> tuple[int, dict[str, int]]:
    for r_idx, row in enumerate(rows[:30]):
        norm = [_norm_header(c) for c in row]
        cols: dict[str, int] = {}
        for idx, h in enumerate(norm):
            if not h:
                continue
            if "date" in h or "日期" in h:
                if "date" not in cols:
                    cols["date"] = idx
            if "weight" in h or "权重" in h:
                if "weight" not in cols:
                    cols["weight"] = idx
            if "指数代码" in h or ("index" in h and "code" in h):
                if "index_code" not in cols:
                    cols["index_code"] = idx
            is_const_code = (
                "成份券代码" in h
                or "成分券代码" in h
                or ("constituent" in h and "code" in h and "index" not in h)
                or "证券代码" in h
                or h in ("代码", "code")
            )
            if is_const_code and "code" not in cols:
                cols["code"] = idx
            is_name = (
                "成份券名称" in h
                or "成分券名称" in h
                or ("constituent" in h and "name" in h and "(eng)" not in h and "英文" not in h)
                or "证券简称" in h
                or (h in ("名称", "name"))
            )
            if is_name and "eng" not in h and "英文" not in h and "指数名称" not in h:
                if "name" not in cols:
                    cols["name"] = idx
        if {"date", "code", "weight"} <= set(cols):
            if "index_code" not in cols:
                raise ValueError("missing_index_code_column")
            return r_idx, cols
    raise ValueError("missing_required_columns")


def parse_closeweight_rows(
    rows: list[list[Any]],
    index_code: str,
    *,
    as_of: date,
    min_count: int | None = None,
    source_url: str | None = None,
) -> dict[str, Any]:
    """Parse rows from the official closeweight sheet with strict validation."""
    expected_code = _parse_code_cell(index_code)
    if expected_code is None:
        raise ValueError("invalid_index_code")
    header_row, cols = _find_columns(rows)
    spec = INDEX_WEIGHT_SPECS.get(expected_code, {})
    fixed_count = spec.get("count")
    spec_min = int(spec.get("min_count", 1))
    spec_max = spec.get("max_count")
    required_min = spec_min if min_count is None else int(min_count)

    records: list[tuple[str, str, float, date]] = []
    seen_codes: set[str] = set()
    row_dates: set[date] = set()
    for raw in rows[header_row + 1 :]:
        if not isinstance(raw, (list, tuple)):
            continue
        values = list(raw)
        if len(values) < 3 or all(v is None or str(v).strip() == "" for v in values):
            continue
        def get(idx: int) -> Any:
            return values[idx] if idx < len(values) else None
        row_date = _parse_date_cell(get(cols["date"]))
        code = _parse_code_cell(get(cols["code"]))
        weight = _parse_weight_cell(get(cols["weight"]))
        raw_name = get(cols["name"]) if "name" in cols else ""
        name = str(raw_name or "").strip()
        if row_date is None:
            raise ValueError("invalid_or_missing_date")
        if row_date > as_of:
            raise ValueError("future_weight_date")
        row_index = _parse_code_cell(get(cols["index_code"]))
        if row_index is None or row_index != expected_code:
            raise ValueError("index_code_mismatch")
        if code is None:
            raise ValueError("invalid_constituent_code")
        if weight is None:
            raise ValueError("invalid_weight")
        if not name:
            raise ValueError("missing_constituent_name")
        if code in seen_codes:
            raise ValueError("duplicate_constituent_code")
        seen_codes.add(code)
        row_dates.add(row_date)
        records.append((code, name, weight, row_date))

    if not records:
        raise ValueError("empty_weight_file")
    if len(row_dates) != 1:
        raise ValueError("inconsistent_weight_date")
    snapshot_date = next(iter(row_dates))
    if snapshot_date > as_of:
        raise ValueError("future_weight_date")
    if not _is_end_of_month_trading_day(snapshot_date):
        raise ValueError("not_month_end")
    if fixed_count is not None:
        if len(records) != int(fixed_count):
            kind = "incomplete_constituent_count" if len(records) < int(fixed_count) else "excess_constituent_count"
            raise ValueError(f"{kind}:{len(records)}!={int(fixed_count)}")
    else:
        if len(records) < required_min:
            raise ValueError(f"incomplete_constituent_count:{len(records)}<{required_min}")
        if spec_max is not None and len(records) > int(spec_max):
            raise ValueError(f"excess_constituent_count:{len(records)}>{int(spec_max)}")

    weight_sum = sum(r[2] for r in records)
    if not (98.0 <= weight_sum <= 102.0):
        raise ValueError(f"invalid_weight_sum:{weight_sum:.4f}")

    ranked = sorted(records, key=lambda r: r[2], reverse=True)
    top5 = ranked[:5]
    top10 = ranked[:10]
    top5_weight = sum(r[2] for r in top5) / weight_sum * 100.0
    top10_weight = sum(r[2] for r in top10) / weight_sum * 100.0
    zero_weight_count = sum(1 for r in records if r[2] == 0.0)
    return {
        "available": True,
        "index_code": expected_code,
        "date": snapshot_date.isoformat(),
        "source": "csindex",
        "source_url": source_url,
        "count": len(records),
        "zero_weight_count": zero_weight_count,
        "weight_sum_pct": round(weight_sum, 6),
        "top5_weight_pct": round(top5_weight, 6),
        "top10_weight_pct": round(top10_weight, 6),
        "top5_names": [r[1] for r in top5],
        "top10_names": [r[1] for r in top10],
        "basis": "month_end_sample_weight",
        "is_month_end": True,
        "not_for_daily_contribution": True,
        "note": _NOTE,
    }


def parse_closeweight_xls(
    data: bytes,
    index_code: str,
    *,
    as_of: date,
    min_count: int | None = None,
    source_url: str | None = None,
) -> dict[str, Any]:
    if not isinstance(data, (bytes, bytearray, memoryview)) or not data:
        raise ValueError("invalid_binary_response")
    try:
        import xlrd  # type: ignore
    except ImportError as exc:  # pragma: no cover - dependency supplied elsewhere
        raise ValueError("xlrd_unavailable") from exc
    try:
        workbook = xlrd.open_workbook(file_contents=bytes(data))
        sheet = workbook.sheet_by_index(0)
        rows = [
            [sheet.cell_value(r, c) for c in range(sheet.ncols)]
            for r in range(sheet.nrows)
        ]
    except Exception as exc:  # noqa: BLE001
        raise ValueError("invalid_excel_workbook") from exc
    return parse_closeweight_rows(
        rows,
        index_code,
        as_of=as_of,
        min_count=min_count,
        source_url=source_url,
    )


def _read_bytes(http: Any, url: str) -> bytes:
    getter = getattr(http, "get_bytes", None)
    if not callable(getter):
        raise ValueError("http_get_bytes_unsupported")
    try:
        raw = getter(
            url,
            headers={"Accept": "application/vnd.ms-excel,application/octet-stream,*/*"},
        )
    except TypeError:
        raw = getter(url)
    if hasattr(raw, "status") and getattr(raw, "status") not in (200, None):
        raise ValueError(f"http_status_{getattr(raw, 'status')}")
    if hasattr(raw, "content"):
        raw = raw.content
    if not isinstance(raw, (bytes, bytearray, memoryview)):
        raise ValueError("invalid_binary_response")
    return bytes(raw)


def fetch_index_weight(
    http: Any,
    index_code: str,
    *,
    as_of: date,
) -> dict[str, Any]:
    code = _parse_code_cell(index_code)
    if code is None or code not in INDEX_WEIGHT_SPECS:
        return _unavailable(str(index_code), "unsupported_index")
    spec = INDEX_WEIGHT_SPECS[code]
    url = str(spec["url"])
    try:
        raw = _read_bytes(http, url)
        return parse_closeweight_xls(
            raw,
            code,
            as_of=as_of,
            min_count=int(spec.get("min_count", 1)),
            source_url=url,
        )
    except Exception as exc:  # noqa: BLE001 - isolate per-index source failure
        reason = str(exc) if isinstance(exc, ValueError) else type(exc).__name__
        return _unavailable(code, reason, url)


def fetch_all_index_weights(
    http: Any,
    *,
    as_of: date,
    index_codes: tuple[str, ...] | None = None,
) -> dict[str, Any]:
    codes = index_codes or tuple(INDEX_WEIGHT_SPECS)
    indices: dict[str, Any] = {}
    for code in codes:
        indices[code] = fetch_index_weight(http, code, as_of=as_of)
    available_codes = [c for c, item in indices.items() if item.get("available")]
    return {
        "available": bool(available_codes),
        "basis": "month_end_sample_weight",
        "note": _NOTE,
        "indices": indices,
    }
