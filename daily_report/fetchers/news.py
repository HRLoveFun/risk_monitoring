"""News and macro event fetchers.

All web/news content is untrusted data: HTML is stripped, length-limited and
rendered escaped.  Events are deduplicated by hash and associated with market
closes only when published at or before the relevant close time (later events
must not be used to explain an earlier close).
"""

from __future__ import annotations

import hashlib
import html
import re
from datetime import UTC, datetime, timedelta
from typing import Any

from daily_report.fetchers.http import HttpClient

_TAG_RE = re.compile(r"<[^>]+>")
_CTRL_RE = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")
_SCRIPT_STYLE_RE = re.compile(
    r"<(script|style)\b[^>]*>.*?</\1\s*>", re.IGNORECASE | re.DOTALL
)

_WSCN_LIVES_URL = "https://api-one-wscn.awtmt.com/apiv1/content/lives"
_WSCN_MACRO_URL = "https://api-one-wscn.awtmt.com/apiv1/finance/macrodatas"
_OLD_LIVES_URL = "https://api-one.wallstcn.com/apiv1/content/lives"
_OLD_FLOW_URL = "https://api-one.wallstcn.com/apiv1/content/information-flow"
_OLD_CALENDAR_URL = "https://api-one.wallstcn.com/apiv1/content/economic-calendar"
_NEWS_LOOKBACK = timedelta(hours=24)
_MACRO_LOOKBACK = timedelta(hours=24)
_MACRO_LOOKAHEAD = timedelta(hours=48)


def _clean_text(value: Any, limit: int = 500) -> str:
    raw = "" if value is None else str(value)
    raw = _SCRIPT_STYLE_RE.sub(" ", raw)
    return sanitize_text(raw, limit)


def _pick_value(item: dict[str, Any], keys: tuple[str, ...]) -> Any:
    """Return the first present non-empty value, preserving numeric zero."""
    for key in keys:
        if key in item:
            value = item[key]
            if value is not None and value != "":
                return value
    return None


def _parse_dt_any(value: Any) -> datetime | None:
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, datetime):
        return value.replace(tzinfo=UTC) if value.tzinfo is None else value.astimezone(UTC)
    if isinstance(value, (int, float)):
        number = float(value)
        if number <= 0:
            return None
        try:
            return datetime.fromtimestamp(number, tz=UTC)
        except (ValueError, OSError, OverflowError):
            return None
    s = str(value).strip()
    if not s:
        return None
    if re.fullmatch(r"-?\d+(?:\.\d+)?", s):
        return _parse_dt_any(float(s))
    if s.endswith("Z"):
        s = s[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(s)
    except ValueError:
        return None
    return dt.replace(tzinfo=UTC) if dt.tzinfo is None else dt.astimezone(UTC)


def _integer_importance(value: Any) -> int:
    if value is None or isinstance(value, bool):
        return 0
    try:
        return int(float(str(value).strip()))
    except (TypeError, ValueError):
        return 0


def _country_region(country: str) -> str:
    text = sanitize_text(country, 40).lower()
    if not text:
        return "other"
    asia = (
        "中国", "日本", "韩国", "澳大利亚", "新西兰", "新加坡", "印度",
        "印度尼西亚", "马来西亚", "泰国", "菲律宾", "越南", "香港", "台湾", "亚洲",
    )
    europe = (
        "欧元区", "德国", "英国", "法国", "意大利", "西班牙", "瑞士",
        "瑞典", "挪威", "波兰", "荷兰", "欧盟", "欧洲",
    )
    americas = ("美国", "加拿大", "墨西哥")
    if any(x in text for x in asia):
        return "asia"
    if any(x in text for x in europe):
        return "europe"
    if any(x in text for x in americas):
        return "us"
    return "other"


def sanitize_text(value: Any, limit: int = 500) -> str:
    text = "" if value is None else str(value)
    text = _TAG_RE.sub(" ", text)
    text = html.unescape(text)
    text = _CTRL_RE.sub("", text)
    text = re.sub(r"\s+", " ", text).strip()
    return text[:limit]


def safe_url(value: Any) -> str:
    url = str(value or "").strip()
    if url.startswith("https://") or url.startswith("http://"):
        return url[:500]
    return ""


def event_hash(source: str, published_at: str, title: str) -> str:
    raw = f"{source}|{published_at[:16]}|{sanitize_text(title, 200).lower()}"
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:32]


def _parse_live_item(item: Any, *, fetched_at: datetime) -> dict[str, Any] | None:
    if not isinstance(item, dict):
        return None
    content = _clean_text(
        _pick_value(item, ("content_text", "content", "title")) or "", 500
    )
    if not content:
        return None
    published = _parse_dt_any(_pick_value(item, ("display_time", "created_at")))
    if published is None:
        return None
    source = "华尔街见闻"
    item_id = _pick_value(item, ("id", "uri")) or ""
    url = safe_url(item.get("uri")) or (
        f"https://wallstreetcn.com/livenews/{item_id}"
        if item_id
        else "https://wallstreetcn.com/live/global"
    )
    raw_title = _pick_value(item, ("title",))
    title = _clean_text(raw_title if raw_title not in (None, "") else content[:80], 160)
    h = event_hash(source, published.isoformat(), title)
    return {
        "event_hash": h,
        "published_at_utc": published.isoformat(),
        "source": source,
        "title": title,
        "url": url,
        "summary": content,
        "fetched_at_utc": fetched_at.isoformat(),
    }


def parse_wallstreetcn_lives(
    payload: dict[str, Any], *, fetched_at: datetime
) -> list[dict[str, Any]]:
    items = ((payload or {}).get("data") or {}).get("items") or []
    out: dict[str, dict[str, Any]] = {}
    seen_ids: set[str] = set()
    for item in items:
        if isinstance(item, dict):
            item_id = _pick_value(item, ("id",))
            if item_id not in (None, ""):
                id_key = str(item_id)
                if id_key in seen_ids:
                    continue
                seen_ids.add(id_key)
        event = _parse_live_item(item, fetched_at=fetched_at)
        if event is None:
            continue
        published = _parse_dt_any(event.get("published_at_utc"))
        if published is None or published > fetched_at:
            continue
        out[event["event_hash"]] = event
    return sorted(out.values(), key=lambda e: e["published_at_utc"], reverse=True)


def _live_priority(item: dict[str, Any], event: dict[str, Any]) -> tuple[float, float]:
    try:
        score = float(_pick_value(item, ("score",)) or 0)
    except (TypeError, ValueError):
        score = 0.0
    rank = max(0.0, score) * 1000.0
    if item.get("is_calendar"):
        rank += 100.0
    if _clean_text(_pick_value(item, ("highlight_title",)), 80):
        rank += 20.0
    if _clean_text(_pick_value(item, ("title",)), 80):
        rank += 10.0
    text = f"{event.get('title', '')} {event.get('summary', '')}"[:500].lower()
    keywords = (
        "美联储", "央行", "利率", "加息", "降息", "通胀", "cpi", "gdp", "非农",
        "关税", "制裁", "战争", "导弹", "中国", "美国", "欧洲", "日本",
        "韩国", "越南", "印度", "政策", "选举",
    )
    hits = sum(1 for word in keywords if word in text)
    rank += min(hits, 5) * 2.0
    published = _parse_dt_any(event.get("published_at_utc"))
    return rank, published.timestamp() if published else 0.0


def _select_live_events(
    items: list[Any], *, now_utc: datetime, limit: int
) -> list[dict[str, Any]]:
    window_start = now_utc - _NEWS_LOOKBACK
    chosen: dict[str, tuple[dict[str, Any], tuple[float, float]]] = {}
    seen_item_ids: set[str] = set()
    for item in items:
        if not isinstance(item, dict):
            continue
        item_id = _pick_value(item, ("id",))
        if item_id not in (None, ""):
            id_key = str(item_id)
            if id_key in seen_item_ids:
                continue
            seen_item_ids.add(id_key)
        event = _parse_live_item(item, fetched_at=now_utc)
        if event is None:
            continue
        published = _parse_dt_any(event.get("published_at_utc"))
        if published is None or published < window_start or published > now_utc:
            continue
        priority = _live_priority(item, event)
        old = chosen.get(event["event_hash"])
        if old is None or priority > old[1]:
            chosen[event["event_hash"]] = (event, priority)
    ranked = sorted(chosen.values(), key=lambda pair: pair[1], reverse=True)
    selected = [event for event, _ in ranked[: max(1, int(limit))]]
    return sorted(selected, key=lambda e: e["published_at_utc"], reverse=True)


class NewsFetcher:
    def __init__(self, http: HttpClient | None = None):
        self.http = http or HttpClient()

    def _fetch_public_lives(
        self, *, now_utc: datetime, limit: int
    ) -> tuple[list[dict[str, Any]], dict[str, Any], str]:
        window_start = now_utc - _NEWS_LOOKBACK
        page_limit = max(40, min(100, int(limit) if int(limit) > 0 else 40))
        cursor = str(int(now_utc.timestamp()))
        raw_items: list[dict[str, Any]] = []
        seen_ids: set[str] = set()
        pages = 0
        next_cursor: Any = None
        errors: list[str] = []
        while pages < 8:
            params = {
                "channel": "global-channel",
                "limit": str(page_limit),
                "cursor": cursor,
            }
            try:
                resp = self.http.get(
                    _WSCN_LIVES_URL,
                    params=params,
                    headers={"Accept": "application/json"},
                )
            except Exception as exc:  # noqa: BLE001
                errors.append(type(exc).__name__)
                break
            if resp.status != 200:
                errors.append(f"HTTP{resp.status}")
                break
            try:
                payload = resp.json()
            except ValueError:
                errors.append("invalid_json")
                break
            if not isinstance(payload, dict):
                errors.append("invalid_payload")
                break
            code = payload.get("code")
            if code not in (None, 0, 20000):
                errors.append(f"code{code}")
                break
            data = payload.get("data") or {}
            items = data.get("items") if isinstance(data, dict) else None
            if not isinstance(items, list) or not items:
                break
            pages += 1
            page_oldest: datetime | None = None
            for item in items:
                if not isinstance(item, dict):
                    continue
                item_id = _pick_value(item, ("id",))
                if item_id not in (None, ""):
                    id_key = str(item_id)
                    if id_key in seen_ids:
                        continue
                    seen_ids.add(id_key)
                published = _parse_dt_any(_pick_value(item, ("display_time", "created_at")))
                if published is not None:
                    if page_oldest is None or published < page_oldest:
                        page_oldest = published
                    if published < window_start:
                        continue
                raw_items.append(item)
            next_cursor = data.get("next_cursor") if isinstance(data, dict) else None
            if page_oldest is not None and page_oldest <= window_start:
                break
            cursor_new = "" if next_cursor is None else str(next_cursor)
            if cursor_new in ("", "0", cursor):
                break
            cursor = cursor_new
        events = _select_live_events(raw_items, now_utc=now_utc, limit=limit)
        if not events:
            return [], {}, ";".join(errors) or "empty"
        return events, {
            "endpoint": _WSCN_LIVES_URL,
            "pages": pages,
            "candidate_count": len(raw_items),
            "window_start_utc": window_start.isoformat(),
            "window_end_utc": now_utc.isoformat(),
        }, ""

    def _fetch_old_lives(
        self, *, now_utc: datetime, limit: int
    ) -> tuple[list[dict[str, Any]], str]:
        try:
            resp = self.http.get(
                _OLD_LIVES_URL,
                params={"channel": "global-channel", "limit": max(40, min(100, int(limit)))},
                headers={"Accept": "application/json"},
            )
            if resp.status != 200:
                return [], f"HTTP{resp.status}"
            payload = resp.json()
            items = ((payload or {}).get("data") or {}).get("items") or []
            events = _select_live_events(items, now_utc=now_utc, limit=limit)
            return events, "" if events else "empty"
        except Exception as exc:  # noqa: BLE001
            return [], type(exc).__name__

    def fetch(
        self, *, now_utc: datetime, limit: int = 40
    ) -> tuple[list[dict[str, Any]], dict[str, Any]]:
        now = now_utc if now_utc.tzinfo is not None else now_utc.replace(tzinfo=UTC)
        now = now.astimezone(UTC)
        errors: list[str] = []
        events, meta, error = self._fetch_public_lives(now_utc=now, limit=limit)
        if events:
            return events, {"status": "ok", "source": "wallstreetcn", "count": len(events), **meta}
        errors.append(f"public:{error or 'empty'}")

        events, backup_error = self._fetch_old_lives(now_utc=now, limit=limit)
        if events:
            return events, {
                "status": "ok",
                "source": "wallstreetcn",
                "count": len(events),
                "backup": "old_lives",
            }
        errors.append(f"old_lives:{backup_error or 'empty'}")

        try:
            resp = self.http.get(
                _OLD_FLOW_URL,
                params={"channel": "global", "accept": "article", "limit": limit},
                headers={"Accept": "application/json"},
            )
            if resp.status != 200:
                errors.append(f"old_flow:HTTP{resp.status}")
            else:
                events = _parse_information_flow(resp.json(), fetched_at=now)
                window_start = now - _NEWS_LOOKBACK
                events = [
                    e
                    for e in events
                    if (dt := _parse_dt_any(e.get("published_at_utc"))) is not None
                    and window_start <= dt <= now
                ]
                if events:
                    return events[: max(1, int(limit))], {
                        "status": "ok",
                        "source": "wallstreetcn",
                        "count": len(events[: max(1, int(limit))]),
                        "backup": "old_information_flow",
                    }
                errors.append("old_flow:empty")
        except Exception as exc:  # noqa: BLE001
            errors.append(f"old_flow:{type(exc).__name__}")
        return [], {
            "status": "not_available",
            "source": "wallstreetcn",
            "error": ";".join(errors),
        }


def _parse_information_flow(
    payload: dict[str, Any], *, fetched_at: datetime
) -> list[dict[str, Any]]:
    items = ((payload or {}).get("data") or {}).get("items") or []
    out: dict[str, dict[str, Any]] = {}
    for item in items:
        if not isinstance(item, dict):
            continue
        content = item.get("content") or {}
        raw_title = item.get("title") or (
            content.get("title") if isinstance(content, dict) else ""
        )
        title = _clean_text(raw_title, 160)
        if not title:
            continue
        published = _parse_dt_any(_pick_value(item, ("display_time", "created_at")))
        if published is None:
            continue
        source = "华尔街见闻"
        url = safe_url(item.get("uri")) or "https://wallstreetcn.com/"
        h = event_hash(source, published.isoformat(), title)
        raw_summary = content.get("text") if isinstance(content, dict) else title
        out[h] = {
            "event_hash": h,
            "published_at_utc": published.isoformat(),
            "source": source,
            "title": title,
            "url": url,
            "summary": _clean_text(raw_summary if raw_summary is not None else title, 500),
            "fetched_at_utc": fetched_at.isoformat(),
        }
    return sorted(out.values(), key=lambda e: e["published_at_utc"], reverse=True)


def parse_macro_events(payload: Any, *, fetched_at: datetime) -> list[dict[str, Any]]:
    """Parse a generic macro calendar JSON list/dict (actual/forecast/previous)."""
    items: list[Any] = []
    if isinstance(payload, list):
        items = payload
    elif isinstance(payload, dict):
        for key in ("events", "items", "data", "list"):
            val = payload.get(key)
            if isinstance(val, list):
                items = val
                break
            if isinstance(val, dict):
                for k2 in ("items", "events", "list"):
                    if isinstance(val.get(k2), list):
                        items = val[k2]
                        break
                if items:
                    break
    out: dict[str, dict[str, Any]] = {}
    for item in items:
        if not isinstance(item, dict):
            continue
        name = _clean_text(_pick_value(item, ("name", "event", "title")), 160)
        if not name:
            continue
        time_raw = _pick_value(item, ("event_time_utc", "event_time", "date", "time"))
        release_raw = _pick_value(item, ("release_time_utc", "release_time")) or time_raw
        time_str = _normalize_time(time_raw)
        if time_str is None:
            continue
        release_str = _normalize_time(release_raw) or time_str
        country = _clean_text(_pick_value(item, ("country", "region")) or "", 40)
        source = _clean_text(_pick_value(item, ("source",)) or "macro_feed", 60)
        url = safe_url(item.get("url"))
        actual = _fmt_macro(_pick_value(item, ("actual",)))
        forecast = _fmt_macro(_pick_value(item, ("forecast", "consensus")))
        previous = _fmt_macro(_pick_value(item, ("previous", "prior")))
        event_dt = _parse_dt_any(time_str)
        if event_dt is not None and event_dt > fetched_at:
            actual = ""
        h = hashlib.sha256(f"{country}|{name}|{time_str}".encode()).hexdigest()[:32]
        out[h] = {
            "event_hash": h,
            "event_time_utc": time_str,
            "release_time_utc": release_str,
            "country": country,
            "name": name,
            "actual": actual,
            "forecast": forecast,
            "previous": previous,
            "source": source,
            "url": url,
            "fetched_at_utc": fetched_at.isoformat(),
        }
    return sorted(out.values(), key=lambda e: e.get("event_time_utc") or "")


def _macro_display_name(item: dict[str, Any]) -> str:
    title = _clean_text(_pick_value(item, ("title", "event", "name")), 160)
    if not title:
        return ""
    quantity = _clean_text(_pick_value(item, ("quantity",)) or "", 20)
    unit = _clean_text(_pick_value(item, ("unit",)) or "", 20)
    if unit:
        if unit in title:
            return title
        return f"{title}（{unit}）"
    if quantity:
        return f"{title}（数量级 {quantity}）"
    return title


def parse_wallstreetcn_macrodatas(
    payload: Any,
    *,
    fetched_at: datetime,
    window_start: datetime | None = None,
    window_end: datetime | None = None,
) -> list[dict[str, Any]]:
    """Parse verified public Wallstreetcn macrodatas items into report events."""
    items: list[Any] = []
    if isinstance(payload, list):
        items = payload
    elif isinstance(payload, dict):
        data = payload.get("data")
        if isinstance(data, dict) and isinstance(data.get("items"), list):
            items = data["items"]
        elif isinstance(payload.get("items"), list):
            items = payload["items"]
    out: dict[str, dict[str, Any]] = {}
    for item in items:
        if not isinstance(item, dict) or item.get("deleted_at"):
            continue
        published = _parse_dt_any(
            _pick_value(item, ("public_date", "display_time", "date"))
        )
        if published is None:
            continue
        if window_start is not None and published < window_start:
            continue
        if window_end is not None and published > window_end:
            continue
        name = _macro_display_name(item)
        if not name:
            continue
        country = _clean_text(_pick_value(item, ("country", "region")) or "", 40)
        actual = _fmt_macro(_pick_value(item, ("actual",)))
        forecast = _fmt_macro(_pick_value(item, ("forecast", "consensus")))
        previous = _fmt_macro(_pick_value(item, ("previous", "prior")))
        if published > fetched_at:
            # Future/upcoming releases must not display an actual value early.
            actual = ""
        source = _clean_text(_pick_value(item, ("source",)) or "华尔街见闻", 60)
        url = safe_url(_pick_value(item, ("uri", "url")))
        time_str = published.isoformat()
        h = hashlib.sha256(f"{country}|{name}|{time_str}".encode()).hexdigest()[:32]
        out[h] = {
            "event_hash": h,
            "event_time_utc": time_str,
            "release_time_utc": time_str,
            "country": country,
            "name": name,
            "actual": actual,
            "forecast": forecast,
            "previous": previous,
            "source": source,
            "url": url,
            "fetched_at_utc": fetched_at.isoformat(),
            "importance": _integer_importance(item.get("importance")),
        }
    return sorted(out.values(), key=lambda e: e.get("event_time_utc") or "")


def _select_macro_events(
    events: list[dict[str, Any]], *, now_utc: datetime, limit: int
) -> list[dict[str, Any]]:
    def rank(ev: dict[str, Any]) -> tuple[int, int, int, float]:
        importance = _integer_importance(ev.get("importance"))
        actual = 1 if str(ev.get("actual") or "").strip() else 0
        dt = _parse_dt_any(ev.get("event_time_utc") or ev.get("release_time_utc"))
        past = 1 if dt is not None and dt <= now_utc else 0
        return importance, actual, past, dt.timestamp() if dt is not None else 0.0

    ranked = sorted(events, key=rank, reverse=True)
    selected: list[dict[str, Any]] = []
    selected_hashes: set[str] = set()
    max_items = max(1, int(limit))
    for region in ("asia", "europe", "us"):
        if len(selected) >= max_items:
            break
        for ev in ranked:
            h = str(ev.get("event_hash") or "")
            if h in selected_hashes:
                continue
            if _country_region(str(ev.get("country") or "")) != region:
                continue
            if _integer_importance(ev.get("importance")) < 2:
                continue
            selected.append(ev)
            selected_hashes.add(h)
            break
    for ev in ranked:
        if len(selected) >= max_items:
            break
        h = str(ev.get("event_hash") or "")
        if h in selected_hashes:
            continue
        selected.append(ev)
        selected_hashes.add(h)
    return sorted(selected, key=lambda e: e.get("event_time_utc") or "")


def _fmt_macro(v: Any) -> str:
    if v is None:
        return ""
    return _clean_text(v, 40)


def _normalize_time(value: Any) -> str | None:
    dt = _parse_dt_any(value)
    return dt.isoformat() if dt is not None else None


class MacroFetcher:
    """Macro calendar fetcher with custom feed priority and public backups.

    A verified public feed can be supplied via ``DAILY_REPORT_MACRO_FEED_URL``
    (JSON list with name/event_time/actual/forecast/previous/country/source).
    The verified Wallstreetcn public macrodatas endpoint is then attempted,
    followed by the legacy economic-calendar endpoint.
    """

    def __init__(self, http: HttpClient | None = None):
        self.http = http or HttpClient()

    def fetch(
        self,
        *,
        now_utc: datetime,
        feed_url: str | None = None,
        limit: int = 60,
    ) -> tuple[list[dict[str, Any]], dict[str, Any]]:
        now = now_utc if now_utc.tzinfo is not None else now_utc.replace(tzinfo=UTC)
        now = now.astimezone(UTC)
        errors: list[str] = []
        if feed_url:
            try:
                resp = self.http.get(feed_url, headers={"Accept": "application/json"})
                if resp.status != 200:
                    errors.append(f"feed:HTTP{resp.status}")
                else:
                    events = parse_macro_events(resp.json(), fetched_at=now)
                    if events:
                        return events, {
                            "status": "ok",
                            "source": feed_url,
                            "count": len(events),
                        }
                    errors.append("feed:empty")
            except Exception as exc:  # noqa: BLE001
                errors.append(f"feed:{type(exc).__name__}")

        window_start = now - _MACRO_LOOKBACK
        window_end = now + _MACRO_LOOKAHEAD
        try:
            resp = self.http.get(
                _WSCN_MACRO_URL,
                params={
                    "start": str(int(window_start.timestamp())),
                    "end": str(int(window_end.timestamp())),
                },
                headers={"Accept": "application/json"},
            )
            if resp.status != 200:
                errors.append(f"public:HTTP{resp.status}")
            else:
                payload = resp.json()
                code = payload.get("code") if isinstance(payload, dict) else None
                if code not in (None, 0, 20000):
                    errors.append(f"public:code{code}")
                else:
                    events = parse_wallstreetcn_macrodatas(
                        payload,
                        fetched_at=now,
                        window_start=window_start,
                        window_end=window_end,
                    )
                    selected = _select_macro_events(events, now_utc=now, limit=limit)
                    if selected:
                        return selected, {
                            "status": "ok",
                            "source": "wallstreetcn",
                            "endpoint": _WSCN_MACRO_URL,
                            "count": len(selected),
                            "window_start_utc": window_start.isoformat(),
                            "window_end_utc": window_end.isoformat(),
                        }
                    errors.append("public:empty")
        except Exception as exc:  # noqa: BLE001
            errors.append(f"public:{type(exc).__name__}")

        try:
            resp = self.http.get(_OLD_CALENDAR_URL, headers={"Accept": "application/json"})
            if resp.status != 200:
                errors.append(f"old:HTTP{resp.status}")
            else:
                events = parse_macro_events(resp.json(), fetched_at=now)
                selected = _select_macro_events(events, now_utc=now, limit=limit)
                if selected:
                    return selected, {
                        "status": "ok",
                        "source": _OLD_CALENDAR_URL,
                        "count": len(selected),
                    }
                errors.append("old:empty")
        except Exception as exc:  # noqa: BLE001
            errors.append(f"old:{type(exc).__name__}")
        return [], {
            "status": "not_available",
            "source": "macro_feed",
            "error": ";".join(errors),
        }


def associate_events_with_close(
    events: list[dict[str, Any]], close_utc: datetime, *, time_key: str = "published_at_utc"
) -> list[dict[str, Any]]:
    """Only events at/before the close can explain that close; later events excluded."""
    out = []
    for e in events:
        raw = e.get(time_key)
        if not raw:
            continue
        try:
            ts = datetime.fromisoformat(str(raw).replace("Z", "+00:00"))
            if ts.tzinfo is None:
                ts = ts.replace(tzinfo=UTC)
        except ValueError:
            continue
        if ts.astimezone(UTC) <= close_utc.astimezone(UTC):
            out.append(e)
    return out
