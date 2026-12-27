"""Minimal non-sensitive cloud delivery marker for public GitHub Actions.

The marker lives on a dedicated state branch (default ``daily-report-state``)
and contains ONLY date -> delivery status, e.g.::

    {"reports": {"2026-12-22": "sent"}, "alerts": {"2026-12-22": "sent"}}

No email address, recipient hash, report content, market history, database or
private data is ever written to this branch.  The built-in ``GITHUB_TOKEN``
with ``contents: write`` is sufficient; no extra private repo/PAT is required.

All writes are read-modify-write with optimistic concurrency (contents API
sha).  Pre-send status transitions use ``sending`` so a crash or a lost SMTP
response cannot cause a blind duplicate send on the next run.
"""

from __future__ import annotations

import base64
import json
import os
import urllib.parse
from typing import Any, Callable

ALLOWED_KINDS = ("reports", "alerts")
ALLOWED_STATUSES = ("sending", "sent", "failed", "unknown")
BLOCKING_PREVIOUS = ("sending", "sent", "unknown")


class CloudStateError(RuntimeError):
    """Could not read/write the minimal cloud delivery marker."""


class CloudStateConflict(CloudStateError):
    """Another run changed the marker; caller must not blindly send."""

    def __init__(self, current_status: str | None):
        super().__init__(f"state conflict (current={current_status or 'absent'})")
        self.current_status = current_status


RequestFn = Callable[[str, str, dict[str, str], dict[str, Any] | None], tuple[int, Any]]


def _default_request(
    method: str,
    url: str,
    headers: dict[str, str],
    json_body: dict[str, Any] | None,
) -> tuple[int, Any]:
    try:
        import requests  # type: ignore
    except ImportError:
        requests = None
    if requests is not None:
        resp = requests.request(method, url, headers=headers, json=json_body, timeout=20)
        try:
            data = resp.json()
        except ValueError:
            data = None
        return int(resp.status_code), data
    import urllib.error
    import urllib.request

    data_bytes = None
    req_headers = dict(headers)
    if json_body is not None:
        data_bytes = json.dumps(json_body).encode("utf-8")
        req_headers.setdefault("Content-Type", "application/json")
    req = urllib.request.Request(url, data=data_bytes, headers=req_headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=20) as resp:  # noqa: S310
            body = resp.read()
            try:
                data = json.loads(body.decode("utf-8"))
            except ValueError:
                data = None
            return int(resp.status), data
    except urllib.error.HTTPError as exc:
        try:
            data = json.loads(exc.read().decode("utf-8"))
        except Exception:  # noqa: BLE001
            data = None
        return int(exc.code), data


def _validate_state(raw: Any) -> dict[str, dict[str, str]]:
    if not isinstance(raw, dict):
        raise CloudStateError("invalid state payload")
    if set(raw) != set(ALLOWED_KINDS):
        raise CloudStateError("state payload missing or unexpected fields")
    out: dict[str, dict[str, str]] = {"reports": {}, "alerts": {}}
    for kind in ALLOWED_KINDS:
        mapping = raw.get(kind)
        if not isinstance(mapping, dict):
            raise CloudStateError("invalid state mapping")
        for day, status in mapping.items():
            if not isinstance(day, str) or not isinstance(status, str):
                raise CloudStateError("invalid state entry")
            if status not in ALLOWED_STATUSES:
                raise CloudStateError("invalid state status")
            out[kind][day] = status
    return out


class CloudStateStore:
    def __init__(
        self,
        repository: str,
        token: str,
        *,
        branch: str = "daily-report-state",
        path: str = "state.json",
        api_base: str = "https://api.github.com",
        request_fn: RequestFn | None = None,
    ):
        if not repository or not token:
            raise CloudStateError("missing repository/token")
        self.repository = repository
        self._token = token
        self.branch = branch or "daily-report-state"
        self.path = path.lstrip("/") or "state.json"
        self.api_base = api_base.rstrip("/")
        self._request = request_fn or _default_request

    def __repr__(self) -> str:
        return (
            f"CloudStateStore(repository={self.repository!r}, branch={self.branch!r}, "
            f"path={self.path!r}, token='***')"
        )

    def _headers(self) -> dict[str, str]:
        return {
            "Authorization": f"Bearer {self._token}",
            "Accept": "application/vnd.github+json",
            "X-GitHub-Api-Version": "2022-11-28",
        }

    def _contents_url(self) -> str:
        path = urllib.parse.quote(self.path, safe="/")
        return f"{self.api_base}/repos/{self.repository}/contents/{path}"

    def _branch_exists(self) -> bool:
        branch = urllib.parse.quote(self.branch, safe="/")
        url = f"{self.api_base}/repos/{self.repository}/git/ref/heads/{branch}"
        try:
            status, _ = self._request("GET", url, self._headers(), None)
        except Exception as exc:  # noqa: BLE001
            raise CloudStateError(f"branch check failed: {type(exc).__name__}") from exc
        if status == 200:
            return True
        if status == 404:
            return False
        raise CloudStateError(f"branch check HTTP {status}")

    def _read_raw(self) -> tuple[dict[str, dict[str, str]], str | None]:
        url = self._contents_url() + "?" + urllib.parse.urlencode({"ref": self.branch})
        try:
            status, data = self._request("GET", url, self._headers(), None)
        except Exception as exc:  # noqa: BLE001
            raise CloudStateError(f"state read failed: {type(exc).__name__}") from exc
        if status == 404:
            # Only a genuinely missing branch may be initialized.  If the
            # branch exists but state.json is missing, fail closed.
            if self._branch_exists():
                raise CloudStateError("state file missing on existing branch")
            return {"reports": {}, "alerts": {}}, None
        if status != 200 or not isinstance(data, dict):
            raise CloudStateError(f"state read HTTP {status}")
        sha = data.get("sha")
        if not isinstance(sha, str) or not sha.strip():
            raise CloudStateError("state sha missing")
        raw_content = data.get("content")
        if not isinstance(raw_content, str) or not raw_content.strip():
            raise CloudStateError("state content empty")
        try:
            content = base64.b64decode(raw_content).decode("utf-8")
        except Exception as exc:  # noqa: BLE001
            raise CloudStateError("state decode failed") from exc
        if not content.strip():
            raise CloudStateError("state content empty")
        try:
            parsed = json.loads(content)
        except Exception as exc:  # noqa: BLE001
            raise CloudStateError("state JSON invalid") from exc
        if parsed is None:
            raise CloudStateError("state content null")
        return _validate_state(parsed), sha.strip()

    def get_status(self, kind: str, report_date: str) -> str | None:
        if kind not in ALLOWED_KINDS:
            raise CloudStateError("invalid kind")
        state, _ = self._read_raw()
        return state[kind].get(report_date)

    def _encode_state(self, state: dict[str, dict[str, str]]) -> str:
        canonical = json.dumps(
            _validate_state(state),
            ensure_ascii=False,
            sort_keys=True,
            separators=(",", ":"),
        )
        return base64.b64encode(canonical.encode("utf-8")).decode("ascii")

    def _write(self, state: dict[str, dict[str, str]], sha: str | None) -> str:
        """Return 'ok' or 'conflict'; raise CloudStateError on other failure."""
        content = self._encode_state(state)
        body: dict[str, Any] = {
            "message": "chore(daily-report): update minimal delivery marker",
            "content": content,
            "branch": self.branch,
        }
        if sha:
            body["sha"] = sha
        try:
            status, _ = self._request("PUT", self._contents_url(), self._headers(), body)
        except Exception as exc:  # noqa: BLE001
            raise CloudStateError(f"state write failed: {type(exc).__name__}") from exc
        if status in (200, 201):
            return "ok"
        if status in (404, 409, 422):
            if sha:
                return "conflict"
            # With no sha, only initialize an orphan branch when the branch
            # truly does not exist.  An existing branch with a missing file
            # must fail closed (retry read will raise).
            if self._branch_exists():
                return "conflict"
            if status == 404 or status in (409, 422):
                return self._create_orphan_branch(content)
        raise CloudStateError(f"state write HTTP {status}")

    def _create_orphan_branch(self, content: str) -> str:
        base = f"{self.api_base}/repos/{self.repository}"
        headers = self._headers()
        try:
            s1, d1 = self._request(
                "POST", f"{base}/git/blobs", headers,
                {"content": content, "encoding": "base64"},
            )
            if s1 not in (200, 201) or not isinstance(d1, dict) or not d1.get("sha"):
                return "conflict" if s1 in (409, 422) else self._fail(f"blob HTTP {s1}")
            s2, d2 = self._request(
                "POST", f"{base}/git/trees", headers,
                {"tree": [{"path": self.path, "mode": "100644", "type": "blob", "sha": d1["sha"]}]},
            )
            if s2 not in (200, 201) or not isinstance(d2, dict) or not d2.get("sha"):
                return "conflict" if s2 in (409, 422) else self._fail(f"tree HTTP {s2}")
            s3, d3 = self._request(
                "POST", f"{base}/git/commits", headers,
                {
                    "message": "chore(daily-report): initialize minimal delivery marker",
                    "tree": d2["sha"],
                    "parents": [],
                },
            )
            if s3 not in (200, 201) or not isinstance(d3, dict) or not d3.get("sha"):
                return "conflict" if s3 in (409, 422) else self._fail(f"commit HTTP {s3}")
            s4, _ = self._request(
                "POST", f"{base}/git/refs", headers,
                {"ref": f"refs/heads/{self.branch}", "sha": d3["sha"]},
            )
            if s4 in (200, 201):
                return "ok"
            if s4 in (409, 422):
                return "conflict"
            return self._fail(f"ref HTTP {s4}")
        except CloudStateError:
            raise
        except Exception as exc:  # noqa: BLE001
            raise CloudStateError(f"state branch create failed: {type(exc).__name__}") from exc

    @staticmethod
    def _fail(message: str) -> str:
        raise CloudStateError(message)

    def update_status(
        self,
        kind: str,
        report_date: str,
        new_status: str,
        *,
        allowed_previous: set[str | None] | None = None,
        require_absent_or_retryable: bool = False,
        max_attempts: int = 4,
    ) -> str | None:
        """Atomically read-check-write status with optimistic conflict retries.

        Returns the previous status.  Raises ``CloudStateConflict`` when the
        current status is not allowed (e.g. already sent/sending/unknown).
        """
        if kind not in ALLOWED_KINDS:
            raise CloudStateError("invalid kind")
        if new_status not in ALLOWED_STATUSES:
            raise CloudStateError("invalid status")
        for _ in range(max_attempts):
            state, sha = self._read_raw()
            current = state[kind].get(report_date)
            if require_absent_or_retryable and current in BLOCKING_PREVIOUS:
                raise CloudStateConflict(current)
            if allowed_previous is not None and current not in allowed_previous:
                raise CloudStateConflict(current)
            state[kind][report_date] = new_status
            result = self._write(state, sha)
            if result == "ok":
                return current
            if result == "conflict":
                continue
        raise CloudStateError("state conflict retry exhausted")


def build_cloud_state_store(settings: Any) -> CloudStateStore | None:
    """Build cloud marker store only when persistence=github_branch."""
    if getattr(settings, "persistence", "local") != "github_branch":
        return None
    repo = os.environ.get("GITHUB_REPOSITORY")
    token = os.environ.get("GITHUB_TOKEN")
    if not repo or not token:
        return None
    return CloudStateStore(
        repo,
        token,
        branch=getattr(settings, "state_branch", "daily-report-state"),
        path=getattr(settings, "state_path", "state.json"),
    )
