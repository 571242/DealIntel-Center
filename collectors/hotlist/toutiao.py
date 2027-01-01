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

TOUTIAO_HOT_URL = "https://www.toutiao.com/hot-event/hot-board/?origin=toutiao_pc"


def parse_toutiao_json(
    raw_text: str,
    *,
    source_name: str = "hotlist_toutiao",
    fetched_at: str | None = None,
) -> list[Item]:
    """Parse Toutiao public hot-board JSON into unified Item objects."""
    payload = parse_json_payload(raw_text, platform="今日头条")
    if not isinstance(payload, dict):
        raise HotlistError("Unexpected Toutiao hot board response shape")
    entries = payload.get("data")
    if not isinstance(entries, list):
        raise HotlistError("Missing data list in Toutiao response")

    items: list[Item] = []
    for entry in entries:
        if not isinstance(entry, dict):
            continue
        title = clean_text(entry.get("Title"))
        cluster_id = str(entry.get("ClusterIdStr") or entry.get("ClusterId") or "").strip()
        raw_url = str(entry.get("Url") or "").strip()
        url = (
            raw_url
            if raw_url.startswith(("http://", "https://"))
            else (f"https://www.toutiao.com/trending/{cluster_id}/" if cluster_id else "")
        )
        if not title or not url:
            continue

        hot_value = parse_int(entry.get("HotValue"))
        label_desc = clean_text(entry.get("LabelDesc"))
        hot_label: str | None = None
        if hot_value is not None:
            hot_label = f"热度 {hot_value:,}" + (f" ({label_desc})" if label_desc else "")
        elif label_desc:
            hot_label = label_desc

        rank = len(items) + 1
        raw: dict[str, Any] = {
            "platform": "今日头条",
            "platform_key": "toutiao",
            "rank": rank,
            "hot_value": hot_value,
            "hot_label": hot_label,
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


class ToutiaoHotlistCollector(BaseHotlistCollector):
    """Tier-1 public collector for Toutiao hot board."""

    platform_key = "toutiao"
    platform_name = "今日头条"
    default_url = TOUTIAO_HOT_URL
    tier = 1

    def parse_response(self, text: str, *, fetched_at: str) -> list[Item]:
        return parse_toutiao_json(
            text,
            source_name=self.source_name,
            fetched_at=fetched_at,
        )
