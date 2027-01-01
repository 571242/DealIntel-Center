from __future__ import annotations

from typing import Any
from urllib.parse import quote_plus

from collectors.hotlist.base import (
    BaseHotlistCollector,
    HotlistError,
    clean_text,
    parse_int,
    parse_json_payload,
)
from collectors.models import Item

BAIDU_HOT_URL = "https://top.baidu.com/api/board?platform=wise&tab=realtime"


def _extract_baidu_entries(payload: dict[str, Any]) -> list[dict[str, Any]]:
    data = payload.get("data")
    if not isinstance(data, dict):
        return []
    cards = data.get("cards")
    if not isinstance(cards, list) or not cards:
        return []

    extracted: list[dict[str, Any]] = []
    for card in cards:
        if not isinstance(card, dict):
            continue
        content = card.get("content")
        if not isinstance(content, list):
            continue
        for entry in content:
            if not isinstance(entry, dict):
                continue
            nested = entry.get("content")
            if isinstance(nested, list):
                extracted.extend(item for item in nested if isinstance(item, dict))
            else:
                extracted.append(entry)
    return extracted


def parse_baidu_json(
    raw_text: str,
    *,
    source_name: str = "hotlist_baidu",
    fetched_at: str | None = None,
) -> list[Item]:
    """Parse Baidu realtime hot-search board JSON into unified Item objects."""
    payload = parse_json_payload(raw_text, platform="百度热搜")
    if not isinstance(payload, dict):
        raise HotlistError("Unexpected Baidu hot board response shape")
    if payload.get("success") is False:
        raise HotlistError("Baidu hot board API returned success=false")

    entries = _extract_baidu_entries(payload)
    if not entries:
        raise HotlistError("Missing hot-search entries in Baidu response")

    items: list[Item] = []
    for entry in entries:
        if entry.get("isTop") is True:
            continue
        word = clean_text(entry.get("word") or entry.get("query"))
        if not word:
            continue
        raw_url = str(entry.get("rawUrl") or entry.get("url") or "").strip()
        if raw_url.startswith(("http://", "https://")):
            url = raw_url
        else:
            query_term = clean_text(entry.get("query") or word)
            url = f"https://www.baidu.com/s?wd={quote_plus(query_term)}"

        hot_score = parse_int(entry.get("hotScore"))
        description = clean_text(entry.get("desc"))[:200]
        rank = len(items) + 1

        raw: dict[str, Any] = {
            "platform": "百度热搜",
            "platform_key": "baidu",
            "rank": rank,
            "hot_value": hot_score,
            "hot_label": f"热搜指数 {hot_score:,}" if hot_score is not None else None,
            "description": description,
            "verified_source": True,
        }
        items.append(
            Item(
                title=word,
                url=url,
                source=source_name,
                category_hint="AI·科技情报",
                published_at=fetched_at,
                raw=raw,
            )
        )

    return items


class BaiduHotlistCollector(BaseHotlistCollector):
    """Tier-1 public collector for Baidu realtime hot search."""

    platform_key = "baidu"
    platform_name = "百度热搜"
    default_url = BAIDU_HOT_URL
    tier = 1

    def parse_response(self, text: str, *, fetched_at: str) -> list[Item]:
        return parse_baidu_json(
            text,
            source_name=self.source_name,
            fetched_at=fetched_at,
        )
