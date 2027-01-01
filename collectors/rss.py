from __future__ import annotations

import re
import xml.etree.ElementTree as ET
from dataclasses import dataclass
from datetime import UTC, datetime
from email.utils import parsedate_to_datetime
from html import unescape
from urllib.parse import urljoin, urlparse

from collectors.base import BaseCollector
from collectors.http_client import HttpClientError, RateLimitedCachedHttpClient
from collectors.models import CollectorResult, Item

_TAG_RE = re.compile(r"<[^>]+>")
_SPACE_RE = re.compile(r"\s+")


@dataclass(slots=True)
class RssFeedConfig:
    """Configuration for a single user-supplied or default RSS/Atom feed."""

    name: str
    url: str
    category_hint: str = "AI·科技情报"
    ttl_seconds: int = 1800
    verified_source: bool = True


DEFAULT_RSS_FEEDS: list[RssFeedConfig] = [
    RssFeedConfig(
        name="rss_github_blog",
        url="https://github.blog/feed/",
        category_hint="开源项目",
        ttl_seconds=1800,
        verified_source=True,
    ),
    RssFeedConfig(
        name="rss_hn_frontpage",
        url="https://hnrss.org/frontpage",
        category_hint="AI·科技情报",
        ttl_seconds=1800,
        verified_source=True,
    ),
]


def _strip_html(text: str) -> str:
    without_tags = _TAG_RE.sub(" ", unescape(text))
    return _SPACE_RE.sub(" ", without_tags).strip()


def _local_name(tag: str) -> str:
    if "}" in tag:
        return tag.rsplit("}", 1)[1].lower()
    return tag.lower()


def _parse_datetime(raw_value: str | None) -> str | None:
    if not raw_value:
        return None
    cleaned = raw_value.strip()
    if not cleaned:
        return None
    try:
        iso_candidate = cleaned.replace("Z", "+00:00")
        dt = datetime.fromisoformat(iso_candidate)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=UTC)
        return dt.astimezone(UTC).isoformat()
    except ValueError:
        pass
    try:
        dt = parsedate_to_datetime(cleaned)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=UTC)
        return dt.astimezone(UTC).isoformat()
    except (TypeError, ValueError):
        return None


def _resolve_link(raw_link: str, base_url: str) -> str:
    candidate = raw_link.strip()
    if not candidate:
        return ""
    resolved = urljoin(base_url, candidate)
    parsed = urlparse(resolved)
    if parsed.scheme in {"http", "https"} and parsed.netloc:
        return resolved
    return ""


def _child_text(element: ET.Element, names: set[str]) -> str:
    for child in element:
        if _local_name(child.tag) in names and child.text:
            text = child.text.strip()
            if text:
                return text
    return ""


def _extract_atom_link(entry: ET.Element, base_url: str) -> str:
    fallback = ""
    for child in entry:
        if _local_name(child.tag) != "link":
            continue
        href = (child.attrib.get("href") or child.text or "").strip()
        if not href:
            continue
        rel = (child.attrib.get("rel") or "alternate").lower()
        resolved = _resolve_link(href, base_url)
        if not resolved:
            continue
        if rel == "alternate":
            return resolved
        if not fallback:
            fallback = resolved
    return fallback


def parse_feed_xml(
    xml_text: str,
    feed: RssFeedConfig,
) -> list[Item]:
    """Parse RSS 2.0 or Atom XML into unified Item records."""
    root = ET.fromstring(xml_text)
    root_name = _local_name(root.tag)
    items: list[Item] = []

    if root_name == "rss" or root_name == "rdf":
        item_elements = [el for el in root.iter() if _local_name(el.tag) == "item"]
        for el in item_elements:
            title = _strip_html(_child_text(el, {"title"}))
            link = _resolve_link(_child_text(el, {"link", "guid"}), feed.url)
            summary = _strip_html(_child_text(el, {"description", "encoded", "summary"}))
            published = _parse_datetime(
                _child_text(el, {"pubdate", "date", "published", "updated"})
            )
            author = _strip_html(_child_text(el, {"author", "creator"}))
            if not title or not link:
                continue
            items.append(
                Item(
                    title=title,
                    url=link,
                    source=feed.name,
                    category_hint=feed.category_hint,
                    published_at=published,
                    raw={
                        "feed_name": feed.name,
                        "description": summary[:280],
                        "author": author or None,
                        "verified_source": feed.verified_source,
                    },
                )
            )
    elif root_name == "feed":
        entry_elements = [el for el in root if _local_name(el.tag) == "entry"]
        for el in entry_elements:
            title = _strip_html(_child_text(el, {"title"}))
            link = _extract_atom_link(el, feed.url)
            summary = _strip_html(_child_text(el, {"summary", "content"}))
            published = _parse_datetime(_child_text(el, {"published", "updated"}))
            if not title or not link:
                continue
            items.append(
                Item(
                    title=title,
                    url=link,
                    source=feed.name,
                    category_hint=feed.category_hint,
                    published_at=published,
                    raw={
                        "feed_name": feed.name,
                        "description": summary[:280],
                        "verified_source": feed.verified_source,
                    },
                )
            )
    else:
        raise ValueError(f"Unsupported feed root element: {root.tag}")

    return items


def parse_rss_feeds_env(raw_env: str | None) -> list[RssFeedConfig]:
    """Parse DEALINTEL_RSS_FEEDS env var.

    Supported formats:
    - Comma-separated URLs: 'https://a.example/feed.xml,https://b.example/atom.xml'
    - Named pipe entries: 'name|url|category_hint,name2|url2|category_hint2'
    """
    if not raw_env or not raw_env.strip():
        return list(DEFAULT_RSS_FEEDS)

    configs: list[RssFeedConfig] = []
    for idx, entry in enumerate(raw_env.split(","), start=1):
        cleaned = entry.strip()
        if not cleaned:
            continue
        if "|" in cleaned:
            parts = [part.strip() for part in cleaned.split("|")]
            name = parts[0] or f"rss_custom_{idx}"
            url = parts[1] if len(parts) > 1 else ""
            category = parts[2] if len(parts) > 2 and parts[2] else "AI·科技情报"
            verified = len(parts) <= 3 or parts[3].lower() != "unverified"
        else:
            parsed = urlparse(cleaned)
            host_slug = re.sub(r"[^a-z0-9]+", "_", parsed.netloc.lower()).strip("_") or str(idx)
            name = f"rss_{host_slug}"
            url = cleaned
            category = "AI·科技情报"
            verified = True

        if url:
            configs.append(
                RssFeedConfig(
                    name=name,
                    url=url,
                    category_hint=category,
                    verified_source=verified,
                )
            )

    return configs or list(DEFAULT_RSS_FEEDS)


def filter_overlapping_rss_feeds(
    feeds: list[RssFeedConfig],
    *,
    active_hotlist_keys: set[str],
    is_custom_env: bool = False,
) -> list[RssFeedConfig]:
    """Omit default rss_hn_frontpage when the HN Algolia hot-list collector is active."""
    if is_custom_env or "hackernews" not in active_hotlist_keys:
        return list(feeds)
    return [
        feed
        for feed in feeds
        if feed.name != "rss_hn_frontpage" and "hnrss.org/frontpage" not in feed.url.lower()
    ]


class RssCollector(BaseCollector):
    """Collects items from a configured RSS 2.0 or Atom feed."""

    def __init__(
        self,
        http_client: RateLimitedCachedHttpClient,
        feed: RssFeedConfig,
        limit: int = 20,
    ) -> None:
        self.http_client = http_client
        self.feed = feed
        self.source_name = feed.name
        self.limit = max(1, limit)

    def collect(self) -> CollectorResult:
        fetched_at = datetime.now(UTC).isoformat()
        try:
            response = self.http_client.get(
                self.feed.url,
                ttl_seconds=self.feed.ttl_seconds,
                source_key=self.source_name,
            )
            items = parse_feed_xml(response.text, self.feed)[: self.limit]
            return CollectorResult(
                source_name=self.source_name,
                items=items,
                from_cache=response.from_cache,
                fetched_at=fetched_at,
                effective_ttl_seconds=response.effective_ttl_seconds,
                content_changed=response.content_changed,
            )
        except Exception as exc:  # noqa: BLE001
            # Never expose query parameters (which may contain private feed tokens) in errors.
            parsed = urlparse(self.feed.url)
            safe_target = f"{parsed.scheme}://{parsed.netloc}{parsed.path}"
            error_kind = exc.error_kind if isinstance(exc, HttpClientError) else "collector_error"
            return CollectorResult(
                source_name=self.source_name,
                items=[],
                error=f"{type(exc).__name__} on {safe_target}: {exc}",
                fetched_at=fetched_at,
                effective_ttl_seconds=self.http_client.get_effective_ttl(
                    self.source_name, default_ttl=self.feed.ttl_seconds
                ),
                error_kind=error_kind,
            )
