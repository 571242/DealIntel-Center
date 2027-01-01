from __future__ import annotations

from typing import Any

from collectors.hotlist.base import (
    BaseHotlistCollector,
    HotlistError,
    clean_text,
    parse_int,
    parse_json_payload,
)
from collectors.models import Item

HACKERNEWS_ALGOLIA_URL = "https://hn.algolia.com/api/v1/search?tags=front_page&hitsPerPage=30"


def parse_hackernews_json(
    raw_text: str,
    *,
    source_name: str = "hotlist_hackernews",
    fetched_at: str | None = None,
) -> list[Item]:
    """Parse Hacker News Algolia front_page JSON into unified Item objects."""
    payload = parse_json_payload(raw_text, platform="Hacker News")
    if not isinstance(payload, dict) or not isinstance(payload.get("hits"), list):
        raise HotlistError("Unexpected Hacker News Algolia response shape")

    items: list[Item] = []
    for entry in payload["hits"]:
        if not isinstance(entry, dict):
            continue
        title = clean_text(entry.get("title") or entry.get("story_title"))
        object_id = str(entry.get("objectID") or "").strip()
        discussion_url = (
            f"https://news.ycombinator.com/item?id={object_id}" if object_id else ""
        )
        url = str(entry.get("url") or entry.get("story_url") or "").strip() or discussion_url
        if not title or not url:
            continue

        points = parse_int(entry.get("points"))
        comments = parse_int(entry.get("num_comments"))
        created_at = str(entry.get("created_at") or "").strip() or fetched_at
        author = clean_text(entry.get("author")) or None

        rank = len(items) + 1
        raw: dict[str, Any] = {
            "platform": "Hacker News",
            "platform_key": "hackernews",
            "rank": rank,
            "hot_value": points,
            "hot_label": f"{points:,} points" if points is not None else None,
            "comments": comments,
            "author": author,
            "discussion_url": discussion_url or None,
            "verified_source": True,
        }
        items.append(
            Item(
                title=title,
                url=url,
                source=source_name,
                category_hint="AI·科技情报",
                published_at=created_at,
                raw=raw,
            )
        )

    return items


class HackerNewsHotlistCollector(BaseHotlistCollector):
    """Tier-1 public collector for Hacker News front page via Algolia API."""

    platform_key = "hackernews"
    platform_name = "Hacker News"
    default_url = HACKERNEWS_ALGOLIA_URL
    tier = 1

    def parse_response(self, text: str, *, fetched_at: str) -> list[Item]:
        return parse_hackernews_json(
            text,
            source_name=self.source_name,
            fetched_at=fetched_at,
        )
