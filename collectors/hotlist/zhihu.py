from __future__ import annotations

import re
from typing import Any

from collectors.hotlist.base import (
    BaseHotlistCollector,
    HotlistError,
    LoginWallError,
    clean_text,
    parse_int,
    parse_json_payload,
    parse_unix_timestamp,
)
from collectors.models import Item

ZHIHU_HOT_URL = "https://www.zhihu.com/api/v3/feed/topstory/hot-lists/total?limit=50"
_WAN_HEAT_RE = re.compile(r"([\d,.]+)\s*万")
_INT_HEAT_RE = re.compile(r"([\d,]+)")


def _parse_zhihu_heat(detail_text: str) -> int | None:
    if not detail_text:
        return None
    wan_match = _WAN_HEAT_RE.search(detail_text)
    if wan_match:
        try:
            return int(float(wan_match.group(1).replace(",", "")) * 10_000)
        except ValueError:
            return None
    int_match = _INT_HEAT_RE.search(detail_text)
    if int_match:
        return parse_int(int_match.group(1))
    return None


def parse_zhihu_json(
    raw_text: str,
    *,
    source_name: str = "hotlist_zhihu",
    fetched_at: str | None = None,
) -> list[Item]:
    """Parse Zhihu hot-list JSON into unified Item objects."""
    payload = parse_json_payload(raw_text, platform="知乎热榜")
    if not isinstance(payload, dict):
        raise HotlistError("Unexpected Zhihu hot-list response shape")

    error_obj = payload.get("error")
    if isinstance(error_obj, dict):
        err_code = error_obj.get("code")
        err_msg = clean_text(error_obj.get("message") or "")
        if err_code in {100, 401, 403, 40352} or "登录" in err_msg or "login" in err_msg.lower():
            raise LoginWallError(
                f"Zhihu API requires login/verification (code {err_code}); not bypassing."
            )
        raise HotlistError(f"Zhihu API error {err_code}: {err_msg}")

    entries = payload.get("data")
    if not isinstance(entries, list):
        raise LoginWallError(
            "Zhihu response missing data list (likely login-walled); not bypassing."
        )

    items: list[Item] = []
    for entry in entries:
        if not isinstance(entry, dict):
            continue
        target = entry.get("target") if isinstance(entry.get("target"), dict) else {}
        title = clean_text(target.get("title") or entry.get("title"))
        question_id = str(target.get("id") or "").strip()
        raw_url = str(target.get("url") or "").strip()
        if question_id and ("api.zhihu.com/questions/" in raw_url or not raw_url):
            url = f"https://www.zhihu.com/question/{question_id}"
        elif raw_url.startswith(("http://", "https://")):
            url = raw_url
        else:
            url = ""
        if not title or not url:
            continue

        detail_text = clean_text(entry.get("detail_text"))
        hot_value = _parse_zhihu_heat(detail_text)
        comments = parse_int(target.get("answer_count"))
        description = clean_text(target.get("excerpt"))[:200]
        published_at = parse_unix_timestamp(target.get("created")) or fetched_at
        rank = len(items) + 1

        raw: dict[str, Any] = {
            "platform": "知乎热榜",
            "platform_key": "zhihu",
            "rank": rank,
            "hot_value": hot_value,
            "hot_label": detail_text or (f"热度 {hot_value:,}" if hot_value is not None else None),
            "comments": comments,
            "description": description,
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


class ZhihuHotlistCollector(BaseHotlistCollector):
    """Tier-2 opt-in collector for Zhihu hot list with strict login-wall guard."""

    platform_key = "zhihu"
    platform_name = "知乎热榜"
    default_url = ZHIHU_HOT_URL
    tier = 2

    def parse_response(self, text: str, *, fetched_at: str) -> list[Item]:
        return parse_zhihu_json(
            text,
            source_name=self.source_name,
            fetched_at=fetched_at,
        )
