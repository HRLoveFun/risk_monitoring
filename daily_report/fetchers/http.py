"""Minimal HTTP client with timeout, retries and no secret logging."""

from __future__ import annotations

import json
import time
import urllib.parse
import urllib.request
from dataclasses import dataclass
from typing import Any, Callable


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
        req_headers = {"User-Agent": self.user_agent, "Accept": "*/*"}
        if headers:
            req_headers.update(headers)
        last_err: Exception | None = None
        for attempt in range(self.retries + 1):
            try:
                return self._get_once(url, req_headers)
            except Exception as exc:  # noqa: BLE001 - network boundary
                last_err = exc
                if attempt < self.retries:
                    self.sleep(1.0 * (attempt + 1))
        raise RuntimeError(f"HTTP 请求失败 {url}: {type(last_err).__name__}") from last_err

    def _get_once(self, url: str, headers: dict[str, str]) -> HttpResponse:
        try:
            import requests  # type: ignore
        except ImportError:
            requests = None
        if requests is not None:
            resp = requests.get(url, headers=headers, timeout=self.timeout)
            text = resp.text[: self.max_bytes]
            return HttpResponse(status=resp.status_code, text=text, url=url)
        req = urllib.request.Request(url, headers=headers)
        with urllib.request.urlopen(req, timeout=self.timeout) as resp:  # noqa: S310 - fixed public URLs
            raw = resp.read(self.max_bytes)
            return HttpResponse(
                status=int(getattr(resp, "status", 200)),
                text=raw.decode("utf-8", errors="replace"),
                url=url,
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
        req_headers = {"User-Agent": self.user_agent, "Accept": "*/*"}
        if headers:
            req_headers.update(headers)
        last_err: Exception | None = None
        for attempt in range(self.retries + 1):
            try:
                return self._get_bytes_once(url, req_headers)
            except Exception as exc:  # noqa: BLE001 - network boundary
                last_err = exc
                if attempt < self.retries:
                    self.sleep(1.0 * (attempt + 1))
        raise RuntimeError(f"HTTP 请求失败 {url}: {type(last_err).__name__}") from last_err

    def _get_bytes_once(self, url: str, headers: dict[str, str]) -> bytes:
        limit = self.max_bytes
        try:
            import requests  # type: ignore
        except ImportError:
            requests = None
        if requests is not None:
            resp = requests.get(url, headers=headers, timeout=self.timeout, stream=True)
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
        with urllib.request.urlopen(req, timeout=self.timeout) as resp:  # noqa: S310 - fixed public URLs
            status = int(getattr(resp, "status", 200))
            if status != 200:
                raise RuntimeError(f"HTTP {status}")
            raw = resp.read(limit + 1)
            if len(raw) > limit:
                raise ValueError("response too large")
            return raw
