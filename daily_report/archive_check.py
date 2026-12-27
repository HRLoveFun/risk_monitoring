"""Standalone offline-testable S3 archive acceptance check.

Usage (manual, no notification, never reads .env):
  DAILY_REPORT_ARCHIVE_S3_ENABLED=1 DAILY_REPORT_ARCHIVE_BACKEND=s3 \\
  DAILY_REPORT_ARCHIVE_S3_BUCKET=... DAILY_REPORT_ARCHIVE_S3_ENDPOINT_URL=https://... \\
  AWS_ACCESS_KEY_ID=... AWS_SECRET_ACCESS_KEY=... \\
  python -m daily_report.archive_check

Only environment variables are read; credentials and endpoint details are
never printed.  The check writes one tiny random object under
``<prefix>/_checks/<uuid>/probe`` using PutObject IfNoneMatch="*", verifies
list/get/digest, confirms a second conditional write with different bytes is
rejected with 412/PreconditionFailed without changing the original digest.
No delete or real report/snapshot keys are touched.
"""

from __future__ import annotations

import argparse
import hashlib
import os
import sys
import uuid
from typing import Any, Callable, Mapping

from daily_report.archive import (
    ArchiveConfig,
    ArchiveError,
    _s3_error_code,
    create_s3_client,
    validate_s3_endpoint,
)


def _truthy(value: str | None) -> bool:
    return (value or "").strip().lower() in ("1", "true", "yes", "on")


def _http_status(exc: BaseException) -> int | None:
    response = getattr(exc, "response", None)
    if isinstance(response, dict):
        status = (response.get("ResponseMetadata") or {}).get("HTTPStatusCode")
        if isinstance(status, int):
            return status
    return None


def _read_body(resp: Any) -> bytes:
    if not isinstance(resp, dict):
        raise ValueError("invalid_response")
    body = resp.get("Body")
    raw = body.read() if hasattr(body, "read") else body
    if not isinstance(raw, (bytes, bytearray)):
        raise ValueError("invalid_body")
    return bytes(raw)


def _digest(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def main(
    argv: list[str] | None = None,
    *,
    env: Mapping[str, str] | None = None,
    client: Any = None,
    out: Callable[[str], Any] | None = None,
    err: Callable[[str], Any] | None = None,
) -> int:
    parser = argparse.ArgumentParser(
        prog="python -m daily_report.archive_check",
        description="S3-compatible archive conditional-write acceptance check (env only)",
    )
    parser.parse_args(argv or [])
    env_map = env if env is not None else os.environ
    emit_out = out if out is not None else print
    emit_err = err if err is not None else (lambda msg: print(msg, file=sys.stderr))

    def ok(step: str) -> None:
        emit_out(f"[ok] {step}")

    def fail(step: str, reason: str) -> int:
        safe = "".join(ch for ch in str(reason) if ch.isalnum() or ch in "_-:.")
        emit_err(f"[fail] {step}: {safe[:80]}")
        return 1

    # 1) Explicit environment configuration (never .env / never print values).
    if not _truthy(env_map.get("DAILY_REPORT_ARCHIVE_S3_ENABLED")):
        return fail("config", "s3_not_enabled")
    if (env_map.get("DAILY_REPORT_ARCHIVE_BACKEND") or "").strip().lower() != "s3":
        return fail("config", "backend_not_s3")
    bucket = (env_map.get("DAILY_REPORT_ARCHIVE_S3_BUCKET") or "").strip()
    if not bucket:
        return fail("config", "bucket_missing")
    endpoint = (env_map.get("DAILY_REPORT_ARCHIVE_S3_ENDPOINT_URL") or "").strip()
    if not endpoint:
        return fail("config", "endpoint_missing")
    endpoint_error = validate_s3_endpoint(endpoint)
    if endpoint_error:
        return fail("config", endpoint_error)
    access_key = (env_map.get("AWS_ACCESS_KEY_ID") or "").strip()
    secret_key = (env_map.get("AWS_SECRET_ACCESS_KEY") or "").strip()
    if not access_key or not secret_key:
        return fail("config", "credentials_missing")
    prefix = (env_map.get("DAILY_REPORT_ARCHIVE_S3_PREFIX") or "raw-snapshots").strip().strip("/")
    if not prefix:
        prefix = "raw-snapshots"
    region = (env_map.get("DAILY_REPORT_ARCHIVE_S3_REGION") or "").strip() or "auto"
    path_style_raw = env_map.get("DAILY_REPORT_ARCHIVE_S3_PATH_STYLE")
    path_style = True if path_style_raw in (None, "") else _truthy(path_style_raw)
    config = ArchiveConfig(
        backend="s3",
        s3_bucket=bucket,
        s3_prefix=prefix,
        s3_endpoint_url=endpoint,
        s3_region=region,
        s3_path_style=path_style,
        s3_enabled=True,
    )
    ok("config")

    # 2) Same production client factory (bounded timeouts/retries, HTTPS only).
    if client is None:
        try:
            client = create_s3_client(config)
        except Exception as exc:  # noqa: BLE001
            return fail(
                "client",
                str(exc) if isinstance(exc, ArchiveError) else type(exc).__name__,
            )
    ok("client")

    check_id = uuid.uuid4().hex
    base_prefix = f"{prefix}/_checks/{check_id}/"
    probe_key = base_prefix + "probe"
    content1 = f"daily-report-archive-check:{check_id}:one".encode("utf-8")
    content2 = f"daily-report-archive-check:{check_id}:two".encode("utf-8")

    # 3) Conditional first write (must be supported; conflict on a fresh key fails).
    try:
        client.put_object(
            Bucket=bucket,
            Key=probe_key,
            Body=content1,
            ContentType="application/octet-stream",
            IfNoneMatch="*",
        )
    except TypeError:
        return fail("put_conditional", "conditional_write_unsupported")
    except Exception as exc:  # noqa: BLE001
        return fail("put_conditional", _s3_error_code(exc))
    ok("put_conditional")

    # 4) Read back and verify digest matches this write.
    digest1 = _digest(content1)
    try:
        got1 = _digest(_read_body(client.get_object(Bucket=bucket, Key=probe_key)))
    except Exception as exc:  # noqa: BLE001
        return fail("get_digest", _s3_error_code(exc))
    if got1 != digest1:
        return fail("get_digest", "digest_mismatch")
    ok("get_digest")

    # 5) List only this random check prefix and confirm probe is visible.
    try:
        listed = client.list_objects_v2(
            Bucket=bucket, Prefix=base_prefix, MaxKeys=1000
        )
    except Exception as exc:  # noqa: BLE001
        return fail("list", _s3_error_code(exc))
    if not isinstance(listed, dict) or not isinstance(listed.get("Contents") or [], list):
        return fail("list", "invalid_response")
    listed_keys = [
        item.get("Key")
        for item in (listed.get("Contents") or [])
        if isinstance(item, dict) and isinstance(item.get("Key"), str)
    ]
    if any(not k.startswith(base_prefix) for k in listed_keys):
        return fail("list", "foreign_key_in_list")
    if probe_key not in listed_keys:
        return fail("list", "probe_missing")
    ok("list")

    # 6) Second conditional write with different bytes on the same key must be
    # rejected with 412/PreconditionFailed (not silently overwritten).
    try:
        client.put_object(
            Bucket=bucket,
            Key=probe_key,
            Body=content2,
            ContentType="application/octet-stream",
            IfNoneMatch="*",
        )
    except TypeError:
        return fail("conditional_conflict", "conditional_write_unsupported")
    except Exception as exc:  # noqa: BLE001
        code = _s3_error_code(exc)
        status = _http_status(exc)
        if code in ("PreconditionFailed", "412") or status == 412:
            ok("conditional_conflict_412")
        else:
            return fail("conditional_conflict", f"unexpected:{code}")
    else:
        return fail("conditional_conflict", "not_enforced")

    # 7) Original digest must remain unchanged after the rejected overwrite.
    try:
        got2 = _digest(_read_body(client.get_object(Bucket=bucket, Key=probe_key)))
    except Exception as exc:  # noqa: BLE001
        return fail("reread_digest", _s3_error_code(exc))
    if got2 != digest1:
        return fail("reread_digest", "digest_changed")
    ok("reread_digest_unchanged")
    emit_out("[ok] completed")
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
