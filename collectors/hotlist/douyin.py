from __future__ import annotations

from typing import Any
from urllib.parse import quote

from collectors.hotlist.base import (
    BaseHotlistCollector,
    HotlistError,
    LoginWallError,
    clean_text,
    parse_int,
    parse_json_payload,
)
from collectors.models import Item

DOUYIN_HOT_URL = "https://www.iesdouyin.com/web/api/v2/hotsearch/billboard/word/"


def parse_douyin_json(
    raw_text: str,
    *,
    source_name: str = "hotlist_douyin",
    fetched_at: str | None = None,
) -> list[Item]:
    """Parse Douyin public hot-search billboard JSON into unified Item objects."""
    payload = parse_json_payload(raw_text, platform="抖音热榜")
    if not isinstance(payload, dict):
        raise HotlistError("Unexpected Douyin hot-search response shape")

    status_code = payload.get("status_code")
    if status_code not in {None, 0}:
        status_msg = clean_text(payload.get("status_msg") or "")
        if "login" in status_msg.lower() or "登录" in status_msg or "验证" in status_msg:
            raise LoginWallError(
                f"Douyin API requires login/verification (status_code {status_code}); "
                "not bypassing."
            )
        raise HotlistError(f"Douyin API error status_code={status_code}")

    entries = payload.get("word_list")
    if not isinstance(entries, list):
        data = payload.get("data")
        entries = data.get("word_list") if isinstance(data, dict) else None
    if not isinstance(entries, list):
        raise LoginWallError(
            "Douyin response missing word_list (likely login-walled); not bypassing."
        )

    items: list[Item] = []
    for entry in entries:
        if not isinstance(entry, dict):
            continue
        word = clean_text(entry.get("word"))
        if not word:
            continue

        hot_value = parse_int(entry.get("hot_value"))
        position = parse_int(entry.get("position")) or (len(items) + 1)
        url = f"https://www.douyin.com/search/{quote(word, safe='')}"

        raw: dict[str, Any] = {
            "platform": "抖音热榜",
            "platform_key": "douyin",
            "rank": position,
            "hot_value": hot_value,
            "hot_label": f"热度 {hot_value:,}" if hot_value is not None else None,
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


class DouyinHotlistCollector(BaseHotlistCollector):
    """Tier-2 opt-in collector for Douyin hot search with strict login-wall guard."""

    platform_key = "douyin"
    platform_name = "抖音热榜"
    default_url = DOUYIN_HOT_URL
    tier = 2

    def parse_response(self, text: str, *, fetched_at: str) -> list[Item]:
        return parse_douyin_json(
            text,
            source_name=self.source_name,
            fetched_at=fetched_at,
        )
