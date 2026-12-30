"""Single-file offline HTML rendering (inline CSS/SVG, no external assets),
mobile-friendly email body and plain-text overview.
"""

from __future__ import annotations

import html
import math
import re
from datetime import UTC, datetime
from typing import Any

from daily_report.calendar import to_beijing
from daily_report.instruments import INSTRUMENTS, FUTURES_FAMILIES
from daily_report.models import AssetClass, PriceType, ReportStatus

# Keep these exact color declarations for regression checks and visual consistency.
CSS = """
:root{--navy:#12395c;--accent:#1f4e79;--bg:#f2f7fb;--card:#fff;--line:#d6e2ec;--muted:#5d6f7f;--ink:#172433;--warn:#8a4b00;--bad:#9b1c1c}
*{box-sizing:border-box}
html{scroll-behavior:smooth}
body{margin:0;background:var(--bg);color:var(--ink);font-family:-apple-system,BlinkMacSystemFont,"PingFang SC","Microsoft YaHei",Arial,sans-serif;font-size:14px;line-height:1.62}
.wrap{max-width:1240px;margin:0 auto;padding:20px 22px 56px}
.hero{background:var(--card);border:1px solid var(--line);border-top:5px solid var(--navy);border-radius:10px;padding:16px 18px;margin-bottom:14px;box-shadow:0 1px 2px rgba(18,57,92,.06)}
h1{font-size:26px;margin:0 0 6px;color:var(--navy);letter-spacing:.01em}
h2{font-size:19px;margin:26px 0 10px;padding:8px 11px;border-left:4px solid var(--navy);background:#e9f2fa;color:var(--navy);border-radius:4px}
h3{font-size:15px;margin:16px 0 6px;color:#163b5c}
.meta{color:var(--muted);font-size:12px;margin:2px 0}
.banner{padding:10px 12px;border-radius:7px;margin:10px 0;border:1px solid var(--line);background:var(--card)}
.banner.warn{background:#fff6e5;border-color:#f0c36d;color:#6b3d00}
.banner.bad{background:#fdecea;border-color:#e6a5a0;color:#7a1f1f}
.banner.ok{background:#eef7f0;border-color:#a8d5b5;color:#174f2a}
.fixture-banner{background:#fff0e6;border:2px solid #c62828;color:#7a1f1f;padding:12px 14px;border-radius:8px;margin:10px 0;font-weight:600}
.fixture-banner .big{display:block;font-size:17px;color:#b71c1c;margin-bottom:3px}
.sim-badge{display:inline-block;background:#c62828;color:#fff;padding:2px 8px;border-radius:4px;font-size:12px;font-weight:700;margin-left:8px;vertical-align:middle;letter-spacing:.02em}
.summary-lines{margin:8px 0 12px;padding-left:20px}
.summary-lines li{margin:6px 0;font-size:15px}
.core-assets td:first-child,.core-assets th:first-child{white-space:nowrap}
.alert-list{margin:6px 0;padding-left:20px}
.alert-list li{margin:4px 0}
.evidence{color:var(--muted);font-size:12px;overflow-wrap:anywhere}
.up{color:#0a7d32}
.down{color:#c62828}
.up,.down{font-weight:600}
.flat{color:var(--muted)}
.missing{color:var(--bad);font-weight:600}
table{border-collapse:collapse;width:100%;margin:8px 0 14px;font-size:12.5px}
th,td{border-bottom:1px solid var(--line);padding:6px 7px;text-align:right;white-space:nowrap;vertical-align:top}
th{background:#eaf2f9;font-weight:600;color:#17395a;position:sticky;top:0;z-index:1}
td:first-child,th:first-child{text-align:left}
td.num,th.num{text-align:right;font-variant-numeric:tabular-nums;font-feature-settings:"tnum"}
.table-scroll{overflow-x:auto;-webkit-overflow-scrolling:touch;border:1px solid var(--line);border-radius:6px;background:#fff}
.table-scroll table{margin:0}
.table-scroll.holiday-scroll table{min-width:720px}
.holiday-table th,.holiday-table td{text-align:center}
.holiday-table th:first-child,.holiday-table td:first-child{text-align:left}
.holiday-table td.holiday-hit{color:var(--bad);font-weight:700}
.card{background:var(--card);border:1px solid var(--line);border-radius:8px;padding:10px 12px;margin:10px 0}
details{border:1px solid var(--line);border-radius:7px;padding:8px 12px;margin:10px 0;background:#fff}
details>summary{cursor:pointer;font-weight:600;color:var(--navy)}
details[open]>summary{margin-bottom:6px}
nav.toc a{display:inline-block;margin:3px 12px 3px 0;color:var(--accent);text-decoration:none;font-size:13px}
nav.toc a:hover{text-decoration:underline}
.chart{background:var(--card);border:1px solid var(--line);border-radius:8px;padding:10px 12px;margin:12px 0;overflow-x:auto}
.chart svg{max-width:100%;height:auto;display:block}
.trend-grid{display:grid;grid-template-columns:repeat(2,minmax(0,1fr));gap:12px}
.chart .trend-grid svg{width:100%;min-width:0;break-inside:avoid}
@media screen and (max-width:900px){.trend-grid{grid-template-columns:1fr}}
.chart-title{font-size:13px;font-weight:600;margin:0 0 4px;color:var(--navy)}
.chart-note{color:var(--muted);font-size:12px;margin-top:4px}
.note{color:var(--muted);font-size:12px;overflow-wrap:anywhere}
ul.news{padding-left:18px}
ul.news li{margin:7px 0}
.tag{display:inline-block;font-size:11px;padding:1px 6px;border-radius:10px;background:#eef5fb;border:1px solid var(--line);margin:0 4px 2px 0;color:#284b6b}
.tag.warn{background:#fff6e5;border-color:#f0c36d;color:#6b3d00}
.tag.missing{background:#fdecea;border-color:#e6a5a0;color:#7a1f1f}
.small{font-size:12px}
a{color:#155a9a;overflow-wrap:anywhere}
@media (max-width:680px){
  .wrap{padding:12px 10px 34px}
  body{font-size:13.5px}
  .hero{padding:12px;border-radius:8px}
  h1{font-size:21px}
  h2{font-size:17px;margin-top:20px}
  h3{font-size:14px}
  th,td{padding:5px 6px;font-size:12px}
  .table-scroll table{min-width:560px}
  .table-scroll.allow-wrap table{min-width:0}
  .summary-lines li{font-size:14px}
  nav.toc a{margin:4px 10px 4px 0}
}
@media print{
  body{background:#fff;font-size:10.5px}
  .wrap{max-width:none;padding:0}
  .hero,.card,.chart,details{border-color:#bbb;box-shadow:none}
  nav.toc{display:none}
  .table-scroll{overflow:visible;border:0}
  .table-scroll table,.table-scroll.holiday-scroll table{min-width:0}
  table{font-size:9px}
  thead{display:table-header-group}
  tr{break-inside:avoid}
  details .fold-body{display:block!important}
  details>summary{list-style:none}
  a{color:#000;text-decoration:none}
  .no-print{display:none}
}
.instrument-label{line-height:1.35}
.instrument-name{font-weight:600}
.instrument-code{color:#5d6f7f;font-size:11px}
.table-scroll.equity-main-table table{min-width:1180px}
.table-scroll.equity-main-table td:first-child,.table-scroll.equity-main-table th:first-child{position:sticky;left:0;z-index:2;background:#fff;border-right:1px solid var(--line);box-shadow:2px 0 4px rgba(18,57,92,.08)}
.table-scroll.equity-main-table th:first-child{z-index:4;background:#eaf2f9}
@media screen{.table-scroll.equity-main-table th,.table-scroll.equity-main-table td{padding-left:5px;padding-right:5px}}
@media print{
  .table-scroll.equity-main-table table{min-width:0}
  .table-scroll.equity-main-table td:first-child,.table-scroll.equity-main-table th:first-child{position:static;box-shadow:none}
}
@media screen and (max-width:680px){.chart svg{min-width:820px}}
"""

_FIXTURE_TOKENS = ("fixture", "mock", "synthetic", "simulated", "demo", "模拟")
_HOLIDAY_MARKET_COLUMNS: tuple[tuple[str, str], ...] = (
    ("CN", "A股"),
    ("HK", "港股"),
    ("US", "美国"),
    ("JP", "日本"),
    ("KR", "韩国"),
    ("SG", "新加坡"),
    ("MY", "马来西亚"),
    ("VN", "越南"),
    ("AU", "澳大利亚"),
    ("NZ", "新西兰"),
    ("UK", "英国"),
    ("EU", "泛欧"),
)
_CORE_ASSET_ROWS: tuple[tuple[str, str, str], ...] = (
    ("股", "us_spx", "pct"),
    ("股", "cn_csi300", "pct"),
    ("股", "hk_hsi", "pct"),
    ("债", "us_y_10y", "bp"),
    ("债", "us_y_2y", "bp"),
    ("汇", "dxy", "pct"),
    ("汇", "usdcny", "pct"),
    ("商品", "gold_spot", "pct"),
    ("商品", "wti", "pct"),
    ("商品", "brent", "pct"),
    ("BTC", "btc", "pct"),
    ("风险", "vix", "pct"),
    ("风险", "move", "pct"),
)
_INDEX_COLORS: dict[str, str] = {
    "equity_cn": "#b42318",
    "equity_hk": "#c2410c",
    "equity_us": "#1d4ed8",
    "equity_eu": "#6d28d9",
    "equity_uk": "#6d28d9",
    "equity_sg": "#a16207",
    "equity_my": "#a16207",
    "equity_vn": "#a16207",
    "equity_jp": "#be185d",
    "equity_kr": "#be185d",
    "equity_au": "#15803d",
    "equity_nz": "#15803d",
}
_INDEX_OTHER_COLOR = "#475569"
_NORMAL_TEXT_COLOR = "#172433"


def esc(v: Any) -> str:
    return html.escape("" if v is None else str(v), quote=True)


def _index_color(iid: str) -> str:
    key = "" if iid is None else str(iid)
    if key.lower() in ("cftc_spx", "cftc_ndx"):
        return _INDEX_COLORS["equity_us"]
    inst = INSTRUMENTS.get(key)
    group = str(_attr(inst, "group", "") or "")
    symbol = str(_attr(inst, "symbol", "") or "")
    is_index = (
        group.startswith("equity_")
        or key.startswith("equity_")
        or key.upper() in ("RSP", "US_SPX_EW")
        or symbol.upper() == "RSP"
    )
    if not is_index:
        return _NORMAL_TEXT_COLOR
    if group in _INDEX_COLORS:
        return _INDEX_COLORS[group]
    if key in _INDEX_COLORS:
        return _INDEX_COLORS[key]
    if key.upper() in ("RSP", "US_SPX_EW"):
        return _INDEX_COLORS["equity_us"]
    return _INDEX_OTHER_COLOR


def _instrument_label(
    data: dict[str, Any] | None,
    iid: str,
    *,
    name: Any = None,
    symbol: Any = None,
    unit: Any = None,
) -> str:
    key = "" if iid is None else str(iid)
    inst = None
    if isinstance(data, dict):
        instruments = data.get("instruments")
        if isinstance(instruments, dict):
            inst = instruments.get(key)
    if inst is None:
        inst = INSTRUMENTS.get(key)
    resolved_name = name
    if resolved_name is None or resolved_name == "":
        resolved_name = _attr(inst, "name_zh", None) if inst is not None else None
    if resolved_name is None or resolved_name == "":
        resolved_name = key
    resolved_symbol = symbol
    if resolved_symbol is None or resolved_symbol == "":
        resolved_symbol = _attr(inst, "symbol", None) if inst is not None else None
    if resolved_symbol is None or resolved_symbol == "":
        resolved_symbol = key
    resolved_unit = unit
    if resolved_unit is None:
        resolved_unit = _attr(inst, "unit", "") if inst is not None else ""
    color = _index_color(key)
    unit_html = ""
    if resolved_unit not in (None, ""):
        unit_html = f" · {esc(resolved_unit)}"
    return (
        "<span class='instrument-label' style='display:inline-block;vertical-align:middle;line-height:1.35'>"
        f"<span class='instrument-name' style='display:block;color:{color};font-weight:600'>{esc(resolved_name)}</span>"
        f"<span class='instrument-code' style='display:block;color:#5d6f7f;font-size:11px'>{esc(resolved_symbol)}{unit_html}</span>"
        "</span>"
    )


def _normalized_zero(number: float, digits: int) -> float:
    return 0.0 if round(number, digits) == 0 else number


def fmt_value(v: float | None, digits: int = 1) -> str:
    if v is None:
        return "—"
    try:
        number = float(v)
    except (TypeError, ValueError):
        return "—"
    if not math.isfinite(number):
        return "—"
    number = _normalized_zero(number, digits)
    return f"{number:,.{digits}f}"


def fmt_signed_pct(v: float | None, digits: int = 1) -> str:
    if v is None:
        return "—"
    try:
        number = float(v)
    except (TypeError, ValueError):
        return "—"
    if not math.isfinite(number):
        return "—"
    if round(number, digits) == 0:
        return f"{0.0:.{digits}f}%"
    return f"{number:+.{digits}f}%"


def fmt_signed_bp(v: float | None, digits: int = 1) -> str:
    if v is None:
        return "—"
    try:
        number = float(v)
    except (TypeError, ValueError):
        return "—"
    if not math.isfinite(number):
        return "—"
    if round(number, digits) == 0:
        return f"{0.0:.{digits}f}bp"
    return f"{number:+.{digits}f}bp"


def change_class(v: float | None) -> str:
    if v is None:
        return "flat"
    try:
        number = float(v)
    except (TypeError, ValueError):
        return "flat"
    if not math.isfinite(number):
        return "flat"
    if number > 0:
        return "up"
    if number < 0:
        return "down"
    return "flat"


def change_span(v: float | None, kind: str = "pct") -> str:
    cls = change_class(v)
    if kind == "bp":
        txt = fmt_signed_bp(v)
    else:
        txt = fmt_signed_pct(v)
    return f'<span class="{cls}">{esc(txt)}</span>'


def _change_inline(v: float | None, kind: str = "pct") -> str:
    cls = change_class(v)
    color = {"up": "#0a7d32", "down": "#c62828", "flat": "#5d6f7f"}[cls]
    txt = fmt_signed_bp(v) if kind == "bp" else fmt_signed_pct(v)
    return f'<span style="color:{color};font-weight:600">{esc(txt)}</span>'


def _attr(obj: Any, name: str, default: Any = None) -> Any:
    if obj is None:
        return default
    if isinstance(obj, dict):
        return obj.get(name, default)
    return getattr(obj, name, default)


def _metric_wrap(data: dict[str, Any], inst_id: str) -> dict[str, Any]:
    return (data.get("metrics") or {}).get(inst_id) or {}


def _metric_periods(data: dict[str, Any], inst_id: str) -> dict[str, Any]:
    wrap = _metric_wrap(data, inst_id).get("periods") or {}
    inner = wrap.get("periods") if isinstance(wrap, dict) else None
    return inner if isinstance(inner, dict) else (wrap if isinstance(wrap, dict) else {})


def _latest_info(data: dict[str, Any], inst_id: str) -> tuple[float | None, str | None]:
    wrap = _metric_wrap(data, inst_id)
    periods = wrap.get("periods") or {}
    latest = wrap.get("latest") if isinstance(periods, dict) else None
    latest_date = wrap.get("latest_date") if isinstance(periods, dict) else None
    if isinstance(periods, dict) and latest is None:
        latest = periods.get("latest")
        latest_date = periods.get("latest_date")
    try:
        latest_num = None if latest is None else float(latest)
    except (TypeError, ValueError):
        latest_num = None
    if latest_num is not None and not math.isfinite(latest_num):
        latest_num = None
    return latest_num, (str(latest_date) if latest_date else None)


def _value(data: dict[str, Any], inst_id: str) -> tuple[float | None, str | None]:
    return _latest_info(data, inst_id)


def _high_low(data: dict[str, Any], inst_id: str) -> dict[str, Any]:
    return _metric_wrap(data, inst_id).get("high_low") or {}


def _period_value(periods: dict[str, Any], key: str, kind: str = "pct") -> float | None:
    p = periods.get(key) or {}
    if not isinstance(p, dict) or not p.get("available"):
        return None
    v = p.get("change_bp") if kind == "bp" else p.get("change_pct")
    if v is None or isinstance(v, bool):
        return None
    try:
        num = float(v)
    except (TypeError, ValueError):
        return None
    return num if math.isfinite(num) else None


def _pct_cell(periods: dict[str, Any], key: str, kind: str = "pct") -> str:
    v = _period_value(periods, key, kind)
    if v is None:
        return '<span class="flat" title="缺失或历史不足">—</span>'
    return change_span(v, kind)


def _safe_url(url: Any) -> str:
    if not isinstance(url, str):
        return ""
    text = url.strip()
    if text.lower().startswith(("http://", "https://")):
        return text
    return ""


def _safe_link(url: Any, label: Any) -> str:
    href = _safe_url(url)
    text = esc(label)
    if href:
        return f'<a href="{esc(href)}" target="_blank" rel="noopener noreferrer">{text}</a>'
    return text


def _parse_dt(value: Any) -> datetime | None:
    if value is None or value == "":
        return None
    if isinstance(value, datetime):
        return value if value.tzinfo else value.replace(tzinfo=UTC)
    text = str(value).strip()
    if not text:
        return None
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(text)
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=UTC)
    return dt


def _fmt_beijing(value: Any, fmt: str = "%Y-%m-%d %H:%M") -> str:
    dt = _parse_dt(value)
    if dt is None:
        return "—"
    try:
        return to_beijing(dt).strftime(fmt)
    except Exception:  # noqa: BLE001
        return "—"


def _contains_fixture_text(value: Any) -> bool:
    if value is None:
        return False
    if isinstance(value, str):
        low = value.lower()
        return any(token in low for token in _FIXTURE_TOKENS)
    if isinstance(value, dict):
        return any(_contains_fixture_text(k) or _contains_fixture_text(v) for k, v in value.items())
    if isinstance(value, (list, tuple, set)):
        return any(_contains_fixture_text(v) for v in value)
    return False


def _iter_source_texts(data: dict[str, Any]):
    fm = data.get("fetch_meta") or {}
    if isinstance(fm, dict):
        for key in ("sources", "source_status"):
            if key in fm:
                yield from _iter_strings(fm.get(key))
    for key in ("sources", "source_status"):
        if key in data:
            yield from _iter_strings(data.get(key))
    for row in data.get("source_rows") or []:
        if isinstance(row, dict):
            for key in ("source", "name_zh", "status"):
                if row.get(key):
                    yield str(row[key])
    for container_key in ("observations", "quotes"):
        container = data.get(container_key) or {}
        if isinstance(container, dict):
            for value in container.values():
                src = _attr(value, "source")
                if src:
                    yield str(src)
    for item in data.get("news") or []:
        if isinstance(item, dict) and item.get("source"):
            yield str(item["source"])
    for item in data.get("macro") or []:
        if isinstance(item, dict) and item.get("source"):
            yield str(item["source"])


def _iter_strings(value: Any):
    if value is None:
        return
    if isinstance(value, str):
        yield value
    elif isinstance(value, dict):
        for k, v in value.items():
            yield str(k)
            yield from _iter_strings(v)
    elif isinstance(value, (list, tuple, set)):
        for v in value:
            yield from _iter_strings(v)
    else:
        yield str(value)


def fixture_detection(data: dict[str, Any]) -> tuple[bool, list[str]]:
    reasons: list[str] = []
    fm = data.get("fetch_meta") or {}
    mode = str(fm.get("mode", "") if isinstance(fm, dict) else "").strip().lower()
    if mode and any(token in mode for token in _FIXTURE_TOKENS):
        reasons.append(f"fetch_meta.mode={mode}")
    if isinstance(fm, dict) and _contains_fixture_text(fm.get("sources")):
        reasons.append("fetch_meta.sources 含夹具/模拟来源")
    if _contains_fixture_text(data.get("sources")):
        reasons.append("sources 含夹具/模拟来源")
    for text in _iter_source_texts(data):
        if _contains_fixture_text(text) and "来源" not in " ".join(reasons):
            reasons.append(f"数据来源含 {text}")
            break
    # Any fixture token in the raw source strings also counts, even if mode is missing.
    if not reasons:
        for text in _iter_source_texts(data):
            if _contains_fixture_text(text):
                reasons.append(f"数据来源含 {text}")
                break
    unique: list[str] = []
    for reason in reasons:
        if reason not in unique:
            unique.append(reason)
    return bool(unique), unique


def _is_fixture(data: dict[str, Any]) -> bool:
    return fixture_detection(data)[0]


def _display_text(text: Any) -> str:
    raw = "" if text is None else str(text)
    # Avoid ambiguous "科创501D" style labels.
    raw = re.sub(r"(?<=[A-Za-z0-9\u4e00-\u9fff])(?=1D(?![A-Za-z]))", " ", raw)
    raw = raw.replace("核心市场完整=True", "核心市场：完整")
    raw = raw.replace("核心市场完整=False", "核心市场：不完整")
    if raw.startswith("P0可比覆盖率"):
        raw = re.sub(r"< (60|90)%", r"< \1.0%", raw)
    return raw


def _qval(q: Any, name: str, default: Any = None) -> Any:
    if isinstance(q, dict):
        return q.get(name, default)
    return getattr(q, name, default)


def _quality_status(data: dict[str, Any]) -> tuple[str, str, str]:
    raw = _qval(data.get("quality") or {}, "status", ReportStatus.PAUSED)
    key = str(getattr(raw, "value", raw)).lower()
    mapping = {
        "normal": ("正常", "ok", "数据质量正常：P0 可比覆盖率达标且核心市场完整。"),
        "degraded": ("降级", "warn", "数据质量降级：部分数据缺失/异常，结论仅基于可用数据并受限。"),
        "paused": ("暂停", "bad", "数据质量暂停：不发布新版本、保留上一版，仅发送告警。"),
    }
    label, cls, banner = mapping.get(key, ("未知", "warn", "数据质量状态未知。"))
    return label, cls, banner


def _quality_compact_text(data: dict[str, Any]) -> str:
    q = data.get("quality") or {}
    label, _, _ = _quality_status(data)
    coverage = _qval(q, "coverage", 0.0) or 0.0
    comparable = _qval(q, "comparable_count", 0) or 0
    expected = _qval(q, "expected_count", 0) or 0
    core_complete = bool(_qval(q, "core_complete", False))
    systemic = bool(_qval(q, "systemic_wrong_date", False))
    return (
        f"数据质量：{label} · P0可比覆盖率 {coverage:.1%} ({comparable}/{expected}) · "
        f"核心市场：{'完整' if core_complete else '不完整'} · 系统性错日：{'是' if systemic else '否'}"
    )


def _market_dates(data: dict[str, Any], *, include_note: bool = True) -> str:
    dates: set[str] = set()
    for row in data.get("source_rows") or []:
        if isinstance(row, dict) and row.get("trade_date"):
            dates.add(str(row["trade_date"])[:10])
    for spec in (data.get("futures") or {}).values():
        if isinstance(spec, dict) and spec.get("trade_date"):
            dates.add(str(spec["trade_date"])[:10])
    for inst_id in (data.get("metrics") or {}):
        _, latest_date = _latest_info(data, inst_id)
        if latest_date:
            dates.add(latest_date[:10])
    if not dates:
        return "—"
    ordered = sorted(dates)
    if len(ordered) == 1:
        return ordered[0]
    note = "（各市场最新本地交易日）" if include_note else ""
    return f"{ordered[0]} 至 {ordered[-1]}{note}"


def _main_summary(data: dict[str, Any]) -> list[dict[str, str]]:
    lines = []
    fx_strength = data.get("fx_strength") or {}
    fx_ranked = fx_strength.get("ranked") if isinstance(fx_strength, dict) else None
    single_fx_ccy = None
    if isinstance(fx_ranked, (list, tuple)) and len(fx_ranked) == 1:
        first = fx_ranked[0]
        if isinstance(first, (list, tuple)) and first:
            single_fx_ccy = str(first[0])
    for item in (data.get("summary") or [])[:3]:
        if isinstance(item, dict):
            text = _display_text(item.get("text"))
            evidence = _display_text(item.get("evidence"))
        else:
            text = _display_text(item)
            evidence = ""
        if single_fx_ccy and text.startswith("外汇相对强弱"):
            text = f"仅 {single_fx_ccy} 有可比的单日数据，暂不对货币强弱排名。"
            evidence = f"只有1种可比币种：{single_fx_ccy}"
        if text:
            lines.append({"text": text, "evidence": evidence})
    return lines


def _core_rows(data: dict[str, Any]) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    instruments = data.get("instruments") or {}
    for group, inst_id, kind in _CORE_ASSET_ROWS:
        inst = instruments.get(inst_id)
        if inst is None:
            continue
        latest, latest_date = _latest_info(data, inst_id)
        periods = _metric_periods(data, inst_id)
        rows.append(
            {
                "group": group,
                "id": inst_id,
                "name": _attr(inst, "name_zh", inst_id),
                "symbol": _attr(inst, "symbol", ""),
                "unit": _attr(inst, "unit", ""),
                "precision": int(_attr(inst, "display_precision", 1) or 1),
                "kind": kind,
                "latest": latest,
                "latest_date": latest_date,
                "periods": periods,
            }
        )
    return rows


def _core_asset_table(data: dict[str, Any]) -> str:
    rows_html = []
    for row in _core_rows(data):
        cells = [
            f"<td><span class='tag'>{esc(row['group'])}</span>"
            f"{_instrument_label(data, row['id'], name=row.get('name'), symbol=row.get('symbol'), unit=row.get('unit'))}</td>",
            f"<td class='num'>{esc(fmt_value(row['latest'], row['precision']))}"
            f"<div class='note'>{esc(row['latest_date'] or '—')}</div></td>",
        ]
        for period in ("1D", "WTD", "MTD", "YTD"):
            cells.append(f"<td class='num'>{_pct_cell(row['periods'], period, row['kind'])}</td>")
        rows_html.append("<tr>" + "".join(cells) + "</tr>")
    head = (
        "<tr><th>类别 / 资产</th><th class='num'>最新</th><th class='num'>1D</th>"
        "<th class='num'>WTD</th><th class='num'>MTD</th><th class='num'>YTD</th></tr>"
    )
    return (
        "<div class='table-scroll'><table class='core-assets'><thead>"
        f"{head}</thead><tbody>{''.join(rows_html)}</tbody></table></div>"
    )


def _extreme_criterion(x: dict[str, Any]) -> str:
    unit = "bp" if x.get("unit") == "bp" else "%"
    is_mad = str(x.get("kind") or x.get("signal") or "").lower() == "mad"
    if not is_mad:
        raw_threshold = x.get("threshold")
        if raw_threshold is None:
            threshold_txt = "—"
        else:
            try:
                threshold_txt = fmt_value(float(raw_threshold), 1)
            except (TypeError, ValueError):
                threshold_txt = str(raw_threshold)
        return f"超过阈值 {threshold_txt}{x.get('unit', unit)}"
    move = x.get("move")
    median = x.get("mad_median")
    mad_value = x.get("mad_value")
    mad_dev = x.get("mad_deviation", x.get("mad_score"))
    try:
        move_f = float(move)
        median_f = float(median)
        median_txt = fmt_signed_bp(median_f) if unit == "bp" else fmt_signed_pct(median_f)
        abs_txt = (
            f"；中位数 {median_txt}，"
            f"绝对偏差 {fmt_value(abs(move_f - median_f), 1)}{unit}"
        )
    except (TypeError, ValueError):
        abs_txt = ""
    try:
        mad_f = float(mad_value)
        mad_dev_f = float(mad_dev)
        valid_mad = math.isfinite(mad_f) and mad_f > 0 and math.isfinite(mad_dev_f)
    except (TypeError, ValueError):
        mad_f = None
        mad_dev_f = None
        valid_mad = False
    if valid_mad:
        return (
            f"偏离中位数 {fmt_value(mad_dev_f, 1)} 倍 MAD"
            f"（判定阈值 6倍MAD{abs_txt}）"
        )
    zero_txt = "MAD=0" if mad_f is not None and math.isfinite(mad_f) and mad_f == 0 else "MAD 非正或无法计算"
    return f"{zero_txt}（无法计算偏离倍数；判定规则为 6倍MAD{abs_txt}），非绝对阈值比较"


def _alerts(data: dict[str, Any]) -> list[str]:
    alerts: list[str] = []
    q = data.get("quality") or {}
    status_label, _, _ = _quality_status(data)
    if status_label in ("降级", "暂停"):
        issues = _qval(q, "issues", []) or []
        extra = "；".join(_display_text(x) for x in issues[:3])
        alerts.append(f"数据质量{status_label}：{extra or '存在缺失或异常，结论受限'}")
    missing = _qval(q, "missing_instruments", []) or []
    stale = _qval(q, "stale_instruments", []) or []
    if missing:
        alerts.append(f"缺失 P0 标的 {len(missing)} 个（保留在质量分母）")
    if stale:
        alerts.append(f"过期/不可比/错日标的 {len(stale)} 个")
    for x in data.get("extremes") or []:
        unit = "bp" if x.get("unit") == "bp" else "%"
        move = x.get("move")
        try:
            move_num = float(move)
            if not math.isfinite(move_num):
                move_txt = f"—{unit}"
            else:
                move_txt = fmt_signed_bp(move_num) if unit == "bp" else fmt_signed_pct(move_num)
        except (TypeError, ValueError):
            move_txt = f"—{unit}"
        alerts.append(
            f"极端行情复核：{x.get('name_zh')} 1D {move_txt}，"
            f"{_extreme_criterion(x)}，保留复核"
        )
    if not alerts:
        alerts.append("未触发极端行情复核阈值，未发现需额外提示的异常。")
    return alerts


def _instrument_table(
    data: dict[str, Any],
    inst_ids: list[str],
    *,
    bp_periods: bool = False,
) -> str:
    def _days_ago_text(days: Any) -> str:
        if days is None:
            return "—"
        try:
            days_int = int(days)
        except (TypeError, ValueError):
            return "—"
        weeks, rem_days = divmod(days_int, 7)
        return f"{weeks}W{rem_days}D"

    rows = []
    for iid in inst_ids:
        inst = (data.get("instruments") or {}).get(iid)
        if inst is None:
            continue
        val, latest_date = _value(data, iid)
        periods = _metric_periods(data, iid)
        hl = _high_low(data, iid)
        kind = "bp" if bp_periods else "pct"
        precision = int(_attr(inst, "display_precision", 1) or 1)
        cells = [
            f"<td>{_instrument_label(data, iid)}</td>",
            f"<td class='num'>{esc(fmt_value(val, precision))}"
            f"<div class='note'>{esc(latest_date or '—')}</div></td>",
            f"<td class='num'>{_pct_cell(periods, '1D', kind)}</td>",
            f"<td class='num'>{_pct_cell(periods, 'WTD', kind)}</td>",
            f"<td class='num'>{_pct_cell(periods, 'MTD', kind)}</td>",
            f"<td class='num'>{_pct_cell(periods, 'QTD', kind)}</td>",
            f"<td class='num'>{_pct_cell(periods, 'YTD', kind)}</td>",
            f"<td class='num'>{_pct_cell(periods, '5D', kind)}</td>",
            f"<td class='num'>{_pct_cell(periods, '20D', kind)}</td>",
            f"<td class='num'>{_pct_cell(periods, '1Y', kind)}</td>",
        ]
        if hl.get("available") and hl.get("history_complete"):
            pos = hl.get("range_position")
            pos_txt = "—"
            if pos is not None:
                try:
                    pos_txt = f"{fmt_value(float(pos) * 100.0, 1)}%"
                except (TypeError, ValueError):
                    pos_txt = "—"
            high_date = hl.get("high_date") or "—"
            high_days_txt = _days_ago_text(hl.get("high_days_ago"))
            low_date = hl.get("low_date") or "—"
            low_days_txt = _days_ago_text(hl.get("low_days_ago"))
            cells.append(
                f"<td class='num'>{esc(fmt_value(hl.get('high'), precision))}"
                f"<div class='note'>{esc(high_date)} · {esc(high_days_txt)}</div></td>"
            )
            cells.append(
                f"<td class='num'>{esc(fmt_value(hl.get('low'), precision))}"
                f"<div class='note'>{esc(low_date)} · {esc(low_days_txt)}</div></td>"
            )
            cells.append(
                f"<td class='num'>{esc(pos_txt)}<div><span class='tag'>完整</span></div></td>"
            )
            dd = hl.get("drawdown_from_high")
            rl = hl.get("rise_from_low")
            unit = hl.get("unit", "%")
            cells.append(
                f"<td class='num'>{change_span(dd, 'bp' if unit == 'bp' else 'pct')}<div class='note'>距高</div></td>"
            )
            cells.append(
                f"<td class='num'>{change_span(rl, 'bp' if unit == 'bp' else 'pct')}<div class='note'>距低</div></td>"
            )
        else:
            missing_text = "缺（历史不足或无可用近一年高低点）"
            obs = (data.get("observations") or {}).get(iid)
            obs_status = _attr(obs, "status")
            obs_status_val = getattr(obs_status, "value", obs_status)
            if obs_status_val == "not_available":
                missing_text = "缺（行情源未返回有效数据）"
            elif hl.get("status") == "insufficient_history":
                missing_text = "缺（近一年交易日数据不完整）"
            cells.append(
                f"<td colspan='5' class='missing'>{missing_text}</td>"
            )
        rows.append("<tr>" + "".join(cells) + "</tr>")
    head = (
        "<tr><th>名称/代码</th><th class='num'>最新</th><th class='num'>1D</th>"
        "<th class='num'>WTD</th><th class='num'>MTD</th><th class='num'>QTD</th>"
        "<th class='num'>YTD</th><th class='num'>5D</th><th class='num'>20D</th>"
        "<th class='num'>1Y</th><th class='num'>近一年高</th><th class='num'>近一年低</th>"
        "<th class='num'>区间位置</th><th class='num'>距高回撤</th><th class='num'>距低上涨</th></tr>"
    )
    return (
        "<div class='table-scroll equity-main-table'><table><thead>"
        f"{head}</thead><tbody>{''.join(rows)}</tbody></table></div>"
    )


def _compact_table(
    data: dict[str, Any],
    inst_ids: list[str],
    *,
    bp_periods: bool = False,
    show_date: bool = True,
) -> str:
    rows = []
    for iid in inst_ids:
        inst = (data.get("instruments") or {}).get(iid)
        if inst is None:
            continue
        val, latest_date = _value(data, iid)
        periods = _metric_periods(data, iid)
        kind = "bp" if bp_periods else "pct"
        precision = int(_attr(inst, "display_precision", 1) or 1)
        cells = [
            f"<td>{_instrument_label(data, iid)}</td>",
            f"<td class='num'>{esc(fmt_value(val, precision))}</td>",
        ]
        if show_date:
            cells.append(f"<td>{esc(latest_date or '—')}</td>")
        for period in ("1D", "WTD", "MTD", "YTD"):
            cells.append(f"<td class='num'>{_pct_cell(periods, period, kind)}</td>")
        rows.append("<tr>" + "".join(cells) + "</tr>")
    head = "<tr><th>名称/代码</th><th class='num'>最新</th>"
    if show_date:
        head += "<th>最新日期</th>"
    head += (
        "<th class='num'>1D</th><th class='num'>WTD</th>"
        "<th class='num'>MTD</th><th class='num'>YTD</th></tr>"
    )
    return (
        "<div class='table-scroll'><table><thead>"
        f"{head}</thead><tbody>{''.join(rows)}</tbody></table></div>"
    )


# ---------------------------------------------------------------------------
# Inline SVG charts (independent, offline, data-driven only)
# ---------------------------------------------------------------------------
_SVG_DARK = "#243746"
_SVG_MUTED = "#5d6f7f"
_SVG_ZERO = "#b8c7d6"
_SVG_GRID = "#e3ebf2"
_SVG_FX_NAMES = {
    "USD": "美元",
    "EUR": "欧元",
    "GBP": "英镑",
    "JPY": "日元",
    "CHF": "瑞士法郎",
    "AUD": "澳元",
    "NZD": "新西兰元",
    "CAD": "加元",
    "NOK": "挪威克朗",
    "SEK": "瑞典克朗",
    "CNY": "人民币",
    "CNH": "离岸人民币",
    "KRW": "韩元",
    "SGD": "新加坡元",
    "MYR": "马来西亚林吉特",
    "VND": "越南盾",
}


def _svg_float(v: Any) -> float | None:
    try:
        number = float(v)
    except (TypeError, ValueError):
        return None
    return number if math.isfinite(number) else None


def _svg_pos(v: Any) -> str:
    return fmt_value(v)


def _svg_pct(v: Any) -> str:
    text = fmt_value(v)
    return text if text == "—" else f"{text}%"


def _svg_spct(v: Any) -> str:
    number = _svg_float(v)
    if number is None:
        return "—"
    if abs(number) < 0.05:
        return f"{fmt_value(0.0)}%"
    return fmt_signed_pct(number)


def _svg_sbp(v: Any) -> str:
    number = _svg_float(v)
    if number is None:
        return "—"
    if abs(number) < 0.05:
        return f"{fmt_value(0.0)}bp"
    return fmt_signed_bp(number)


def _svg_text_px(text: Any, size: float) -> float:
    return sum(size * (1.0 if ord(ch) > 127 else 0.6) for ch in str(text))


def _svg_label_w(items: list[tuple[str, str]], *, min_w: int = 150, pad: int = 18) -> int:
    widest = 0.0
    for name, symbol in items:
        widest = max(widest, _svg_text_px(name, 11.5) * 1.04, _svg_text_px(symbol, 9.5))
    return max(min_w, int(math.ceil(widest)) + pad)


def _svg_open(svg_w: int, height: int, aria: str) -> str:
    return (
        f'<svg viewBox="0 0 {svg_w} {height}" width="{svg_w}" height="{height}" role="img" '
        f'aria-label="{esc(aria)}">'
    )


def _svg_finish(parts: list[str]) -> str:
    parts.append("</svg>")
    return "".join(parts)


def _svg_resolve(
    data: dict[str, Any] | None,
    iid: str,
    *,
    name: Any = None,
    symbol: Any = None,
) -> tuple[str, str, str]:
    inst = None
    if isinstance(data, dict) and iid:
        inst = (data.get("instruments") or {}).get(iid)
    if inst is None and iid:
        inst = INSTRUMENTS.get(iid)
    resolved_name = name if name not in (None, "") else (_attr(inst, "name_zh", None) or iid or "")
    resolved_symbol = symbol if symbol not in (None, "") else (_attr(inst, "symbol", None) or iid or "")
    is_index = isinstance(iid, str) and (iid in INSTRUMENTS or iid in ("cftc_spx", "cftc_ndx"))
    color = _index_color(iid) if is_index else _SVG_DARK
    return str(resolved_name), str(resolved_symbol), color


def _svg_label_text(
    x: float,
    name_y: float,
    code_y: float,
    name: str,
    symbol: str,
    color: str,
    *,
    anchor: str = "end",
    name_size: float = 11.5,
    code_size: float = 9.5,
) -> str:
    out = [
        f'<text x="{x:.1f}" y="{name_y:.1f}" text-anchor="{anchor}" font-size="{name_size}" '
        f'font-weight="600" fill="{color}">{esc(name)}</text>'
    ]
    if symbol:
        out.append(
            f'<text x="{x:.1f}" y="{code_y:.1f}" text-anchor="{anchor}" font-size="{code_size}" '
            f'fill="{_SVG_MUTED}">{esc(symbol)}</text>'
        )
    return "".join(out)


def svg_equity_comparison(
    ranking: list[dict[str, Any]],
    positions: list[dict[str, Any]],
    *,
    width: int = 1120,
) -> str:
    clean = []
    for row in ranking or []:
        if not isinstance(row, dict):
            continue
        iid = str(row.get("id") or "")
        inst = INSTRUMENTS.get(iid)
        if inst is not None and (
            _attr(inst, "asset_class", None) != AssetClass.EQUITY
            or _attr(inst, "price_type", None) != PriceType.INDEX_CLOSE
        ):
            continue
        value = _svg_float(row.get("value"))
        if value is None:
            continue
        clean.append((row, iid, value))
    if not clean:
        return "<div class='note'>暂无可用股指涨跌排序数据。</div>"
    pos_by_id: dict[str, tuple[float | None, bool]] = {}
    for row in positions or []:
        if not isinstance(row, dict):
            continue
        pid = str(row.get("id") or "")
        if not pid:
            continue
        pos_by_id[pid] = (_svg_float(row.get("position")), bool(row.get("complete")))
    meta = []
    for r, iid, _val in clean:
        name, symbol, color = _svg_resolve(None, iid, name=r.get("name"), symbol=r.get("symbol"))
        meta.append((name, symbol, color))
    label_w = _svg_label_w([(m[0], m[1]) for m in meta])
    lval_w = 78
    rval_w = 64
    gap = 22
    pad = 8
    plot_left = label_w + 6
    min_left_plot, min_right_plot = 160, 200
    svg_w = max(int(width), plot_left + min_left_plot + lval_w + gap + min_right_plot + rval_w + pad)
    remaining = svg_w - (plot_left + lval_w + gap + rval_w + pad)
    left_plot_w = max(min_left_plot, int(remaining * 0.44))
    right_plot_w = max(min_right_plot, remaining - left_plot_w)
    left_x0 = plot_left
    left_x1 = left_x0 + left_plot_w
    left_val_right = left_x1 + lval_w
    right_x0 = left_val_right + gap
    right_x1 = right_x0 + right_plot_w
    right_val_right = right_x1 + rval_w
    row_h = 38
    top = 26
    rows_bottom = top + len(clean) * row_h
    height = rows_bottom + 24
    zero_x = (left_x0 + left_x1) / 2
    max_abs = max(abs(val) for _r, _iid, val in clean) or 1.0
    scale = (left_plot_w / 2) / max_abs
    parts = [_svg_open(svg_w, height, "股指日涨跌与一年区间对照")]
    parts.append(
        f'<text x="{(left_x0 + left_x1) / 2:.1f}" y="16" text-anchor="middle" font-size="13" '
        f'font-weight="600" fill="{_SVG_DARK}">{esc("股指1D涨跌排序")}</text>'
    )
    parts.append(
        f'<text x="{(right_x0 + right_x1) / 2:.1f}" y="16" text-anchor="middle" font-size="13" '
        f'font-weight="600" fill="{_SVG_DARK}">{esc("近一年区间位置")}</text>'
    )
    parts.append(
        f'<line x1="{zero_x:.1f}" y1="{top - 4}" x2="{zero_x:.1f}" y2="{rows_bottom}" stroke="{_SVG_ZERO}" stroke-width="1"/>'
    )
    for x_frac in (0.0, 0.25, 0.5, 0.75, 1.0):
        x = right_x0 + x_frac * right_plot_w
        parts.append(
            f'<line x1="{x:.1f}" y1="{top - 2}" x2="{x:.1f}" y2="{rows_bottom}" stroke="{_SVG_GRID}" stroke-width="1"/>'
        )
        parts.append(
            f'<text x="{x:.1f}" y="{rows_bottom + 16:.1f}" text-anchor="middle" font-size="10" '
            f'fill="{_SVG_MUTED}">{esc(_svg_pct(x_frac * 100))}</text>'
        )
    for i, ((r, iid, val), (name, symbol, color)) in enumerate(zip(clean, meta)):
        y = top + i * row_h
        cy = y + row_h / 2
        sign_color = "#0a7d32" if val > 0 else "#c62828" if val < 0 else _SVG_MUTED
        bar_w = abs(val) * scale
        bx = zero_x if val >= 0 else zero_x - bar_w
        parts.append(_svg_label_text(label_w - 6, y + 15, y + 28, name, symbol, color))
        parts.append(
            f'<rect x="{bx:.1f}" y="{cy - 7:.1f}" width="{bar_w:.1f}" height="14" fill="{sign_color}" opacity="0.86"/>'
        )
        parts.append(
            f'<text x="{left_val_right - 4:.1f}" y="{cy + 4:.1f}" text-anchor="end" font-size="11" '
            f'fill="{sign_color}">{esc(_svg_spct(val))}</text>'
        )
        pos, complete = pos_by_id.get(iid, (None, False))
        parts.append(
            f'<line x1="{right_x0:.1f}" y1="{cy:.1f}" x2="{right_x1:.1f}" y2="{cy:.1f}" '
            f'stroke="{_SVG_GRID}" stroke-width="4"/>'
        )
        if pos is None:
            parts.append(
                f'<text x="{right_val_right - 4:.1f}" y="{cy + 3.5:.1f}" text-anchor="end" font-size="10" '
                f'fill="{_SVG_MUTED}">—</text>'
            )
            continue
        clamped = max(0.0, min(1.0, pos))
        x = right_x0 + clamped * right_plot_w
        point_color = "#12395c" if complete else "#8b8b8b"
        parts.append(f'<circle cx="{x:.1f}" cy="{cy:.1f}" r="5" fill="{point_color}"/>')
        parts.append(
            f'<text x="{right_val_right - 4:.1f}" y="{cy + 3.5:.1f}" text-anchor="end" font-size="10" '
            f'fill="{point_color}">{esc(_svg_pct(clamped * 100))}</text>'
        )
    return _svg_finish(parts)


def svg_yield_curves(data: dict[str, Any]) -> str:
    curves = {
        "美国": [("3M", "us_y_3m"), ("2Y", "us_y_2y"), ("5Y", "us_y_5y"), ("10Y", "us_y_10y"), ("30Y", "us_y_30y")],
        "中国": [("2Y", "cn_y_2y"), ("10Y", "cn_y_10y")],
        "日本": [("2Y", "jp_y_2y"), ("10Y", "jp_y_10y")],
        "德国": [("2Y", "de_y_2y"), ("10Y", "de_y_10y")],
        "法国": [("2Y", "fr_y_2y"), ("10Y", "fr_y_10y")],
        "英国": [("2Y", "uk_y_2y"), ("10Y", "uk_y_10y")],
    }
    series = []
    all_tenors = ["3M", "2Y", "5Y", "10Y", "30Y"]
    colors = {"美国": "#12395c", "中国": "#c62828", "日本": "#7b1fa2", "德国": "#0a7d32", "法国": "#ef6c00", "英国": "#00838f"}
    for country, pairs in curves.items():
        pts = []
        for tenor, iid in pairs:
            val, _ = _value(data, iid)
            if val is not None:
                pts.append((tenor, val))
        if len(pts) >= 2:
            series.append((country, pts))
    if not series:
        return "<div class='note'>暂无足够期限收益率数据绘制曲线对照。</div>"
    width, height = 920, 280
    left, right, top, bottom = 56, 20, 18, 36
    plot_w, plot_h = width - left - right, height - top - bottom
    all_vals = [v for _, pts in series for _, v in pts]
    vmin, vmax = min(all_vals), max(all_vals)
    if vmax == vmin:
        vmax = vmin + 1
    pad = (vmax - vmin) * 0.1
    vmin -= pad
    vmax += pad

    def x_of(tenor: str) -> float:
        idx = all_tenors.index(tenor) if tenor in all_tenors else 0
        return left + (idx / (len(all_tenors) - 1)) * plot_w

    def y_of(v: float) -> float:
        return top + (1 - (v - vmin) / (vmax - vmin)) * plot_h

    parts = [_svg_open(width, height, "主要国债收益率曲线对照")]
    for i in range(5):
        v = vmin + (vmax - vmin) * i / 4
        y = y_of(v)
        parts.append(f'<line x1="{left}" y1="{y:.1f}" x2="{width - right}" y2="{y:.1f}" stroke="{_SVG_GRID}"/>')
        parts.append(
            f'<text x="{left - 6}" y="{y + 4:.1f}" text-anchor="end" font-size="10" fill="{_SVG_MUTED}">{esc(_svg_pct(v))}</text>'
        )
    for idx, tenor in enumerate(all_tenors):
        x = left + (idx / (len(all_tenors) - 1)) * plot_w
        parts.append(
            f'<text x="{x:.1f}" y="{height - 12}" text-anchor="middle" font-size="11" fill="#40566b">{esc(tenor)}</text>'
        )
    for si, (country, pts) in enumerate(series):
        coords = " ".join(f"{x_of(t):.1f},{y_of(v):.1f}" for t, v in pts)
        color = colors.get(country, "#333")
        parts.append(f'<polyline points="{coords}" fill="none" stroke="{color}" stroke-width="2.2"/>')
        for t, v in pts:
            parts.append(f'<circle cx="{x_of(t):.1f}" cy="{y_of(v):.1f}" r="3.5" fill="{color}"/>')
        lx = left + 10 + (si % 3) * 150
        ly = top + 12 + (si // 3) * 18
        parts.append(f'<rect x="{lx}" y="{ly - 8}" width="18" height="3" fill="{color}"/>')
        parts.append(f'<text x="{lx + 23}" y="{ly - 4}" font-size="11" fill="{_SVG_DARK}">{esc(country)}</text>')
    return _svg_finish(parts)


def svg_trends(trends: dict[str, Any], *, width: int = 920) -> str:
    if not trends:
        return "<div class='note'>暂无近期走势数据。</div>"

    def _parse_series(tid: str, info: Any, kind: str) -> dict[str, Any] | None:
        if not isinstance(info, dict):
            return None
        parsed_points: list[tuple[Any, float]] = []
        for point in info.get("points") or []:
            if not isinstance(point, (list, tuple)) or len(point) < 2:
                continue
            parsed = _parse_dt(point[0])
            day = parsed.date() if parsed else None
            val = _svg_float(point[1])
            if day is None or val is None:
                continue
            parsed_points.append((day, val))
        # A zero/negative index level cannot serve as a comparison base.
        values = sorted((d, v) for d, v in parsed_points if v > 0 or kind == "yield")[-120:]
        if not values:
            return None
        if kind == "pct":
            base = values[0][1]
            values = [(d, (v / base - 1) * 100) for d, v in values]
        name, symbol, label_color = _svg_resolve(None, tid, name=info.get("name"))
        return {
            "id": tid,
            "name": name,
            "symbol": symbol,
            "label_color": label_color,
            "values": values,
            "kind": kind,
            "count": len(values),
        }

    # Name colours are the shared market key for the table, ranking and trends.
    groups = {
        _INDEX_COLORS["equity_cn"]: "中国内地",
        _INDEX_COLORS["equity_hk"]: "香港",
        _INDEX_COLORS["equity_us"]: "美国",
        _INDEX_COLORS["equity_eu"]: "欧洲（含英国）",
        _INDEX_COLORS["equity_sg"]: "东南亚",
        _INDEX_COLORS["equity_jp"]: "日韩",
        _INDEX_COLORS["equity_au"]: "澳新",
    }
    grouped = {color: [] for color in groups}
    others = []
    for tid, info in trends.items():
        inst = INSTRUMENTS.get(tid)
        target = _INDEX_COLORS.get(inst.group) if inst else None
        if target is not None:
            kind = "pct"
        elif tid == "us_y_10y" or (
            inst is not None and _attr(inst, "price_type", None) == PriceType.YIELD_PCT
        ):
            kind = "yield"
        else:
            kind = "price"
        series = _parse_series(tid, info, kind)
        if series is None:
            continue
        if target is not None:
            grouped[target].append(series)
        else:
            others.append(series)
    panels: list[dict[str, Any]] = []
    for base_color, title in groups.items():
        if grouped[base_color]:
            panels.append(
                {"title": title, "series": grouped[base_color], "group": True, "base": base_color, "kind": "pct"}
            )
    for series in others:
        panels.append(
            {"title": series["name"], "series": [series], "group": False, "base": series["label_color"], "kind": series["kind"]}
        )
    if not panels:
        return "<div class='note'>暂无足够近期走势数据。</div>"

    # Keep each panel readable on a phone and avoid horizontal scrolling.
    panel_w = max(456, width // 2)
    row_h = 272
    px = py = 0
    content_pad = 12
    result = []
    for panel in panels:
        parts = [_svg_open(panel_w, row_h, "近期走势 · " + panel["title"])]
        series_list = panel["series"]
        inner_w = panel_w - content_pad * 2
        colors = ("#1d4ed8", "#c05616", "#047967", "#a22f75", "#6250ab") if panel["group"] else ("#285479",)
        max_count = max(s["count"] for s in series_list)
        note = f"近{max_count}个交易日"
        parts.append(
            f'<rect x="{px}" y="{py}" width="{panel_w}" height="{row_h}" rx="4" '
            f'fill="#f7fafd" stroke="{_SVG_GRID}"/>'
        )
        content_x = px + content_pad
        if panel["group"]:
            parts.append(
                f'<text x="{content_x}" y="{py + 20}" font-size="14" font-weight="600" '
                f'fill="{panel["base"]}">{esc(panel["title"])}</text>'
            )
            parts.append(
                f'<text x="{px + panel_w - content_pad}" y="{py + 20}" text-anchor="end" '
                f'font-size="10.5" fill="{_SVG_MUTED}">{esc(note)}</text>'
            )
            legend_top = py + 30
            legend_cols = 2 if len(series_list) > 1 else 1
            col_w = inner_w / legend_cols
            for si, series in enumerate(series_list):
                row, col = divmod(si, legend_cols)
                ex = content_x + col * col_w
                ey = legend_top + row * 34
                color = colors[si % len(colors)]
                parts.append(
                    f'<line x1="{ex:.1f}" y1="{ey + 8:.1f}" x2="{ex + 12:.1f}" y2="{ey + 8:.1f}" '
                    f'stroke="{color}" stroke-width="2.4" stroke-linecap="round"/>'
                )
                parts.append(f'<circle cx="{ex + 6:.1f}" cy="{ey + 8:.1f}" r="2.1" fill="{color}"/>')
                parts.append(
                    f'<text x="{ex + 17:.1f}" y="{ey + 10:.1f}" font-size="12" font-weight="600" '
                    f'fill="{series["label_color"]}">{esc(series["name"])}</text>'
                )
                if series["symbol"]:
                    parts.append(
                        f'<text x="{ex + 17:.1f}" y="{ey + 25:.1f}" font-size="10.5" '
                        f'fill="{_SVG_MUTED}">{esc(series["symbol"])}</text>'
                    )
            plot_top = 42 + 34 * math.ceil(len(series_list) / legend_cols)
        else:
            series = series_list[0]
            color = colors[0]
            parts.append(
                _svg_label_text(
                    content_x, py + 20, py + 34, series["name"], series["symbol"], series["label_color"],
                    anchor="start",
                )
            )
            parts.append(
                f'<text x="{px + panel_w - content_pad}" y="{py + 20}" text-anchor="end" '
                f'font-size="10.5" fill="{_SVG_MUTED}">{esc(note)}</text>'
            )
            plot_top = 52
        plot_h = row_h - plot_top - 26
        plot_left = content_pad + 56
        plot_right = px + panel_w - content_pad
        plot_w = max(1.0, plot_right - plot_left)
        plot_bottom = plot_top + plot_h

        kind = panel["kind"]
        all_vals = [val for series in series_list for _d, val in series["values"]]
        if kind == "pct":
            vmin = min([0.0] + all_vals)
            vmax = max([0.0] + all_vals)
        else:
            vmin, vmax = min(all_vals), max(all_vals)
        span = vmax - vmin
        if span < 1e-12:
            if kind == "pct":
                vmin, vmax = -1.0, 1.0
            else:
                shrink = 0.05 if kind == "yield" else max(abs(vmin) * 0.01, 0.5)
                vmin -= shrink
                vmax += shrink
        else:
            margin = span * 0.08
            if kind in ("pct", "yield"):
                margin = max(margin, 0.05)
            vmin -= margin
            vmax += margin
        raw_step = max((vmax - vmin) / 4.0, 0.1)
        magnitude = 10 ** math.floor(math.log10(raw_step))
        norm = raw_step / magnitude
        nice = next(n for n in (1, 2, 2.5, 5, 10) if norm <= n)
        step = nice * magnitude
        ticks = [i * step for i in range(math.floor(vmin / step), math.ceil(vmax / step) + 1)]
        vmin, vmax = ticks[0], ticks[-1]

        dates = sorted({day for series in series_list for day, _val in series["values"]})
        if not dates:
            continue
        min_day, max_day = dates[0], dates[-1]
        day_span = (max_day - min_day).days
        if len(dates) == 1:
            x_tick_days = [min_day]
        elif len(dates) == 2:
            x_tick_days = [min_day, max_day]
        else:
            midpoint = dates[len(dates) // 2]
            fraction = (midpoint - min_day).days / day_span
            x_tick_days = [min_day, midpoint, max_day] if 0.3 < fraction < 0.7 else [min_day, max_day]

        def x_of(day: Any) -> float:
            if day_span <= 0:
                return plot_left + plot_w / 2.0
            return plot_left + ((day - min_day).days / day_span) * plot_w

        def y_of(pct: float) -> float:
            return plot_top + (1.0 - (pct - vmin) / (vmax - vmin)) * plot_h

        for tick_val in ticks:
            ty = y_of(tick_val)
            is_zero = abs(tick_val) < 1e-12
            stroke = _SVG_ZERO if is_zero else _SVG_GRID
            width_attr = "1.1" if is_zero else "1"
            parts.append(
                f'<line x1="{plot_left:.1f}" y1="{ty:.1f}" x2="{plot_right:.1f}" y2="{ty:.1f}" '
                f'stroke="{stroke}" stroke-width="{width_attr}"/>'
            )
            if kind == "pct":
                tick_label = _svg_spct(tick_val)
            elif kind == "yield":
                tick_label = _svg_pct(tick_val)
            else:
                tick_label = fmt_value(tick_val)
            parts.append(
                f'<text x="{plot_left - 5:.1f}" y="{ty + 3:.1f}" text-anchor="end" font-size="10.5" '
                f'fill="{_SVG_MUTED}">{esc(tick_label)}</text>'
            )
        parts.append(
            f'<line x1="{plot_left:.1f}" y1="{plot_bottom:.1f}" x2="{plot_right:.1f}" '
            f'y2="{plot_bottom:.1f}" stroke="{_SVG_GRID}" stroke-width="1"/>'
        )
        for ti, day in enumerate(x_tick_days):
            tx = x_of(day)
            if len(x_tick_days) == 1:
                anchor = "middle"
            elif ti == 0:
                anchor = "start"
            elif ti == len(x_tick_days) - 1:
                anchor = "end"
            else:
                anchor = "middle"
            parts.append(
                f'<line x1="{tx:.1f}" y1="{plot_bottom:.1f}" x2="{tx:.1f}" y2="{plot_bottom + 3:.1f}" '
                f'stroke="{_SVG_ZERO}" stroke-width="1"/>'
            )
            parts.append(
                f'<text x="{tx:.1f}" y="{plot_bottom + 13:.1f}" text-anchor="{anchor}" font-size="10.5" '
                f'fill="{_SVG_MUTED}">{esc(day.strftime("%Y-%m-%d"))}</text>'
            )
        for si, series in enumerate(series_list):
            color = colors[si % len(colors)]
            coords = [f"{x_of(day):.1f},{y_of(val):.1f}" for day, val in series["values"]]
            if not coords:
                continue
            parts.append(
                f'<polyline points="{" ".join(coords)}" fill="none" stroke="{color}" '
                f'stroke-width="1.7" stroke-linejoin="round" stroke-linecap="round"/>'
            )
            last_day, last_val = series["values"][-1]
            parts.append(
                f'<circle cx="{x_of(last_day):.1f}" cy="{y_of(last_val):.1f}" r="2.4" fill="{color}"/>'
            )
        result.append(_svg_finish(parts))
    return "<div class='trend-grid'>" + "".join(result) + "</div>"


def svg_cftc(rows: list[dict[str, Any]], *, width: int = 920) -> str:
    clean = []
    for row in rows or []:
        pct = row.get("percentile")
        if pct is None:
            continue
        try:
            pct_num = float(pct)
        except (TypeError, ValueError):
            continue
        if math.isfinite(pct_num):
            clean.append({**row, "percentile": pct_num})
    if not clean:
        return "<div class='note'>暂无CFTC 52周分位数据。</div>"
    meta = []
    for r in clean:
        iid = str(r.get("id") or "")
        name, symbol, color = _svg_resolve(None, iid, name=r.get("name"), symbol=r.get("symbol") or iid)
        meta.append((name, symbol, color))
    label_w = _svg_label_w([(m[0], m[1]) for m in meta])
    pct_w = 62
    svg_w = max(int(width), label_w + 6 + 220 + pct_w + 6)
    row_h = 34
    top = 8
    height = top + len(clean) * row_h + 10
    plot_left = label_w + 6
    plot_right = svg_w - pct_w - 6
    plot_w = max(1.0, plot_right - plot_left)
    parts = [_svg_open(svg_w, height, "CFTC持仓52周分位")]
    for i, (r, (name, symbol, color)) in enumerate(zip(clean, meta)):
        y = top + i * row_h
        pct = max(0.0, min(100.0, r["percentile"]))
        bar_w = pct / 100 * plot_w
        bar_color = "#12395c" if pct >= 50 else "#8a6d3b"
        parts.append(_svg_label_text(label_w - 6, y + 13, y + 26, name, symbol, color))
        parts.append(f'<rect x="{plot_left:.1f}" y="{y + 9:.1f}" width="{plot_w:.1f}" height="14" fill="#eef3f8"/>')
        parts.append(
            f'<rect x="{plot_left:.1f}" y="{y + 9:.1f}" width="{bar_w:.1f}" height="14" fill="{bar_color}" opacity="0.85"/>'
        )
        parts.append(
            f'<text x="{svg_w - 8:.1f}" y="{y + 21:.1f}" text-anchor="end" font-size="11" fill="{_SVG_DARK}">{esc(_svg_pct(pct))}</text>'
        )
    return _svg_finish(parts)


def svg_fx_strength(strength: dict[str, Any], *, width: int = 920) -> str:
    if not isinstance(strength, dict) or not strength.get("available"):
        return "<div class='note'>暂无足够汇率数据生成币种强弱图。</div>"
    rows = []
    for item in strength.get("ranked") or []:
        if not isinstance(item, (list, tuple)) or len(item) < 2:
            continue
        try:
            value = float(item[1])
        except (TypeError, ValueError):
            continue
        if math.isfinite(value):
            rows.append((str(item[0]), value))
    if len(rows) < 2:
        return "<div class='note'>暂无足够货币对1D数据生成币种强弱图。</div>"
    meta = [(_SVG_FX_NAMES.get(ccy, ccy), ccy) for ccy, _ in rows]
    label_w = _svg_label_w(meta, min_w=96)
    value_w = 72
    svg_w = max(int(width), label_w + 6 + 200 + value_w + 6)
    row_h = 34
    top = 24
    height = top + len(rows) * row_h + 10
    plot_left = label_w + 6
    plot_right = svg_w - value_w - 6
    plot_w = max(1.0, plot_right - plot_left)
    zero_x = (plot_left + plot_right) / 2
    max_abs = max(abs(v) for _, v in rows) or 1.0
    scale = (plot_w / 2) / max_abs
    parts = [_svg_open(svg_w, height, "币种相对美元1D强弱")]
    parts.append(
        f'<text x="{label_w}" y="14" font-size="10" fill="{_SVG_MUTED}">强弱（1D，相对美元，%）</text>'
    )
    parts.append(
        f'<line x1="{zero_x:.1f}" y1="20" x2="{zero_x:.1f}" y2="{height - 6}" stroke="{_SVG_ZERO}" stroke-width="1"/>'
    )
    for i, ((ccy, val), (name, symbol)) in enumerate(zip(rows, meta)):
        y = top + i * row_h
        sign_color = "#0a7d32" if val > 0 else "#c62828" if val < 0 else _SVG_MUTED
        bar_w = abs(val) * scale
        x = zero_x if val >= 0 else zero_x - bar_w
        parts.append(_svg_label_text(label_w - 6, y + 13, y + 26, name, symbol, _SVG_DARK))
        parts.append(
            f'<rect x="{x:.1f}" y="{y + 9:.1f}" width="{bar_w:.1f}" height="14" fill="{sign_color}" opacity="0.86"/>'
        )
        parts.append(
            f'<text x="{svg_w - 8:.1f}" y="{y + 21:.1f}" text-anchor="end" font-size="11" fill="{sign_color}">{esc(_svg_spct(val))}</text>'
        )
    return _svg_finish(parts)


def svg_rate_changes(data: dict[str, Any], *, width: int = 920) -> str:
    rows = []
    for inst in data.get("instrument_list") or []:
        if _attr(inst, "group", "") != "rates_govt":
            continue
        iid = _attr(inst, "id", "")
        periods = _metric_periods(data, iid)
        change_bp = _period_value(periods, "1D", "bp")
        if change_bp is None:
            continue
        rows.append((str(iid), str(_attr(inst, "name_zh", iid)), change_bp))
    if len(rows) < 2:
        return "<div class='note'>暂无足够主要国债1D bp变动数据。</div>"
    rows.sort(key=lambda x: x[2])
    meta = []
    for iid, name, _ in rows:
        rname, symbol, color = _svg_resolve(data, iid, name=name)
        meta.append((rname, symbol, color))
    label_w = _svg_label_w([(m[0], m[1]) for m in meta])
    value_w = 76
    svg_w = max(int(width), label_w + 6 + 200 + value_w + 6)
    row_h = 34
    top = 8
    height = top + len(rows) * row_h + 10
    plot_left = label_w + 6
    plot_right = svg_w - value_w - 6
    plot_w = max(1.0, plot_right - plot_left)
    zero_x = (plot_left + plot_right) / 2
    max_abs = max(abs(v) for _, _, v in rows) or 1.0
    scale = (plot_w / 2) / max_abs
    parts = [_svg_open(svg_w, height, "主要国债1D bp变动")]
    parts.append(
        f'<line x1="{zero_x:.1f}" y1="4" x2="{zero_x:.1f}" y2="{height - 6}" stroke="{_SVG_ZERO}" stroke-width="1"/>'
    )
    for i, ((_iid, _name, val), (name, symbol, color)) in enumerate(zip(rows, meta)):
        y = top + i * row_h
        sign_color = "#0a7d32" if val > 0 else "#c62828" if val < 0 else _SVG_MUTED
        bar_w = abs(val) * scale
        x = zero_x if val >= 0 else zero_x - bar_w
        parts.append(_svg_label_text(label_w - 6, y + 13, y + 26, name, symbol, color))
        parts.append(
            f'<rect x="{x:.1f}" y="{y + 9:.1f}" width="{bar_w:.1f}" height="14" fill="{sign_color}" opacity="0.86"/>'
        )
        parts.append(
            f'<text x="{svg_w - 8:.1f}" y="{y + 21:.1f}" text-anchor="end" font-size="11" fill="{sign_color}">{esc(_svg_sbp(val))}</text>'
        )
    return _svg_finish(parts)


def svg_oil_structure(futures: dict[str, Any], *, width: int = 920) -> str:
    if not isinstance(futures, dict):
        futures = {}
    series = []
    months: list[str] = []
    colors = {"wti": "#12395c", "brent": "#ef6c00"}
    labels = {"wti": "WTI原油", "brent": "布伦特原油"}
    for family in ("wti", "brent"):
        spec = futures.get(family) or {}
        if not isinstance(spec, dict) or not spec.get("available"):
            continue
        pts = []
        for key in ("m1", "m2", "m3"):
            contract = spec.get(key) or {}
            month = contract.get("contract_month")
            raw = contract.get("settlement")
            if raw is None:
                raw = contract.get("close")
            if not month or raw is None:
                continue
            try:
                price = float(raw)
            except (TypeError, ValueError):
                continue
            if not math.isfinite(price) or price <= 0:
                continue
            pts.append((str(month), price))
            if str(month) not in months:
                months.append(str(month))
        if len(pts) >= 2:
            series.append((family, pts))
    if not series or not months:
        return "<div class='note'>暂无足够原油合约期限结构数据（需至少两个有效月份）。</div>"
    months.sort()
    width, height = int(width), 280
    left, right, top, bottom = 64, 24, 44, 42
    plot_w, plot_h = width - left - right, height - top - bottom
    all_vals = [v for _, pts in series for _, v in pts]
    vmin, vmax = min(all_vals), max(all_vals)
    if vmax == vmin:
        vmax = vmin + 1
    pad = (vmax - vmin) * 0.15
    vmin -= pad
    vmax += pad

    def x_of(month: str) -> float:
        idx = months.index(month)
        if len(months) == 1:
            return left + plot_w / 2
        return left + idx / (len(months) - 1) * plot_w

    def y_of(v: float) -> float:
        return top + (1 - (v - vmin) / (vmax - vmin)) * plot_h

    parts = [_svg_open(width, height, "原油M1-M3合约期限结构")]
    for i in range(5):
        v = vmin + (vmax - vmin) * i / 4
        y = y_of(v)
        parts.append(f'<line x1="{left}" y1="{y:.1f}" x2="{width - right}" y2="{y:.1f}" stroke="{_SVG_GRID}"/>')
        parts.append(
            f'<text x="{left - 6}" y="{y + 4:.1f}" text-anchor="end" font-size="10" fill="{_SVG_MUTED}">{esc(_svg_pos(v))}</text>'
        )
    for month in months:
        parts.append(
            f'<text x="{x_of(month):.1f}" y="{height - 16}" text-anchor="middle" font-size="10" fill="#40566b">{esc(month)}</text>'
        )
    for si, (family, pts) in enumerate(series):
        color = colors.get(family, "#12395c")
        coords = " ".join(f"{x_of(m):.1f},{y_of(v):.1f}" for m, v in pts)
        parts.append(f'<polyline points="{coords}" fill="none" stroke="{color}" stroke-width="2.2"/>')
        for m, v in pts:
            parts.append(f'<circle cx="{x_of(m):.1f}" cy="{y_of(v):.1f}" r="3.5" fill="{color}"/>')
            parts.append(
                f'<text x="{x_of(m):.1f}" y="{y_of(v) - 8:.1f}" text-anchor="middle" font-size="9" fill="{color}">{esc(_svg_pos(v))}</text>'
            )
        family_spec = FUTURES_FAMILIES.get(family) or {}
        legend_name = str(family_spec.get("name_zh") or labels.get(family, family))
        legend_code = str(family_spec.get("root") or "")
        lx = left + 8 + si * 150
        parts.append(f'<rect x="{lx}" y="14" width="18" height="3" fill="{color}"/>')
        parts.append(
            _svg_label_text(lx + 23, 16, 28, legend_name, legend_code, _SVG_DARK, anchor="start", name_size=11, code_size=9.5)
        )
    return _svg_finish(parts)


def svg_volatility(data: dict[str, Any], *, width: int = 920) -> str:
    rows = []
    for inst in data.get("instrument_list") or []:
        if _attr(inst, "asset_class", None) != AssetClass.VOLATILITY:
            continue
        iid = _attr(inst, "id", "")
        latest, _ = _value(data, iid)
        if latest is None or latest < 0:
            continue
        periods = _metric_periods(data, iid)
        change_pct = _period_value(periods, "1D", "pct")
        rows.append((str(iid), str(_attr(inst, "name_zh", iid)), latest, change_pct))
    if len(rows) < 2:
        return "<div class='note'>暂无足够波动率指标数据。</div>"
    meta = []
    for iid, name, _, _ in rows:
        rname, symbol, color = _svg_resolve(data, iid, name=name)
        meta.append((rname, symbol, color))
    label_w = _svg_label_w([(m[0], m[1]) for m in meta])
    latest_w = 64
    change_w = 68
    svg_w = max(int(width), label_w + 6 + 200 + latest_w + change_w + 8)
    row_h = 34
    top = 8
    height = top + len(rows) * row_h + 10
    plot_left = label_w + 6
    plot_right = svg_w - latest_w - change_w - 8
    plot_w = max(1.0, plot_right - plot_left)
    latest_x = plot_right + latest_w - 8
    change_x = svg_w - 8
    max_val = max(v for _, _, v, _ in rows) or 1.0
    parts = [_svg_open(svg_w, height, "波动率指标最新水平与1D变化")]
    for i, ((_iid, _name, latest, change_pct), (name, symbol, color)) in enumerate(zip(rows, meta)):
        y = top + i * row_h
        bar_w = max(1.0, latest / max_val * plot_w)
        bar_color = (
            "#12395c"
            if change_pct is None
            else "#0a7d32"
            if change_pct > 0
            else "#c62828"
            if change_pct < 0
            else _SVG_MUTED
        )
        parts.append(_svg_label_text(label_w - 6, y + 13, y + 26, name, symbol, color))
        parts.append(f'<rect x="{plot_left:.1f}" y="{y + 9:.1f}" width="{plot_w:.1f}" height="14" fill="#eef3f8"/>')
        parts.append(
            f'<rect x="{plot_left:.1f}" y="{y + 9:.1f}" width="{bar_w:.1f}" height="14" fill="{bar_color}" opacity="0.82"/>'
        )
        parts.append(
            f'<text x="{latest_x:.1f}" y="{y + 21:.1f}" text-anchor="end" font-size="11" fill="{_SVG_DARK}">{esc(_svg_pos(latest))}</text>'
        )
        if change_pct is not None:
            parts.append(
                f'<text x="{change_x:.1f}" y="{y + 21:.1f}" text-anchor="end" font-size="11" fill="{bar_color}">{esc(_svg_spct(change_pct))}</text>'
            )
    return _svg_finish(parts)

# ---------------------------------------------------------------------------
# Chapter sections
# ---------------------------------------------------------------------------
def _chapter_overview(data: dict[str, Any]) -> str:
    fixture, reasons = fixture_detection(data)
    fixture_html = ""
    if fixture:
        fixture_html = (
            "<div class='fixture-banner' role='alert'><span class='big'>"
            "模拟数据 · 非真实行情</span>"
            "本页使用离线夹具/模拟数据，仅用于版式、规则与流程校验，不代表任何真实市场报价或投资建议。"
            f"<div class='note'>识别依据：{esc('；'.join(reasons))}</div></div>"
        )
    label, banner_cls, banner_txt = _quality_status(data)
    q = data.get("quality") or {}
    coverage = _qval(q, "coverage", 0.0) or 0.0
    comparable = _qval(q, "comparable_count", 0) or 0
    expected = _qval(q, "expected_count", 0) or 0
    core_complete = bool(_qval(q, "core_complete", False))
    systemic = bool(_qval(q, "systemic_wrong_date", False))
    snap = data.get("snapshot") or {}
    late_note = ""
    if snap.get("is_late_catchup"):
        late_note = (
            "<div class='banner warn'>本次为迟启动补运行：计划快照 07:30（北京时间），"
            f"实际采集 {esc(_fmt_beijing(snap.get('actual_collection_time_utc')))}（北京时间）；"
            "历史行情按观测日筛选，部分利率数据可能含事后修订，无法还原当时可见版本。</div>"
        )
    backfill_note = ""
    if data.get("is_backfill"):
        backfill_note = (
            f"<div class='banner warn'>本版本为回补版本 v{esc(data.get('version'))}，"
            f"替代 v{esc(data.get('supersedes_version'))} 的展示；原版文件与版本记录保持不变。</div>"
        )
    lines = _main_summary(data)
    lines_html = "".join(f"<li>{esc(item['text'])}</li>" for item in lines)
    if not lines_html:
        lines_html = "<li>暂无足够合格数据生成主线，请查看附录中的数据来源与质量。</li>"
    alerts_html = "".join(f"<li>{esc(item)}</li>" for item in _alerts(data))
    market_dates = _market_dates(data, include_note=False)
    meta_line = (
        f"北京时间业务日 {esc(data.get('report_date'))} · 市场日期（各市场最新本地交易日）：{esc(market_dates)} · "
        f"报告生成（北京时间）：{esc(_fmt_beijing(data.get('generated_at_utc')))} · v{esc(data.get('version'))}"
    )
    return f"""
<section id="overview">
<h2>1. 速览</h2>
{fixture_html}
<div class='banner {banner_cls}'>{esc(banner_txt)} {esc(_quality_compact_text(data))}</div>
{late_note}{backfill_note}
<h3>今日主线（1-3条）</h3>
<ol class="summary-lines">{lines_html}</ol>
<h3>核心资产速览</h3>
<p class='meta'>{meta_line}</p>
{_core_asset_table(data)}
<h3>异常与质量提示</h3>
<ul class="alert-list">{alerts_html}</ul>
</section>"""


def _chapter_equities(data: dict[str, Any]) -> str:
    groups = ["equity_cn", "equity_hk", "equity_us", "equity_jp", "equity_kr", "equity_sg", "equity_my", "equity_vn", "equity_au", "equity_nz", "equity_eu", "equity_uk"]
    ids = [i.id for i in data["instrument_list"] if i.group in groups and i.id != "us_spx_ew"]
    extremes = data.get("extremes") or []
    ext_html = "<p class='note'>未触发极端行情复核阈值。</p>"
    if extremes:
        ext_rows = "".join(
            f"<tr><td>{_instrument_label(data, x.get('instrument_id') or '', name=x.get('name_zh'), symbol=x.get('symbol'))}</td>"
            f"<td class='num'>{change_span(x.get('move'), 'bp' if x.get('unit') == 'bp' else 'pct')}</td>"
            f"<td>{esc(_extreme_criterion(x))}</td></tr>"
            for x in extremes
        )
        ext_html = (
            "<div class='table-scroll'><table><thead><tr><th>标的</th>"
            "<th class='num'>1D变动</th><th>复核依据</th></tr></thead>"
            f"<tbody>{ext_rows}</tbody></table></div>"
        )
    charts = data.get("charts") or {}
    return f"""
<section id="equities">
<h2>2. 全球权益市场</h2>
{_instrument_table(data, ids)}
<h3>极端行情复核</h3>
{ext_html}
<div class='chart'>{svg_equity_comparison(charts.get('ranking') or [], charts.get('positions') or [])}</div>
<div class='chart'><div class='chart-title'>近期走势</div>{svg_trends(charts.get('trends') or {})}</div>
</section>"""


def _chapter_sectors(data: dict[str, Any]) -> str:
    def sector_html(block: dict[str, Any], title: str) -> str:
        rows = []
        for r in block.get("rows") or []:
            rows.append(
                f"<tr><td>{_instrument_label(data, r.get('id') or '', name=r.get('name_zh'), symbol=r.get('symbol'))}</td>"
                f"<td class='num'>{change_span(r.get('return_1d_pct'))}</td>"
                f"<td class='num'>{esc(fmt_value(r.get('latest'), 1))}</td></tr>"
            )
        br = block.get("breadth") or {}
        breadth = (
            f"上涨 {br.get('advancers')} / 下跌 {br.get('decliners')} / 平盘 {br.get('unchanged')}，"
            f"上涨占比 {br.get('advance_ratio', 0):.1%}"
            if br.get("available")
            else "成分涨跌数据不足"
        )
        eq = block.get("equal_weight_return_1d_pct")
        eq_txt = fmt_signed_pct(eq, 1)
        return f"""
<h3>{esc(title)}</h3>
<p class='note'>等权平均 1D：{esc(eq_txt)}；广度：{esc(breadth)}。</p>
<div class='table-scroll'><table class='allow-wrap'><thead><tr><th>标的</th><th class='num'>1D</th><th class='num'>最新</th></tr></thead><tbody>{''.join(rows) or "<tr><td colspan='3'>暂无数据</td></tr>"}</tbody></table></div>"""
    inst_map = data.get("instruments") or {}

    def _registered_name_html(value: Any) -> str:
        key = str(value)
        if key in inst_map or key in INSTRUMENTS:
            return _instrument_label(data, key)
        return esc(value)

    conc = data.get("concentration") or {}
    if conc.get("available"):
        conc_rows = "".join(
            f"<tr><td>前{esc(n)}大</td><td class='num'>{esc(fmt_value(v.get('weight_pct'), 1))}%</td>"
            f"<td>{'、'.join(_registered_name_html(x) for x in (v.get('names') or []))}</td></tr>"
            for n, v in (conc.get("top") or {}).items()
        )
        conc_html = (
            "<div class='table-scroll'><table class='allow-wrap'><thead><tr><th>集中度</th>"
            "<th class='num'>权重占比</th><th>名称</th></tr></thead>"
            f"<tbody>{conc_rows}</tbody></table></div>"
        )
    else:
        conc_html = f"<p class='note'>集中度：不可用（{esc(conc.get('reason', '缺少可靠权重'))}）。</p>"
    contrib = data.get("index_contribution") or {}
    if contrib.get("available"):
        top = "、".join(
            f"{_registered_name_html(k)} {esc(_signed_1(v, 'pp'))}"
            for k, v in (contrib.get("top_positive") or [])[:3]
        )
        bottom = "、".join(
            f"{_registered_name_html(k)} {esc(_signed_1(v, 'pp'))}"
            for k, v in (contrib.get("top_negative") or [])[:3]
        )
        contrib_html = f"<p>一般指数贡献度（按可靠权重）：正向 {top}；负向 {bottom}。</p>"
    else:
        contrib_html = f"<p class='note'>一般指数贡献度：不可用（{esc(contrib.get('reason', '缺少可靠权重'))}）。</p>"
    themes = []
    for r in ((data.get("sectors") or {}).get("china_adr") or {}).get("rows") or []:
        ret = r.get("return_1d_pct")
        if ret is not None and abs(ret) >= 2.0:
            label = _instrument_label(data, r.get('id') or '', name=r.get('name_zh'), symbol=r.get('symbol'))
            themes.append(f"{label} {esc(fmt_signed_pct(ret, 1))}")
    themes_html = "、".join(themes) if themes else "暂无单日±2.0%以上的重点主题异动"
    adr_block = (data.get("sectors") or {}).get("china_adr") or {}
    cn_weights = data.get("cn_index_weights") or {}
    cn_indices = cn_weights.get("indices") if isinstance(cn_weights, dict) else {}
    index_order = ["000300", "000985", "000688", "931643"]
    if isinstance(cn_indices, dict):
        for code in cn_indices:
            if code not in index_order:
                index_order.append(code)
    cn_index_map = {
        "000300": ("cn_csi300", "沪深300"),
        "000985": ("cn_csi_all", "中证全指"),
        "000688": ("cn_star50", "科创50"),
        "931643": ("cn_star_chinext50", "科创创业50"),
    }
    cn_rows = []
    for code in index_order:
        item = cn_indices.get(code) if isinstance(cn_indices, dict) else None
        iid, idx_name = cn_index_map.get(code, (str(code), str(code)))
        idx_label = _instrument_label(data, iid, name=idx_name, symbol=str(code))
        if not isinstance(item, dict) or not item.get("available"):
            reason = ""
            if isinstance(item, dict):
                reason = str(item.get("reason") or item.get("error") or "不可用")
            else:
                reason = "不可用"
            cn_rows.append(
                f"<tr><td>{idx_label}</td><td>—</td><td class='num'>—</td>"
                f"<td class='num'>—</td><td class='num'>—</td>"
                f"<td class='missing'>{esc(reason)}</td></tr>"
            )
            continue
        names = "、".join(str(x) for x in (item.get("top10_names") or [])[:10])
        cn_rows.append(
            f"<tr><td>{idx_label}</td><td>{esc(item.get('date'))}</td>"
            f"<td class='num'>{esc(item.get('count'))}</td>"
            f"<td class='num'>{esc(_svg_pct(item.get('top5_weight_pct')))}</td>"
            f"<td class='num'>{esc(_svg_pct(item.get('top10_weight_pct')))}</td>"
            f"<td>{esc(names)}</td></tr>"
        )
    cn_html = (
        "<h3>A股指数月末样本权重与集中度（各指数独立）</h3>"
        "<div class='table-scroll'><table class='allow-wrap'><thead><tr>"
        "<th>指数</th><th>日期</th><th class='num'>数量</th>"
        "<th class='num'>Top5</th><th class='num'>Top10</th><th>主要名称/状态</th>"
        f"</tr></thead><tbody>{''.join(cn_rows)}</tbody></table></div>"
    )
    return f"""
<section id="sectors">
<h2>3. 行业主题及特色板块</h2>
{sector_html(adr_block, '美股板块：中概股')}
{cn_html}
<h3>集中度与一般指数贡献度</h3>
{conc_html}{contrib_html}
<p class='note'>重点主题（|1D|≥2.0%的样本个股）：{themes_html}。</p>
</section>"""


def _signed_1(v: Any, suffix: str = "") -> str:
    if v is None:
        return "—"
    try:
        number = float(v)
    except (TypeError, ValueError):
        return "—"
    if not math.isfinite(number):
        return "—"
    if round(number, 1) == 0:
        return f"0.0{suffix}"
    return f"{number:+,.1f}{suffix}"


def _chapter_rates(data: dict[str, Any]) -> str:
    yield_ids = [i.id for i in data["instrument_list"] if i.group == "rates_govt"]
    money_ids = [
        i.id for i in data["instrument_list"]
        if i.group in ("rates_cn_money", "rates_cn_irs", "rates_cn_policy", "rates_cn_ncd", "rates_us_money", "rates_us_policy", "rates_ois", "rates_meeting", "rates_eu_policy", "rates_jp_policy", "rates_uk_policy", "rates_term_premium")
    ]
    spread_insts = data.get("instruments") or {}

    def _term_spread_label(sp: dict[str, Any]) -> str:
        label = sp.get("label")
        long_id = sp.get("long_id")
        short_id = sp.get("short_id")
        long_inst = spread_insts.get(long_id) if long_id else None
        if long_inst is None and long_id:
            long_inst = INSTRUMENTS.get(long_id)
        short_inst = spread_insts.get(short_id) if short_id else None
        if short_inst is None and short_id:
            short_inst = INSTRUMENTS.get(short_id)
        long_sym = str(_attr(long_inst, "symbol", "") or "").strip() if long_inst is not None else ""
        short_sym = str(_attr(short_inst, "symbol", "") or "").strip() if short_inst is not None else ""
        if long_sym and short_sym:
            return _instrument_label(
                data,
                str(long_id),
                name=label,
                symbol=f"{long_sym} − {short_sym}",
                unit="",
            )
        return esc(label)

    spread_rows = []
    for sp in data.get("term_spreads") or []:
        spread_label = _term_spread_label(sp)
        if sp.get("available"):
            spread_rows.append(
                f"<tr><td>{spread_label}</td><td class='num'>{esc(fmt_signed_bp(sp.get('spread_bp'), 1))}</td>"
                f"<td class='num'>{change_span(sp.get('change_1d_bp'), 'bp')}</td>"
                f"<td>{esc(sp.get('date'))}</td></tr>"
            )
        else:
            spread_rows.append(
                f"<tr><td>{spread_label}</td><td colspan='3' class='missing'>—（数据不足）</td></tr>"
            )
    obs_map = data.get("observations") or {}
    lag_ids = (
        "uk_y_10y",
        "us_term_premium_10y",
        "uk_sonia_ois_1y",
        "uk_sonia_ois_2y",
        "uk_sonia_ois_5y",
        "uk_sonia_ois_10y",
    )
    lag_rows = []
    for iid in lag_ids:
        obs = obs_map.get(iid) if isinstance(obs_map, dict) else None
        if obs is None:
            continue
        val = _attr(obs, "value", None)
        if val is None:
            continue
        label = _instrument_label(data, iid)
        data_date = _attr(obs, "local_trade_date", None) or _attr(obs, "trade_date", None)
        status_raw = _attr(obs, "status", "")
        status = str(getattr(status_raw, "value", status_raw))
        meta = _attr(obs, "meta", {}) or {}
        lagged = status not in ("ok", "normal") or bool(meta.get("lagged") or meta.get("reference_only"))
        note = (
            "滞后/参考值，仅标注数据日，不参与1D"
            if lagged
            else "已发布观测值参考，不补零"
        )
        lag_rows.append(
            f"<tr><td>{label}</td><td>{esc(str(data_date) if data_date else '—')}</td>"
            f"<td class='num'>{esc(fmt_value(val, 1))}%</td><td>{esc(status or '—')}</td>"
            f"<td>{esc(note)}</td></tr>"
        )
    lag_html = (
        "<div class='table-scroll'><table class='allow-wrap'><thead><tr><th>品种</th>"
        "<th>数据日</th><th class='num'>数值</th><th>状态</th><th>说明</th></tr></thead>"
        f"<tbody>{''.join(lag_rows)}</tbody></table></div>"
        if lag_rows
        else "<p class='note'>暂无英国国债/美国ACM已发布滞后参考值。</p>"
    )
    return f"""
<section id="rates">
<h2>4. 利率</h2>
<h3>主要国债收益率（水平 %，变动 bp）</h3>
{_instrument_table(data, yield_ids, bp_periods=True)}
<h3>滞后参考（英国央行 / 美国ACM；仅数据日与参考值）</h3>
{lag_html}
<h3>期限利差</h3>
<div class='table-scroll'><table class='allow-wrap'><thead><tr><th>利差</th><th class='num'>当前</th><th class='num'>1D变动</th><th>日期</th></tr></thead><tbody>{''.join(spread_rows)}</tbody></table></div>
<div class='chart'><div class='chart-title'>主要国债1D bp变动</div>{svg_rate_changes(data)}</div>
<div class='chart'><div class='chart-title'>收益率曲线对照（最新可见值）</div>{svg_yield_curves(data)}</div>
<details><summary>展开：货币市场、IRS、政策利率、NCD与OIS/会议定价</summary>
<div class="fold-body">{_compact_table(data, money_ids, bp_periods=True)}</div></details>
</section>"""


def _chapter_fx(data: dict[str, Any]) -> str:
    fx_ids = [i.id for i in data["instrument_list"] if i.asset_class == AssetClass.FX]
    strength = data.get("fx_strength") or {}
    if strength.get("available"):
        srows = "".join(
            f"<tr><td>{_instrument_label(data, str(ccy), name=_SVG_FX_NAMES.get(ccy, ccy), symbol=ccy, unit='')}</td>"
            f"<td class='num'>{change_span(val)}</td></tr>"
            for ccy, val in (strength.get("ranked") or [])
        )
        strength_html = (
            "<details><summary>展开：币种相对美元强弱（1D）数值表</summary><div class='fold-body'>"
            "<div class='table-scroll'><table class='allow-wrap'><thead><tr><th>币种</th>"
            "<th class='num'>相对美元强弱(1D)</th></tr></thead>"
            f"<tbody>{srows}</tbody></table></div>"
            "</div></details>"
        )
    else:
        strength_html = ""
    metrics_map = data.get("metrics") or {}
    snap_ids = [i.id for i in data["instrument_list"] if i.id in (data.get("quotes") or {})]
    snap_rows = []
    for iid in snap_ids:
        q = data["quotes"][iid]
        meta = _attr(q, "meta", {}) or {}
        info = (metrics_map.get(iid) or {}).get("snapshot_change") or {}
        price = info.get("price") if info else _attr(q, "price")
        if price is None:
            price_html = "—"
            change_html = "—"
            baseline_bj = "—"
            quote_time_bj = "—"
        else:
            price_html = esc(fmt_value(price, 1))
            baseline_raw = (
                info.get("baseline_time_utc")
                if info
                else (
                    meta.get("previous_quote_time_utc")
                    or meta.get("previous_captured_at_utc")
                    or meta.get("baseline_time_utc")
                )
            )
            baseline_bj = (
                _fmt_beijing(baseline_raw, "%Y-%m-%d %H:%M:%S")
                if baseline_raw
                else "—"
            )
            quote_raw = (
                info.get("quote_time_utc")
                if info
                else (
                    _attr(q, "captured_at_utc")
                    if not meta.get("captured_at_inferred")
                    else None
                )
            )
            quote_time_bj = (
                _fmt_beijing(quote_raw, "%Y-%m-%d %H:%M:%S")
                if quote_raw
                else "—"
            )
            if info:
                change_pct = info.get("change_pct")
                change_available = bool(info.get("change_available"))
                if change_available and change_pct is not None:
                    if info.get("cross_period"):
                        change_html = (
                            "<span class='tag'>较上次可得快照</span> "
                            + change_span(change_pct)
                        )
                    elif info.get("adjacent_session"):
                        change_html = (
                            "<span class='tag'>较上一交易日快照</span> "
                            + change_span(change_pct)
                        )
                    elif info.get("is_24h"):
                        change_html = "<span class='tag'>24h</span> " + change_span(change_pct)
                    else:
                        change_html = change_span(change_pct)
                else:
                    change_html = "—"
            else:
                # Metrics can omit stale instruments; only show a reference
                # change when both timestamps are verifiable and baseline < quote.
                quote_dt = _parse_dt(quote_raw)
                baseline_dt = _parse_dt(baseline_raw)
                price_num = None
                prev_num = None
                try:
                    raw_price = float(price)
                    if math.isfinite(raw_price) and raw_price > 0:
                        price_num = raw_price
                except (TypeError, ValueError):
                    pass
                try:
                    raw_prev = float(_attr(q, "previous_price"))
                    if math.isfinite(raw_prev) and raw_prev > 0:
                        prev_num = raw_prev
                except (TypeError, ValueError):
                    pass
                if (
                    quote_dt is not None
                    and baseline_dt is not None
                    and baseline_dt < quote_dt
                    and price_num is not None
                    and prev_num is not None
                ):
                    fallback_pct = (price_num / prev_num - 1.0) * 100.0
                    if math.isfinite(fallback_pct):
                        change_html = (
                            "<span class='tag'>较上次可得快照（仅参考）</span> "
                            + change_span(fallback_pct)
                        )
                    else:
                        change_html = "—"
                else:
                    change_html = "—"
        completed_raw = info.get("request_completed_utc") if info else None
        if completed_raw is None:
            completed_raw = meta.get("completed_at_utc") or meta.get("completed_at")
        completed_bj = (
            _fmt_beijing(completed_raw, "%Y-%m-%d %H:%M:%S")
            if completed_raw
            else "—"
        )
        snap_rows.append(
            f"<tr><td>{_instrument_label(data, iid)}</td>"
            f"<td class='num'>{price_html}</td>"
            f"<td>{change_html}</td>"
            f"<td>{esc(baseline_bj)}</td>"
            f"<td>{esc(quote_time_bj)}</td>"
            f"<td>{esc(completed_bj)}</td>"
            f"<td>{esc(_attr(q, 'source'))} / {esc(_attr(q, 'status'))}</td></tr>"
        )
    return f"""
<section id="fx">
<h2>5. 外汇</h2>
{_instrument_table(data, fx_ids)}
<div class='chart'><div class='chart-title'>币种相对美元强弱（1D）</div>{svg_fx_strength(strength)}</div>
{strength_html}
<details><summary>展开：07:30 快照（FX/现货/BTC；北京时间与来源分列）</summary>
<div class="fold-body"><div class='table-scroll'><table class='allow-wrap'><thead><tr><th>标的</th><th class='num'>快照价</th><th>变化（24h或参考）</th><th>基准北京时间</th><th>报价时间(北京)</th><th>请求完成(北京)</th><th>来源/状态</th></tr></thead><tbody>{''.join(snap_rows) or "<tr><td colspan='7'>暂无快照数据</td></tr>"}</tbody></table></div></div></details>
</section>"""


def _chapter_commodities(data: dict[str, Any]) -> str:
    ids = [i.id for i in data["instrument_list"] if i.asset_class in (AssetClass.COMMODITY, AssetClass.CRYPTO)]
    futures = data.get("futures") or {}
    frows = []
    for family, spec in futures.items():
        meta = FUTURES_FAMILIES.get(family) or {}
        if meta:
            family_cell = _instrument_label(
                data,
                str(meta.get("spot_instrument") or family),
                name=meta.get("name_zh"),
                symbol=meta.get("root"),
                unit=meta.get("unit"),
            )
        else:
            family_cell = esc(family)
        if not isinstance(spec, dict) or not spec.get("available"):
            reason = spec.get("reason", spec.get("status")) if isinstance(spec, dict) else "不可用"
            frows.append(
                f"<tr><td>{family_cell}</td><td colspan='8' class='missing'>不可用：{esc(reason)}</td></tr>"
            )
            continue
        m1 = spec.get("m1") or {}
        m2 = spec.get("m2") or {}
        m3 = spec.get("m3") or {}
        sp = spec.get("spreads") or {}
        ref = len(spec.get("reference_only") or [])
        m1_price = m1.get("settlement") if m1.get("settlement") is not None else m1.get("close")
        m2_price = m2.get("settlement") if m2.get("settlement") is not None else m2.get("close")
        m3_price = m3.get("settlement") if m3.get("settlement") is not None else m3.get("close")
        basis_status = sp.get("spot_m1_status")
        basis_note = "" if sp.get("spot_m1") is not None else (
            f"；基差未出({basis_status})" if basis_status and basis_status != "ok" else "；基差未出"
        )
        m1_m2_pct = sp.get("m1_m2_pct")
        m2_m3_pct = sp.get("m2_m3_pct")
        frows.append(
            f"<tr><td>{family_cell}</td><td>{esc(spec.get('trade_date'))}</td>"
            f"<td class='num'>{esc(m1.get('contract_month'))} / {esc(fmt_value(m1_price, 1))}</td>"
            f"<td class='num'>{esc(m2.get('contract_month'))} / {esc(fmt_value(m2_price, 1))}</td>"
            f"<td class='num'>{esc(m3.get('contract_month'))} / {esc(fmt_value(m3_price, 1))}</td>"
            f"<td class='num'>{esc(fmt_value(sp.get('m1_m2'), 1))} / "
            f"{esc(fmt_signed_pct(m1_m2_pct, 1) if m1_m2_pct is not None else '—')}</td>"
            f"<td class='num'>{esc(fmt_value(sp.get('m2_m3'), 1))} / "
            f"{esc(fmt_signed_pct(m2_m3_pct, 1) if m2_m3_pct is not None else '—')}</td>"
            f"<td class='num'>{esc(fmt_value(sp.get('spot_m1'), 1))} / "
            f"{esc(fmt_signed_pct(sp.get('spot_m1_pct'), 1) if sp.get('spot_m1_pct') is not None else '—')}</td>"
            f"<td>未知月份仅参考 {ref} 条；连续序列 {len((spec.get('continuous') or {}).get('series') or [])} 点{esc(basis_note)}</td></tr>"
        )
    return f"""
<section id="commodities">
<h2>6. 商品及BTC</h2>
{_instrument_table(data, ids)}
<div class='chart'><div class='chart-title'>原油结构（WTI / 布伦特 M1-M3 实际合约价格）</div>{svg_oil_structure(futures)}</div>
<h3>期货实际合约、价差与连续序列</h3>
<div class='table-scroll'><table><thead><tr><th>品种</th><th>交易日</th><th class='num'>M1</th><th class='num'>M2</th><th class='num'>M3</th><th class='num'>M1-M2</th><th class='num'>M2-M3</th><th class='num'>现货-M1</th><th>说明</th></tr></thead><tbody>{''.join(frows) or "<tr><td colspan='9'>暂无实际合约链数据</td></tr>"}</tbody></table></div>
</section>"""


def _chapter_cftc(data: dict[str, Any]) -> str:
    rows = []
    cftc_codes: dict[str, str] = {}
    for c in data.get("cftc") or []:
        if not isinstance(c, dict):
            continue
        cid = str(c.get("id") or "")
        raw_code = c.get("contract_market_code")
        display_code = str(raw_code).strip() if raw_code not in (None, "") else cid
        cftc_codes[cid] = display_code
        cftc_label = _instrument_label(data, cid, name=c.get("name_zh"), symbol=display_code)
        if not c.get("available"):
            rows.append(
                f"<tr><td>{cftc_label}</td><td>{esc(c.get('report_type'))}</td>"
                f"<td colspan='7' class='missing'>不可用：{esc(c.get('reason', c.get('status')))}</td></tr>"
            )
            continue
        week = c.get("week_change_same_weekday")
        week_txt = _signed_1(week) if week is not None else f"缺失({c.get('week_change_status')})"
        pct = c.get("percentile_52w")
        pct_txt = "—" if pct is None else f"{fmt_value(pct, 1)}%"
        rows.append(
            f"<tr><td>{cftc_label}</td><td>{esc(c.get('report_type'))} futures-only</td>"
            f"<td>{esc(c.get('report_date'))}</td><td>{esc(c.get('release_date') or '未知')}</td>"
            f"<td class='num'>{esc(fmt_value(c.get('open_interest'), 1))}</td>"
            f"<td class='num'>{esc(fmt_value(c.get('primary_net'), 1))}</td>"
            f"<td class='num'>{esc(fmt_value(c.get('change_vs_previous'), 1))}</td>"
            f"<td class='num'>{esc(week_txt)}</td>"
            f"<td class='num'>{esc(pct_txt)}</td></tr>"
        )
    charts = data.get("charts") or {}
    chart_rows = []
    for row in charts.get("cftc") or []:
        if isinstance(row, dict):
            item = dict(row)
            rid = str(row.get("id") or "")
            item["symbol"] = cftc_codes.get(rid) or rid
            chart_rows.append(item)
        else:
            chart_rows.append(row)
    return f"""
<section id="cftc">
<h2>7. CFTC持仓</h2>
<div class='table-scroll'><table><thead><tr><th>品种</th><th>报告类型</th><th>统计日</th><th>实际发布日</th><th class='num'>未平仓</th><th class='num'>主净头寸</th><th class='num'>较上期</th><th class='num'>同星期周变</th><th class='num'>52周分位</th></tr></thead><tbody>{''.join(rows) or "<tr><td colspan='9'>暂无CFTC数据</td></tr>"}</tbody></table></div>
<div class='chart'><div class='chart-title'>CFTC主净头寸52周分位</div>{svg_cftc(chart_rows)}</div>
</section>"""


def _chapter_vol(data: dict[str, Any]) -> str:
    ids = [i.id for i in data["instrument_list"] if i.asset_class == AssetClass.VOLATILITY]
    return f"""
<section id="volatility">
<h2>8. 波动率</h2>
{_instrument_table(data, ids)}
<div class='chart'><div class='chart-title'>波动率指标最新水平与1D变化</div>{svg_volatility(data)}</div>
</section>"""


def format_macro_value(v: Any) -> str:
    if v is None:
        return "—"
    if isinstance(v, bool):
        return str(v)
    if isinstance(v, (int, float)):
        number = float(v)
        if not math.isfinite(number):
            return "—"
        if round(number, 1) == 0:
            number = 0.0
        return fmt_value(number, 1)
    text = str(v)
    if not text.strip():
        return "—"
    m = re.fullmatch(r"\s*([+-]?(?:(?:[0-9]{1,3}(?:,[0-9]{3})+|[0-9]+)(?:\.[0-9]+)?|\.[0-9]+))([^0-9]*)\s*", text)
    if not m:
        return text
    try:
        number = float(m.group(1).replace(",", ""))
    except ValueError:
        return text
    if not math.isfinite(number):
        return text
    if round(number, 1) == 0:
        number = 0.0
    prefix = "+" if number > 0 and m.group(1).startswith("+") else ""
    return f"{prefix}{fmt_value(number, 1)}{m.group(2)}"


def _chapter_macro_news(data: dict[str, Any]) -> str:
    macro_rows = []
    for ev in data.get("macro") or []:
        if not isinstance(ev, dict):
            continue
        link = _safe_link(ev.get("url"), ev.get("name"))
        macro_rows.append(
            f"<tr><td>{esc(ev.get('event_time_utc'))}</td><td>{esc(ev.get('country'))}</td>"
            f"<td>{link}</td><td class='num'>{esc(format_macro_value(ev.get('actual')))}</td>"
            f"<td class='num'>{esc(format_macro_value(ev.get('forecast')))}</td><td class='num'>{esc(format_macro_value(ev.get('previous')))}</td>"
            f"<td>{esc(ev.get('source'))}</td></tr>"
        )
    news_items = []
    for ev in data.get("news") or []:
        if not isinstance(ev, dict):
            continue
        raw_url = ev.get("url")
        link = _safe_link(raw_url, ev.get("title"))
        before = ev.get("before_market_close") or {}
        tags = [m for m, ok in before.items() if ok]
        tag_html = "".join(f"<span class='tag'>{esc(m)}收盘前</span>" for m in tags[:4])
        if not tags:
            tag_html = "<span class='tag warn'>晚于主要市场收盘，不用于解释先收盘</span>"
        if raw_url and not _safe_url(raw_url):
            tag_html += "<span class='tag missing'>链接已移除非http(s)地址</span>"
        news_items.append(
            f"<li><span class='note'>{esc(ev.get('published_at_utc'))} · {esc(ev.get('source'))}</span> {link}"
            f"<div class='small'>{tag_html}</div><div class='note'>{esc(ev.get('summary'))}</div></li>"
        )
    return f"""
<section id="macro-news">
<h2>9. 宏观与重大事件</h2>
<h3>宏观发布</h3>
<div class='table-scroll'><table><thead><tr><th>时间(UTC)</th><th>国家/地区</th><th>事件</th><th class='num'>实际</th><th class='num'>预期</th><th class='num'>前值</th><th>来源</th></tr></thead><tbody>{''.join(macro_rows) or "<tr><td colspan='7'>暂无可用宏观发布数据</td></tr>"}</tbody></table></div>
<h3>新闻与重大事件</h3>
<ul class="news">{''.join(news_items) or "<li>暂无可用新闻数据</li>"}</ul>
</section>"""


def _chapter_followup(data: dict[str, Any]) -> str:
    fu = data.get("follow_up") or {}
    macro_items = []
    for ev in fu.get("upcoming_macro") or []:
        if not isinstance(ev, dict):
            continue
        macro_items.append(
            f"<li>{esc(ev.get('event_time_utc'))} · {esc(ev.get('country'))} · {esc(ev.get('name'))}</li>"
        )
    known_markets = {code for code, _label in _HOLIDAY_MARKET_COLUMNS}
    holidays_by_date: dict[str, dict[str, str]] = {}
    for h in fu.get("upcoming_holidays") or []:
        if not isinstance(h, dict):
            continue
        date_txt = str(h.get("date") or "").strip()
        market = str(h.get("market") or "").strip()
        if not date_txt or market not in known_markets:
            continue
        day_map = holidays_by_date.setdefault(date_txt, {})
        if bool(h.get("partial")):
            day_map.setdefault(market, "partial")
        else:
            day_map[market] = "full"
    holiday_head = "<th scope='col'>日期</th>" + "".join(
        f"<th scope='col'>{esc(label)}</th>" for _, label in _HOLIDAY_MARKET_COLUMNS
    )
    holiday_rows = []
    for date_txt in sorted(holidays_by_date):
        active = holidays_by_date[date_txt]
        cells = [f"<th scope='row'>{esc(date_txt)}</th>"]
        for code, _label in _HOLIDAY_MARKET_COLUMNS:
            state = active.get(code)
            if state == "full":
                cells.append("<td class='holiday-hit'>×</td>")
            elif state == "partial":
                label = "缩短交易日" if code in ("AU", "NZ") else "半日交易"
                cells.append(
                    f"<td title=\"{label}\" style=\"color:#12395c;font-weight:700\">P</td>"
                )
            else:
                cells.append("<td></td>")
        holiday_rows.append("<tr>" + "".join(cells) + "</tr>")
    holiday_table = (
        "<div class='table-scroll holiday-scroll'><table class='holiday-table'>"
        f"<thead><tr>{holiday_head}</tr></thead>"
        f"<tbody>{''.join(holiday_rows)}</tbody></table></div>"
    )
    holiday_empty = "" if holiday_rows else "<p class='note'>未来7天无主要市场假期记录</p>"
    next_sched = fu.get("next_schedule_beijing") or {}
    return f"""
<section id="followup">
<h2>10. 后续关注</h2>
<h3>待发布宏观事件</h3>
<ul>{''.join(macro_items) or "<li>暂无可靠未来宏观日历数据</li>"}</ul>
<h3>市场假期</h3>
{holiday_table}{holiday_empty}
<h3>下次计划时间（北京时间）</h3>
<p class='note'>快照 {esc(_fmt_beijing(next_sched.get('snapshot')))} · 冻结 {esc(_fmt_beijing(next_sched.get('freeze')))} · 交付 {esc(_fmt_beijing(next_sched.get('deliver')))}（均为北京时间）</p>
<p class='note'>仅供个人研究参考，不构成投资建议。</p>
</section>"""


def _appendix_quality(data: dict[str, Any]) -> str:
    q = data.get("quality") or {}
    status_label, _, _ = _quality_status(data)
    issues = "".join(f"<li>{esc(_display_text(x))}</li>" for x in (_qval(q, "issues", []) or [])) or "<li>无</li>"
    rows = []
    for r in data.get("source_rows") or []:
        if not isinstance(r, dict):
            continue
        meta = r.get("meta") or {}
        cross = meta.get("cross_check_csindex") or meta.get("cross_check_yahoo") or meta.get("cross_check_stooq")
        cross_txt = ""
        if isinstance(cross, dict):
            cross_txt = (
                f"交叉校验差异 {fmt_value(cross.get('diff_pct', 0), 1)}% "
                f"({'通过' if cross.get('ok') else '冲突'})"
            )
        fill = meta.get("official_backfill")
        if r.get("id") == "eu_stoxx600" and isinstance(fill, dict) and fill.get("dates"):
            cross_txt = f"STOXX 官方收盘补齐 {len(fill['dates'])} 日，核对 {fill.get('overlap_count', 0)} 日"
        rows.append(
            f"<tr><td>{_instrument_label(data, r.get('id') or '', name=r.get('name_zh'))}</td><td>{esc(r.get('asset_class'))}</td>"
            f"<td>{'P0' if r.get('is_p0') else '—'}</td><td>{esc(r.get('source'))}</td>"
            f"<td>{esc(r.get('price_type'))}</td><td>{esc(r.get('status'))}</td>"
            f"<td>{esc(r.get('trade_date') or '—')}</td><td>{esc(r.get('fetched_at_utc') or '—')}</td>"
            f"<td>{'有' if r.get('has_history') else '无'}</td><td>{esc(cross_txt)}</td></tr>"
        )
    fm = data.get("fetch_meta") or {}
    news_meta = fm.get("news") or {} if isinstance(fm, dict) else {}
    macro_meta = fm.get("macro") or {} if isinstance(fm, dict) else {}
    fixture, reasons = fixture_detection(data)
    summary_evidence = "".join(
        f"<li>{esc(item['text'])}<div class='evidence'>证据：{esc(item['evidence'])}</div></li>"
        for item in _main_summary(data)
    ) or "<li>无</li>"
    coverage = _qval(q, "coverage", 0.0) or 0.0
    comparable = _qval(q, "comparable_count", 0) or 0
    expected = _qval(q, "expected_count", 0) or 0
    core_complete = bool(_qval(q, "core_complete", False))
    systemic = bool(_qval(q, "systemic_wrong_date", False))
    excluded = _qval(q, "excluded_holidays", []) or []
    missing = _qval(q, "missing_instruments", []) or []
    snap = data.get("snapshot") or {}
    return f"""
<details id="quality">
<summary>附录：数据来源与质量</summary>
<div class="fold-body">
<div class='meta'>报告日（北京时间业务日）：{esc(data.get('report_date'))} · 版本 v{esc(data.get('version'))}
· 生成时间（UTC）：{esc(data.get('generated_at_utc'))}
· 快照计划（UTC）：{esc(snap.get('planned_snapshot_time_utc'))} · 实际采集（UTC）：{esc(snap.get('actual_collection_time_utc'))}
· 冻结（UTC）：{esc(snap.get('frozen_at_utc'))}</div>
{"<div class='banner bad'>模拟数据识别：<b>离线夹具/模拟来源</b>，非真实行情。" + esc("；".join(reasons)) + "</div>" if fixture else ""}
<p>质量状态：<b>{esc(status_label)}</b>；P0可比覆盖率 {coverage:.1%}（{comparable}/{expected}）；核心市场：{'完整' if core_complete else '不完整'}；系统性错日：{'是' if systemic else '否'}；真实休市排除 {len(excluded)} 个；缺失 {len(missing)} 个（保留在分母）。</p>
<ul>{issues}</ul>
<p class='note'>新闻源状态：{esc(news_meta.get('status', '未知'))} {esc(news_meta.get('error', ''))}；宏观源状态：{esc(macro_meta.get('status', '未知'))} {esc(macro_meta.get('error', ''))}。采集模式：{esc(fm.get('mode', '未知') if isinstance(fm, dict) else '未知')}。</p>
<details><summary>摘要证据明细</summary><div class="fold-body"><ul>{summary_evidence}</ul></div></details>
<div class='table-scroll'><table><thead><tr><th>标的</th><th>类别</th><th>P0</th><th>来源</th><th>价格类型</th><th>状态</th><th>交易日</th><th>获取时间(UTC)</th><th>历史</th><th>交叉校验</th></tr></thead><tbody>{''.join(rows)}</tbody></table></div>
</div>
</details>"""


def _hero_fixture_banner(data: dict[str, Any]) -> str:
    fixture, reasons = fixture_detection(data)
    if not fixture:
        return ""
    return (
        "<div class='fixture-banner' role='alert'><span class='big'>"
        "模拟数据 · 非真实行情</span>"
        "本页为离线夹具/模拟数据演示，不是真实市场行情，不构成投资建议。"
        f"<div class='note'>识别依据：{esc('；'.join(reasons))}</div></div>"
    )


def render_html(data: dict[str, Any]) -> str:
    fixture, _ = fixture_detection(data)
    base_title = f"全球市场日报 {data.get('report_date')}"
    title = f"{base_title}（模拟数据，非真实行情）" if fixture else base_title
    h1 = "全球市场日报"
    if fixture:
        h1 += "<span class='sim-badge'>模拟数据 · 非真实行情</span>"
    toc = """
<details open class="toc-box"><summary>目录</summary>
<div class="fold-body"><nav class="toc">
<a href="#overview">1. 速览</a><a href="#equities">2. 全球权益市场</a>
<a href="#sectors">3. 行业主题及特色板块</a><a href="#rates">4. 利率</a>
<a href="#fx">5. 外汇</a><a href="#commodities">6. 商品及BTC</a>
<a href="#cftc">7. CFTC持仓</a><a href="#volatility">8. 波动率</a>
<a href="#macro-news">9. 宏观与重大事件</a><a href="#followup">10. 后续关注</a>
<a href="#quality">附录：数据来源与质量</a>
</nav></div></details>"""
    body = "".join(
        [
            _chapter_overview(data),
            _chapter_equities(data),
            _chapter_sectors(data),
            _chapter_rates(data),
            _chapter_fx(data),
            _chapter_commodities(data),
            _chapter_cftc(data),
            _chapter_vol(data),
            _chapter_macro_news(data),
            _chapter_followup(data),
            _appendix_quality(data),
        ]
    )
    fixture_banner = _hero_fixture_banner(data)
    meta_dates = (
        f"北京时间业务日 {esc(data.get('report_date'))} · 市场日期："
        f"{esc(_market_dates(data, include_note=False))} · v{esc(data.get('version'))}"
    )
    return f"""<!DOCTYPE html>
<html lang="zh-CN">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<meta name="color-scheme" content="light">
<title>{esc(title)}</title>
<style>{CSS}</style>
</head>
<body>
<div class="wrap">
<header class="hero">
<h1>{h1}</h1>
{fixture_banner}
<div class="meta">{meta_dates}</div>
</header>
{toc}
{body}
</div>
</body>
</html>"""


def _email_core_table(data: dict[str, Any]) -> str:
    rows_html = []
    for row in _core_rows(data):
        cells = [
            f"<td style='padding:5px 6px;border-bottom:1px solid #d6e2ec;white-space:nowrap'>"
            f"<span style='color:#5d6f7f;font-size:11px'>{esc(row['group'])}</span> "
            f"{_instrument_label(data, row['id'], name=row.get('name'), symbol=row.get('symbol'), unit=row.get('unit'))}</td>",
            f"<td style='padding:5px 6px;border-bottom:1px solid #d6e2ec;text-align:right;white-space:nowrap'>"
            f"{esc(fmt_value(row['latest'], row['precision']))}</td>",
        ]
        for period in ("1D", "WTD", "MTD", "YTD"):
            v = _period_value(row["periods"], period, row["kind"])
            cells.append(
                f"<td style='padding:5px 6px;border-bottom:1px solid #d6e2ec;text-align:right;white-space:nowrap'>"
                f"{_change_inline(v, row['kind'])}</td>"
            )
        rows_html.append("<tr>" + "".join(cells) + "</tr>")
    head = (
        "<tr style='background:#eaf2f9;color:#17395a'>"
        "<th style='padding:5px 6px;text-align:left'>资产</th>"
        "<th style='padding:5px 6px;text-align:right'>最新</th>"
        "<th style='padding:5px 6px;text-align:right'>1D</th>"
        "<th style='padding:5px 6px;text-align:right'>WTD</th>"
        "<th style='padding:5px 6px;text-align:right'>MTD</th>"
        "<th style='padding:5px 6px;text-align:right'>YTD</th></tr>"
    )
    return (
        "<div style='overflow-x:auto;-webkit-overflow-scrolling:touch;border:1px solid #d6e2ec;border-radius:6px'>"
        "<table style='border-collapse:collapse;width:100%;font-size:12px;min-width:520px'>"
        f"<thead>{head}</thead><tbody>{''.join(rows_html)}</tbody></table></div>"
    )


def render_email_body(data: dict[str, Any]) -> str:
    """Static Chinese overview for the email body (same source as web summary)."""
    fixture, reasons = fixture_detection(data)
    q_text = _quality_compact_text(data)
    lines = _main_summary(data)
    items = "".join(
        f"<li style='margin:5px 0'>{esc(item['text'])}</li>"
        for item in lines
    ) or "<li>暂无足够合格数据生成主线。</li>"
    alerts = "".join(
        f"<li style='margin:4px 0'>{esc(item)}</li>"
        for item in _alerts(data)
    )
    fixture_html = ""
    if fixture:
        fixture_html = (
            "<div style='background:#fff0e6;border:2px solid #c62828;color:#7a1f1f;"
            "padding:10px 12px;border-radius:8px;margin:0 0 10px;font-weight:600'>"
            "<span style='display:block;font-size:17px;color:#b71c1c'>模拟数据 · 非真实行情</span>"
            "本邮件使用离线夹具/模拟数据，仅用于版式与流程校验，不是真实市场行情。"
            f"<div style='color:#5d6f7f;font-size:11px;font-weight:400'>识别依据：{esc('；'.join(reasons))}</div>"
            "</div>"
        )
    title = f"全球市场日报 {esc(data.get('report_date'))}（v{esc(data.get('version'))}）"
    if fixture:
        title = f"全球市场日报（模拟数据，非真实行情） {esc(data.get('report_date'))}（v{esc(data.get('version'))}）"
    meta = (
        f"北京时间业务日 {esc(data.get('report_date'))} · 市场日期（各市场最新本地交易日）："
        f"{esc(_market_dates(data))} · 生成（北京时间）{esc(_fmt_beijing(data.get('generated_at_utc')))}"
    )
    late_html = ""
    if (data.get("snapshot") or {}).get("is_late_catchup"):
        late_html = (
            "<p style='color:#8a5a00;font-size:12px'>注：本次为迟启动补运行，实际采集时间已注明，"
            "未伪造07:30快照。历史行情按观测日筛选，部分利率数据可能含事后修订，"
            "无法还原当时可见版本。</p>"
        )
    return f"""<!DOCTYPE html><html lang="zh-CN"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<style>
@media only screen and (max-width:640px){{
  body{{font-size:14px!important}}
  .email-wrap{{padding:10px!important}}
  h2{{font-size:19px!important}}
  table{{font-size:11px!important}}
}}
</style></head>
<body style="margin:0;background:#f2f7fb;color:#172433;font-family:Arial,'Microsoft YaHei',sans-serif;font-size:14px;line-height:1.62">
<div class="email-wrap" style="max-width:720px;margin:0 auto;padding:14px 12px">
{fixture_html}
<h2 style="margin:0 0 6px;color:#12395c;font-size:22px;line-height:1.35">{title}</h2>
<p style="color:#5d6f7f;font-size:12px;margin:0 0 4px">{meta}</p>{late_html}
<p style="color:#5d6f7f;font-size:12px;margin:0 0 10px">{esc(q_text)}</p>
<h3 style="margin:12px 0 6px;color:#163b5c">今日主线（1-3条）</h3>
<ol style="margin:6px 0 12px;padding-left:20px">{items}</ol>
<h3 style="margin:12px 0 6px;color:#163b5c">核心资产速览</h3>
{_email_core_table(data)}
<h3 style="margin:12px 0 6px;color:#163b5c">异常与质量提示</h3>
<ul style="margin:6px 0 12px;padding-left:20px">{alerts}</ul>
<p>完整图表与10章详情见附件 HTML 文件（单文件离线，自带样式与图表）。</p>
<p style="color:#5d6f7f;font-size:12px">本邮件由本地/私有配置发送，默认预览不发送；不构成投资建议。缺失数据不补零、不捏造；技术字段与来源见 HTML 附录。</p>
</div>
</body></html>"""


def render_text(data: dict[str, Any]) -> str:
    fixture, reasons = fixture_detection(data)
    q_text = _quality_compact_text(data)
    lines = [
        f"全球市场日报 {data.get('report_date')}（v{data.get('version')}）",
    ]
    if fixture:
        lines.append(f"【模拟数据 · 非真实行情】离线夹具/模拟来源：{'；'.join(reasons)}")
    lines.extend(
        [
            f"北京时间业务日：{data.get('report_date')} | 市场日期：{_market_dates(data)}",
            q_text,
            f"生成时间（北京时间）：{_fmt_beijing(data.get('generated_at_utc'))}",
            "",
            "速览：",
        ]
    )
    for item in _main_summary(data):
        lines.append(f"- {item['text']}")
        lines.append(f"  证据：{item['evidence']}")
    lines.append("")
    lines.append("核心资产速览：")
    for row in _core_rows(data):
        parts = [f"{row['group']} {row['name']}", fmt_value(row["latest"], row["precision"])]
        for period in ("1D", "WTD", "MTD", "YTD"):
            v = _period_value(row["periods"], period, row["kind"])
            txt = fmt_signed_bp(v) if row["kind"] == "bp" else fmt_signed_pct(v)
            parts.append(f"{period} {txt}")
        lines.append("- " + " | ".join(parts))
    lines.append("")
    lines.append("异常与质量提示：")
    for alert in _alerts(data):
        lines.append(f"- {alert}")
    if (data.get("snapshot") or {}).get("is_late_catchup"):
        late_text = (
            "注：本次为迟启动补运行，实际采集时间已注明，未伪造07:30快照。"
            "历史行情按观测日筛选，部分利率数据可能含事后修订，无法还原当时可见版本。"
        )
        lines.extend(["", late_text])
    if data.get("is_backfill"):
        lines.append(f"注：回补版本 v{data.get('version')}，原版 v{data.get('supersedes_version')} 保持不变。")
    lines.extend(
        [
            "",
            "完整图表与10章详情见附件 HTML 文件；邮件正文为静态中文速览。",
            "本报告仅供个人研究参考，不构成投资建议。",
        ]
    )
    return "\n".join(lines)


def render_index(versions: list[dict[str, Any]], statuses: list[dict[str, Any]]) -> str:
    rows = []
    for v in versions:
        href = v.get("html_path") or ""
        rows.append(
            f"<tr><td>{esc(v.get('report_date'))}</td><td>v{esc(v.get('version'))}</td>"
            f"<td>{esc(v.get('status'))}</td><td>{'回补' if v.get('is_backfill') else '—'}</td>"
            f"<td>{esc(v.get('created_at_utc'))}</td><td>{esc(v.get('sent_at_utc') or '未发送')}</td>"
            f"<td><a href='{esc(href)}'>打开</a></td></tr>"
        )
    status_rows = "".join(
        f"<tr><td>{esc(s.get('report_date'))}</td><td>{esc(s.get('status'))}</td>"
        f"<td>{esc(s.get('updated_at_utc'))}</td><td>{esc(s.get('note') or '')}</td></tr>"
        for s in statuses
    )
    return f"""<!DOCTYPE html><html lang="zh-CN"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>全球市场日报归档索引</title><style>{CSS}</style></head>
<body><div class="wrap"><h1>全球市场日报归档索引</h1>
<p class="note">默认保存在本地 ~/DailyReport/，按月归档；此页与 latest.html 仅本地/私有持久化目录，不进入公开仓库。</p>
<h2>已发布版本</h2>
<div class="table-scroll"><table><thead><tr><th>报告日</th><th>版本</th><th>状态</th><th>回补</th><th>生成(UTC)</th><th>发送(UTC)</th><th>文件</th></tr></thead><tbody>{''.join(rows) or "<tr><td colspan=7>暂无版本</td></tr>"}</tbody></table></div>
<h2>报告状态（含暂停/异常）</h2>
<div class="table-scroll"><table><thead><tr><th>报告日</th><th>状态</th><th>更新时间(UTC)</th><th>备注</th></tr></thead><tbody>{status_rows or "<tr><td colspan=4>暂无</td></tr>"}</tbody></table></div>
</div></body></html>"""
