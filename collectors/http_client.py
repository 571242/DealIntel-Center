from __future__ import annotations

import gzip
import hashlib
import json
import time
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from urllib.error import HTTPError, URLError
from urllib.parse import urlparse
from urllib.request import Request, urlopen

from collectors.adaptive import (
    AdaptiveTTLPolicy,
    compute_content_hash,
    parse_retry_after,
    sanitize_source_key,
)

DEFAULT_USER_AGENT = (
    "DealIntelCenter/0.1 (+https://github.com/571242/DealIntel-Center; polite-bot)"
)

_LOGIN_PATH_MARKERS = (
    "/login",
    "/signin",
    "/sign-in",
    "/passport",
    "/sso",
    "/account/login",
    "/captcha",
    "/verify",
    "passport.weibo.com",
    "weibo.com/login",
    "zhihu.com/signin",
)
_LOGIN_BODY_MARKERS = (
    "passport",
    "signin",
    "sign in",
    "log in",
    "login",
    "扫码登录",
    "请先登录",
    "账号登录",
    "安全验证",
    "人机验证",
    "captcha",
)


class HttpClientError(RuntimeError):
    """Typed HTTP client failure with structured error_kind telemetry."""

    def __init__(
        self,
        message: str,
        *,
        error_kind: str = "http_error",
        status_code: int | None = None,
        retry_after_seconds: float | None = None,
    ) -> None:
        super().__init__(message)
        self.error_kind = error_kind
        self.status_code = status_code
        self.retry_after_seconds = retry_after_seconds


class LoginWallHttpError(HttpClientError):
    """Raised when an endpoint returns 401/403 or redirects to a login wall."""

    def __init__(self, message: str, *, status_code: int | None = None) -> None:
        super().__init__(message, error_kind="login_wall", status_code=status_code)


class RateLimitHttpError(HttpClientError):
    """Raised when an endpoint returns HTTP 429 Too Many Requests."""

    def __init__(
        self,
        message: str,
        *,
        status_code: int | None = 429,
        retry_after_seconds: float | None = None,
    ) -> None:
        super().__init__(
            message,
            error_kind="rate_limit",
            status_code=status_code,
            retry_after_seconds=retry_after_seconds,
        )


class CooldownActiveError(HttpClientError):
    """Raised when a source is skipped because an adaptive cooldown window is active."""

    def __init__(
        self,
        message: str,
        *,
        error_kind: str = "cooldown",
        retry_after_seconds: float | None = None,
    ) -> None:
        super().__init__(
            message,
            error_kind=error_kind,
            retry_after_seconds=retry_after_seconds,
        )


def detect_login_wall_response(
    status_code: int,
    headers: dict[str, str],
    text: str,
    *,
    expected_json: bool = True,
) -> str | None:
    """Return a concise reason if an HTTP response indicates a login wall or auth redirect."""
    if status_code in {401, 403}:
        return f"HTTP {status_code} access denied"

    headers_lower = {k.lower(): v for k, v in headers.items()}
    location = headers_lower.get("location", "").lower()
    if location and any(marker in location for marker in _LOGIN_PATH_MARKERS):
        return "redirected to login page"

    content_type = headers_lower.get("content-type", "").lower()
    body_prefix = text.lstrip()[:4096]
    body_lower = body_prefix.lower()
    looks_like_html = (
        "text/html" in content_type
        or body_lower.startswith("<!doctype html")
        or body_lower.startswith("<html")
    )
    if expected_json and looks_like_html:
        if any(marker in body_lower for marker in _LOGIN_BODY_MARKERS):
            return "HTML login page returned instead of JSON"
        return "HTML page returned instead of JSON (possible login redirect)"

    return None


@dataclass(slots=True)
class HttpResponse:
    url: str
    status_code: int
    text: str
    headers: dict[str, str]
    from_cache: bool = False
    effective_ttl_seconds: int | None = None
    content_changed: bool | None = None


class RateLimitedCachedHttpClient:
    """Polite HTTP client with per-host rate limiting, adaptive TTLs, and disk caching.

    This client strictly accesses public HTTP/HTTPS endpoints and never attempts
    to bypass authentication or login walls.
    """

    def __init__(
        self,
        cache_dir: Path,
        min_interval_seconds: float = 1.0,
        per_host_intervals: dict[str, float] | None = None,
        default_ttl_seconds: int = 1800,
        timeout_seconds: float = 20.0,
        user_agent: str = DEFAULT_USER_AGENT,
        adaptive_policy: AdaptiveTTLPolicy | None = None,
        sleep_fn: Callable[[float], None] = time.sleep,
        clock_fn: Callable[[], float] = time.monotonic,
        wall_clock_fn: Callable[[], float] = time.time,
        opener: Callable[[Request, float], tuple[int, dict[str, str], bytes]] | None = None,
    ) -> None:
        self.cache_dir = Path(cache_dir)
        self.cache_dir.mkdir(parents=True, exist_ok=True)
        self.min_interval_seconds = max(0.0, min_interval_seconds)
        self.per_host_intervals: dict[str, float] = {
            host.strip().lower(): max(0.0, float(interval))
            for host, interval in (per_host_intervals or {}).items()
            if host.strip()
        }
        self.default_ttl_seconds = max(0, default_ttl_seconds)
        self.timeout_seconds = timeout_seconds
        self.user_agent = user_agent
        self.adaptive_policy = adaptive_policy
        self._sleep = sleep_fn
        self._clock = clock_fn
        self._wall_clock = wall_clock_fn
        self._opener = opener or self._default_open
        self._last_request_by_host: dict[str, float] = {}

    @staticmethod
    def _default_open(request: Request, timeout: float) -> tuple[int, dict[str, str], bytes]:
        with urlopen(request, timeout=timeout) as resp:  # noqa: S310
            headers = {k.lower(): v for k, v in resp.headers.items()}
            return resp.status, headers, resp.read()

    @staticmethod
    def _validate_url(url: str) -> str:
        parsed = urlparse(url)
        if parsed.scheme not in {"http", "https"} or not parsed.netloc:
            raise ValueError(f"Unsupported or invalid HTTP URL: {url!r}")
        return parsed.netloc.lower()

    @staticmethod
    def _decode_body(raw_bytes: bytes, headers: dict[str, str]) -> str:
        encoding = headers.get("content-encoding", "").lower()
        data = raw_bytes
        if ("gzip" in encoding or raw_bytes[:2] == b"\x1f\x8b") and raw_bytes:
            try:
                data = gzip.decompress(raw_bytes)
            except (OSError, EOFError):
                data = raw_bytes
        return data.decode("utf-8", errors="replace")

    @staticmethod
    def _extract_retry_after(headers: Any) -> str | None:
        if headers is None:
            return None
        if isinstance(headers, dict):
            for k, v in headers.items():
                if str(k).lower() == "retry-after":
                    return str(v)
            return None
        getter = getattr(headers, "get", None)
        if callable(getter):
            val = getter("Retry-After") or getter("retry-after")
            return str(val) if val is not None else None
        return None

    def _cache_paths(self, url: str) -> tuple[Path, Path]:
        digest = hashlib.sha256(url.encode("utf-8")).hexdigest()
        return self.cache_dir / f"{digest}.meta.json", self.cache_dir / f"{digest}.body"

    def _load_cache(self, url: str) -> tuple[dict[str, object], str] | None:
        meta_path, body_path = self._cache_paths(url)
        if not meta_path.exists() or not body_path.exists():
            return None
        try:
            meta = json.loads(meta_path.read_text(encoding="utf-8"))
            body = body_path.read_text(encoding="utf-8")
            return meta, body
        except (OSError, ValueError):
            return None

    def _save_cache(
        self,
        url: str,
        status_code: int,
        headers: dict[str, str],
        body: str,
    ) -> None:
        meta_path, body_path = self._cache_paths(url)
        meta = {
            "status_code": status_code,
            "fetched_at": self._wall_clock(),
            "etag": headers.get("etag"),
            "last_modified": headers.get("last-modified"),
            "content_type": headers.get("content-type", ""),
        }
        meta_path.write_text(json.dumps(meta, ensure_ascii=False), encoding="utf-8")
        body_path.write_text(body, encoding="utf-8")

    def _interval_for_host(self, host: str) -> float:
        return self.per_host_intervals.get(host.lower(), self.min_interval_seconds)

    def _enforce_rate_limit(self, host: str) -> None:
        interval = self._interval_for_host(host)
        if interval <= 0:
            return
        now = self._clock()
        last = self._last_request_by_host.get(host)
        if last is not None:
            elapsed = now - last
            remaining = interval - elapsed
            if remaining > 0:
                self._sleep(remaining)
        self._last_request_by_host[host] = self._clock()

    def get_effective_ttl(self, source_key: str, *, default_ttl: int | None = None) -> int:
        fallback = self.default_ttl_seconds if default_ttl is None else max(0, default_ttl)
        if self.adaptive_policy is not None:
            return self.adaptive_policy.get_effective_ttl(source_key, default_ttl=fallback)
        return fallback

    def record_source_failure(
        self,
        source_key: str,
        *,
        error_kind: str,
        retry_after_seconds: float | None = None,
    ) -> None:
        if self.adaptive_policy is not None:
            self.adaptive_policy.record_failure(
                source_key,
                error_kind=error_kind,
                retry_after_seconds=retry_after_seconds,
                now_wall=self._wall_clock(),
            )

    def _handle_not_modified(
        self,
        url: str,
        key: str,
        cached: tuple[dict[str, object], str],
        resp_headers: dict[str, str],
        ttl_override: int | None,
        fallback_ttl: int,
        now_wall: float,
    ) -> HttpResponse:
        meta, body = cached
        merged_headers = {
            k: str(v)
            for k, v in {
                "etag": resp_headers.get("etag") or meta.get("etag"),
                "last-modified": resp_headers.get("last-modified") or meta.get("last_modified"),
                "content-type": resp_headers.get("content-type") or meta.get("content_type"),
            }.items()
            if v
        }
        effective_ttl = fallback_ttl
        if self.adaptive_policy is not None:
            effective_ttl, _ = self.adaptive_policy.record_success(
                key,
                not_modified=True,
                base_ttl_override=ttl_override,
                now_wall=now_wall,
            )
        self._save_cache(url, 200, merged_headers, body)
        return HttpResponse(
            url=url,
            status_code=200,
            text=body,
            headers=merged_headers,
            from_cache=True,
            effective_ttl_seconds=effective_ttl,
            content_changed=False,
        )

    def get(
        self,
        url: str,
        ttl_seconds: int | None = None,
        extra_headers: dict[str, str] | None = None,
        *,
        source_key: str | None = None,
        expected_json: bool = False,
    ) -> HttpResponse:
        host = self._validate_url(url)
        key = sanitize_source_key(source_key or url)
        now_wall = self._wall_clock()
        fallback_ttl = self.default_ttl_seconds if ttl_seconds is None else max(0, ttl_seconds)

        if self.adaptive_policy is not None:
            cooldown = self.adaptive_policy.get_active_cooldown(key, now_wall=now_wall)
            if cooldown is not None:
                remaining, err_kind = cooldown
                raise CooldownActiveError(
                    f"Source {key} in {err_kind} cooldown ({int(round(remaining))}s remaining).",
                    error_kind=err_kind,
                    retry_after_seconds=remaining,
                )
            ttl = self.adaptive_policy.get_effective_ttl(key, default_ttl=fallback_ttl)
        else:
            ttl = fallback_ttl

        cached = self._load_cache(url)
        if cached is not None:
            meta, body = cached
            fetched_at = float(meta.get("fetched_at", 0.0))
            if ttl > 0 and (now_wall - fetched_at) < ttl:
                return HttpResponse(
                    url=url,
                    status_code=int(meta.get("status_code", 200)),
                    text=body,
                    headers={
                        k: str(v)
                        for k, v in {
                            "etag": meta.get("etag"),
                            "last-modified": meta.get("last_modified"),
                            "content-type": meta.get("content_type"),
                        }.items()
                        if v
                    },
                    from_cache=True,
                    effective_ttl_seconds=ttl,
                    content_changed=False,
                )

        headers: dict[str, str] = {
            "User-Agent": self.user_agent,
            "Accept": "text/html,application/xhtml+xml,application/xml,text/xml;q=0.9,*/*;q=0.8",
            "Accept-Encoding": "gzip",
        }
        if extra_headers:
            headers.update(extra_headers)
        if cached is not None:
            meta, _ = cached
            if meta.get("etag"):
                headers["If-None-Match"] = str(meta["etag"])
            if meta.get("last_modified"):
                headers["If-Modified-Since"] = str(meta["last_modified"])

        self._enforce_rate_limit(host)
        request = Request(url, headers=headers, method="GET")

        try:
            status_code, raw_resp_headers, raw_bytes = self._opener(request, self.timeout_seconds)
        except HTTPError as exc:
            if exc.code == 304 and cached is not None:
                return self._handle_not_modified(
                    url, key, cached, {}, ttl_seconds, ttl, now_wall
                )
            if exc.code in {401, 403}:
                self.record_source_failure(key, error_kind="login_wall")
                raise LoginWallHttpError(
                    f"Access denied (HTTP {exc.code}) for {host}; login walls are not bypassed.",
                    status_code=exc.code,
                ) from exc
            if exc.code == 429:
                retry_after = parse_retry_after(
                    self._extract_retry_after(exc.headers), now_wall
                )
                self.record_source_failure(
                    key, error_kind="rate_limit", retry_after_seconds=retry_after
                )
                raise RateLimitHttpError(
                    f"Rate limited (HTTP 429) fetching {host}",
                    status_code=429,
                    retry_after_seconds=retry_after,
                ) from exc
            self.record_source_failure(key, error_kind="http_error")
            raise HttpClientError(
                f"HTTP error {exc.code} fetching {host}",
                error_kind="http_error",
                status_code=exc.code,
            ) from exc
        except URLError as exc:
            self.record_source_failure(key, error_kind="network_error")
            raise HttpClientError(
                f"Network error fetching {host}: {exc.reason}",
                error_kind="network_error",
            ) from exc

        resp_headers = {k.lower(): v for k, v in raw_resp_headers.items()}

        if status_code == 304 and cached is not None:
            return self._handle_not_modified(
                url, key, cached, resp_headers, ttl_seconds, ttl, now_wall
            )

        if status_code in {401, 403}:
            self.record_source_failure(key, error_kind="login_wall")
            raise LoginWallHttpError(
                f"Access denied (HTTP {status_code}) for {host}; login walls are not bypassed.",
                status_code=status_code,
            )

        if status_code == 429:
            retry_after = parse_retry_after(
                self._extract_retry_after(resp_headers), now_wall
            )
            self.record_source_failure(
                key, error_kind="rate_limit", retry_after_seconds=retry_after
            )
            raise RateLimitHttpError(
                f"Rate limited (HTTP 429) fetching {host}",
                status_code=429,
                retry_after_seconds=retry_after,
            )

        text = self._decode_body(raw_bytes, resp_headers)

        login_reason = detect_login_wall_response(
            status_code, resp_headers, text, expected_json=expected_json
        )
        if login_reason is not None:
            self.record_source_failure(key, error_kind="login_wall")
            raise LoginWallHttpError(
                f"Login wall detected ({login_reason}) for {host}; login walls are not bypassed.",
                status_code=status_code,
            )

        effective_ttl = ttl
        content_changed: bool | None = None
        if 200 <= status_code < 300:
            if self.adaptive_policy is not None:
                effective_ttl, content_changed = self.adaptive_policy.record_success(
                    key,
                    content_hash=compute_content_hash(text),
                    base_ttl_override=ttl_seconds,
                    now_wall=now_wall,
                )
            self._save_cache(url, status_code, resp_headers, text)

        return HttpResponse(
            url=url,
            status_code=status_code,
            text=text,
            headers=resp_headers,
            from_cache=False,
            effective_ttl_seconds=effective_ttl,
            content_changed=content_changed,
        )

    def get_json(
        self,
        url: str,
        ttl_seconds: int | None = None,
        extra_headers: dict[str, str] | None = None,
        *,
        source_key: str | None = None,
    ) -> Any:
        """Fetch and parse a public JSON endpoint with gzip decoding and login-redirect guards."""
        headers: dict[str, str] = {"Accept": "application/json"}
        if extra_headers:
            headers.update(extra_headers)

        response = self.get(
            url,
            ttl_seconds=ttl_seconds,
            extra_headers=headers,
            source_key=source_key,
            expected_json=True,
        )
        try:
            return json.loads(response.text)
        except ValueError as exc:
            host = self._validate_url(url)
            raise HttpClientError(
                f"Invalid JSON payload from {host}",
                error_kind="parse_error",
                status_code=response.status_code,
            ) from exc
