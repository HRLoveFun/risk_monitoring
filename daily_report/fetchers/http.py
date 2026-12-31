"""Minimal HTTP client with timeout, retries and no secret logging."""

from __future__ import annotations

import json
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass
from typing import Any, Callable


class _NoRedirectHandler(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):  # type: ignore[no-untyped-def]
        return None


def _has_api_key(url: str) -> bool:
    query = urllib.parse.urlsplit(url).query
    return any(
        str(key).casefold() == "api_key"
        for key, _ in urllib.parse.parse_qsl(query, keep_blank_values=True)
    )


def _public_url(url: str) -> str:
    parts = urllib.parse.urlsplit(url)
    return urllib.parse.urlunsplit((parts.scheme, parts.netloc, parts.path, "", ""))


@dataclass
class HttpResponse:
    status: int
    text: str
    url: str

    def json(self) -> Any:
        return json.loads(self.text)


class HttpClient:
    def __init__(
        self,
        *,
        timeout: float = 20.0,
        retries: int = 2,
        sleep: Callable[[float], None] = time.sleep,
        max_bytes: int = 16_000_000,
        user_agent: str = "Mozilla/5.0 (compatible; DailyReport/0.1; +local)",
    ):
        self.timeout = timeout
        self.retries = retries
        self.sleep = sleep
        self.max_bytes = max_bytes
        self.user_agent = user_agent

    def get(
        self,
        url: str,
        *,
        headers: dict[str, str] | None = None,
        params: dict[str, Any] | None = None,
    ) -> HttpResponse:
        if params:
            sep = "&" if "?" in url else "?"
            url = url + sep + urllib.parse.urlencode(params, doseq=True)
        sensitive = _has_api_key(url)
        req_headers = {"User-Agent": self.user_agent, "Accept": "*/*"}
        if headers:
            req_headers.update(headers)
        last_err: Exception | None = None
        for attempt in range(self.retries + 1):
            try:
                return self._get_once(url, req_headers, sensitive=sensitive)
            except Exception as exc:  # noqa: BLE001 - network boundary
                last_err = exc
                if attempt < self.retries:
                    self.sleep(1.0 * (attempt + 1))
        if sensitive:
            raise RuntimeError(
                f"HTTP 请求失败: {type(last_err).__name__}"
            ) from None
        raise RuntimeError(f"HTTP 请求失败 {url}: {type(last_err).__name__}") from last_err

    def post_json(
        self,
        url: str,
        payload: Any,
        *,
        headers: dict[str, str] | None = None,
        form: bool = False,
    ) -> HttpResponse:
        """Single-attempt POST expecting JSON. Avoid logging the URL or payload."""
        req_headers = {
            "User-Agent": self.user_agent,
            "Accept": "application/json",
            "Content-Type": "application/x-www-form-urlencoded" if form else "application/json",
        }
        if headers:
            req_headers.update(headers)
        req = urllib.request.Request(
            url,
            data=(urllib.parse.urlencode(payload) if form else json.dumps(payload)).encode("utf-8"),
            headers=req_headers,
            method="POST",
        )
        try:
            with urllib.request.urlopen(req, timeout=self.timeout) as resp:  # noqa: S310
                raw = resp.read(self.max_bytes)
                return HttpResponse(
                    status=int(getattr(resp, "status", 200)),
                    text=raw.decode("utf-8", errors="replace"),
                    url=_public_url(url),
                )
        except urllib.error.HTTPError as exc:
            raw = exc.read(self.max_bytes)
            return HttpResponse(
                status=int(exc.code),
                text=raw.decode("utf-8", errors="replace"),
                url=_public_url(url),
            )
        except Exception as exc:  # noqa: BLE001 - network boundary
            raise RuntimeError(f"HTTP POST 请求失败: {type(exc).__name__}") from None

    def _get_once(
        self, url: str, headers: dict[str, str], *, sensitive: bool = False
    ) -> HttpResponse:
        try:
            import requests  # type: ignore
        except ImportError:
            requests = None
        if requests is not None:
            kwargs: dict[str, Any] = {}
            if sensitive:
                kwargs["allow_redirects"] = False
            resp = requests.get(url, headers=headers, timeout=self.timeout, **kwargs)
            text = resp.text[: self.max_bytes]
            return HttpResponse(
                status=resp.status_code,
                text=text,
                url=_public_url(url) if sensitive else url,
            )
        req = urllib.request.Request(url, headers=headers)
        if sensitive:
            opener = urllib.request.build_opener(_NoRedirectHandler())
            resp_cm = opener.open(req, timeout=self.timeout)
        else:
            resp_cm = urllib.request.urlopen(req, timeout=self.timeout)  # noqa: S310 - fixed public URLs
        with resp_cm as resp:
            raw = resp.read(self.max_bytes)
            return HttpResponse(
                status=int(getattr(resp, "status", 200)),
                text=raw.decode("utf-8", errors="replace"),
                url=_public_url(url) if sensitive else url,
            )

    def get_bytes(
        self,
        url: str,
        *,
        headers: dict[str, str] | None = None,
        params: dict[str, Any] | None = None,
    ) -> bytes:
        """Fetch a bounded binary response with the same retry policy as get()."""
        if params:
            sep = "&" if "?" in url else "?"
            url = url + sep + urllib.parse.urlencode(params, doseq=True)
        sensitive = _has_api_key(url)
        req_headers = {"User-Agent": self.user_agent, "Accept": "*/*"}
        if headers:
            req_headers.update(headers)
        last_err: Exception | None = None
        for attempt in range(self.retries + 1):
            try:
                return self._get_bytes_once(url, req_headers, sensitive=sensitive)
            except Exception as exc:  # noqa: BLE001 - network boundary
                last_err = exc
                if attempt < self.retries:
                    self.sleep(1.0 * (attempt + 1))
        if sensitive:
            raise RuntimeError(
                f"HTTP 请求失败: {type(last_err).__name__}"
            ) from None
        raise RuntimeError(f"HTTP 请求失败 {url}: {type(last_err).__name__}") from last_err

    def _get_bytes_once(
        self, url: str, headers: dict[str, str], *, sensitive: bool = False
    ) -> bytes:
        limit = self.max_bytes
        try:
            import requests  # type: ignore
        except ImportError:
            requests = None
        if requests is not None:
            kwargs: dict[str, Any] = {"stream": True}
            if sensitive:
                kwargs["allow_redirects"] = False
            resp = requests.get(url, headers=headers, timeout=self.timeout, **kwargs)
            try:
                if resp.status_code != 200:
                    raise RuntimeError(f"HTTP {resp.status_code}")
                chunks: list[bytes] = []
                total = 0
                for chunk in resp.iter_content(65536):
                    if not chunk:
                        continue
                    total += len(chunk)
                    if total > limit:
                        raise ValueError("response too large")
                    chunks.append(chunk)
                return b"".join(chunks)
            finally:
                close = getattr(resp, "close", None)
                if callable(close):
                    close()
        req = urllib.request.Request(url, headers=headers)
        if sensitive:
            opener = urllib.request.build_opener(_NoRedirectHandler())
            resp_cm = opener.open(req, timeout=self.timeout)
        else:
            resp_cm = urllib.request.urlopen(req, timeout=self.timeout)  # noqa: S310 - fixed public URLs
        with resp_cm as resp:
            status = int(getattr(resp, "status", 200))
            if status != 200:
                raise RuntimeError(f"HTTP {status}")
            raw = resp.read(limit + 1)
            if len(raw) > limit:
                raise ValueError("response too large")
            return raw
