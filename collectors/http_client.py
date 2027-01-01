from __future__ import annotations

import hashlib
import json
import time
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.parse import urlparse
from urllib.request import Request, urlopen

DEFAULT_USER_AGENT = (
    "DealIntelCenter/0.1 (+https://github.com/571242/DealIntel-Center; polite-bot)"
)


@dataclass(slots=True)
class HttpResponse:
    url: str
    status_code: int
    text: str
    headers: dict[str, str]
    from_cache: bool = False


class RateLimitedCachedHttpClient:
    """Polite HTTP client with per-host rate limiting and local disk caching (TTL + ETag).

    This client strictly accesses public HTTP/HTTPS endpoints and never attempts
    to bypass authentication or login walls.
    """

    def __init__(
        self,
        cache_dir: Path,
        min_interval_seconds: float = 1.0,
        default_ttl_seconds: int = 1800,
        timeout_seconds: float = 20.0,
        user_agent: str = DEFAULT_USER_AGENT,
        sleep_fn: Callable[[float], None] = time.sleep,
        clock_fn: Callable[[], float] = time.monotonic,
        wall_clock_fn: Callable[[], float] = time.time,
        opener: Callable[[Request, float], tuple[int, dict[str, str], bytes]] | None = None,
    ) -> None:
        self.cache_dir = Path(cache_dir)
        self.cache_dir.mkdir(parents=True, exist_ok=True)
        self.min_interval_seconds = max(0.0, min_interval_seconds)
        self.default_ttl_seconds = max(0, default_ttl_seconds)
        self.timeout_seconds = timeout_seconds
        self.user_agent = user_agent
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

    def _enforce_rate_limit(self, host: str) -> None:
        if self.min_interval_seconds <= 0:
            return
        now = self._clock()
        last = self._last_request_by_host.get(host)
        if last is not None:
            elapsed = now - last
            remaining = self.min_interval_seconds - elapsed
            if remaining > 0:
                self._sleep(remaining)
        self._last_request_by_host[host] = self._clock()

    def get(
        self,
        url: str,
        ttl_seconds: int | None = None,
        extra_headers: dict[str, str] | None = None,
    ) -> HttpResponse:
        host = self._validate_url(url)
        ttl = self.default_ttl_seconds if ttl_seconds is None else max(0, ttl_seconds)
        cached = self._load_cache(url)
        now_wall = self._wall_clock()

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
                )

        headers: dict[str, str] = {
            "User-Agent": self.user_agent,
            "Accept": "text/html,application/xhtml+xml,application/xml,text/xml;q=0.9,*/*;q=0.8",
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
            status_code, resp_headers, raw_bytes = self._opener(request, self.timeout_seconds)
        except HTTPError as exc:
            if exc.code == 304 and cached is not None:
                meta, body = cached
                merged_headers = {
                    k: str(v)
                    for k, v in {
                        "etag": meta.get("etag"),
                        "last-modified": meta.get("last_modified"),
                        "content-type": meta.get("content_type"),
                    }.items()
                    if v
                }
                self._save_cache(url, 200, merged_headers, body)
                return HttpResponse(
                    url=url,
                    status_code=200,
                    text=body,
                    headers=merged_headers,
                    from_cache=True,
                )
            if exc.code in {401, 403}:
                raise RuntimeError(
                    f"Access denied (HTTP {exc.code}) for {host}; login walls are not bypassed."
                ) from exc
            raise RuntimeError(f"HTTP error {exc.code} fetching {host}") from exc
        except URLError as exc:
            raise RuntimeError(f"Network error fetching {host}: {exc.reason}") from exc

        if status_code == 304 and cached is not None:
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
            self._save_cache(url, 200, merged_headers, body)
            return HttpResponse(
                url=url,
                status_code=200,
                text=body,
                headers=merged_headers,
                from_cache=True,
            )

        text = raw_bytes.decode("utf-8", errors="replace")
        if 200 <= status_code < 300:
            self._save_cache(url, status_code, resp_headers, text)
        return HttpResponse(
            url=url,
            status_code=status_code,
            text=text,
            headers=resp_headers,
            from_cache=False,
        )
