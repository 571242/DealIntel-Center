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

V2EX_HOT_URL = "https://www.v2ex.com/api/topics/hot.json"


def parse_v2ex_json(
    raw_text: str,
    *,
    source_name: str = "hotlist_v2ex",
    fetched_at: str | None = None,
) -> list[Item]:
    """Parse V2EX public hot topics JSON into unified Item objects."""
    payload = parse_json_payload(raw_text, platform="V2EX")
    if not isinstance(payload, list):
        raise HotlistError("Unexpected V2EX hot topics response shape")

    items: list[Item] = []
    for entry in payload:
        if not isinstance(entry, dict):
            continue
        title = clean_text(entry.get("title"))
        topic_id = entry.get("id")
        url = str(entry.get("url") or "").strip()
        if not url and topic_id is not None:
            url = f"https://www.v2ex.com/t/{topic_id}"
        if not title or not url:
            continue

        replies = parse_int(entry.get("replies"))
        description = clean_text(entry.get("content"))[:200]
        node_info = entry.get("node") if isinstance(entry.get("node"), dict) else {}
        member_info = entry.get("member") if isinstance(entry.get("member"), dict) else {}
        node_title = clean_text(node_info.get("title")) or None
        author = clean_text(member_info.get("username")) or None
        published_at = parse_unix_timestamp(entry.get("created")) or fetched_at

        rank = len(items) + 1
        raw: dict[str, Any] = {
            "platform": "V2EX",
            "platform_key": "v2ex",
            "rank": rank,
            "hot_value": None,
            "hot_label": None,
            "comments": replies,
            "description": description,
            "node": node_title,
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


class V2exHotlistCollector(BaseHotlistCollector):
    """Tier-1 public collector for V2EX hot topics."""

    platform_key = "v2ex"
    platform_name = "V2EX"
    default_url = V2EX_HOT_URL
    tier = 1

    def parse_response(self, text: str, *, fetched_at: str) -> list[Item]:
        return parse_v2ex_json(
            text,
            source_name=self.source_name,
            fetched_at=fetched_at,
        )
