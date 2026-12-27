"""Optional vendor-neutral raw snapshot archive (local filesystem or private S3-compatible).

Disabled by default.  Configuration is environment-only so no required
Secrets/workflow changes are needed.  Local filesystem is preferred; S3 is
enabled only with an explicit switch and lazily imports boto3 (tests inject a
fake client and never touch a real object service).
"""

from __future__ import annotations

import gzip
import hashlib
import io
import json
import logging
import math
import os
import re
import tempfile
import uuid
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import Any, Mapping
from urllib.parse import urlsplit

from daily_report.calendar import previous_trading_day, schedule_times_utc, to_beijing
from daily_report.instruments import INSTRUMENTS
from daily_report.models import AssetClass, DataStatus, PriceType

logger = logging.getLogger("daily_report")

SCHEMA = "daily_report.raw_snapshot.v1"
_DATE_FILE_RE = re.compile(r"^(\d{4}-\d{2}-\d{2})\.json\.gz$")
_EMAIL_RE = re.compile(r"([A-Za-z0-9._%+-])[A-Za-z0-9._%+-]*@([A-Za-z0-9.-]+\.[A-Za-z]{2,})")
_SENSITIVE_KEY_TOKENS = (
    "mail", "email", "password", "passwd", "secret", "token", "auth",
    "cookie", "credential", "recipient", "smtp", "html", "body",
    "summary", "title", "news", "article", "headline", "url", "uri",
    "message", "content", "raw",
)
_SAFE_QUOTE_META_KEYS = {
    "previous_quote_time_utc", "previous_captured_at_utc", "baseline_time_utc",
    "previous_quote_date_beijing", "baseline_date", "snapshot_basis",
    "quote_time_utc", "observed_at_utc", "available_at_utc", "target_snapshot_utc",
    "target_time_utc", "completed_at_utc", "captured_at_inferred",
    "excluded_reason", "late_arrival", "request_late", "data_interval_seconds",
    "snapshot_integrity",
}


class ArchiveError(RuntimeError):
    pass


SNAPSHOT_WINDOW_BEFORE = timedelta(minutes=45)
SNAPSHOT_WINDOW_AFTER = timedelta(seconds=60)
S3_LIST_MAX_PAGES = 50
SAFE_S3_ERROR_CODES = frozenset({
    "AccessDenied", "AuthorizationHeaderMalformed", "BadDigest", "BucketAlreadyExists",
    "ConditionalRequestConflict", "EntityTooLarge", "Forbidden", "InternalError",
    "InvalidAccessKeyId", "InvalidArgument", "InvalidRequest", "MethodNotAllowed",
    "NoSuchBucket", "NoSuchKey", "NotFound", "NotImplemented", "OperationAborted",
    "PreconditionFailed", "QuotaExceeded", "RequestTimeout", "RequestTimeTooSkewed",
    "ServiceUnavailable", "SignatureDoesNotMatch", "SlowDown", "Throttling",
    "TooManyRequests", "Unauthorized", "412", "404",
})


def _in_snapshot_window(ts: datetime, target: datetime) -> bool:
    """Registry real window: target 07:30 Beijing -45min .. +60s."""
    return target - SNAPSHOT_WINDOW_BEFORE <= ts <= target + SNAPSHOT_WINDOW_AFTER


class ArchiveIntegrityError(ArchiveError):
    pass


@dataclass(frozen=True)
class ArchiveConfig:
    backend: str = "disabled"  # disabled | local | s3
    local_dir: Path | None = None
    s3_bucket: str | None = None
    s3_prefix: str = "raw-snapshots"
    s3_endpoint_url: str | None = None
    s3_region: str | None = "auto"
    s3_path_style: bool = True
    s3_enabled: bool = False
    restore_limit: int = 15


@dataclass
class ArchiveResult:
    status: str  # ok | exists | disabled | error
    backend: str = "disabled"
    key: str | None = None
    sha256: str | None = None
    verified: bool = False
    error: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "status": self.status,
            "backend": self.backend,
            "key": self.key,
            "sha256": self.sha256,
            "verified": self.verified,
            "error": self.error,
        }


def _truthy(value: str | None) -> bool:
    return (value or "").strip().lower() in ("1", "true", "yes", "on")


def validate_s3_endpoint(endpoint_url: str | None) -> str | None:
    """Return a sanitized error code for unsafe/non-HTTPS endpoints, else None."""
    if endpoint_url is None:
        return None
    raw = str(endpoint_url).strip()
    if not raw:
        return None
    try:
        parsed = urlsplit(raw)
    except ValueError:
        return "endpoint_invalid"
    if parsed.scheme.lower() != "https":
        return "endpoint_not_https"
    if parsed.username is not None or parsed.password is not None or "@" in parsed.netloc:
        return "endpoint_credentials"
    if "?" in raw or parsed.query:
        return "endpoint_query"
    if "#" in raw or parsed.fragment:
        return "endpoint_fragment"
    if not parsed.hostname:
        return "endpoint_invalid"
    return None


def resolve_archive_config(
    env: Mapping[str, str] | None = None,
    *,
    allow_s3: bool = True,
) -> ArchiveConfig:
    env = os.environ if env is None else env
    backend_raw = (env.get("DAILY_REPORT_ARCHIVE_BACKEND") or "").strip().lower()
    local_raw = (env.get("DAILY_REPORT_ARCHIVE_DIR") or "").strip()
    s3_switch = _truthy(env.get("DAILY_REPORT_ARCHIVE_S3_ENABLED"))
    bucket = (env.get("DAILY_REPORT_ARCHIVE_S3_BUCKET") or "").strip() or None
    prefix = (env.get("DAILY_REPORT_ARCHIVE_S3_PREFIX") or "raw-snapshots").strip().strip("/")
    endpoint = (env.get("DAILY_REPORT_ARCHIVE_S3_ENDPOINT_URL") or "").strip() or None
    region = (env.get("DAILY_REPORT_ARCHIVE_S3_REGION") or "").strip() or "auto"
    path_style_raw = env.get("DAILY_REPORT_ARCHIVE_S3_PATH_STYLE")
    path_style = True if path_style_raw in (None, "") else _truthy(path_style_raw)
    limit_raw = (env.get("DAILY_REPORT_ARCHIVE_RESTORE_DAYS") or "").strip()
    endpoint_error = validate_s3_endpoint(endpoint)
    if (
        endpoint_error
        and s3_switch
        and allow_s3
        and backend_raw not in ("local", "fs", "filesystem", "disabled", "off", "none", "0")
    ):
        # Sanitized warning only; never echo the endpoint URL or credentials.
        logger.warning(
            "原始快照归档 S3 endpoint 配置不安全(%s)，已禁用 S3 归档",
            endpoint_error,
        )

    def _limit(default: int, cap: int) -> int:
        try:
            n = int(limit_raw) if limit_raw else default
        except ValueError:
            n = default
        return max(1, min(cap, n))

    if backend_raw in ("disabled", "off", "none", "0"):
        return ArchiveConfig(backend="disabled")
    if backend_raw in ("local", "fs", "filesystem"):
        if not local_raw:
            return ArchiveConfig(backend="disabled")
        return ArchiveConfig(
            backend="local",
            local_dir=Path(local_raw).expanduser().resolve(),
            restore_limit=_limit(400, 500),
        )
    if backend_raw in ("s3", "s3_compatible", "s3-compatible"):
        if not (allow_s3 and s3_switch and bucket) or endpoint_error:
            return ArchiveConfig(backend="disabled")
        return ArchiveConfig(
            backend="s3", s3_bucket=bucket, s3_prefix=prefix,
            s3_endpoint_url=endpoint, s3_region=region, s3_path_style=path_style,
            s3_enabled=True, restore_limit=_limit(15, 500),
        )
    # Prefer local filesystem when configured; else explicit S3 switch only.
    if local_raw:
        return ArchiveConfig(
            backend="local",
            local_dir=Path(local_raw).expanduser().resolve(),
            restore_limit=_limit(400, 500),
        )
    if allow_s3 and s3_switch and bucket and not endpoint_error:
        return ArchiveConfig(
            backend="s3", s3_bucket=bucket, s3_prefix=prefix,
            s3_endpoint_url=endpoint, s3_region=region, s3_path_style=path_style,
            s3_enabled=True, restore_limit=_limit(15, 500),
        )
    return ArchiveConfig(backend="disabled")


def create_s3_client(config: ArchiveConfig, *, client: Any = None) -> Any:
    """Create/cached S3 SDK client with bounded timeouts, retries and HTTPS-only."""
    if client is not None:
        return client
    if config.backend != "s3" or not config.s3_enabled:
        raise ArchiveError("s3_not_enabled")
    endpoint_error = validate_s3_endpoint(config.s3_endpoint_url)
    if endpoint_error:
        raise ArchiveError(endpoint_error)
    try:
        import boto3  # type: ignore
        from botocore.config import Config as BotoConfig  # type: ignore
    except ImportError as exc:
        raise ArchiveError("boto3_missing") from exc
    kwargs: dict[str, Any] = {}
    endpoint = (config.s3_endpoint_url or "").strip() or None
    if endpoint:
        kwargs["endpoint_url"] = endpoint
    region = (config.s3_region or "").strip()
    # Standard AWS default endpoint: let SDK resolve region/endpoint when "auto".
    if region and not (endpoint is None and region.lower() == "auto"):
        kwargs["region_name"] = region
    config_kwargs: dict[str, Any] = {
        "connect_timeout": 5,
        "read_timeout": 15,
        "retries": {"max_attempts": 2, "mode": "standard"},
        "max_pool_connections": 10,
    }
    if config.s3_path_style:
        config_kwargs["s3"] = {"addressing_style": "path"}
    kwargs["config"] = BotoConfig(**config_kwargs)
    try:
        return boto3.client("s3", **kwargs)
    except Exception as exc:  # noqa: BLE001
        raise ArchiveError("s3_client_init_failed") from exc


def _finite(value: Any) -> bool:
    if value is None or isinstance(value, bool):
        return False
    try:
        return math.isfinite(float(value))
    except (TypeError, ValueError):
        return False


def _is_yield(price_type: Any) -> bool:
    return str(price_type) in (
        PriceType.YIELD_PCT.value, PriceType.MONEY_MARKET.value, PriceType.IRS.value,
        PriceType.OIS.value, PriceType.POLICY_RATE.value,
    )


def _valid_price(value: Any, price_type: Any = None) -> bool:
    if not _finite(value):
        return False
    f = float(value)
    if _is_yield(price_type):
        return True
    return f > 0


def _parse_dt(value: Any) -> datetime | None:
    if not value:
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


def _parse_date(value: Any) -> date | None:
    if not value:
        return None
    try:
        return date.fromisoformat(str(value)[:10])
    except ValueError:
        return None


def _iso(value: Any) -> str | None:
    if value is None:
        return None
    if isinstance(value, datetime):
        dt = value if value.tzinfo is not None else value.replace(tzinfo=UTC)
        return dt.astimezone(UTC).isoformat()
    if isinstance(value, date):
        return value.isoformat()
    return str(value)


def _safe_str(value: Any, limit: int = 120) -> str:
    text = "" if value is None else str(value)
    text = re.sub(r"(?is)<(script|style)\b[^>]*>.*?</\1\s*>", " ", text)
    text = re.sub(r"<[^>]*>", " ", text)
    text = _EMAIL_RE.sub("[redacted]", text)
    text = re.sub(r"[\x00-\x1f\x7f]+", " ", text)
    return text.strip()[:limit]


def _sensitive_key(key: Any) -> bool:
    lower = str(key).lower()
    return any(tok in lower for tok in _SENSITIVE_KEY_TOKENS)


def _sanitize(value: Any, depth: int = 0) -> Any:
    if depth > 8:
        return None
    if value is None or isinstance(value, (bool, int)):
        return value
    if isinstance(value, float):
        return value if math.isfinite(value) else None
    if isinstance(value, str):
        return _safe_str(value, 160)
    if isinstance(value, (datetime, date)):
        return _iso(value)
    if isinstance(value, dict):
        out: dict[str, Any] = {}
        for k, v in value.items():
            if _sensitive_key(k):
                continue
            cleaned = _sanitize(v, depth + 1)
            if cleaned is not None:
                out[str(k)] = cleaned
        return out
    if isinstance(value, (list, tuple)):
        cleaned_list = []
        for item in list(value)[:600]:
            cleaned = _sanitize(item, depth + 1)
            if cleaned is not None:
                cleaned_list.append(cleaned)
        return cleaned_list
    return _safe_str(value, 80)


def _safe_quote_meta(meta: Any) -> dict[str, Any]:
    if not isinstance(meta, dict):
        return {}
    out: dict[str, Any] = {}
    for key in _SAFE_QUOTE_META_KEYS:
        if key not in meta:
            continue
        val = meta.get(key)
        if isinstance(val, (bool, int)) or (isinstance(val, float) and math.isfinite(val)):
            out[key] = val
        elif isinstance(val, str):
            out[key] = _safe_str(val, 80)
    return out


def build_raw_snapshot(
    bundle: Any,
    report_date: date,
    *,
    planned_snapshot_time: datetime,
    actual_collection_time: datetime,
    is_late_catchup: bool,
) -> dict[str, Any]:
    """Build minimal audited raw snapshot from a completed CollectionBundle."""
    observations: dict[str, Any] = {}
    for inst_id, obs in (getattr(bundle, "observations", {}) or {}).items():
        status = str(getattr(obs, "status", ""))
        value = getattr(obs, "value", None)
        d = getattr(obs, "local_trade_date", None) or getattr(obs, "trade_date", None)
        if status != DataStatus.OK.value or d is None or not _finite(value):
            continue
        price_type = str(getattr(obs, "price_type", ""))
        if not _valid_price(value, price_type):
            continue
        observations[str(inst_id)] = {
            "instrument_id": str(inst_id),
            "trade_date": d.isoformat(),
            "value": float(value),
            "source": _safe_str(getattr(obs, "source", ""), 80),
            "price_type": _safe_str(price_type, 40),
            "unit": _safe_str(getattr(obs, "unit", ""), 40),
            "status": DataStatus.OK.value,
            "timezone": _safe_str(getattr(obs, "timezone", ""), 40),
            "observation_time_utc": _iso(getattr(obs, "observation_time_utc", None)),
            "fetched_at_utc": _iso(getattr(obs, "fetched_at_utc", None)),
        }

    quotes: dict[str, Any] = {}
    for inst_id, quote in (getattr(bundle, "quotes", {}) or {}).items():
        if str(getattr(quote, "status", "")) != DataStatus.OK.value:
            continue
        price = getattr(quote, "price", None)
        captured = _parse_dt(getattr(quote, "captured_at_utc", None))
        if captured is None or not _valid_price(price, getattr(quote, "price_type", None)):
            continue
        prev = getattr(quote, "previous_price", None)
        prev_val = float(prev) if _finite(prev) and float(prev) > 0 else None
        chg = getattr(quote, "change_24h_pct", None)
        chg_val = float(chg) if _finite(chg) else None
        quotes[str(inst_id)] = {
            "instrument_id": str(inst_id),
            "captured_at_utc": captured.isoformat(),
            "price": float(price),
            "previous_price": prev_val,
            "change_24h_pct": chg_val,
            "source": _safe_str(getattr(quote, "source", ""), 80),
            "status": DataStatus.OK.value,
            "price_type": _safe_str(getattr(quote, "price_type", ""), 40),
            "meta": _safe_quote_meta(getattr(quote, "meta", {}) or {}),
        }

    raw = {
        "schema": SCHEMA,
        "report_date": report_date.isoformat(),
        "planned_snapshot_time_utc": _iso(planned_snapshot_time),
        "actual_collection_time_utc": _iso(actual_collection_time),
        "is_late_catchup": bool(is_late_catchup),
        "observations": observations,
        "quotes": quotes,
        "futures": _sanitize(getattr(bundle, "futures", {}) or {}),
        "cftc": _sanitize(getattr(bundle, "cftc", []) or []),
        "source_status": _sanitize(
            {
                k: {
                    "status": v.get("status"),
                    "source": v.get("source"),
                }
                for k, v in (getattr(bundle, "source_status", {}) or {}).items()
                if isinstance(v, dict)
            }
            if isinstance(getattr(bundle, "source_status", None), dict)
            else {}
        ),
    }
    return raw


def _canonical(data: dict[str, Any]) -> str:
    return json.dumps(data, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False)


def _pack(report_date: date, data: dict[str, Any]) -> bytes:
    body = dict(data)
    body.pop("integrity", None)
    digest = hashlib.sha256(_canonical(body).encode("utf-8")).hexdigest()
    envelope = {**body, "integrity": {"algorithm": "sha256", "value": digest}}
    raw_json = _canonical(envelope).encode("utf-8")
    return gzip.compress(raw_json, compresslevel=6, mtime=0)


def _unpack(raw_bytes: bytes, expected_date: date) -> tuple[dict[str, Any], str]:
    try:
        decompressed = gzip.decompress(raw_bytes)
    except Exception as exc:  # noqa: BLE001
        raise ArchiveIntegrityError("gzip decode failed") from exc
    try:
        envelope = json.loads(decompressed.decode("utf-8"))
    except Exception as exc:  # noqa: BLE001
        raise ArchiveIntegrityError("json decode failed") from exc
    if not isinstance(envelope, dict) or envelope.get("schema") != SCHEMA:
        raise ArchiveIntegrityError("schema invalid")
    if envelope.get("report_date") != expected_date.isoformat():
        raise ArchiveIntegrityError("report_date mismatch")
    integrity = envelope.get("integrity")
    if not isinstance(integrity, dict) or integrity.get("algorithm") != "sha256":
        raise ArchiveIntegrityError("integrity missing")
    body = dict(envelope)
    body.pop("integrity", None)
    digest = hashlib.sha256(_canonical(body).encode("utf-8")).hexdigest()
    if integrity.get("value") != digest:
        raise ArchiveIntegrityError("integrity mismatch")
    return body, digest


def _s3_error_code(exc: BaseException) -> str:
    """Return only a known-safe error code, bounded HTTP status or local type.

    Never echo arbitrary remote-provided Error.Code values (they could carry
    sensitive text); unknown codes collapse to HTTP<status> or the local
    exception class name.
    """
    response = getattr(exc, "response", None)
    if isinstance(response, dict):
        error = response.get("Error")
        code = error.get("Code") if isinstance(error, dict) else None
        if isinstance(code, str) and code in SAFE_S3_ERROR_CODES:
            return code
        metadata = response.get("ResponseMetadata")
        status = metadata.get("HTTPStatusCode") if isinstance(metadata, dict) else None
        if isinstance(status, int) and not isinstance(status, bool) and 100 <= status <= 599:
            return f"HTTP{status}"
    name = "".join(ch for ch in type(exc).__name__ if ch.isalnum() or ch == "_")[:40]
    return name or "S3Error"


class RawSnapshotArchive:
    def __init__(self, config: ArchiveConfig, *, client: Any = None):
        self.config = config
        self._client = client
        self.backend = config.backend
        self.enabled = config.backend in ("local", "s3")
        default_limit = 400 if config.backend == "local" else 15
        self.restore_limit = max(1, min(500, int(config.restore_limit or default_limit)))

    def _get_client(self) -> Any:
        if self.backend == "s3":
            endpoint_error = validate_s3_endpoint(self.config.s3_endpoint_url)
            if endpoint_error:
                raise ArchiveError(endpoint_error)
        if self._client is not None:
            return self._client
        # Cache the SDK client for the lifetime of this archive instance.
        self._client = create_s3_client(self.config)
        return self._client

    def key_for(self, report_date: date) -> str:
        name = f"{report_date.isoformat()}.json.gz"
        if self.backend == "s3":
            return f"{self.config.s3_prefix}/{name}"
        return name

    def _local_path(self, report_date: date) -> Path:
        assert self.config.local_dir is not None
        return self.config.local_dir / self.key_for(report_date)

    def write_raw(self, report_date: date, data: dict[str, Any]) -> ArchiveResult:
        if not self.enabled:
            return ArchiveResult(status="disabled", backend=self.backend)
        try:
            body = _pack(report_date, data)
            digest = _unpack(body, report_date)[1]
        except Exception as exc:  # noqa: BLE001
            return ArchiveResult(status="error", backend=self.backend, error=type(exc).__name__)
        if self.backend == "local":
            return self._write_local(report_date, body, digest)
        return self._write_s3(report_date, body, digest)

    def _write_local(self, report_date: date, body: bytes, digest: str) -> ArchiveResult:
        try:
            assert self.config.local_dir is not None
            self.config.local_dir.mkdir(parents=True, exist_ok=True)
            path = self._local_path(report_date)
            if path.exists():
                return self._existing_local(report_date, digest)
            tmp = self.config.local_dir / f".{report_date.isoformat()}.{os.getpid()}.{uuid.uuid4().hex}.tmp"
            try:
                tmp.write_bytes(body)
                try:
                    os.link(tmp, path)
                except FileExistsError:
                    return self._existing_local(report_date, digest)
                except OSError:
                    try:
                        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
                    except FileExistsError:
                        return self._existing_local(report_date, digest)
                    with os.fdopen(fd, "wb") as fh:
                        fh.write(body)
            finally:
                try:
                    tmp.unlink()
                except OSError:
                    pass
            verified = self.verify(report_date)
            if not verified.verified or verified.sha256 != digest:
                return ArchiveResult(
                    status="error", backend="local", key=str(path), sha256=digest,
                    verified=False,
                    error=(
                        "readback_digest_mismatch"
                        if verified.verified
                        else "readback_verify_failed"
                    ),
                )
            return ArchiveResult(
                status="ok", backend="local", key=str(path), sha256=digest, verified=True,
            )
        except Exception as exc:  # noqa: BLE001
            return ArchiveResult(status="error", backend="local", error=type(exc).__name__)

    def _existing_local(self, report_date: date, new_digest: str) -> ArchiveResult:
        check = self.verify(report_date)
        key = str(self._local_path(report_date))
        if not check.verified:
            return ArchiveResult(
                status="error", backend="local", key=key, sha256=new_digest,
                verified=False, error="existing_invalid",
            )
        return ArchiveResult(
            status="exists", backend="local", key=key, sha256=check.sha256, verified=True,
        )

    def _write_s3(self, report_date: date, body: bytes, digest: str) -> ArchiveResult:
        key = self.key_for(report_date)
        try:
            client = self._get_client()
            try:
                # Conditional create only; never fall back to HEAD + unconditional
                # PUT (would overwrite a concurrent same-date archive).
                client.put_object(
                    Bucket=self.config.s3_bucket, Key=key, Body=body,
                    ContentType="application/gzip", IfNoneMatch="*",
                )
            except TypeError:
                return ArchiveResult(
                    status="error", backend="s3", key=key,
                    error="conditional_write_unsupported",
                )
            except Exception as exc:  # noqa: BLE001
                code = _s3_error_code(exc)
                if code in ("PreconditionFailed", "412", "ConditionalRequestConflict", "HTTP409", "HTTP412"):
                    check = self.verify(report_date)
                    if not check.verified:
                        return ArchiveResult(
                            status="error", backend="s3", key=key,
                            verified=False, error="existing_invalid",
                        )
                    return ArchiveResult(
                        status="exists", backend="s3", key=key, sha256=check.sha256,
                        verified=True,
                    )
                return ArchiveResult(
                    status="error", backend="s3", key=key, error=_safe_str(code, 60),
                )
            verified = self.verify(report_date)
            if not verified.verified or verified.sha256 != digest:
                return ArchiveResult(
                    status="error", backend="s3", key=key, sha256=digest,
                    verified=False,
                    error=(
                        "readback_digest_mismatch"
                        if verified.verified
                        else "readback_verify_failed"
                    ),
                )
            return ArchiveResult(
                status="ok", backend="s3", key=key, sha256=digest, verified=True,
            )
        except Exception as exc:  # noqa: BLE001
            err = _s3_error_code(exc) if not isinstance(exc, ArchiveError) else str(exc)
            return ArchiveResult(status="error", backend="s3", key=key, error=_safe_str(err, 60))

    def _read_s3(self, report_date: date) -> tuple[dict[str, Any], str] | None:
        key = self.key_for(report_date)
        client = self._get_client()
        try:
            resp = client.get_object(Bucket=self.config.s3_bucket, Key=key)
        except Exception as exc:  # noqa: BLE001
            if _s3_error_code(exc) in ("NoSuchKey", "404", "NotFound", "HTTP404"):
                return None
            raise ArchiveError(f"s3_read:{_s3_error_code(exc)}") from exc
        body = resp.get("Body")
        raw = body.read() if hasattr(body, "read") else body
        if not isinstance(raw, (bytes, bytearray)):
            raise ArchiveError("s3_body_invalid")
        return _unpack(bytes(raw), report_date)

    def _read_local(self, report_date: date) -> tuple[dict[str, Any], str] | None:
        path = self._local_path(report_date)
        if not path.is_file():
            return None
        return _unpack(path.read_bytes(), report_date)

    def _read_with_digest(self, report_date: date) -> tuple[dict[str, Any], str] | None:
        if not self.enabled:
            return None
        if self.backend == "local":
            return self._read_local(report_date)
        return self._read_s3(report_date)

    def read_raw(self, report_date: date) -> dict[str, Any] | None:
        result = self._read_with_digest(report_date)
        return result[0] if result is not None else None

    def verify(self, report_date: date) -> ArchiveResult:
        if not self.enabled:
            return ArchiveResult(status="disabled", backend=self.backend)
        try:
            result = self._read_with_digest(report_date)
            if result is None:
                return ArchiveResult(status="error", backend=self.backend, error="missing")
            _data, digest = result
            return ArchiveResult(status="ok", backend=self.backend, sha256=digest, verified=True)
        except Exception as exc:  # noqa: BLE001
            return ArchiveResult(
                status="error", backend=self.backend, error=_safe_error(exc),
            )

    def _list_local_before(self, report_date: date) -> list[tuple[date, Path]]:
        assert self.config.local_dir is not None
        d = self.config.local_dir
        if not d.is_dir():
            return []
        out: list[tuple[date, Path]] = []
        for path in d.iterdir():
            m = _DATE_FILE_RE.match(path.name)
            if not m or not path.is_file():
                continue
            day = _parse_date(m.group(1))
            if day is not None and day < report_date:
                out.append((day, path))
        out.sort(key=lambda x: x[0], reverse=True)
        return out[: self.restore_limit]

    def _list_s3_before(self, report_date: date) -> list[tuple[date, date]]:
        client = self._get_client()
        prefix_raw = (self.config.s3_prefix or "").strip("/")
        prefix = f"{prefix_raw}/" if prefix_raw else ""
        found: dict[date, date] = {}
        token: str | None = None
        requested_tokens: set[str] = set()
        for _page in range(S3_LIST_MAX_PAGES):
            kwargs: dict[str, Any] = {
                "Bucket": self.config.s3_bucket,
                "Prefix": prefix,
                "MaxKeys": 1000,
            }
            if token is not None:
                kwargs["ContinuationToken"] = token
            try:
                resp = client.list_objects_v2(**kwargs)
            except Exception as exc:  # noqa: BLE001
                raise ArchiveError(f"s3_list:{_s3_error_code(exc)}") from exc
            if not isinstance(resp, dict):
                raise ArchiveError("s3_list_invalid_response")
            saw_not_before = False
            contents = resp.get("Contents") or []
            if not isinstance(contents, list):
                raise ArchiveError("s3_list_invalid_contents")
            for item in contents:
                if not isinstance(item, dict):
                    continue
                key = item.get("Key")
                if not isinstance(key, str) or not key.startswith(prefix):
                    continue
                rel = key[len(prefix):]
                if "/" in rel:
                    continue
                m = _DATE_FILE_RE.fullmatch(rel)
                if not m:
                    continue
                day = _parse_date(m.group(1))
                if day is None:
                    continue
                if day >= report_date:
                    saw_not_before = True
                    continue
                found.setdefault(day, day)
            if saw_not_before:
                break
            if not bool(resp.get("IsTruncated")):
                break
            next_token = resp.get("NextContinuationToken")
            if not isinstance(next_token, str) or not next_token.strip():
                raise ArchiveError("s3_list_token_missing")
            if next_token in requested_tokens or next_token == token:
                raise ArchiveError("s3_list_token_repeat")
            requested_tokens.add(next_token)
            token = next_token
        else:
            raise ArchiveError("s3_list_page_limit")
        out = sorted(found.items(), key=lambda x: x[0], reverse=True)
        return out[: self.restore_limit]

    def restore_histories(self, report_date: date) -> dict[str, list[tuple[date, float]]]:
        """Restore validated same-basis qualified history strictly before report_date."""
        if not self.enabled:
            return {}
        try:
            refs = (
                self._list_local_before(report_date)
                if self.backend == "local"
                else self._list_s3_before(report_date)
            )
        except Exception as exc:  # noqa: BLE001
            logger.warning("原始快照归档列表失败(不影响日报): %s", _safe_error(exc))
            return {}
        by_inst: dict[str, dict[date, float]] = {}
        for archive_day, ref in sorted(refs, key=lambda x: x[0]):
            try:
                if self.backend == "local":
                    data, _digest = _unpack(Path(ref).read_bytes(), archive_day)  # type: ignore[arg-type]
                else:
                    got = self._read_s3(archive_day)
                    if got is None:
                        continue
                    data, _digest = got
            except Exception as exc:  # noqa: BLE001
                logger.warning("原始快照归档读取校验失败(跳过): date=%s err=%s", archive_day, _safe_error(exc))
                continue
            self._extract_points(data, archive_day, report_date, by_inst)
        return {k: sorted(v.items()) for k, v in by_inst.items() if v}

    def _extract_points(
        self,
        data: dict[str, Any],
        archive_day: date,
        cutoff_report_date: date,
        by_inst: dict[str, dict[date, float]],
    ) -> None:
        if archive_day >= cutoff_report_date:
            return
        if bool(data.get("is_late_catchup")):
            return  # not same-basis 07:30 history
        if data.get("report_date") != archive_day.isoformat():
            return

        def add(inst_id: str, day: date, value: float) -> bool:
            if day >= cutoff_report_date or not math.isfinite(value):
                return False
            inst = INSTRUMENTS.get(inst_id)
            if inst is None or inst.computed:
                return False
            if value <= 0 and not _is_yield(inst.price_type):
                return False
            bucket = by_inst.setdefault(inst_id, {})
            old = bucket.get(day)
            if old is not None:
                if abs(old - value) > max(1e-9, abs(old) * 1e-9):
                    logger.warning("归档历史日期数值冲突(跳过): id=%s date=%s", inst_id, day)
                    return False
                return True
            bucket[day] = float(value)
            return True

        for inst_id, raw in (data.get("observations") or {}).items():
            if not isinstance(raw, dict):
                continue
            inst = INSTRUMENTS.get(str(inst_id))
            if inst is None or inst.computed or self._is_snapshot_inst(inst):
                continue
            if raw.get("status") != DataStatus.OK.value:
                continue
            if str(raw.get("price_type")) != str(inst.price_type) or str(raw.get("unit")) != str(inst.unit):
                continue
            value = raw.get("value")
            day = _parse_date(raw.get("trade_date"))
            if day is None or not _valid_price(value, inst.price_type):
                continue
            if day >= archive_day:
                continue
            add(str(inst_id), day, float(value))

        for inst_id, raw in (data.get("quotes") or {}).items():
            if not isinstance(raw, dict):
                continue
            inst = INSTRUMENTS.get(str(inst_id))
            if inst is None or inst.computed or not self._is_snapshot_inst(inst):
                continue
            if raw.get("status") != DataStatus.OK.value:
                continue
            if str(raw.get("price_type")) != str(inst.price_type):
                continue
            price = raw.get("price")
            if not _valid_price(price, inst.price_type):
                continue
            captured = _parse_dt(raw.get("captured_at_utc"))
            if captured is None:
                continue
            meta = raw.get("meta") if isinstance(raw.get("meta"), dict) else {}
            if meta.get("captured_at_inferred"):
                continue  # inferred timestamps are forbidden
            captured_bj = to_beijing(captured)
            snapshot_day = captured_bj.date()
            if snapshot_day != archive_day:
                continue
            target_snapshot = schedule_times_utc(archive_day)["snapshot"]
            if not _in_snapshot_window(captured, target_snapshot):
                continue
            add(str(inst_id), snapshot_day, float(price))

            prev_price = raw.get("previous_price")
            prev_time = _parse_dt(
                meta.get("previous_quote_time_utc")
                or meta.get("previous_captured_at_utc")
                or meta.get("baseline_time_utc")
            )
            if prev_time is None or not _valid_price(prev_price, inst.price_type):
                continue
            if prev_time >= captured:
                continue
            inst_is_crypto = inst.asset_class == AssetClass.CRYPTO or inst.price_type == PriceType.CRYPTO
            if inst_is_crypto:
                prev_target = target_snapshot - timedelta(hours=24)
                if not _in_snapshot_window(prev_time, prev_target):
                    continue
                if abs((captured - prev_time).total_seconds() - 86400.0) > 1.0:
                    continue
            else:
                expected_prev_day = previous_trading_day("GLOBAL", snapshot_day)
                prev_target = schedule_times_utc(expected_prev_day)["snapshot"]
                if not _in_snapshot_window(prev_time, prev_target):
                    continue
            prev_day = to_beijing(prev_time).date()
            if prev_day >= cutoff_report_date or prev_day >= snapshot_day:
                continue
            add(str(inst_id), prev_day, float(prev_price))

    @staticmethod
    def _is_snapshot_inst(inst: Any) -> bool:
        return (
            inst.asset_class in (AssetClass.FX,)
            or inst.price_type in (PriceType.FX, PriceType.SPOT, PriceType.CRYPTO)
        )


def _safe_error(exc: BaseException) -> str:
    if isinstance(exc, ArchiveError):
        return _safe_str(str(exc), 80)
    return type(exc).__name__


def build_archive_from_env(
    settings: Any = None, *, allow_s3: bool = True
) -> RawSnapshotArchive:
    """Build archive from environment; local filesystem preferred."""
    config = resolve_archive_config(os.environ, allow_s3=allow_s3)
    if settings is not None and getattr(settings, "simulated_time", False):
        if config.backend == "s3":
            config = ArchiveConfig(backend="disabled")
    return RawSnapshotArchive(config)
