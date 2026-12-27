"""SQLite persistence, immutable snapshots, versioning, delivery ledger and
cross-process locking.

All data stays in the configured local data directory (default
``~/DailyReport``).  In GitHub Actions the directory must be a checkout of a
private persistence repository; the public workflow never commits report data
or uploads artifacts.
"""

from __future__ import annotations

import contextlib
import fcntl
import hashlib
import json
import math
import sqlite3
from datetime import UTC, date, datetime
from pathlib import Path
from typing import Any, Iterator

from daily_report.models import DataStatus, Observation, QuoteSnapshot

SCHEMA = """
CREATE TABLE IF NOT EXISTS history (
    instrument_id TEXT NOT NULL,
    trade_date TEXT NOT NULL,
    value REAL,
    source TEXT,
    price_type TEXT,
    unit TEXT,
    status TEXT,
    fetched_at_utc TEXT,
    meta_json TEXT,
    PRIMARY KEY (instrument_id, trade_date)
);

CREATE TABLE IF NOT EXISTS observations (
    report_date TEXT NOT NULL,
    instrument_id TEXT NOT NULL,
    trade_date TEXT,
    value REAL,
    source TEXT,
    price_type TEXT,
    unit TEXT,
    status TEXT,
    fetched_at_utc TEXT,
    observation_time_utc TEXT,
    release_time_utc TEXT,
    local_trade_date TEXT,
    timezone TEXT,
    meta_json TEXT,
    PRIMARY KEY (report_date, instrument_id)
);

CREATE TABLE IF NOT EXISTS quote_snapshots (
    report_date TEXT NOT NULL,
    instrument_id TEXT NOT NULL,
    captured_at_utc TEXT,
    price REAL,
    change_24h_pct REAL,
    previous_price REAL,
    source TEXT,
    status TEXT,
    price_type TEXT,
    meta_json TEXT,
    PRIMARY KEY (report_date, instrument_id)
);

CREATE TABLE IF NOT EXISTS report_snapshots (
    report_date TEXT PRIMARY KEY,
    created_at_utc TEXT NOT NULL,
    planned_snapshot_time_utc TEXT,
    actual_collection_time_utc TEXT,
    frozen_at_utc TEXT,
    status TEXT NOT NULL,
    is_late_catchup INTEGER NOT NULL DEFAULT 0,
    payload_json TEXT NOT NULL,
    payload_hash TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS report_snapshot_revisions (
    report_date TEXT NOT NULL,
    revision INTEGER NOT NULL,
    created_at_utc TEXT NOT NULL,
    planned_snapshot_time_utc TEXT,
    actual_collection_time_utc TEXT,
    is_late_catchup INTEGER NOT NULL DEFAULT 0,
    source_note TEXT,
    payload_json TEXT NOT NULL,
    payload_hash TEXT NOT NULL,
    PRIMARY KEY (report_date, revision)
);

CREATE TABLE IF NOT EXISTS report_versions (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    report_date TEXT NOT NULL,
    version INTEGER NOT NULL,
    created_at_utc TEXT NOT NULL,
    status TEXT NOT NULL,
    html_path TEXT NOT NULL,
    snapshot_hash TEXT,
    summary_json TEXT,
    is_backfill INTEGER NOT NULL DEFAULT 0,
    supersedes_version INTEGER,
    published INTEGER NOT NULL DEFAULT 1,
    sent_at_utc TEXT,
    UNIQUE (report_date, version)
);

CREATE TABLE IF NOT EXISTS deliveries (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    report_date TEXT NOT NULL,
    version INTEGER,
    recipient_hash TEXT NOT NULL,
    kind TEXT NOT NULL,
    status TEXT NOT NULL,
    message_id TEXT,
    error TEXT,
    attempted_at_utc TEXT NOT NULL,
    sent_at_utc TEXT
);
CREATE UNIQUE INDEX IF NOT EXISTS idx_deliveries_sent
    ON deliveries(report_date, recipient_hash, kind)
    WHERE status = 'sent';

CREATE TABLE IF NOT EXISTS report_status (
    report_date TEXT PRIMARY KEY,
    updated_at_utc TEXT NOT NULL,
    status TEXT NOT NULL,
    quality_json TEXT,
    note TEXT
);

CREATE TABLE IF NOT EXISTS fetch_runs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    report_date TEXT,
    run_type TEXT,
    started_at_utc TEXT,
    finished_at_utc TEXT,
    status TEXT,
    error_summary TEXT
);

CREATE TABLE IF NOT EXISTS news_events (
    event_hash TEXT PRIMARY KEY,
    published_at_utc TEXT,
    source TEXT,
    title TEXT,
    url TEXT,
    summary TEXT,
    fetched_at_utc TEXT
);

CREATE TABLE IF NOT EXISTS macro_events (
    event_hash TEXT PRIMARY KEY,
    event_time_utc TEXT,
    release_time_utc TEXT,
    country TEXT,
    name TEXT,
    actual TEXT,
    forecast TEXT,
    previous TEXT,
    source TEXT,
    url TEXT,
    fetched_at_utc TEXT
);
"""


def utc_now_iso(now: datetime | None = None) -> str:
    dt = now or datetime.now(UTC)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=UTC)
    return dt.astimezone(UTC).isoformat()


def parse_dt(value: str | None) -> datetime | None:
    if not value:
        return None
    s = value
    if s.endswith("Z"):
        s = s[:-1] + "+00:00"
    dt = datetime.fromisoformat(s)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=UTC)
    return dt.astimezone(UTC)


def to_jsonable(value: Any) -> Any:
    """Explicitly normalize payloads to JSON-safe ISO-8601 values.

    Unknown objects raise ``TypeError`` instead of being silently stringified
    by ``json.dumps(default=str)``.  Tuples become lists; dates/datetimes become
    ISO strings; dict keys are strings.
    """
    if value is None or isinstance(value, (str, int, bool)):
        return value
    if isinstance(value, float):
        if not math.isfinite(value):
            raise TypeError("JSON payload contains non-finite float")
        return value
    if isinstance(value, datetime):
        dt = value if value.tzinfo is not None else value.replace(tzinfo=UTC)
        return dt.isoformat()
    if isinstance(value, date):
        return value.isoformat()
    if isinstance(value, Path):
        return str(value)
    if isinstance(value, dict):
        return {str(k): to_jsonable(v) for k, v in value.items()}
    if isinstance(value, (list, tuple, set)):
        return [to_jsonable(v) for v in value]
    raise TypeError(f"Unsupported JSON payload type: {type(value).__name__}")


def canonical_json(value: Any) -> str:
    return json.dumps(
        to_jsonable(value),
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
        allow_nan=False,
    )


@contextlib.contextmanager
def file_lock(path: Path) -> Iterator[None]:
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "a+", encoding="utf-8") as fh:
        fcntl.flock(fh.fileno(), fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(fh.fileno(), fcntl.LOCK_UN)


class Storage:
    def __init__(self, db_path: Path):
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._init()

    def connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self.db_path, timeout=30.0)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA synchronous=NORMAL")
        conn.execute("PRAGMA busy_timeout=30000")
        conn.execute("PRAGMA foreign_keys=ON")
        return conn

    def _init(self) -> None:
        with self.connect() as conn:
            conn.executescript(SCHEMA)
            conn.commit()

    @contextlib.contextmanager
    def lock(self, lock_dir: Path, name: str) -> Iterator[None]:
        with file_lock(Path(lock_dir) / f"{name}.lock"):
            yield

    # ------------------------------------------------------------------
    # History and observations
    # ------------------------------------------------------------------
    def upsert_history(self, observations: list[Observation]) -> int:
        rows = []
        for o in observations:
            d = o.local_trade_date or o.trade_date
            if (
                o.status != DataStatus.OK
                or d is None
                or o.value is None
                or not math.isfinite(float(o.value))
            ):
                continue
            rows.append(
                (
                    o.instrument_id,
                    d.isoformat(),
                    float(o.value),
                    o.source,
                    str(o.price_type),
                    o.unit,
                    str(o.status),
                    utc_now_iso(o.fetched_at_utc),
                    json.dumps(to_jsonable(o.meta), ensure_ascii=False, allow_nan=False),
                )
            )
        if not rows:
            return 0
        with self.connect() as conn:
            conn.executemany(
                """
                INSERT INTO history (instrument_id, trade_date, value, source, price_type, unit, status, fetched_at_utc, meta_json)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(instrument_id, trade_date) DO UPDATE SET
                    value=excluded.value,
                    source=excluded.source,
                    price_type=excluded.price_type,
                    unit=excluded.unit,
                    status=excluded.status,
                    fetched_at_utc=excluded.fetched_at_utc,
                    meta_json=excluded.meta_json
                """,
                rows,
            )
            conn.commit()
        return len(rows)

    def upsert_history_series(
        self,
        instrument_id: str,
        points: list[tuple[date, float]],
        *,
        source: str,
        price_type: str,
        unit: str,
        status: str = "ok",
        fetched_at: datetime | None = None,
        meta: dict[str, Any] | None = None,
    ) -> int:
        if status != DataStatus.OK.value:
            return 0
        now = utc_now_iso(fetched_at)
        meta_json = json.dumps(to_jsonable(meta or {}), ensure_ascii=False, allow_nan=False)
        rows = [
            (instrument_id, d.isoformat(), float(v), source, price_type, unit, status, now, meta_json)
            for d, v in points
            if v is not None and math.isfinite(float(v))
        ]
        if not rows:
            return 0
        with self.connect() as conn:
            conn.executemany(
                """
                INSERT INTO history (instrument_id, trade_date, value, source, price_type, unit, status, fetched_at_utc, meta_json)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(instrument_id, trade_date) DO UPDATE SET
                    value=excluded.value,
                    source=excluded.source,
                    price_type=excluded.price_type,
                    unit=excluded.unit,
                    status=excluded.status,
                    fetched_at_utc=excluded.fetched_at_utc,
                    meta_json=excluded.meta_json
                """,
                rows,
            )
            conn.commit()
        return len(rows)

    def get_history(
        self,
        instrument_id: str,
        end_date: date | None = None,
        limit: int | None = None,
    ) -> list[tuple[date, float]]:
        sql = (
            "SELECT trade_date, value FROM history "
            "WHERE instrument_id = ? AND value IS NOT NULL AND status = 'ok'"
        )
        params: list[Any] = [instrument_id]
        if end_date is not None:
            sql += " AND trade_date <= ?"
            params.append(end_date.isoformat())
        sql += " ORDER BY trade_date ASC"
        if limit is not None:
            sql += " LIMIT ?"
            params.append(limit)
        with self.connect() as conn:
            rows = conn.execute(sql, params).fetchall()
        out: list[tuple[date, float]] = []
        for r in rows:
            try:
                v = float(r["value"])
                if not math.isfinite(v):
                    continue
                out.append((date.fromisoformat(r["trade_date"]), v))
            except (TypeError, ValueError):
                continue
        return out

    def save_observations(self, report_date: date, observations: list[Observation]) -> None:
        rows = []
        for o in observations:
            d = o.to_dict()
            rows.append(
                (
                    report_date.isoformat(),
                    o.instrument_id,
                    d["trade_date"],
                    o.value,
                    o.source,
                    d["price_type"],
                    o.unit,
                    d["status"],
                    d["fetched_at_utc"],
                    d["observation_time_utc"],
                    d["release_time_utc"],
                    d["local_trade_date"],
                    o.timezone,
                    json.dumps(to_jsonable(o.meta), ensure_ascii=False, allow_nan=False),
                )
            )
        if not rows:
            return
        with self.connect() as conn:
            conn.executemany(
                """
                INSERT INTO observations (
                    report_date, instrument_id, trade_date, value, source, price_type, unit, status,
                    fetched_at_utc, observation_time_utc, release_time_utc, local_trade_date, timezone, meta_json
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(report_date, instrument_id) DO UPDATE SET
                    trade_date=excluded.trade_date, value=excluded.value, source=excluded.source,
                    price_type=excluded.price_type, unit=excluded.unit, status=excluded.status,
                    fetched_at_utc=excluded.fetched_at_utc, observation_time_utc=excluded.observation_time_utc,
                    release_time_utc=excluded.release_time_utc, local_trade_date=excluded.local_trade_date,
                    timezone=excluded.timezone, meta_json=excluded.meta_json
                """,
                rows,
            )
            conn.commit()

    # ------------------------------------------------------------------
    # Snapshots (07:30 / 07:40 freeze)
    # ------------------------------------------------------------------
    def get_snapshot(self, report_date: date) -> dict[str, Any] | None:
        with self.connect() as conn:
            row = conn.execute(
                "SELECT * FROM report_snapshots WHERE report_date = ?",
                (report_date.isoformat(),),
            ).fetchone()
        if row is None:
            return None
        out = dict(row)
        out["payload"] = json.loads(out["payload_json"])
        out["is_late_catchup"] = bool(out["is_late_catchup"])
        return out

    def save_snapshot(
        self,
        report_date: date,
        payload: dict[str, Any],
        *,
        created_at: datetime,
        planned_snapshot_time: datetime | None,
        actual_collection_time: datetime,
        is_late_catchup: bool,
        overwrite_unfrozen: bool = True,
    ) -> dict[str, Any]:
        existing = self.get_snapshot(report_date)
        if existing is not None:
            if existing.get("frozen_at_utc"):
                raise RuntimeError(f"报告日 {report_date} 的快照已冻结，拒绝覆盖")
            if not overwrite_unfrozen:
                return existing
        safe_payload = to_jsonable(payload)
        canonical = json.dumps(
            safe_payload,
            ensure_ascii=False,
            sort_keys=True,
            separators=(",", ":"),
            allow_nan=False,
        )
        payload_hash = hashlib.sha256(canonical.encode("utf-8")).hexdigest()
        with self.connect() as conn:
            conn.execute(
                """
                INSERT INTO report_snapshots (
                    report_date, created_at_utc, planned_snapshot_time_utc,
                    actual_collection_time_utc, frozen_at_utc, status,
                    is_late_catchup, payload_json, payload_hash
                ) VALUES (?, ?, ?, ?, NULL, ?, ?, ?, ?)
                ON CONFLICT(report_date) DO UPDATE SET
                    created_at_utc=excluded.created_at_utc,
                    planned_snapshot_time_utc=excluded.planned_snapshot_time_utc,
                    actual_collection_time_utc=excluded.actual_collection_time_utc,
                    status=excluded.status,
                    is_late_catchup=excluded.is_late_catchup,
                    payload_json=excluded.payload_json,
                    payload_hash=excluded.payload_hash
                WHERE report_snapshots.frozen_at_utc IS NULL
                """,
                (
                    report_date.isoformat(),
                    utc_now_iso(created_at),
                    utc_now_iso(planned_snapshot_time) if planned_snapshot_time else None,
                    utc_now_iso(actual_collection_time),
                    "late_catchup" if is_late_catchup else "collected",
                    1 if is_late_catchup else 0,
                    canonical,
                    payload_hash,
                ),
            )
            conn.commit()
        return self.get_snapshot(report_date) or {}

    def freeze_snapshot(self, report_date: date, frozen_at: datetime) -> dict[str, Any] | None:
        with self.connect() as conn:
            conn.execute(
                """
                UPDATE report_snapshots
                SET frozen_at_utc = COALESCE(frozen_at_utc, ?), status = 'frozen'
                WHERE report_date = ?
                """,
                (utc_now_iso(frozen_at), report_date.isoformat()),
            )
            conn.commit()
        return self.get_snapshot(report_date)

    def save_snapshot_revision(
        self,
        report_date: date,
        payload: dict[str, Any],
        *,
        created_at: datetime,
        planned_snapshot_time: datetime | None,
        actual_collection_time: datetime,
        is_late_catchup: bool,
        source_note: str = "",
    ) -> dict[str, Any]:
        """Store a revised backfill input without touching the original snapshot."""
        safe_payload = to_jsonable(payload)
        canonical = json.dumps(
            safe_payload,
            ensure_ascii=False,
            sort_keys=True,
            separators=(",", ":"),
            allow_nan=False,
        )
        payload_hash = hashlib.sha256(canonical.encode("utf-8")).hexdigest()
        with self.connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            row = conn.execute(
                "SELECT COALESCE(MAX(revision), 0) AS r FROM report_snapshot_revisions WHERE report_date = ?",
                (report_date.isoformat(),),
            ).fetchone()
            revision = int(row["r"]) + 1
            conn.execute(
                """
                INSERT INTO report_snapshot_revisions (
                    report_date, revision, created_at_utc, planned_snapshot_time_utc,
                    actual_collection_time_utc, is_late_catchup, source_note,
                    payload_json, payload_hash
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    report_date.isoformat(),
                    revision,
                    utc_now_iso(created_at),
                    utc_now_iso(planned_snapshot_time) if planned_snapshot_time else None,
                    utc_now_iso(actual_collection_time),
                    1 if is_late_catchup else 0,
                    source_note[:300],
                    canonical,
                    payload_hash,
                ),
            )
            conn.commit()
        return {
            "report_date": report_date.isoformat(),
            "revision": revision,
            "payload": safe_payload,
            "payload_hash": payload_hash,
            "actual_collection_time_utc": utc_now_iso(actual_collection_time),
            "is_late_catchup": bool(is_late_catchup),
            "source_note": source_note[:300],
        }

    def list_snapshot_revisions(self, report_date: date) -> list[dict[str, Any]]:
        with self.connect() as conn:
            rows = conn.execute(
                "SELECT * FROM report_snapshot_revisions WHERE report_date = ? ORDER BY revision ASC",
                (report_date.isoformat(),),
            ).fetchall()
        out = []
        for r in rows:
            d = dict(r)
            d["payload"] = json.loads(d.pop("payload_json"))
            d["is_late_catchup"] = bool(d["is_late_catchup"])
            out.append(d)
        return out

    # ------------------------------------------------------------------
    # Report versions and status
    # ------------------------------------------------------------------
    def next_version_number(self, report_date: date) -> int:
        with self.connect() as conn:
            row = conn.execute(
                "SELECT COALESCE(MAX(version), 0) AS v FROM report_versions WHERE report_date = ?",
                (report_date.isoformat(),),
            ).fetchone()
        return int(row["v"]) + 1

    def create_version(
        self,
        report_date: date,
        *,
        status: str,
        html_path: str,
        snapshot_hash: str | None,
        summary: dict[str, Any] | None,
        created_at: datetime | None = None,
        is_backfill: bool = False,
        supersedes_version: int | None = None,
        published: bool = True,
    ) -> int:
        with self.connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            row = conn.execute(
                "SELECT COALESCE(MAX(version), 0) AS v FROM report_versions WHERE report_date = ?",
                (report_date.isoformat(),),
            ).fetchone()
            version = int(row["v"]) + 1
            conn.execute(
                """
                INSERT INTO report_versions (
                    report_date, version, created_at_utc, status, html_path,
                    snapshot_hash, summary_json, is_backfill, supersedes_version, published
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    report_date.isoformat(),
                    version,
                    utc_now_iso(created_at),
                    status,
                    html_path,
                    snapshot_hash,
                    json.dumps(to_jsonable(summary or {}), ensure_ascii=False, allow_nan=False),
                    1 if is_backfill else 0,
                    supersedes_version,
                    1 if published else 0,
                ),
            )
            conn.commit()
        return version

    def list_versions(self, report_date: date | None = None) -> list[dict[str, Any]]:
        sql = "SELECT * FROM report_versions"
        params: list[Any] = []
        if report_date is not None:
            sql += " WHERE report_date = ?"
            params.append(report_date.isoformat())
        sql += " ORDER BY report_date DESC, version DESC"
        with self.connect() as conn:
            rows = conn.execute(sql, params).fetchall()
        out = []
        for r in rows:
            d = dict(r)
            d["is_backfill"] = bool(d["is_backfill"])
            d["published"] = bool(d["published"])
            d["summary"] = json.loads(d["summary_json"]) if d["summary_json"] else {}
            out.append(d)
        return out

    def get_version(self, report_date: date, version: int) -> dict[str, Any] | None:
        with self.connect() as conn:
            row = conn.execute(
                "SELECT * FROM report_versions WHERE report_date = ? AND version = ?",
                (report_date.isoformat(), version),
            ).fetchone()
        if row is None:
            return None
        d = dict(row)
        d["is_backfill"] = bool(d["is_backfill"])
        d["published"] = bool(d["published"])
        d["summary"] = json.loads(d["summary_json"]) if d["summary_json"] else {}
        return d

    def latest_published_version(self, before_or_on: date | None = None) -> dict[str, Any] | None:
        sql = "SELECT * FROM report_versions WHERE published = 1"
        params: list[Any] = []
        if before_or_on is not None:
            sql += " AND report_date <= ?"
            params.append(before_or_on.isoformat())
        sql += " ORDER BY report_date DESC, version DESC LIMIT 1"
        with self.connect() as conn:
            row = conn.execute(sql, params).fetchone()
        if row is None:
            return None
        d = dict(row)
        d["is_backfill"] = bool(d["is_backfill"])
        d["published"] = bool(d["published"])
        d["summary"] = json.loads(d["summary_json"]) if d["summary_json"] else {}
        return d

    def record_report_status(
        self,
        report_date: date,
        status: str,
        quality: dict[str, Any] | None,
        note: str = "",
        now: datetime | None = None,
    ) -> None:
        with self.connect() as conn:
            conn.execute(
                """
                INSERT INTO report_status (report_date, updated_at_utc, status, quality_json, note)
                VALUES (?, ?, ?, ?, ?)
                ON CONFLICT(report_date) DO UPDATE SET
                    updated_at_utc=excluded.updated_at_utc,
                    status=excluded.status,
                    quality_json=excluded.quality_json,
                    note=excluded.note
                """,
                (
                    report_date.isoformat(),
                    utc_now_iso(now),
                    status,
                    json.dumps(to_jsonable(quality or {}), ensure_ascii=False, allow_nan=False),
                    note,
                ),
            )
            conn.commit()

    def list_report_statuses(self) -> list[dict[str, Any]]:
        with self.connect() as conn:
            rows = conn.execute(
                "SELECT * FROM report_status ORDER BY report_date DESC"
            ).fetchall()
        return [dict(r) for r in rows]

    # ------------------------------------------------------------------
    # Delivery ledger / alerts
    # ------------------------------------------------------------------
    def has_successful_delivery(
        self, report_date: date, recipient_hash: str, kind: str = "report"
    ) -> bool:
        with self.connect() as conn:
            row = conn.execute(
                """
                SELECT 1 FROM deliveries
                WHERE report_date = ? AND recipient_hash = ? AND kind = ? AND status = 'sent'
                LIMIT 1
                """,
                (report_date.isoformat(), recipient_hash, kind),
            ).fetchone()
        return row is not None

    def has_uncertain_delivery(
        self, report_date: date, recipient_hash: str, kind: str = "report"
    ) -> bool:
        with self.connect() as conn:
            row = conn.execute(
                """
                SELECT 1 FROM deliveries
                WHERE report_date = ? AND recipient_hash = ? AND kind = ? AND status = 'unknown'
                LIMIT 1
                """,
                (report_date.isoformat(), recipient_hash, kind),
            ).fetchone()
        return row is not None

    def record_delivery(
        self,
        report_date: date,
        *,
        recipient_hash: str,
        kind: str,
        status: str,
        version: int | None = None,
        message_id: str | None = None,
        error: str | None = None,
        now: datetime | None = None,
    ) -> None:
        ts = utc_now_iso(now)
        with self.connect() as conn:
            conn.execute(
                """
                INSERT INTO deliveries (
                    report_date, version, recipient_hash, kind, status,
                    message_id, error, attempted_at_utc, sent_at_utc
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    report_date.isoformat(),
                    version,
                    recipient_hash,
                    kind,
                    status,
                    message_id,
                    (error or "")[:500] or None,
                    ts,
                    ts if status == "sent" else None,
                ),
            )
            conn.commit()

    def mark_version_sent(self, report_date: date, version: int, now: datetime | None = None) -> None:
        with self.connect() as conn:
            conn.execute(
                "UPDATE report_versions SET sent_at_utc = ? WHERE report_date = ? AND version = ?",
                (utc_now_iso(now), report_date.isoformat(), version),
            )
            conn.commit()

    def delivery_history(self, report_date: date | None = None) -> list[dict[str, Any]]:
        sql = "SELECT * FROM deliveries"
        params: list[Any] = []
        if report_date is not None:
            sql += " WHERE report_date = ?"
            params.append(report_date.isoformat())
        sql += " ORDER BY id ASC"
        with self.connect() as conn:
            rows = conn.execute(sql, params).fetchall()
        return [dict(r) for r in rows]

    # ------------------------------------------------------------------
    # Runs, news and macro
    # ------------------------------------------------------------------
    def record_run(
        self,
        report_date: date | None,
        run_type: str,
        started_at: datetime,
        finished_at: datetime,
        status: str,
        error_summary: str = "",
    ) -> None:
        with self.connect() as conn:
            conn.execute(
                """
                INSERT INTO fetch_runs (report_date, run_type, started_at_utc, finished_at_utc, status, error_summary)
                VALUES (?, ?, ?, ?, ?, ?)
                """,
                (
                    report_date.isoformat() if report_date else None,
                    run_type,
                    utc_now_iso(started_at),
                    utc_now_iso(finished_at),
                    status,
                    error_summary[:500],
                ),
            )
            conn.commit()

    def upsert_news(self, events: list[dict[str, Any]]) -> None:
        if not events:
            return
        with self.connect() as conn:
            conn.executemany(
                """
                INSERT INTO news_events (event_hash, published_at_utc, source, title, url, summary, fetched_at_utc)
                VALUES (?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(event_hash) DO UPDATE SET
                    published_at_utc=excluded.published_at_utc, title=excluded.title,
                    url=excluded.url, summary=excluded.summary, fetched_at_utc=excluded.fetched_at_utc
                """,
                [
                    (
                        e.get("event_hash"),
                        e.get("published_at_utc"),
                        e.get("source"),
                        e.get("title"),
                        e.get("url"),
                        e.get("summary"),
                        e.get("fetched_at_utc"),
                    )
                    for e in events
                ],
            )
            conn.commit()

    def upsert_macro(self, events: list[dict[str, Any]]) -> None:
        if not events:
            return
        with self.connect() as conn:
            conn.executemany(
                """
                INSERT INTO macro_events (
                    event_hash, event_time_utc, release_time_utc, country, name,
                    actual, forecast, previous, source, url, fetched_at_utc
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(event_hash) DO UPDATE SET
                    event_time_utc=excluded.event_time_utc, release_time_utc=excluded.release_time_utc,
                    actual=excluded.actual, forecast=excluded.forecast, previous=excluded.previous,
                    source=excluded.source, url=excluded.url, fetched_at_utc=excluded.fetched_at_utc
                """,
                [
                    (
                        e.get("event_hash"),
                        e.get("event_time_utc"),
                        e.get("release_time_utc"),
                        e.get("country"),
                        e.get("name"),
                        e.get("actual"),
                        e.get("forecast"),
                        e.get("previous"),
                        e.get("source"),
                        e.get("url"),
                        e.get("fetched_at_utc"),
                    )
                    for e in events
                ],
            )
            conn.commit()

    def list_news(self, since_utc: str | None = None, limit: int = 100) -> list[dict[str, Any]]:
        sql = "SELECT * FROM news_events"
        params: list[Any] = []
        if since_utc:
            sql += " WHERE published_at_utc >= ?"
            params.append(since_utc)
        sql += " ORDER BY published_at_utc DESC LIMIT ?"
        params.append(limit)
        with self.connect() as conn:
            rows = conn.execute(sql, params).fetchall()
        return [dict(r) for r in rows]

    def list_macro(self, limit: int = 100) -> list[dict[str, Any]]:
        with self.connect() as conn:
            rows = conn.execute(
                "SELECT * FROM macro_events ORDER BY COALESCE(event_time_utc, release_time_utc) DESC LIMIT ?",
                (limit,),
            ).fetchall()
        return [dict(r) for r in rows]
