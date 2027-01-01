from __future__ import annotations

from typing import Any

from collectors.hotlist.base import (
    BaseHotlistCollector,
    HotlistError,
    clean_text,
    parse_int,
    parse_json_payload,
    parse_unix_timestamp,
)
from collectors.models import Item

SSPAI_HOT_URL = (
    "https://sspai.com/api/v1/article/tag/page/get?limit=20&tag=%E7%83%AD%E9%97%A8%E6%96%87%E7%AB%A0"
)


def parse_sspai_json(
    raw_text: str,
    *,
    source_name: str = "hotlist_sspai",
    fetched_at: str | None = None,
) -> list[Item]:
    """Parse SSPai public hot articles JSON into unified Item objects."""
    payload = parse_json_payload(raw_text, platform="少数派")
    if not isinstance(payload, dict):
        raise HotlistError("Unexpected SSPai response shape")
    if payload.get("error") not in {None, 0}:
        raise HotlistError(f"SSPai API error {payload.get('error')}")

    entries = payload.get("data")
    if not isinstance(entries, list):
        raise HotlistError("Missing data list in SSPai response")

    items: list[Item] = []
    for entry in entries:
        if not isinstance(entry, dict):
            continue
        article_id = str(entry.get("id") or "").strip()
        title = clean_text(entry.get("title"))
        url = f"https://sspai.com/post/{article_id}" if article_id else ""
        if not title or not url:
            continue

        likes = parse_int(entry.get("like_count"))
        comments = parse_int(entry.get("comment_count"))
        description = clean_text(entry.get("summary"))[:200]
        author_obj = entry.get("author") if isinstance(entry.get("author"), dict) else {}
        author = clean_text(author_obj.get("nickname")) or None
        published_at = parse_unix_timestamp(entry.get("released_time")) or fetched_at

        rank = len(items) + 1
        raw: dict[str, Any] = {
            "platform": "少数派",
            "platform_key": "sspai",
            "rank": rank,
            "hot_value": likes,
            "hot_label": f"{likes:,} 点赞" if likes is not None else None,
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
                published_at=published_at,
                raw=raw,
            )
        )

    return items


class SspaiHotlistCollector(BaseHotlistCollector):
    """Tier-1 public collector for SSPai hot articles."""

    platform_key = "sspai"
    platform_name = "少数派"
    default_url = SSPAI_HOT_URL
    tier = 1

    def parse_response(self, text: str, *, fetched_at: str) -> list[Item]:
        return parse_sspai_json(
            text,
            source_name=self.source_name,
            fetched_at=fetched_at,
        )
