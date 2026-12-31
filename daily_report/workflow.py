"""End-to-end workflow: collect snapshot, freeze, render/publish, deliver, alert.

Security and idempotency:
* Default is preview (no SMTP).  Real send requires --send + env switch and
  passes ``send_guard`` (single recipient by default, private persistence in
  GitHub Actions, encrypted SMTP only, offline/simulated paths blocked).
* File lock + SQLite delivery ledger provide per-report-date dedupe; dedupe is
  checked BEFORE writing/rendering; delivery is marked only after SMTP success;
  ambiguous post-send failures block blind resend; alerts are deduped per
  report date.
* Original version files and snapshots are immutable.  Backfill requires fresh
  revised input, creates a separate snapshot revision + new version, never
  modifies the original snapshot/version and never sends email.
* Paused quality never overwrites latest.html / previous version.
"""

from __future__ import annotations

import logging
import math
import os
import sqlite3
import time
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import Any, Callable

from daily_report.archive import RawSnapshotArchive, build_archive_from_env, build_raw_snapshot
from daily_report.calendar import schedule_times_utc
from daily_report.cloud_state import CloudStateConflict, CloudStateError, CloudStateStore
from daily_report.config import Settings, redact_sensitive, send_guard
from daily_report.fetchers.http import HttpClient
from daily_report.instruments import DAILY_CLOSE_IDS, INSTRUMENTS, INSTRUMENT_LIST
from daily_report.models import DataQuality, DataStatus, ReportStatus
from daily_report.notifier import AmbiguousSendError, send_alert, send_email
from daily_report.quality import evaluate_quality
from daily_report.registry import CollectionBundle, collect_bundle
from daily_report.render import (
    render_email_body,
    render_html,
    render_index,
    render_text,
)
from daily_report.report import build_report_data
from daily_report.storage import Storage, to_jsonable

logger = logging.getLogger("daily_report")


@dataclass
class Outcome:
    mode: str
    report_date: str
    status: str
    preview_path: str | None = None
    version: int | None = None
    html_path: str | None = None
    sent: bool = False
    send_denied: bool = False
    deduped: bool = False
    paused: bool = False
    waiting: bool = False
    message: str = ""
    alert_sent: bool = False

    def to_dict(self) -> dict[str, Any]:
        return {
            "mode": self.mode,
            "report_date": self.report_date,
            "status": self.status,
            "preview_path": self.preview_path,
            "version": self.version,
            "html_path": self.html_path,
            "sent": self.sent,
            "send_denied": self.send_denied,
            "deduped": self.deduped,
            "paused": self.paused,
            "waiting": self.waiting,
            "message": self.message,
            "alert_sent": self.alert_sent,
        }


def atomic_write(path: Path, content: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(content, encoding="utf-8")
    os.replace(tmp, path)


def _parse_iso(value: Any) -> datetime | None:
    if value is None or value == "":
        return None
    if isinstance(value, datetime):
        dt = value
    else:
        s = str(value).strip()
        if s.endswith("Z"):
            s = s[:-1] + "+00:00"
        try:
            dt = datetime.fromisoformat(s)
        except ValueError:
            return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=UTC)
    return dt.astimezone(UTC)


def _merge_histories(
    storage: Storage,
    bundle: CollectionBundle,
    report_date: date,
    *,
    archive: RawSnapshotArchive | None = None,
    archive_histories: dict[str, list[tuple[date, float]]] | None = None,
) -> dict[str, list[tuple[date, float]]]:
    """Merge fetched history with SQLite, excluding stale/conflict/missing.

    Only current observations with status ``ok`` contribute history to the
    report.  Old/conflicting/stale values are never allowed to become the
    latest series point for a formal report.  Optional archived raw history is
    strictly earlier than report_date and validated/qualified before merging.
    """
    restored: dict[str, list[tuple[date, float]]] = {}
    if archive_histories is not None:
        restored = archive_histories
    elif archive is not None and getattr(archive, "enabled", False):
        try:
            restored = archive.restore_histories(report_date)
        except Exception as exc:  # noqa: BLE001
            logger.warning("原始快照归档历史恢复失败(不影响日报): %s", type(exc).__name__)
            restored = {}
    restored = _clean_archive_histories(restored, report_date)
    merged: dict[str, list[tuple[date, float]]] = {}
    all_ids = {i.id for i in INSTRUMENT_LIST if not i.computed} | set(bundle.histories)
    daily_close_ids = set(DAILY_CLOSE_IDS)
    for inst_id in all_ids:
        obs = bundle.observations.get(inst_id)
        if obs is None or obs.status != DataStatus.OK or obs.value is None:
            merged[inst_id] = []
            continue
        if str(inst_id) in daily_close_ids:
            meta = getattr(obs, "meta", None)
            if not isinstance(meta, dict) or meta.get("daily_close") is not True:
                merged[inst_id] = []
                continue
            # Only newly qualified daily-close archive and freshly fetched
            # daily histories; never mix legacy SQLite intraday minute rows.
            by_date: dict[date, float] = dict(restored.get(inst_id) or {})
        else:
            by_date = dict(restored.get(inst_id) or {})
            existing = storage.get_history(inst_id, end_date=report_date)
            by_date.update({d: v for d, v in existing})
        for d, v in bundle.histories.get(inst_id, []):
            if d <= report_date and v is not None and math.isfinite(float(v)):
                by_date[d] = float(v)
        merged[inst_id] = sorted(by_date.items())
    return merged


def _clean_archive_histories(
    histories: dict[str, list[tuple[date, float]]], report_date: date
) -> dict[str, list[tuple[date, float]]]:
    """Keep only qualified archived points strictly earlier than report_date."""
    out: dict[str, list[tuple[date, float]]] = {}
    for inst_id, points in (histories or {}).items():
        inst = INSTRUMENTS.get(inst_id)
        if inst is None or inst.computed:
            continue
        clean: dict[date, float] = {}
        for d, v in points or []:
            try:
                fv = float(v)
            except (TypeError, ValueError):
                continue
            if d >= report_date or not math.isfinite(fv):
                continue
            if fv <= 0 and str(inst.price_type) not in (
                "yield_pct", "money_market", "irs", "ois", "policy_rate",
            ):
                continue
            clean[d] = fv
        if clean:
            out[inst_id] = sorted(clean.items())
    return out


def _bundle_histories(
    bundle: CollectionBundle, report_date: date
) -> dict[str, list[tuple[date, float]]]:
    """History from fetched bundle only (no SQLite read/write; offline preview)."""
    merged: dict[str, list[tuple[date, float]]] = {}
    all_ids = {i.id for i in INSTRUMENT_LIST if not i.computed} | set(bundle.histories)
    for inst_id in all_ids:
        obs = bundle.observations.get(inst_id)
        if obs is None or obs.status != DataStatus.OK or obs.value is None:
            merged[inst_id] = []
            continue
        by_date: dict[date, float] = {}
        for d, v in bundle.histories.get(inst_id, []):
            if d <= report_date and v is not None and math.isfinite(float(v)):
                by_date[d] = float(v)
        merged[inst_id] = sorted(by_date.items())
    return merged


def _filter_late_events(
    news: list[dict[str, Any]],
    macro: list[dict[str, Any]],
    cutoff: datetime,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]], int]:
    """Filter events fetched late so post-cutoff events are not treated as on-time."""
    kept_news: list[dict[str, Any]] = []
    excluded = 0
    for e in news:
        ts = _parse_iso(e.get("published_at_utc"))
        if ts is None or ts <= cutoff:
            kept_news.append(e)
        else:
            excluded += 1
    kept_macro: list[dict[str, Any]] = []
    for e in macro:
        ts = _parse_iso(e.get("event_time_utc") or e.get("release_time_utc"))
        if ts is None or ts <= cutoff:
            kept_macro.append(e)
        elif not e.get("actual"):
            # Future event without actual is valid follow-up data.
            kept_macro.append(e)
        else:
            excluded += 1
    return kept_news, kept_macro, excluded


def _build_payload(
    bundle: CollectionBundle,
    report_date: date,
    now_utc: datetime,
    *,
    planned_snapshot_time: datetime,
    actual_collection_time: datetime,
    is_late_catchup: bool,
    histories: dict[str, list[tuple[date, float]]],
    quality: DataQuality,
    frozen_at: datetime | None = None,
    cutoff_utc: datetime | None = None,
) -> dict[str, Any]:
    observations: dict[str, Any] = {}
    for k, v in bundle.observations.items():
        d = v.to_dict()
        if is_late_catchup:
            meta = dict(d.get("meta") or {})
            meta.update(
                {
                    "late_catchup": True,
                    "planned_snapshot_time_utc": planned_snapshot_time.isoformat(),
                    "actual_collection_time_utc": actual_collection_time.isoformat(),
                }
            )
            d["meta"] = meta
        observations[k] = d

    cutoff = cutoff_utc or (planned_snapshot_time if is_late_catchup else actual_collection_time)
    news = list(bundle.news)
    macro = list(bundle.macro)
    excluded_late_events = 0
    if is_late_catchup:
        news, macro, excluded_late_events = _filter_late_events(news, macro, cutoff)
    fetch_meta = dict(bundle.fetch_meta)
    if is_late_catchup:
        fetch_meta["late_cutoff_utc"] = cutoff.isoformat()
        fetch_meta["late_excluded_events"] = excluded_late_events
        fetch_meta["snapshot_integrity"] = "late_catchup_actual_time_not_0900"

    payload = {
        "report_date": report_date.isoformat(),
        "planned_snapshot_time_utc": planned_snapshot_time.isoformat(),
        "actual_collection_time_utc": actual_collection_time.isoformat(),
        "frozen_at_utc": frozen_at.isoformat() if frozen_at else None,
        "is_late_catchup": bool(is_late_catchup),
        "snapshot_integrity": (
            "late_catchup_actual_time_not_0900" if is_late_catchup else "on_time_0900_window"
        ),
        "observations": observations,
        "histories": {
            k: [[d.isoformat(), v] for d, v in pts] for k, pts in histories.items()
        },
        "quotes": {k: v.to_dict() for k, v in bundle.quotes.items()},
        "futures": bundle.futures,
        "cftc": bundle.cftc,
        "news": news,
        "macro": macro,
        "source_status": bundle.source_status,
        "weights": bundle.weights,
        "constituents": bundle.constituents,
        "fetch_meta": fetch_meta,
        "quality": quality.to_dict(),
    }
    return to_jsonable(payload)


def _require_no_live_network(settings: Settings, fixture_dir: str | Path | None, http_client: Any) -> None:
    effective_fixture = fixture_dir or settings.fixture_dir
    if settings.simulated_time and effective_fixture is None and http_client is None:
        raise RuntimeError("模拟时间/离线模式禁止访问真实网络，请提供 --fixture-dir 或注入 http_client")


def collect_snapshot(
    settings: Settings,
    storage: Storage,
    report_date: date,
    now_utc: datetime,
    *,
    fixture_dir: str | Path | None = None,
    http_client: HttpClient | None = None,
    use_yfinance: bool | None = None,
) -> dict[str, Any]:
    """Collect and persist a snapshot; never overwrite a frozen snapshot.

    Strict window: no collection before 09:00 Beijing; 09:10 is the freeze
    cutoff.  Late catch-up runs record the actual collection time and never
    backdate it to 09:00/09:10.
    """
    existing = storage.get_snapshot(report_date)
    times = schedule_times_utc(report_date)
    snapshot_time = times["snapshot"]
    freeze_time = times["freeze"]
    if existing is not None:
        if existing.get("frozen_at_utc"):
            logger.info("报告日 %s 快照已冻结，复用而不重新抓取", report_date)
            return existing
        if now_utc >= freeze_time:
            logger.info("报告日 %s 已过冻结时点，冻结已有快照(不覆盖)", report_date)
            return storage.freeze_snapshot(report_date, freeze_time) or existing
        # First collection inside the 09:00-09:10 window is the snapshot;
        # keep it stable rather than refetching later prices before freeze.
        return existing

    if now_utc < snapshot_time:
        raise RuntimeError("未到09:00(北京时间)快照窗口，拒绝提前采集")
    _require_no_live_network(settings, fixture_dir, http_client)

    is_late = now_utc > freeze_time
    planned = snapshot_time
    bundle = collect_bundle(
        settings,
        report_date,
        now_utc,
        fixture_dir=fixture_dir,
        http_client=http_client,
        use_yfinance=use_yfinance,
    )
    offline_or_sim = bool(fixture_dir or settings.fixture_dir or settings.simulated_time)
    archive: RawSnapshotArchive | None = None
    archive_histories: dict[str, list[tuple[date, float]]] = {}
    # Offline fixture / simulated-time runs must never read or write formal
    # local archives or S3, nor mix archived history into those runs.
    if not offline_or_sim:
        try:
            archive = build_archive_from_env(settings, allow_s3=True)
            if archive.enabled:
                archive_histories = _clean_archive_histories(
                    archive.restore_histories(report_date), report_date
                )
        except Exception as exc:  # noqa: BLE001
            logger.warning("原始快照归档初始化/恢复失败(不影响日报): %s", type(exc).__name__)
            archive = None
            archive_histories = {}
    histories = _merge_histories(
        storage, bundle, report_date, archive_histories=archive_histories
    )
    # Restore validated archived points into SQLite (earlier than report_date),
    # never overwriting an existing qualified history row for the same date.
    for inst_id, pts in archive_histories.items():
        inst = INSTRUMENTS.get(inst_id)
        if inst is None or inst.computed or not pts:
            continue
        try:
            if inst_id in DAILY_CLOSE_IDS:
                # Do not consult unproven legacy SQLite intraday rows for the
                # daily-close universe; write validated archive daily points.
                new_pts = [(d, v) for d, v in pts if d < report_date]
            else:
                existing_dates = {
                    d for d, _v in storage.get_history(inst_id, end_date=report_date)
                }
                new_pts = [
                    (d, v) for d, v in pts if d < report_date and d not in existing_dates
                ]
            if new_pts:
                storage.upsert_history_series(
                    inst_id,
                    new_pts,
                    source="raw_archive",
                    price_type=str(inst.price_type),
                    unit=inst.unit,
                    status=DataStatus.OK.value,
                )
        except Exception as exc:  # noqa: BLE001
            logger.warning("归档历史落库失败(不影响日报): %s", type(exc).__name__)
    # Only OK observations are persisted to history (storage also filters).
    storage.upsert_history(list(bundle.observations.values()))
    storage.save_observations(report_date, list(bundle.observations.values()))
    quality = evaluate_quality(
        report_date, bundle.observations, histories, quotes=bundle.quotes
    )
    payload = _build_payload(
        bundle,
        report_date,
        now_utc,
        planned_snapshot_time=planned,
        actual_collection_time=now_utc,
        is_late_catchup=is_late,
        histories=histories,
        quality=quality,
        cutoff_utc=planned if is_late else now_utc,
    )
    saved = storage.save_snapshot(
        report_date,
        payload,
        created_at=now_utc,
        planned_snapshot_time=planned,
        actual_collection_time=now_utc,
        is_late_catchup=is_late,
        overwrite_unfrozen=True,
    )
    if now_utc >= freeze_time:
        # On-time runs freeze at the 09:10 cutoff; late catch-up must use its
        # actual run time, never a backdated 09:10 timestamp.
        frozen_at = now_utc if is_late else freeze_time
        saved = storage.freeze_snapshot(report_date, frozen_at) or saved
    # Archive only after the formal snapshot completed; immutable one file per
    # report date.  Any failure is non-fatal and logged without secrets.
    if archive is not None and archive.enabled:
        try:
            raw = build_raw_snapshot(
                bundle,
                report_date,
                planned_snapshot_time=planned,
                actual_collection_time=now_utc,
                is_late_catchup=is_late,
            )
            result = archive.write_raw(report_date, raw)
            if result.status == "error":
                logger.warning(
                    "原始快照归档失败(不影响日报): backend=%s err=%s",
                    result.backend,
                    result.error or "unknown",
                )
            else:
                logger.info(
                    "原始快照归档: status=%s backend=%s verified=%s",
                    result.status,
                    result.backend,
                    result.verified,
                )
        except Exception as exc:  # noqa: BLE001
            logger.warning("原始快照归档失败(不影响日报): %s", type(exc).__name__)
    return saved


def _archive_path(settings: Settings, report_date: date, version: int) -> tuple[Path, str]:
    month_dir = settings.data_dir / report_date.strftime("%Y-%m")
    filename = f"daily_report_{report_date.isoformat()}_v{version}.html"
    path = month_dir / filename
    rel = str(path.relative_to(settings.data_dir))
    return path, rel


def _update_index(settings: Settings, storage: Storage) -> None:
    versions = storage.list_versions()
    statuses = storage.list_report_statuses()
    atomic_write(settings.index_path, render_index(versions, statuses))


def _latest_version_for_date(storage: Storage, report_date: date) -> dict[str, Any] | None:
    versions = storage.list_versions(report_date)
    return versions[0] if versions else None


def _should_update_latest(storage: Storage, report_date: date, version: int) -> bool:
    latest = storage.latest_published_version()
    if latest is None:
        return True
    return (report_date.isoformat(), int(version)) >= (
        str(latest["report_date"]),
        int(latest["version"]),
    )


def _maybe_update_latest(
    settings: Settings, storage: Storage, report_date: date, version: int, html: str
) -> bool:
    if not _should_update_latest(storage, report_date, version):
        logger.info("latest.html 当前为更新版本，跳过用 v%s 倒退覆盖", version)
        return False
    atomic_write(settings.latest_path, html)
    return True


def _find_reusable_version(
    storage: Storage, report_date: date, snapshot_hash: str, status: str
) -> dict[str, Any] | None:
    versions = storage.list_versions(report_date)
    for v in versions:
        if (
            v.get("snapshot_hash") == snapshot_hash
            and v.get("status") == status
            and not v.get("is_backfill")
            and v.get("published")
        ):
            return v
    return None


def _send_alert_deduped(
    settings: Settings,
    storage: Storage,
    report_date: date,
    reason: str,
    now_utc: datetime,
    smtp_factory: Callable[..., Any] | None,
    state_store: CloudStateStore | None = None,
) -> tuple[bool, str]:
    rhash = settings.recipient_hash()
    day = report_date.isoformat()
    if state_store is not None:
        try:
            cloud_status = state_store.get_status("alerts", day)
        except CloudStateError as exc:
            logger.error("云端告警状态读取失败，安全起见不发送: %s", type(exc).__name__)
            return False, "云端告警状态读取失败，安全起见不发送"
        if cloud_status in ("sent", "sending", "unknown"):
            if cloud_status == "sent":
                return False, "云端告警已发送，去重跳过"
            return False, f"云端告警状态为 {cloud_status}，防止盲目重发"
    if storage.has_successful_delivery(report_date, rhash, kind="alert"):
        return False, "同一报告日告警已发送，去重跳过"
    if storage.has_uncertain_delivery(report_date, rhash, kind="alert"):
        return False, "同一报告日告警状态不确定，禁止盲目重发"
    if state_store is not None:
        try:
            state_store.update_status("alerts", day, "sending", allowed_previous={None, "failed"})
        except CloudStateConflict as exc:
            return False, f"云端告警状态冲突({exc.current_status or 'absent'})，跳过"
        except CloudStateError as exc:
            logger.error("云端告警发送中标记写入失败，安全起见不发送: %s", type(exc).__name__)
            return False, "云端告警状态写入失败，安全起见不发送"
    safe_reason = redact_sensitive(reason, settings)
    try:
        mid = send_alert(
            settings,
            report_date=day,
            reason=safe_reason,
            smtp_factory=smtp_factory,
        )
        if state_store is not None:
            try:
                state_store.update_status("alerts", day, "sent", allowed_previous={"sending"})
            except CloudStateError as exc:
                logger.error("云端告警已发送但状态标记失败: %s", type(exc).__name__)
                storage.record_delivery(
                    report_date,
                    recipient_hash=rhash,
                    kind="alert",
                    status="unknown",
                    error=type(exc).__name__,
                    now=now_utc,
                )
                return False, "告警已发送但云端状态标记失败，后续不盲发，请人工核对"
        try:
            storage.record_delivery(
                report_date,
                recipient_hash=rhash,
                kind="alert",
                status="sent",
                message_id=mid,
                now=now_utc,
            )
        except sqlite3.IntegrityError:
            return False, "告警投递记录已存在，去重跳过"
        return True, "告警已发送"
    except AmbiguousSendError as exc:
        if state_store is not None:
            try:
                state_store.update_status("alerts", day, "unknown", allowed_previous={"sending"})
            except CloudStateError:
                pass
        storage.record_delivery(
            report_date,
            recipient_hash=rhash,
            kind="alert",
            status="unknown",
            error=type(exc).__name__,
            now=now_utc,
        )
        logger.warning("告警发送结果不确定: %s", type(exc).__name__)
        return False, "告警发送响应丢失，状态未知，禁止盲目重发"
    except Exception as exc:  # noqa: BLE001
        if state_store is not None:
            try:
                state_store.update_status("alerts", day, "failed", allowed_previous={"sending"})
            except CloudStateError:
                pass
        storage.record_delivery(
            report_date,
            recipient_hash=rhash,
            kind="alert",
            status="failed",
            error=type(exc).__name__,
            now=now_utc,
        )
        logger.error("告警发送失败: %s", type(exc).__name__)
        return False, f"告警发送失败: {type(exc).__name__}"


def _is_alert_dedupe_skip(message: str) -> bool:
    """True only for normal same-day alert dedupe, not send/state failures."""
    if not message:
        return False
    if "告警投递记录已存在" in message:
        return True
    if "云端告警已发送" in message:
        return True
    return "告警已发送" in message and "去重跳过" in message


def _reject_backfill_without_input(settings: Settings, fixture_dir: str | Path | None) -> bool:
    effective_fixture = fixture_dir or settings.fixture_dir
    if effective_fixture is not None:
        return False
    allow_live = os.environ.get("DAILY_REPORT_ALLOW_LIVE_BACKFILL", "").lower() in (
        "1", "true", "yes",
    )
    return not (allow_live and not settings.simulated_time)


def _deliver_backfill(
    settings: Settings,
    storage: Storage,
    report_date: date,
    now_utc: datetime,
    *,
    fixture_dir: str | Path | None,
    http_client: HttpClient | None,
    use_yfinance: bool | None,
) -> Outcome:
    """Create a new version from freshly collected revised input; never send."""
    if _reject_backfill_without_input(settings, fixture_dir):
        return Outcome(
            mode="deliver",
            report_date=report_date.isoformat(),
            status="backfill_rejected",
            message="回补需重新提供修订输入(--fixture-dir 或注入 http_client)，不重新渲染旧快照；未发布/未发送",
        )
    times = schedule_times_utc(report_date)
    effective_fixture = fixture_dir or settings.fixture_dir
    _require_no_live_network(settings, effective_fixture, http_client)
    bundle = collect_bundle(
        settings,
        report_date,
        now_utc,
        fixture_dir=effective_fixture,
        http_client=http_client,
        use_yfinance=use_yfinance,
    )
    histories = _merge_histories(storage, bundle, report_date)
    quality = evaluate_quality(
        report_date, bundle.observations, histories, quotes=bundle.quotes
    )
    if quality.status == ReportStatus.PAUSED:
        storage.record_report_status(
            report_date,
            str(quality.status),
            quality.to_dict(),
            note="回补数据质量暂停，不覆盖上一版",
            now=now_utc,
        )
        return Outcome(
            mode="deliver",
            report_date=report_date.isoformat(),
            status="paused",
            paused=True,
            message="回补数据质量暂停，未发布新版本/未发送",
        )
    is_late = now_utc > times["freeze"]
    payload = _build_payload(
        bundle,
        report_date,
        now_utc,
        planned_snapshot_time=times["snapshot"],
        actual_collection_time=now_utc,
        is_late_catchup=is_late,
        histories=histories,
        quality=quality,
        cutoff_utc=times["snapshot"] if is_late else now_utc,
    )
    payload["backfill_source"] = "fixture" if effective_fixture is not None else "live"
    revision = storage.save_snapshot_revision(
        report_date,
        payload,
        created_at=now_utc,
        planned_snapshot_time=times["snapshot"],
        actual_collection_time=now_utc,
        is_late_catchup=is_late,
        source_note=f"backfill revised input={payload['backfill_source']}",
    )
    payload = dict(payload)
    payload["revision"] = revision["revision"]

    latest_same_day = _latest_version_for_date(storage, report_date)
    supersedes = int(latest_same_day["version"]) if latest_same_day else None
    version = storage.next_version_number(report_date)
    path, html_path_rel = _archive_path(settings, report_date, version)
    if path.exists():
        raise RuntimeError("目标回补版本归档文件已存在，拒绝覆盖原版")
    data = build_report_data(
        payload,
        report_date,
        now_utc=now_utc,
        version=version,
        is_backfill=True,
        supersedes_version=supersedes,
        settings=settings,
    )
    html = render_html(data)
    atomic_write(path, html)
    version = storage.create_version(
        report_date,
        status=str(quality.status),
        html_path=html_path_rel,
        snapshot_hash=revision["payload_hash"],
        summary={
            "summary": data.get("summary"),
            "quality": quality.to_dict(),
            "is_late_catchup": is_late,
            "backfill": True,
            "supersedes_version": supersedes,
            "snapshot_revision": revision["revision"],
        },
        created_at=now_utc,
        is_backfill=True,
        supersedes_version=supersedes,
        published=True,
    )
    storage.record_report_status(
        report_date,
        str(quality.status),
        quality.to_dict(),
        note=f"published v{version} (backfill rev{revision['revision']})",
        now=now_utc,
    )
    _maybe_update_latest(settings, storage, report_date, version, html)
    _update_index(settings, storage)
    return Outcome(
        mode="deliver",
        report_date=report_date.isoformat(),
        status=str(quality.status),
        version=version,
        html_path=str(path),
        sent=False,
        message=f"回补版本 v{version} 已生成（不发送，原版/原快照保持不变）",
    )


def deliver_report(
    settings: Settings,
    storage: Storage,
    report_date: date,
    now_utc: datetime,
    *,
    send_requested: bool,
    fixture_dir: str | Path | None = None,
    backfill: bool = False,
    smtp_factory: Callable[..., Any] | None = None,
    http_client: HttpClient | None = None,
    use_yfinance: bool | None = None,
    state_store: CloudStateStore | None = None,
) -> Outcome:
    settings.ensure_dirs()
    with storage.lock(settings.lock_dir, f"deliver_{report_date.isoformat()}"):
        times = schedule_times_utc(report_date)

        if backfill:
            # Backfill never sends email and never re-renders the old snapshot.
            return _deliver_backfill(
                settings,
                storage,
                report_date,
                now_utc,
                fixture_dir=fixture_dir,
                http_client=http_client,
                use_yfinance=use_yfinance,
            )

        # Strict 09:30 Beijing delivery gate: no outbound mail before 09:30.
        if send_requested and now_utc < times["deliver"]:
            return Outcome(
                mode="deliver",
                report_date=report_date.isoformat(),
                status="too_early",
                send_denied=True,
                message="未到09:30(北京时间)交付时点，禁止对外发送；未写版本/未发送",
            )

        # Dedupe BEFORE any render/write when a real send would be allowed.
        if send_requested:
            allowed_early, _ = send_guard(
                settings,
                send_requested=True,
                fixture_dir=fixture_dir,
                smtp_factory=smtp_factory,
                now_utc=now_utc,
                report_date=report_date,
            )
            if allowed_early:
                rhash = settings.recipient_hash()
                latest = _latest_version_for_date(storage, report_date) or {}
                if state_store is not None:
                    try:
                        cloud_status = state_store.get_status("reports", report_date.isoformat())
                    except CloudStateError as exc:
                        logger.error("云端最小去重状态读取失败，拒绝发送: %s", type(exc).__name__)
                        return Outcome(
                            mode="deliver",
                            report_date=report_date.isoformat(),
                            status="state_error",
                            send_denied=True,
                            message=f"读取云端最小去重状态失败，安全起见拒绝发送: {type(exc).__name__}",
                        )
                    if cloud_status == "sent":
                        return Outcome(
                            mode="deliver",
                            report_date=report_date.isoformat(),
                            status=str(latest.get("status", "normal")),
                            version=latest.get("version"),
                            html_path=(
                                str(settings.data_dir / latest["html_path"])
                                if latest.get("html_path")
                                else None
                            ),
                            deduped=True,
                            message=f"云端标记显示 {report_date} 已发送，去重在写之前跳过",
                        )
                    if cloud_status in ("sending", "unknown"):
                        return Outcome(
                            mode="deliver",
                            report_date=report_date.isoformat(),
                            status="delivery_unknown",
                            version=latest.get("version"),
                            html_path=(
                                str(settings.data_dir / latest["html_path"])
                                if latest.get("html_path")
                                else None
                            ),
                            deduped=True,
                            message=f"云端标记为 {cloud_status}，防止盲目重发；请人工核对",
                        )
                if storage.has_successful_delivery(report_date, rhash, kind="report"):
                    logger.info("报告日 %s 已成功发送，去重在写之前跳过", report_date)
                    return Outcome(
                        mode="deliver",
                        report_date=report_date.isoformat(),
                        status=str(latest.get("status", "normal")),
                        version=latest.get("version"),
                        html_path=(
                            str(settings.data_dir / latest["html_path"])
                            if latest.get("html_path")
                            else None
                        ),
                        deduped=True,
                        message=f"报告日 {report_date} 已发送，去重在写之前跳过",
                    )
                if storage.has_uncertain_delivery(report_date, rhash, kind="report"):
                    logger.warning("报告日 %s 存在状态不确定的投递，禁止盲目重发", report_date)
                    return Outcome(
                        mode="deliver",
                        report_date=report_date.isoformat(),
                        status="delivery_unknown",
                        version=latest.get("version"),
                        html_path=(
                            str(settings.data_dir / latest["html_path"])
                            if latest.get("html_path")
                            else None
                        ),
                        deduped=True,
                        message="上次发送响应丢失，状态未知，已阻止自动重发；请人工核对",
                    )

        snap = storage.get_snapshot(report_date)
        if snap is None:
            if now_utc < times["snapshot"]:
                return Outcome(
                    mode="deliver",
                    report_date=report_date.isoformat(),
                    status="waiting",
                    waiting=True,
                    message="未到09:00(北京时间)快照窗口，未采集/未发送",
                )
            snap = collect_snapshot(
                settings,
                storage,
                report_date,
                now_utc,
                fixture_dir=fixture_dir,
                http_client=http_client,
                use_yfinance=use_yfinance,
            )
        elif not snap.get("frozen_at_utc") and now_utc >= times["freeze"]:
            # Freeze the on-time snapshot at the 09:10 cutoff; never refetch.
            snap = storage.freeze_snapshot(report_date, times["freeze"]) or snap

        payload = dict(snap.get("payload") or {})
        payload["frozen_at_utc"] = snap.get("frozen_at_utc")
        payload["is_late_catchup"] = bool(snap.get("is_late_catchup"))
        quality = DataQuality.from_dict(payload.get("quality") or {})

        if quality.status == ReportStatus.PAUSED:
            storage.record_report_status(
                report_date,
                str(quality.status),
                quality.to_dict(),
                note="数据质量暂停，不覆盖上一版",
                now=now_utc,
            )
            allowed, reason = send_guard(
                settings,
                send_requested=send_requested,
                fixture_dir=fixture_dir,
                smtp_factory=smtp_factory,
                now_utc=now_utc,
                report_date=report_date,
            )
            alert_sent = False
            msg = "数据质量暂停，仅告警，不发布新版本/不覆盖上一版"
            if send_requested and not allowed:
                logger.warning("暂停告警被发送守卫拒绝: %s", reason)
                return Outcome(
                    mode="deliver",
                    report_date=report_date.isoformat(),
                    status="paused",
                    paused=True,
                    send_denied=True,
                    message=f"{msg}; 发送被拒绝: {reason}",
                )
            if allowed:
                alert_sent, alert_msg = _send_alert_deduped(
                    settings,
                    storage,
                    report_date,
                    "; ".join(quality.issues[:5]) or "P0数据质量暂停",
                    now_utc,
                    smtp_factory,
                    state_store=state_store,
                )
                msg = f"{msg}; {alert_msg}"
                if not alert_sent and not _is_alert_dedupe_skip(alert_msg):
                    return Outcome(
                        mode="deliver",
                        report_date=report_date.isoformat(),
                        status="alert_failed",
                        paused=True,
                        alert_sent=False,
                        message=msg,
                    )
            else:
                logger.info("预览/未启用发送: %s (%s)", msg, reason)
            return Outcome(
                mode="deliver",
                report_date=report_date.isoformat(),
                status="paused",
                paused=True,
                alert_sent=alert_sent,
                message=msg,
            )

        reusable = _find_reusable_version(
            storage, report_date, snap.get("payload_hash", ""), str(quality.status)
        )
        if reusable is not None:
            version = int(reusable["version"])
            html_path_rel = reusable["html_path"]
            path = settings.data_dir / html_path_rel
            supersedes = None
        else:
            version = storage.next_version_number(report_date)
            path, html_path_rel = _archive_path(settings, report_date, version)
            supersedes = None

        data = build_report_data(
            payload,
            report_date,
            now_utc=now_utc,
            version=version,
            is_backfill=False,
            supersedes_version=supersedes,
            settings=settings,
        )
        rendered_html = render_html(data)

        if reusable is not None and path.exists():
            # Immutable original: never rewrite an existing version file.
            html_for_latest = path.read_text(encoding="utf-8")
        else:
            if path.exists():
                raise RuntimeError("目标版本归档文件已存在，拒绝覆盖原版")
            atomic_write(path, rendered_html)
            html_for_latest = rendered_html

        if reusable is None:
            summary = {
                "summary": data.get("summary"),
                "quality": quality.to_dict(),
                "is_late_catchup": bool(snap.get("is_late_catchup")),
                "backfill": False,
                "supersedes_version": supersedes,
            }
            version = storage.create_version(
                report_date,
                status=str(quality.status),
                html_path=html_path_rel,
                snapshot_hash=snap.get("payload_hash"),
                summary=summary,
                created_at=now_utc,
                is_backfill=False,
                supersedes_version=supersedes,
                published=True,
            )

        _maybe_update_latest(settings, storage, report_date, version, html_for_latest)
        storage.record_report_status(
            report_date,
            str(quality.status),
            quality.to_dict(),
            note=f"published v{version}",
            now=now_utc,
        )
        _update_index(settings, storage)

        allowed, reason = send_guard(
            settings,
            send_requested=send_requested,
            fixture_dir=fixture_dir,
            smtp_factory=smtp_factory,
            now_utc=now_utc,
            report_date=report_date,
        )
        if not allowed:
            if send_requested:
                logger.warning("发送被拒绝: %s", reason)
                return Outcome(
                    mode="deliver",
                    report_date=report_date.isoformat(),
                    status=str(quality.status),
                    version=version,
                    html_path=str(path),
                    send_denied=True,
                    message=f"已生成本地版本 v{version}；发送被拒绝: {reason}",
                )
            return Outcome(
                mode="deliver",
                report_date=report_date.isoformat(),
                status=str(quality.status),
                version=version,
                html_path=str(path),
                message=f"预览模式已生成 v{version}，未发送({reason})",
            )

        rhash = settings.recipient_hash()
        if storage.has_successful_delivery(report_date, rhash, kind="report"):
            logger.info("报告日 %s 已成功发送，跳过重复发送", report_date)
            return Outcome(
                mode="deliver",
                report_date=report_date.isoformat(),
                status=str(quality.status),
                version=version,
                html_path=str(path),
                deduped=True,
                message=f"报告日 {report_date} 已发送，按报告日去重跳过",
            )
        if storage.has_uncertain_delivery(report_date, rhash, kind="report"):
            return Outcome(
                mode="deliver",
                report_date=report_date.isoformat(),
                status="delivery_unknown",
                version=version,
                html_path=str(path),
                deduped=True,
                message="上次发送响应丢失，状态未知，已阻止自动重发；请人工核对",
            )

        # Cloud minimal marker: atomically move to "sending" before SMTP.  If
        # this fails or conflicts, never send blindly.
        if state_store is not None:
            try:
                state_store.update_status(
                    "reports",
                    report_date.isoformat(),
                    "sending",
                    allowed_previous={None, "failed"},
                )
            except CloudStateConflict as exc:
                if exc.current_status == "sent":
                    return Outcome(
                        mode="deliver",
                        report_date=report_date.isoformat(),
                        status=str(quality.status),
                        version=version,
                        html_path=str(path),
                        deduped=True,
                        message="云端标记显示已发送，跳过重复发送",
                    )
                return Outcome(
                    mode="deliver",
                    report_date=report_date.isoformat(),
                    status="delivery_unknown",
                    version=version,
                    html_path=str(path),
                    deduped=True,
                    message=f"云端发送状态冲突({exc.current_status or 'absent'})，防止盲目重发",
                )
            except CloudStateError as exc:
                logger.error("云端发送中标记写入失败，拒绝发送: %s", type(exc).__name__)
                return Outcome(
                    mode="deliver",
                    report_date=report_date.isoformat(),
                    status="state_error",
                    version=version,
                    html_path=str(path),
                    send_denied=True,
                    message=f"云端发送中标记写入失败，安全起见拒绝发送: {type(exc).__name__}",
                )

        flags = []
        if quality.status == ReportStatus.DEGRADED:
            flags.append("【降级】")
        if snap.get("is_late_catchup"):
            flags.append("【迟启动补运行】")
        subject = f"{''.join(flags)}市场日期 {data['market_date']} 每日全球市场风险速览 v{version}"
        try:
            mid = send_email(
                settings,
                subject=subject,
                html_body=render_email_body(data),
                text_body=render_text(data),
                attachment_path=path,
                smtp_factory=smtp_factory,
            )
        except AmbiguousSendError as exc:
            # Lost response after possible acceptance: record unknown, do not
            # retry now or blindly on the next run.
            logger.warning("报告发送响应丢失，状态不确定: %s", type(exc).__name__)
            if state_store is not None:
                try:
                    state_store.update_status(
                        "reports", report_date.isoformat(), "unknown",
                        allowed_previous={"sending"},
                    )
                except CloudStateError:
                    pass
            storage.record_delivery(
                report_date,
                recipient_hash=rhash,
                kind="report",
                status="unknown",
                version=version,
                error=type(exc).__name__,
                now=now_utc,
            )
            return Outcome(
                mode="deliver",
                report_date=report_date.isoformat(),
                status="delivery_unknown",
                version=version,
                html_path=str(path),
                alert_sent=False,
                message="发送响应丢失，已记录状态未知并阻止自动重发；请人工核对",
            )
        except Exception as exc:  # noqa: BLE001
            logger.error("报告发送失败，可重试: %s", type(exc).__name__)
            if state_store is not None:
                try:
                    state_store.update_status(
                        "reports", report_date.isoformat(), "failed",
                        allowed_previous={"sending"},
                    )
                except CloudStateError:
                    pass
            storage.record_delivery(
                report_date,
                recipient_hash=rhash,
                kind="report",
                status="failed",
                version=version,
                error=type(exc).__name__,
                now=now_utc,
            )
            alert_sent = False
            alert_msg = ""
            if send_requested and allowed:
                alert_sent, alert_msg = _send_alert_deduped(
                    settings,
                    storage,
                    report_date,
                    f"报告 v{version} 发送失败: {type(exc).__name__}",
                    now_utc,
                    smtp_factory,
                    state_store=state_store,
                )
            return Outcome(
                mode="deliver",
                report_date=report_date.isoformat(),
                status="send_failed",
                version=version,
                html_path=str(path),
                alert_sent=alert_sent,
                message=f"发送失败，未写成功标记，下次重试；{alert_msg}",
            )

        state_sync_failed = False
        if state_store is not None:
            try:
                state_store.update_status(
                    "reports", report_date.isoformat(), "sent",
                    allowed_previous={"sending"},
                )
            except CloudStateError as exc:
                state_sync_failed = True
                logger.error("邮件已发送但云端最小标记写入失败: %s", type(exc).__name__)

        try:
            storage.record_delivery(
                report_date,
                recipient_hash=rhash,
                kind="report",
                status="sent",
                version=version,
                message_id=mid,
                now=now_utc,
            )
        except sqlite3.IntegrityError:
            logger.warning("报告投递记录已存在，未重复写入")
            return Outcome(
                mode="deliver",
                report_date=report_date.isoformat(),
                status=str(quality.status),
                version=version,
                html_path=str(path),
                deduped=True,
                message="投递记录已存在，按报告日去重跳过重复标记",
            )
        storage.mark_version_sent(report_date, version, now=now_utc)
        _update_index(settings, storage)
        if state_sync_failed:
            return Outcome(
                mode="deliver",
                report_date=report_date.isoformat(),
                status="state_sync_failed",
                version=version,
                html_path=str(path),
                sent=True,
                message="邮件已发送但云端最小标记写入失败；标记保持发送中/需人工核对，下次不会盲发",
            )
        logger.info("报告日 %s v%s 发送成功并标记去重", report_date, version)
        return Outcome(
            mode="deliver",
            report_date=report_date.isoformat(),
            status=str(quality.status),
            version=version,
            html_path=str(path),
            sent=True,
            message=f"v{version} 已发送",
        )


def preview_report(
    settings: Settings,
    storage: Storage,
    report_date: date,
    now_utc: datetime,
    *,
    fixture_dir: str | Path | None = None,
    http_client: HttpClient | None = None,
    use_yfinance: bool | None = None,
    save_history: bool = False,
) -> Outcome:
    """Collect/render a local preview without sending or touching latest/versions.

    Preview never persists market history/observations or demo fixture data to
    SQLite.  Offline fixture/simulated previews also avoid reading production
    SQLite history so demo data cannot leak into/from the production archive.
    """
    settings.ensure_dirs()
    _require_no_live_network(settings, fixture_dir, http_client)
    bundle = collect_bundle(
        settings,
        report_date,
        now_utc,
        fixture_dir=fixture_dir,
        http_client=http_client,
        use_yfinance=use_yfinance,
    )
    offline_preview = bool(fixture_dir or settings.fixture_dir or settings.simulated_time)
    if offline_preview:
        histories = _bundle_histories(bundle, report_date)
    else:
        histories = _merge_histories(storage, bundle, report_date)
    if save_history and not offline_preview:
        storage.upsert_history(list(bundle.observations.values()))
        storage.save_observations(report_date, list(bundle.observations.values()))
    quality = evaluate_quality(
        report_date, bundle.observations, histories, quotes=bundle.quotes
    )
    times = schedule_times_utc(report_date)
    is_late = now_utc > times["freeze"]
    payload = _build_payload(
        bundle,
        report_date,
        now_utc,
        planned_snapshot_time=times["snapshot"],
        actual_collection_time=now_utc,
        is_late_catchup=is_late,
        histories=histories,
        quality=quality,
        frozen_at=None,
        cutoff_utc=times["snapshot"] if is_late else now_utc,
    )
    data = build_report_data(
        payload,
        report_date,
        now_utc=now_utc,
        version=1,
        settings=settings,
    )
    html = render_html(data)
    preview_path = settings.data_dir / "preview.html"
    atomic_write(preview_path, html)
    month_dir = settings.data_dir / report_date.strftime("%Y-%m")
    ts = now_utc.strftime("%Y%m%dT%H%M%SZ")
    archive_preview = month_dir / f"daily_report_{report_date.isoformat()}_preview_{ts}.html"
    atomic_write(archive_preview, html)
    # Preview intentionally does not record rows in production SQLite.
    return Outcome(
        mode="preview",
        report_date=report_date.isoformat(),
        status=str(quality.status),
        preview_path=str(preview_path),
        html_path=str(archive_preview),
        message=f"预览已生成（未发送，未覆盖 latest.html）: {preview_path}",
    )


def run_auto(
    settings: Settings,
    storage: Storage,
    report_date: date,
    now_utc: datetime,
    *,
    send_requested: bool,
    fixture_dir: str | Path | None = None,
    backfill: bool = False,
    wait: bool = False,
    sleep: Callable[[float], None] = time.sleep,
    smtp_factory: Callable[..., Any] | None = None,
    http_client: HttpClient | None = None,
    use_yfinance: bool | None = None,
    state_store: CloudStateStore | None = None,
) -> Outcome:
    """Scheduled path: 09:00 snapshot, 09:10 freeze, 09:30 delivery."""
    settings.ensure_dirs()
    times = schedule_times_utc(report_date)
    current = now_utc
    if current < times["snapshot"]:
        wait_seconds = (times["snapshot"] - current).total_seconds()
        if wait and wait_seconds <= settings.wait_max_seconds:
            logger.info("提前触发，等待 %.1f 秒至09:00快照窗口", wait_seconds)
            sleep(wait_seconds)
            current = times["snapshot"]
        else:
            logger.info("尚未到09:00快照窗口，本次不采集(可稍后触发)")
            return Outcome(
                mode="auto",
                report_date=report_date.isoformat(),
                status="waiting",
                waiting=True,
                message="未到09:00快照窗口，等待后续触发",
            )
    if current < times["freeze"]:
        collect_snapshot(
            settings,
            storage,
            report_date,
            current,
            fixture_dir=fixture_dir,
            http_client=http_client,
            use_yfinance=use_yfinance,
        )
        return Outcome(
            mode="auto",
            report_date=report_date.isoformat(),
            status="collected",
            message="09:00快照已采集，待09:10冻结/09:30交付",
        )
    if current < times["deliver"]:
        snap = storage.get_snapshot(report_date)
        if snap is None:
            snap = collect_snapshot(
                settings,
                storage,
                report_date,
                current,
                fixture_dir=fixture_dir,
                http_client=http_client,
                use_yfinance=use_yfinance,
            )
        elif not snap.get("frozen_at_utc"):
            snap = storage.freeze_snapshot(report_date, min(current, times["freeze"])) or snap
        return Outcome(
            mode="auto",
            report_date=report_date.isoformat(),
            status="frozen",
            message="快照已冻结，待09:30交付",
        )
    return deliver_report(
        settings,
        storage,
        report_date,
        current,
        send_requested=send_requested,
        fixture_dir=fixture_dir,
        backfill=backfill,
        smtp_factory=smtp_factory,
        http_client=http_client,
        use_yfinance=use_yfinance,
        state_store=state_store,
    )


def run_morning(
    settings: Settings,
    storage: Storage,
    report_date: date,
    now_utc: datetime,
    *,
    send_requested: bool,
    fixture_dir: str | Path | None = None,
    wait: bool = True,
    sleep: Callable[[float], None] = time.sleep,
    clock: Callable[[], datetime] | None = None,
    max_wait_seconds: float | None = None,
    smtp_factory: Callable[..., Any] | None = None,
    http_client: HttpClient | None = None,
    use_yfinance: bool | None = None,
    state_store: CloudStateStore | None = None,
) -> Outcome:
    """Single-runner morning orchestration for cloud Actions.

    Waits for 09:00 Beijing snapshot, freezes at 09:10, and delivers at 09:30
    in the same process/runner.  Late starts record actual times and never
    backdate the snapshot.  If started too early to reach 09:00 within the
    wait budget, returns waiting without collecting or sending.
    """
    settings.ensure_dirs()
    times = schedule_times_utc(report_date)
    now_fn = clock or (lambda: datetime.now(UTC))
    budget = (
        settings.wait_max_seconds
        if max_wait_seconds is None
        else float(max_wait_seconds)
    )
    # Allow the full 08:50 -> 09:30 window by default for morning mode.
    if max_wait_seconds is None:
        budget = max(budget, 45 * 60.0)
    current = now_utc

    def _wait_until(target: datetime) -> bool:
        nonlocal current
        current = max(current, now_fn())
        delta = (target - current).total_seconds()
        if delta <= 0:
            return True
        if not wait or delta > budget:
            return False
        logger.info("等待 %.1f 秒至北京时间阶段时点", delta)
        sleep(delta)
        current = max(current, now_fn(), target)
        return True

    # Stage 1: 09:00 snapshot window.
    if current < times["snapshot"]:
        if not _wait_until(times["snapshot"]):
            return Outcome(
                mode="morning",
                report_date=report_date.isoformat(),
                status="waiting",
                waiting=True,
                message="距09:00快照窗口超出等待上限，本次不采集/不发送",
            )
    snap = storage.get_snapshot(report_date)
    if snap is None:
        collect_snapshot(
            settings,
            storage,
            report_date,
            current,
            fixture_dir=fixture_dir,
            http_client=http_client,
            use_yfinance=use_yfinance,
        )

    # Stage 2: 09:10 freeze cutoff.
    current = max(current, now_fn())
    if current < times["freeze"]:
        _wait_until(times["freeze"])
    current = max(current, now_fn())
    snap = storage.get_snapshot(report_date)
    if snap is None:
        collect_snapshot(
            settings,
            storage,
            report_date,
            current,
            fixture_dir=fixture_dir,
            http_client=http_client,
            use_yfinance=use_yfinance,
        )
    elif not snap.get("frozen_at_utc"):
        storage.freeze_snapshot(report_date, times["freeze"])

    # Stage 3: 09:30 delivery.
    current = max(current, now_fn())
    if current < times["deliver"]:
        _wait_until(times["deliver"])
    current = max(current, now_fn())
    return deliver_report(
        settings,
        storage,
        report_date,
        current,
        send_requested=send_requested,
        fixture_dir=fixture_dir,
        smtp_factory=smtp_factory,
        http_client=http_client,
        use_yfinance=use_yfinance,
        state_store=state_store,
    )
