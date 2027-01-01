from __future__ import annotations

from datetime import UTC, datetime
from typing import Any
from urllib.parse import quote_plus

from collectors.hotlist.base import (
    BaseHotlistCollector,
    HotlistError,
    RiskControlError,
    clean_text,
    parse_int,
    parse_json_payload,
    parse_unix_timestamp,
    redact_url,
)
from collectors.http_client import HttpClientError, HttpResponse
from collectors.models import CollectorResult, Item

# Public hotword endpoint that does not require WBI signature forging.
BILIBILI_HOTWORD_URL = "https://s.search.bilibili.com/main/hotword"
_RISK_CONTROL_CODES = {-352, -412}


def parse_bilibili_json(
    raw_text: str,
    *,
    source_name: str = "hotlist_bilibili",
    fetched_at: str | None = None,
) -> list[Item]:
    """Parse Bilibili public hotword or popular JSON without WBI signature forging."""
    payload = parse_json_payload(raw_text, platform="哔哩哔哩")
    if not isinstance(payload, dict):
        raise HotlistError("Unexpected Bilibili response shape")

    code = payload.get("code")
    if code in _RISK_CONTROL_CODES:
        raise RiskControlError(
            f"Bilibili risk-control triggered (code {code}); WBI signature forging is disabled."
        )
    if code not in {None, 0}:
        raise HotlistError(f"Bilibili API error code {code}")

    items: list[Item] = []

    # Shape 1: s.search.bilibili.com/main/hotword -> {"code": 0, "list": [...]}
    hotword_list = payload.get("list")
    if isinstance(hotword_list, list):
        for entry in hotword_list:
            if not isinstance(entry, dict):
                continue
            keyword = clean_text(entry.get("keyword"))
            title = clean_text(entry.get("show_name") or keyword)
            if not title:
                continue
            search_term = keyword or title
            url = f"https://search.bilibili.com/all?keyword={quote_plus(search_term)}"
            heat_score = parse_int(entry.get("heat_score"))
            pos = parse_int(entry.get("pos")) or (len(items) + 1)

            raw: dict[str, Any] = {
                "platform": "哔哩哔哩",
                "platform_key": "bilibili",
                "rank": pos,
                "hot_value": heat_score,
                "hot_label": f"热搜热度 {heat_score:,}" if heat_score is not None else "站内热搜",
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

    # Shape 2: api.bilibili.com/x/web-interface/popular -> {"code": 0, "data": {"list": [...]}}
    data = payload.get("data")
    popular_list = data.get("list") if isinstance(data, dict) else None
    if isinstance(popular_list, list):
        for entry in popular_list:
            if not isinstance(entry, dict):
                continue
            title = clean_text(entry.get("title"))
            bvid = str(entry.get("bvid") or "").strip()
            short_link = str(entry.get("short_link_v2") or "").strip()
            url = (
                f"https://www.bilibili.com/video/{bvid}"
                if bvid
                else (short_link if short_link.startswith(("http://", "https://")) else "")
            )
            if not title or not url:
                continue

            stat = entry.get("stat") if isinstance(entry.get("stat"), dict) else {}
            owner = entry.get("owner") if isinstance(entry.get("owner"), dict) else {}
            views = parse_int(stat.get("view"))
            replies = parse_int(stat.get("reply"))
            description = clean_text(entry.get("desc"))[:200]
            published_at = parse_unix_timestamp(entry.get("pubdate")) or fetched_at
            rank = len(items) + 1

            raw = {
                "platform": "哔哩哔哩",
                "platform_key": "bilibili",
                "rank": rank,
                "hot_value": views,
                "hot_label": f"{views:,} 播放" if views is not None else None,
                "comments": replies,
                "description": description,
                "author": clean_text(owner.get("name")) or None,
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

    raise HotlistError("Missing hotword or popular list in Bilibili response")


class BilibiliHotlistCollector(BaseHotlistCollector):
    """Tier-1 public collector for Bilibili hotword/popular endpoints (no WBI forging)."""

    platform_key = "bilibili"
    platform_name = "哔哩哔哩"
    default_url = BILIBILI_HOTWORD_URL
    tier = 1

    def _check_response_guards(self, response: HttpResponse) -> None:
        if response.status_code == 412:
            raise RiskControlError(
                "Bilibili HTTP 412 risk-control triggered; WBI signature forging is disabled."
            )
        super()._check_response_guards(response)

    def parse_response(self, text: str, *, fetched_at: str) -> list[Item]:
        return parse_bilibili_json(
            text,
            source_name=self.source_name,
            fetched_at=fetched_at,
        )

    def collect(self) -> CollectorResult:
        fetched_at = datetime.now(UTC).isoformat()
        safe_target = redact_url(self.url)
        try:
            response = self.http_client.get(
                self.url,
                ttl_seconds=self.ttl_seconds,
                extra_headers=self._build_extra_headers(),
                source_key=self.source_name,
                expected_json=self.expected_json,
            )
            self._check_response_guards(response)
            items = self.parse_response(response.text, fetched_at=fetched_at)[: self.limit]
            return CollectorResult(
                source_name=self.source_name,
                items=items,
                from_cache=response.from_cache,
                fetched_at=fetched_at,
                effective_ttl_seconds=response.effective_ttl_seconds,
                content_changed=response.content_changed,
            )
        except Exception as exc:  # noqa: BLE001
            message = str(exc)
            if "HTTP error 412" in message:
                message = (
                    "Bilibili HTTP 412 risk-control triggered; WBI signature forging is disabled."
                )
                exc_name = RiskControlError.__name__
                error_kind = "risk_control"
                self.http_client.record_source_failure(self.source_name, error_kind="risk_control")
            elif isinstance(exc, RiskControlError):
                exc_name = type(exc).__name__
                error_kind = "risk_control"
                self.http_client.record_source_failure(self.source_name, error_kind="risk_control")
            elif isinstance(exc, HttpClientError):
                exc_name = type(exc).__name__
                error_kind = exc.error_kind
            else:
                exc_name = type(exc).__name__
                error_kind = "collector_error"
            if self.url and self.url in message:
                message = message.replace(self.url, safe_target)
            return CollectorResult(
                source_name=self.source_name,
                items=[],
                error=f"{exc_name} on {safe_target}: {message}",
                fetched_at=fetched_at,
                effective_ttl_seconds=self.http_client.get_effective_ttl(
                    self.source_name, default_ttl=self.ttl_seconds
                ),
                error_kind=error_kind,
            )
