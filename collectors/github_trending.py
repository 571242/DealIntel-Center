from __future__ import annotations

import re
from datetime import UTC, datetime
from html.parser import HTMLParser
from urllib.parse import urljoin

from collectors.base import BaseCollector
from collectors.http_client import HttpClientError, RateLimitedCachedHttpClient
from collectors.models import CollectorResult, Item

GITHUB_BASE_URL = "https://github.com"
GITHUB_TRENDING_URL = "https://github.com/trending"

_WHITESPACE_RE = re.compile(r"\s+")
_REPO_PATH_RE = re.compile(r"^/([A-Za-z0-9_.-]+)/([A-Za-z0-9_.-]+)$")
_INT_RE = re.compile(r"[\d,]+")


def _clean_text(text: str) -> str:
    return _WHITESPACE_RE.sub(" ", text).strip()


class _GitHubTrendingParser(HTMLParser):
    """Lightweight stdlib HTML parser for GitHub Trending repository cards."""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.repos: list[dict[str, str]] = []
        self._in_article = False
        self._article_depth = 0
        self._current: dict[str, str] | None = None

        self._in_h2 = False
        self._in_repo_link = False
        self._in_desc = False
        self._in_lang = False
        self._in_stars_link = False
        self._in_today_span = False
        self._buf: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        attr_map = {k: (v or "") for k, v in attrs}
        classes = set(attr_map.get("class", "").split())

        if tag == "article" and "Box-row" in classes and not self._in_article:
            self._in_article = True
            self._article_depth = 1
            self._current = {
                "repo_path": "",
                "title": "",
                "description": "",
                "language": "",
                "stars": "",
                "stars_today": "",
            }
            return

        if not self._in_article or self._current is None:
            return

        if tag == "article":
            self._article_depth += 1

        if tag == "h2":
            self._in_h2 = True
        elif tag == "a" and self._in_h2:
            href = attr_map.get("href", "").strip()
            if _REPO_PATH_RE.match(href):
                self._current["repo_path"] = href
                self._in_repo_link = True
                self._buf = []
        elif tag == "p" and not self._current["description"]:
            self._in_desc = True
            self._buf = []
        elif tag == "span" and attr_map.get("itemprop") == "programmingLanguage":
            self._in_lang = True
            self._buf = []
        elif tag == "a":
            href = attr_map.get("href", "")
            if href.endswith("/stargazers") and not self._current["stars"]:
                self._in_stars_link = True
                self._buf = []
        elif tag == "span" and "float-sm-right" in classes:
            self._in_today_span = True
            self._buf = []

    def handle_data(self, data: str) -> None:
        if any(
            (
                self._in_repo_link,
                self._in_desc,
                self._in_lang,
                self._in_stars_link,
                self._in_today_span,
            )
        ):
            self._buf.append(data)

    def handle_endtag(self, tag: str) -> None:
        if not self._in_article or self._current is None:
            return

        if tag == "a" and self._in_repo_link:
            text = _clean_text("".join(self._buf))
            self._current["title"] = text.replace(" / ", "/")
            self._in_repo_link = False
            self._buf = []
        elif tag == "h2" and self._in_h2:
            self._in_h2 = False
        elif tag == "p" and self._in_desc:
            self._current["description"] = _clean_text("".join(self._buf))
            self._in_desc = False
            self._buf = []
        elif tag == "span" and self._in_lang:
            self._current["language"] = _clean_text("".join(self._buf))
            self._in_lang = False
            self._buf = []
        elif tag == "a" and self._in_stars_link:
            self._current["stars"] = _clean_text("".join(self._buf))
            self._in_stars_link = False
            self._buf = []
        elif tag == "span" and self._in_today_span:
            self._current["stars_today"] = _clean_text("".join(self._buf))
            self._in_today_span = False
            self._buf = []
        elif tag == "article":
            self._article_depth -= 1
            if self._article_depth <= 0:
                if self._current["repo_path"]:
                    self.repos.append(self._current)
                self._in_article = False
                self._current = None


def parse_github_trending_html(
    html: str,
    source_name: str = "github_trending",
    fetched_at: str | None = None,
) -> list[Item]:
    """Parse GitHub Trending HTML into unified Item objects."""
    parser = _GitHubTrendingParser()
    parser.feed(html)
    items: list[Item] = []

    for entry in parser.repos:
        repo_path = entry["repo_path"]
        match = _REPO_PATH_RE.match(repo_path)
        if not match:
            continue
        owner, repo = match.group(1), match.group(2)
        canonical_name = f"{owner}/{repo}"
        url = urljoin(GITHUB_BASE_URL, f"/{canonical_name}")
        description = entry["description"]
        title = f"{canonical_name} — {description}" if description else canonical_name

        stars_match = _INT_RE.search(entry["stars"])
        stars_count = int(stars_match.group(0).replace(",", "")) if stars_match else None
        today_match = _INT_RE.search(entry["stars_today"])
        stars_today = int(today_match.group(0).replace(",", "")) if today_match else None

        items.append(
            Item(
                title=title,
                url=url,
                source=source_name,
                category_hint="开源项目",
                published_at=fetched_at,
                raw={
                    "repo": canonical_name,
                    "description": description,
                    "language": entry["language"] or None,
                    "stars": stars_count,
                    "stars_today": stars_today,
                    "stars_today_text": entry["stars_today"] or None,
                    "verified_source": True,
                },
            )
        )

    return items


class GitHubTrendingCollector(BaseCollector):
    """Collects public repositories from GitHub Trending."""

    def __init__(
        self,
        http_client: RateLimitedCachedHttpClient,
        url: str = GITHUB_TRENDING_URL,
        source_name: str = "github_trending",
        ttl_seconds: int = 1800,
        limit: int = 25,
    ) -> None:
        self.http_client = http_client
        self.url = url
        self.source_name = source_name
        self.ttl_seconds = ttl_seconds
        self.limit = max(1, limit)

    def collect(self) -> CollectorResult:
        fetched_at = datetime.now(UTC).isoformat()
        try:
            response = self.http_client.get(
                self.url,
                ttl_seconds=self.ttl_seconds,
                source_key=self.source_name,
            )
            items = parse_github_trending_html(
                response.text,
                source_name=self.source_name,
                fetched_at=fetched_at,
            )[: self.limit]
            return CollectorResult(
                source_name=self.source_name,
                items=items,
                from_cache=response.from_cache,
                fetched_at=fetched_at,
                effective_ttl_seconds=response.effective_ttl_seconds,
                content_changed=response.content_changed,
            )
        except Exception as exc:  # noqa: BLE001
            error_kind = exc.error_kind if isinstance(exc, HttpClientError) else "collector_error"
            return CollectorResult(
                source_name=self.source_name,
                items=[],
                error=str(exc),
                fetched_at=fetched_at,
                effective_ttl_seconds=self.http_client.get_effective_ttl(
                    self.source_name, default_ttl=self.ttl_seconds
                ),
                error_kind=error_kind,
            )
