from __future__ import annotations

import json
import re
from abc import abstractmethod
from datetime import UTC, datetime
from typing import Any
from urllib.parse import urlparse

from collectors.base import BaseCollector
from collectors.http_client import HttpResponse, RateLimitedCachedHttpClient
from collectors.models import CollectorResult, Item

_WHITESPACE_RE = re.compile(r"\s+")
_HTML_TAG_RE = re.compile(r"<[^>]+>")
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


class HotlistError(RuntimeError):
    """Base error for hot-list collection and parsing failures."""


class LoginWallError(HotlistError):
    """Raised when an endpoint requires login or redirects to a login wall."""


class RiskControlError(HotlistError):
    """Raised when a platform triggers anti-bot/risk-control checks (e.g. HTTP 412 / -352)."""


def clean_text(value: Any) -> str:
    """Normalize whitespace and strip simple HTML tags from a source text field."""
    if value is None:
        return ""
    text = _HTML_TAG_RE.sub(" ", str(value))
    return _WHITESPACE_RE.sub(" ", text).strip()


def redact_url(url: str) -> str:
    """Return scheme://netloc/path without query parameters or fragments."""
    parsed = urlparse(url)
    if parsed.scheme and parsed.netloc:
        return f"{parsed.scheme}://{parsed.netloc}{parsed.path}"
    return url.split("?", 1)[0].split("#", 1)[0]


def parse_unix_timestamp(value: Any) -> str | None:
    """Convert a Unix timestamp (seconds or milliseconds) into an ISO-8601 UTC string."""
    if value is None or isinstance(value, bool):
        return None
    try:
        numeric = float(value)
    except (TypeError, ValueError):
        return None
    if numeric <= 0:
        return None
    if numeric > 10_000_000_000:
        numeric /= 1000.0
    try:
        return datetime.fromtimestamp(numeric, tz=UTC).isoformat()
    except (OverflowError, OSError, ValueError):
        return None


def parse_int(value: Any) -> int | None:
    """Safely parse a non-boolean integer or numeric string into int."""
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value
    if isinstance(value, float):
        return int(value)
    text = str(value).strip().replace(",", "")
    if not text:
        return None
    try:
        return int(float(text))
    except ValueError:
        return None


def parse_json_payload(raw_text: str, *, platform: str) -> Any:
    """Parse a JSON response body or raise HotlistError."""
    try:
        return json.loads(raw_text)
    except ValueError as exc:
        raise HotlistError(f"Invalid JSON payload from {platform}") from exc


def detect_login_wall(response: HttpResponse, *, expected_json: bool = True) -> str | None:
    """Return a concise reason if the HTTP response indicates a login wall or auth redirect."""
    if response.status_code in {401, 403}:
        return f"HTTP {response.status_code} access denied"

    headers_lower = {k.lower(): v for k, v in response.headers.items()}
    location = headers_lower.get("location", "").lower()
    if location and any(marker in location for marker in _LOGIN_PATH_MARKERS):
        return "redirected to login page"

    content_type = headers_lower.get("content-type", "").lower()
    body_prefix = response.text.lstrip()[:4096]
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


class BaseHotlistCollector(BaseCollector):
    """Shared base class for direct modular hot-list collectors."""

    platform_key: str = ""
    platform_name: str = ""
    default_url: str = ""
    tier: int = 1
    expected_json: bool = True
    default_headers: dict[str, str] = {"Accept": "application/json, text/plain, */*"}

    def __init__(
        self,
        http_client: RateLimitedCachedHttpClient,
        *,
        url: str | None = None,
        source_name: str | None = None,
        ttl_seconds: int = 1800,
        limit: int = 15,
    ) -> None:
        self.http_client = http_client
        self.url = url or self.default_url
        self.source_name = source_name or f"hotlist_{self.platform_key}"
        self.ttl_seconds = ttl_seconds
        self.limit = max(1, limit)

    def _build_extra_headers(self) -> dict[str, str]:
        return dict(self.default_headers)

    def _check_response_guards(self, response: HttpResponse) -> None:
        login_reason = detect_login_wall(response, expected_json=self.expected_json)
        if login_reason is not None:
            raise LoginWallError(
                f"Login wall detected ({login_reason}); authentication is never bypassed."
            )
        if response.status_code >= 400:
            raise HotlistError(f"HTTP error {response.status_code}")

    @abstractmethod
    def parse_response(self, text: str, *, fetched_at: str) -> list[Item]:
        """Parse the fetched response payload into unified Item objects."""

    def collect(self) -> CollectorResult:
        fetched_at = datetime.now(UTC).isoformat()
        safe_target = redact_url(self.url)
        try:
            response = self.http_client.get(
                self.url,
                ttl_seconds=self.ttl_seconds,
                extra_headers=self._build_extra_headers(),
            )
            self._check_response_guards(response)
            items = self.parse_response(response.text, fetched_at=fetched_at)[: self.limit]
            return CollectorResult(
                source_name=self.source_name,
                items=items,
                from_cache=response.from_cache,
                fetched_at=fetched_at,
            )
        except Exception as exc:  # noqa: BLE001
            message = str(exc)
            if self.url and self.url in message:
                message = message.replace(self.url, safe_target)
            return CollectorResult(
                source_name=self.source_name,
                items=[],
                error=f"{type(exc).__name__} on {safe_target}: {message}",
                fetched_at=fetched_at,
            )
