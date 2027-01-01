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

JUEJIN_HOT_URL = "https://api.juejin.cn/content_api/v1/content/article_rank?category_id=1&type=hot"


def parse_juejin_json(
    raw_text: str,
    *,
    source_name: str = "hotlist_juejin",
    fetched_at: str | None = None,
) -> list[Item]:
    """Parse Juejin public hot article rank JSON into unified Item objects."""
    payload = parse_json_payload(raw_text, platform="掘金")
    if not isinstance(payload, dict):
        raise HotlistError("Unexpected Juejin response shape")
    if payload.get("err_no") not in {None, 0}:
        raise HotlistError(f"Juejin API error {payload.get('err_no')}")

    entries = payload.get("data")
    if not isinstance(entries, list):
        raise HotlistError("Missing data list in Juejin response")

    items: list[Item] = []
    for entry in entries:
        if not isinstance(entry, dict):
            continue
        content = entry.get("content") if isinstance(entry.get("content"), dict) else {}
        counter = (
            entry.get("content_counter") if isinstance(entry.get("content_counter"), dict) else {}
        )
        author_obj = entry.get("author") if isinstance(entry.get("author"), dict) else {}

        content_id = str(content.get("content_id") or "").strip()
        title = clean_text(content.get("title"))
        url = f"https://juejin.cn/post/{content_id}" if content_id else ""
        if not title or not url:
            continue

        hot_rank = parse_int(counter.get("hot_rank"))
        comments = parse_int(counter.get("comment_count"))
        description = clean_text(content.get("brief"))[:200]
        author = clean_text(author_obj.get("name")) or None

        rank = len(items) + 1
        raw: dict[str, Any] = {
            "platform": "掘金",
            "platform_key": "juejin",
            "rank": rank,
            "hot_value": hot_rank,
            "hot_label": f"热度 {hot_rank:,}" if hot_rank is not None else None,
            "comments": comments,
            "description": description,
            "author": author,
            "verified_source": True,
        }
        items.append(
            Item(
                title=title,
                url=url,
                source=source_name,
                category_hint="AI·科技情报",
                published_at=fetched_at,
                raw=raw,
            )
        )

    return items


class JuejinHotlistCollector(BaseHotlistCollector):
    """Tier-1 public collector for Juejin hot articles."""

    platform_key = "juejin"
    platform_name = "掘金"
    default_url = JUEJIN_HOT_URL
    tier = 1

    def parse_response(self, text: str, *, fetched_at: str) -> list[Item]:
        return parse_juejin_json(
            text,
            source_name=self.source_name,
            fetched_at=fetched_at,
        )
