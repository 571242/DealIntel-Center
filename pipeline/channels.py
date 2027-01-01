from __future__ import annotations

from collectors.models import Item

CHANNELS: tuple[str, ...] = (
    "真免费羊毛",
    "付费优惠",
    "AI·科技情报",
    "开源项目",
    "模型动态",
    "游戏限免",
)

CREDIBILITY_VERIFIED = "来源直采"
CREDIBILITY_UNVERIFIED = "待核实"

_HINT_ALIAS_MAP: dict[str, str] = {
    "真免费羊毛": "真免费羊毛",
    "免费": "真免费羊毛",
    "free": "真免费羊毛",
    "deal": "付费优惠",
    "付费优惠": "付费优惠",
    "优惠": "付费优惠",
    "ai·科技情报": "AI·科技情报",
    "科技": "AI·科技情报",
    "tech": "AI·科技情报",
    "ai": "AI·科技情报",
    "开源项目": "开源项目",
    "开源": "开源项目",
    "opensource": "开源项目",
    "github": "开源项目",
    "模型动态": "模型动态",
    "model": "模型动态",
    "llm": "模型动态",
    "游戏限免": "游戏限免",
    "game": "游戏限免",
}


def map_channel(category_hint: str) -> str:
    """M1 pass-through channel mapping to the six DESIGN.md channels."""
    cleaned = category_hint.strip()
    if cleaned in CHANNELS:
        return cleaned
    lowered = cleaned.lower()
    if lowered in _HINT_ALIAS_MAP:
        return _HINT_ALIAS_MAP[lowered]
    return "AI·科技情报"


def _is_int(value: object) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def _has_hotlist_metadata(raw: dict[str, object]) -> bool:
    return bool(
        _is_int(raw.get("rank"))
        or _is_int(raw.get("hot_value"))
        or str(raw.get("hot_label") or "").strip()
        or _is_int(raw.get("comments"))
    )


def determine_credibility(item: Item) -> str:
    """Mark unverified or incomplete items as 待核实 instead of fabricating details."""
    raw = item.raw or {}
    if raw.get("verified_source") is False:
        return CREDIBILITY_UNVERIFIED

    if _has_hotlist_metadata(raw):
        return CREDIBILITY_VERIFIED

    description = str(raw.get("description") or "").strip()
    has_metadata = bool(description or raw.get("stars") is not None or item.published_at)
    if not has_metadata:
        return CREDIBILITY_UNVERIFIED

    # If the source gave no description AND no publication time, mark as 待核实.
    if not description and not item.published_at:
        return CREDIBILITY_UNVERIFIED

    return CREDIBILITY_VERIFIED


def build_plain_summary(item: Item, credibility: str) -> str:
    """Build a concise plain-language explanation strictly from real source metadata."""
    raw = item.raw or {}
    description = str(raw.get("description") or "").strip()
    parts: list[str] = []

    if description:
        parts.append(description[:160] + ("…" if len(description) > 160 else ""))

    meta_bits: list[str] = []
    platform = str(raw.get("platform") or "").strip()
    rank = raw.get("rank")
    hot_label = str(raw.get("hot_label") or "").strip()
    hot_value = raw.get("hot_value")
    comments = raw.get("comments")

    if platform:
        meta_bits.append(f"平台：{platform}")
    if _is_int(rank):
        meta_bits.append(f"排名：#{rank}")
    if hot_label:
        if hot_label.startswith(("热度", "热搜")):
            meta_bits.append(hot_label)
        else:
            meta_bits.append(f"热度：{hot_label}")
    elif _is_int(hot_value):
        meta_bits.append(f"热度：{hot_value:,}")
    if _is_int(comments):
        meta_bits.append(f"讨论：{comments:,}")

    language = raw.get("language")
    stars = raw.get("stars")
    stars_today = raw.get("stars_today")
    if language:
        meta_bits.append(f"语言：{language}")
    if _is_int(stars):
        meta_bits.append(f"Stars：{stars:,}")
    if _is_int(stars_today):
        meta_bits.append(f"今日新增：{stars_today:,}")

    if meta_bits:
        parts.append(" · ".join(meta_bits))

    if not parts:
        return "来源仅提供标题与链接，缺少更多细节，建议点击原链接核实（待核实）。"

    summary = " | ".join(parts)
    if credibility == CREDIBILITY_UNVERIFIED and "待核实" not in summary:
        summary = f"{summary}（来源信息不完整，待核实）"
    return summary
