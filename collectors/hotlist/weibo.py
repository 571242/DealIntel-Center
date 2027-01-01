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

WEIBO_HOT_URL = "https://weibo.com/ajax/side/hotSearch"


def parse_weibo_json(
    raw_text: str,
    *,
    source_name: str = "hotlist_weibo",
    fetched_at: str | None = None,
) -> list[Item]:
    """Parse Weibo public hotSearch JSON into unified Item objects."""
    payload = parse_json_payload(raw_text, platform="微博热搜")
    if not isinstance(payload, dict):
        raise HotlistError("Unexpected Weibo hotSearch response shape")

    if payload.get("ok") == 0:
        msg = clean_text(payload.get("msg") or payload.get("message") or "")
        if "login" in msg.lower() or "登录" in msg or "passport" in str(payload.get("url") or ""):
            raise LoginWallError(
                "Weibo API requested login; authentication is never bypassed."
            )
        raise HotlistError(f"Weibo API returned ok=0 ({msg or 'unavailable'})")

    data = payload.get("data")
    realtime = data.get("realtime") if isinstance(data, dict) else None
    if not isinstance(realtime, list):
        raise LoginWallError(
            "Weibo response missing realtime list (likely login-walled); not bypassing."
        )

    items: list[Item] = []
    for entry in realtime:
        if not isinstance(entry, dict):
            continue
        if bool(entry.get("is_ad")):
            continue
        word = clean_text(entry.get("word") or entry.get("note"))
        if not word:
            continue

        hot_num = parse_int(entry.get("num") or entry.get("raw_hot"))
        label_name = clean_text(entry.get("label_name"))
        hot_label: str | None = None
        if hot_num is not None:
            hot_label = f"热度 {hot_num:,}" + (f" ({label_name})" if label_name else "")
        elif label_name:
            hot_label = label_name

        url = f"https://s.weibo.com/weibo?q={quote(f'#{word}#', safe='')}"
        rank = len(items) + 1
        raw: dict[str, Any] = {
            "platform": "微博热搜",
            "platform_key": "weibo",
            "rank": rank,
            "hot_value": hot_num,
            "hot_label": hot_label,
            "category": clean_text(entry.get("category")) or None,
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


class WeiboHotlistCollector(BaseHotlistCollector):
    """Tier-2 opt-in collector for Weibo hot search with strict login-wall guard."""

    platform_key = "weibo"
    platform_name = "微博热搜"
    default_url = WEIBO_HOT_URL
    tier = 2

    def parse_response(self, text: str, *, fetched_at: str) -> list[Item]:
        return parse_weibo_json(
            text,
            source_name=self.source_name,
            fetched_at=fetched_at,
        )
