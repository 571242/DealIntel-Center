from __future__ import annotations

import json
import re
import urllib.error
import urllib.request
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any

from collectors.models import Item
from pipeline.channels import (
    CHANNELS,
    CREDIBILITY_UNVERIFIED,
    CREDIBILITY_VERIFIED,
    build_plain_summary,
    determine_credibility,
    map_channel,
)

OFFER_TYPES: tuple[str, ...] = (
    "直接免费",
    "条件免费",
    "试用",
    "抽奖",
    "付费",
)

DEFAULT_AI_BASE_URL = "https://api.openai.com/v1"
DEFAULT_AI_MODEL = "gpt-4o-mini"
DEFAULT_AI_TIMEOUT = 20.0
DEFAULT_AI_MAX_ITEMS = 30

SCORING_PROFILE_FRESH_NEWS_FIRST = "fresh_news_first"
SCORING_PROFILE_LEGACY_DEAL_FIRST = "legacy_deal_first"
DEFAULT_SCORING_PROFILE = SCORING_PROFILE_FRESH_NEWS_FIRST
VALID_SCORING_PROFILES: tuple[str, ...] = (
    SCORING_PROFILE_FRESH_NEWS_FIRST,
    SCORING_PROFILE_LEGACY_DEAL_FIRST,
)

NEWS_CHANNELS: tuple[str, ...] = (
    "AI·科技情报",
    "开源项目",
    "模型动态",
)
DEAL_CHANNELS: tuple[str, ...] = (
    "真免费羊毛",
    "付费优惠",
    "游戏限免",
)

DEAL_DISCUSSION_COMMENT_THRESHOLD = 50

_VALID_CREDIBILITIES: tuple[str, ...] = (CREDIBILITY_VERIFIED, CREDIBILITY_UNVERIFIED)
_DEADLINE_RAW_KEYS: tuple[str, ...] = (
    "deadline_at",
    "deadline",
    "expires_at",
    "end_time",
    "valid_until",
)

_ISO_DATETIME_RE = re.compile(
    r"(?P<dt>\d{4}-\d{2}-\d{2}[T ]\d{2}:\d{2}(?::\d{2})?(?:Z|[+-]\d{2}:?\d{2})?)"
)
_DEADLINE_DATE_RE = re.compile(
    r"(?:截止(?:时间|日期|至)?|有效期至|ends?\s+(?:on|by)?|until|expires?\s+(?:on|by)?)"
    r"[:：\s]*(?P<date>\d{4}-\d{2}-\d{2})",
    re.IGNORECASE,
)
_REL_HOURS_EN_RE = re.compile(
    r"(?:(?:ends?|expires?)\s+in\s+(?P<h1>\d{1,3})\s*(?:h|hr|hrs|hour|hours)\b"
    r"|(?P<h2>\d{1,3})\s*(?:h|hr|hrs|hour|hours)\s*(?:left|remaining)\b)",
    re.IGNORECASE,
)
_REL_MINS_EN_RE = re.compile(
    r"(?:(?:ends?|expires?)\s+in\s+(?P<m1>\d{1,4})\s*(?:m|min|mins|minute|minutes)\b"
    r"|(?P<m2>\d{1,4})\s*(?:m|min|mins|minute|minutes)\s*(?:left|remaining)\b)",
    re.IGNORECASE,
)
_REL_HOURS_ZH_RE = re.compile(
    r"(?:(?:仅剩|还剩|剩余)\s*(?P<h1>\d{1,3})\s*(?:小时|h)\b"
    r"|(?P<h2>\d{1,3})\s*(?:小时|h)(?:内|后)?(?:截止|结束|过期|失效|到期))",
    re.IGNORECASE,
)
_REL_MINS_ZH_RE = re.compile(
    r"(?:(?:仅剩|还剩|剩余)\s*(?P<m1>\d{1,4})\s*分钟"
    r"|(?P<m2>\d{1,4})\s*分钟(?:内|后)?(?:截止|结束|过期|失效|到期))",
)
_URGENT_24H_CUES: tuple[str, ...] = (
    "24h only",
    "24 hours only",
    "within 24h",
    "within 24 hours",
    "ends today",
    "today only",
    "expires tonight",
    "expires today",
    "last chance",
    "flash sale",
    "flash deal",
    "今日截止",
    "今晚截止",
    "当天有效",
    "仅限今日",
    "限时24小时",
    "24小时内",
    "24h内",
    "最后一天",
    "即将截止",
    "即将结束",
    "临期",
)

_RAFFLE_CUES: tuple[str, ...] = (
    "抽奖",
    "抽送",
    "转发抽",
    "中奖",
    "giveaway",
    "raffle",
    "sweepstake",
    "lottery",
    "lucky draw",
)
_TRIAL_CUES: tuple[str, ...] = (
    "试用",
    "体验版",
    "免费体验",
    "限时体验",
    "free trial",
    "trial",
    "7-day free",
    "14-day free",
    "30-day free",
    "14天免费",
    "7天免费",
    "30天免费",
)
_CONDITIONAL_FREE_CUES: tuple[str, ...] = (
    "条件免费",
    "邀请免费",
    "拉新",
    "新人专享",
    "新用户免费",
    "学生免费",
    "教育优惠",
    "需绑卡",
    "需实名",
    "完成任务",
    "打卡领",
    "积分兑换",
    "签到领",
    "关注领取",
    "转发领取",
    "首月免费",
    "github student",
    "student pack",
    "edu email",
    "with credit card",
    "referral",
    "invite friends",
)
_DIRECT_FREE_STRONG_CUES: tuple[str, ...] = (
    "直接免费",
    "免费领取",
    "喜加一",
    "100% off",
    "free to keep",
    "永久免费",
    "免费开源",
    "白嫖",
    "直领",
    "限免",
    "freebie",
)
_PAID_CUES: tuple[str, ...] = (
    "付费优惠",
    "付费",
    "史低",
    "特价",
    "立减",
    "优惠码",
    "优惠券",
    "折扣",
    "折起",
    "半价",
    "% off",
    "discount",
    "promo code",
    "coupon",
    "deal",
    "sale",
    "subscription",
    "pricing",
    "paid plan",
)
_GAME_CUES: tuple[str, ...] = (
    "steam",
    "epic games",
    "gog",
    "xbox",
    "playstation",
    "switch",
    "喜加一",
    "游戏限免",
)
_MODEL_CUES: tuple[str, ...] = (
    "llm",
    "gpt-",
    "claude",
    "gemini",
    "deepseek",
    "qwen",
    "llama",
    "mistral",
    "openai",
    "anthropic",
    "大模型",
    "模型发布",
    "模型降价",
    "api 降价",
)
_OSS_CUES: tuple[str, ...] = (
    "open source",
    "open-source",
    "github.com/",
    "开源",
)
_STRONG_DEAL_DISCUSSION_CUES: tuple[str, ...] = (
    "值得买吗",
    "值不值得买",
    "值得入吗",
    "拼车",
    "求拼",
    "合租",
    "有羊毛吗",
    "求优惠",
    "求折扣",
    "还能领吗",
    "怎么领",
    "有人买过吗",
    "晒单",
    "优惠讨论",
    "羊毛讨论",
    "should i buy",
    "worth buying",
    "any deals",
    "deal chatter",
    "coupon request",
    "deal discussion",
)
_GENERAL_DISCUSSION_CUES: tuple[str, ...] = (
    "求助",
    "求推荐",
    "问一下",
    "请问",
    "值不值得",
    "好用吗",
    "靠谱吗",
    "踩坑",
    "避坑",
    "大家怎么看",
    "讨论",
    "吐槽",
    "翻车",
    "还有吗",
    "求邀请",
    "闲聊",
    "worth it",
    "is this worth",
    "anyone tried",
    "looking for",
    "recommendations",
    "discussion",
    "megathread",
    "thoughts on",
    "what do you think",
    "question:",
    "ask:",
)
_DEAL_CONTEXT_CUES: tuple[str, ...] = (
    "羊毛",
    "优惠",
    "折扣",
    "免费",
    "白嫖",
    "限免",
    "特价",
    "史低",
    "会员",
    "续费",
    "deal",
    "deals",
    "promo",
    "coupon",
    "discount",
    "sale",
    "freebie",
    "subscription",
)
_DISCUSSION_THREAD_TYPES: tuple[str, ...] = (
    "discussion",
    "question",
    "chatter",
    "thread",
    "ask",
)


def normalize_scoring_profile(profile: str | None) -> str:
    """Validate and normalize a scoring profile name."""
    if profile is None:
        return DEFAULT_SCORING_PROFILE
    cleaned = profile.strip().lower()
    if not cleaned:
        return DEFAULT_SCORING_PROFILE
    if cleaned not in VALID_SCORING_PROFILES:
        allowed = ", ".join(VALID_SCORING_PROFILES)
        raise ValueError(f"Invalid scoring_profile: {profile!r}. Must be one of: {allowed}")
    return cleaned


def is_deal_discussion(
    *,
    title: str,
    description: str = "",
    channel: str = "",
    raw: dict[str, Any] | None = None,
) -> bool:
    """Detect deal-discussion / chatter threads deterministically from title, text, and metadata."""
    meta = raw or {}
    if meta.get("is_discussion") is True:
        return True
    for key in ("thread_type", "post_type", "kind"):
        val = str(meta.get(key) or "").strip().lower()
        if val in _DISCUSSION_THREAD_TYPES and (
            channel in DEAL_CHANNELS
            or any(cue in f"{title} {description}".lower() for cue in _DEAL_CONTEXT_CUES)
        ):
            return True

    combined = f"{title} {description}".lower()
    if any(cue in combined for cue in _STRONG_DEAL_DISCUSSION_CUES):
        return True

    is_deal_context = channel in DEAL_CHANNELS or any(
        cue in combined for cue in _DEAL_CONTEXT_CUES
    )
    if is_deal_context:
        if any(cue in combined for cue in _GENERAL_DISCUSSION_CUES):
            return True
        if "?" in title or "？" in title:
            return True

    comments = meta.get("comments")
    return (
        channel in DEAL_CHANNELS
        and _is_int(comments)
        and comments >= DEAL_DISCUSSION_COMMENT_THRESHOLD
    )


@dataclass(slots=True)
class GraderConfig:
    """Configuration for OpenAI-compatible AI grading with offline fallback."""

    api_key: str | None = None
    base_url: str = DEFAULT_AI_BASE_URL
    model: str = DEFAULT_AI_MODEL
    timeout: float = DEFAULT_AI_TIMEOUT
    max_items: int = DEFAULT_AI_MAX_ITEMS
    scoring_profile: str = DEFAULT_SCORING_PROFILE

    def __post_init__(self) -> None:
        self.api_key = (self.api_key or "").strip() or None
        self.base_url = (self.base_url or DEFAULT_AI_BASE_URL).strip() or DEFAULT_AI_BASE_URL
        self.model = (self.model or DEFAULT_AI_MODEL).strip() or DEFAULT_AI_MODEL
        self.timeout = max(1.0, float(self.timeout))
        self.max_items = max(0, int(self.max_items))
        self.scoring_profile = normalize_scoring_profile(self.scoring_profile)

    @property
    def ai_enabled(self) -> bool:
        return bool(self.api_key) and self.max_items > 0


@dataclass(slots=True)
class GradeResult:
    """Structured grade produced by AI or deterministic fallback."""

    value_score: int
    offer_type: str
    channel: str
    credibility: str
    summary: str
    expiring_24h: bool
    deadline_at: str | None
    graded_at: str
    grade_model: str | None
    grade_source: str


def _ensure_utc(dt: datetime) -> datetime:
    if dt.tzinfo is None:
        return dt.replace(tzinfo=UTC)
    return dt.astimezone(UTC)


def parse_iso_datetime(value: object) -> datetime | None:
    """Parse an ISO-8601 date or datetime string into a UTC datetime."""
    if not isinstance(value, str):
        return None
    cleaned = value.strip()
    if not cleaned:
        return None
    if re.fullmatch(r"\d{4}-\d{2}-\d{2}", cleaned):
        try:
            dt = datetime.fromisoformat(f"{cleaned}T23:59:59+00:00")
            return _ensure_utc(dt)
        except ValueError:
            return None
    normalized = cleaned[:-1] + "+00:00" if cleaned.endswith("Z") else cleaned
    try:
        dt = datetime.fromisoformat(normalized)
    except ValueError:
        return None
    return _ensure_utc(dt)


def compute_expire_at(
    now: datetime,
    default_ttl_hours: int,
    deadline_at: str | None,
) -> datetime:
    """Compute expire_at = min(deadline_at, now + default_ttl_hours) when deadline_at exists."""
    now_utc = _ensure_utc(now)
    default_expire = now_utc + timedelta(hours=max(1, default_ttl_hours))
    deadline_dt = parse_iso_datetime(deadline_at)
    if deadline_dt is None:
        return default_expire
    return min(deadline_dt, default_expire)


def is_expiring_within_24h(
    now: datetime,
    expire_at: datetime,
    *,
    flagged_expiring_24h: bool = False,
) -> bool:
    """Return True when remaining time until expire_at is <= 24h or explicitly flagged urgent."""
    if flagged_expiring_24h:
        return True
    now_utc = _ensure_utc(now)
    expire_utc = _ensure_utc(expire_at)
    return (expire_utc - now_utc) <= timedelta(hours=24)


def detect_deadline_and_expiry(item: Item, now: datetime) -> tuple[str | None, bool]:
    """Extract an explicit deadline or urgent 24h countdown cue from item metadata."""
    now_utc = _ensure_utc(now)
    raw = item.raw or {}

    for key in _DEADLINE_RAW_KEYS:
        parsed = parse_iso_datetime(raw.get(key))
        if parsed is not None:
            remaining = parsed - now_utc
            return parsed.isoformat(), remaining <= timedelta(hours=24)

    text = f"{item.title} {str(raw.get('description') or '')}".strip()

    iso_match = _ISO_DATETIME_RE.search(text)
    if iso_match:
        parsed = parse_iso_datetime(iso_match.group("dt"))
        if parsed is not None:
            remaining = parsed - now_utc
            return parsed.isoformat(), remaining <= timedelta(hours=24)

    date_match = _DEADLINE_DATE_RE.search(text)
    if date_match:
        parsed = parse_iso_datetime(date_match.group("date"))
        if parsed is not None:
            remaining = parsed - now_utc
            return parsed.isoformat(), remaining <= timedelta(hours=24)

    for pattern in (_REL_HOURS_EN_RE, _REL_HOURS_ZH_RE):
        match = pattern.search(text)
        if match:
            hours_str = match.group("h1") or match.group("h2")
            hours = int(hours_str)
            deadline_dt = now_utc + timedelta(hours=hours)
            return deadline_dt.isoformat(), hours <= 24

    for pattern in (_REL_MINS_EN_RE, _REL_MINS_ZH_RE):
        match = pattern.search(text)
        if match:
            mins_str = match.group("m1") or match.group("m2")
            mins = int(mins_str)
            deadline_dt = now_utc + timedelta(minutes=mins)
            return deadline_dt.isoformat(), mins <= 24 * 60

    lowered = text.lower()
    if any(cue in lowered for cue in _URGENT_24H_CUES):
        return None, True

    return None, False


def _classify_offer_type_fallback(item: Item, channel: str) -> str:
    raw = item.raw or {}
    text = f"{item.title} {str(raw.get('description') or '')} {item.category_hint}".lower()

    if any(cue in text for cue in _RAFFLE_CUES):
        return "抽奖"
    if any(cue in text for cue in _TRIAL_CUES):
        return "试用"
    if any(cue in text for cue in _CONDITIONAL_FREE_CUES):
        return "条件免费"
    if any(cue in text for cue in _DIRECT_FREE_STRONG_CUES):
        return "直接免费"
    if channel == "付费优惠" or any(cue in text for cue in _PAID_CUES):
        return "付费"
    return "直接免费"


def _refine_channel_fallback(item: Item, offer_type: str) -> str:
    base_channel = map_channel(item.category_hint)
    raw = item.raw or {}
    text = f"{item.title} {str(raw.get('description') or '')} {item.url}".lower()

    if any(cue in text for cue in _GAME_CUES) and (
        offer_type in ("直接免费", "条件免费") or "free" in text or "限免" in text
    ):
        return "游戏限免"
    if any(cue in text for cue in _MODEL_CUES):
        return "模型动态"
    if (
        item.source == "github_trending"
        or raw.get("stars") is not None
        or any(cue in text for cue in _OSS_CUES)
    ) and base_channel not in ("模型动态", "游戏限免"):
        return "开源项目"
    if offer_type == "付费" and any(cue in text for cue in _PAID_CUES):
        return "付费优惠"
    if (
        offer_type in ("直接免费", "条件免费")
        and any(cue in text for cue in _DIRECT_FREE_STRONG_CUES + _CONDITIONAL_FREE_CUES)
        and base_channel not in ("开源项目", "游戏限免", "模型动态")
    ):
        return "真免费羊毛"
    return base_channel


def _is_int(value: object) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def _score_value_fallback(
    item: Item,
    *,
    offer_type: str,
    credibility: str,
    expiring_24h: bool,
    channel: str | None = None,
    now: datetime | None = None,
    scoring_profile: str = DEFAULT_SCORING_PROFILE,
) -> int:
    profile = normalize_scoring_profile(scoring_profile)
    raw = item.raw or {}
    resolved_channel = channel or _refine_channel_fallback(item, offer_type)
    score = 50

    if profile == SCORING_PROFILE_LEGACY_DEAL_FIRST:
        offer_bonus = {
            "直接免费": 15,
            "条件免费": 8,
            "试用": 4,
            "付费": 2,
            "抽奖": -10,
        }
        score += offer_bonus.get(offer_type, 0)

        if expiring_24h:
            score += 10
    else:
        discussion = is_deal_discussion(
            title=item.title,
            description=str(raw.get("description") or ""),
            channel=resolved_channel,
            raw=raw,
        )
        offer_bonus = {
            "直接免费": 6,
            "条件免费": 3,
            "试用": 1,
            "付费": 0,
            "抽奖": -12,
        }
        score += offer_bonus.get(offer_type, 0)

        if expiring_24h and not discussion:
            score += 3

        if discussion:
            score -= 12

        pub_dt = parse_iso_datetime(item.published_at)
        if pub_dt is not None:
            now_utc = _ensure_utc(now or datetime.now(UTC))
            age_hours = max(0.0, (now_utc - pub_dt).total_seconds() / 3600.0)
            if resolved_channel in NEWS_CHANNELS:
                if age_hours <= 6.0:
                    score += 14
                elif age_hours <= 24.0:
                    score += 8
                elif age_hours > 48.0:
                    score -= 6
            else:
                if age_hours <= 6.0:
                    score += 4
                elif age_hours > 48.0:
                    score -= 10
                elif age_hours > 24.0:
                    score -= 6

    stars = raw.get("stars")
    if _is_int(stars):
        if stars >= 10000:
            score += 15
        elif stars >= 1000:
            score += 10
        elif stars >= 100:
            score += 5

    stars_today = raw.get("stars_today")
    if _is_int(stars_today):
        if stars_today >= 200:
            score += 10
        elif stars_today >= 50:
            score += 5

    rank = raw.get("rank")
    if _is_int(rank):
        if rank <= 3:
            score += 10
        elif rank <= 10:
            score += 5

    hot_value = raw.get("hot_value")
    if _is_int(hot_value):
        if hot_value >= 100000:
            score += 8
        elif hot_value >= 10000:
            score += 4

    comments = raw.get("comments")
    if _is_int(comments):
        if profile == SCORING_PROFILE_LEGACY_DEAL_FIRST:
            if comments >= 100:
                score += 6
            elif comments >= 20:
                score += 3
        elif resolved_channel not in DEAL_CHANNELS and comments >= 50:
            score += 2

    if credibility == CREDIBILITY_UNVERIFIED:
        score -= 15

    return max(0, min(100, score))


def grade_item_fallback(
    item: Item,
    *,
    now: datetime | None = None,
    scoring_profile: str = DEFAULT_SCORING_PROFILE,
) -> GradeResult:
    """Deterministic offline grader used when AI credentials are absent or API calls fail."""
    profile = normalize_scoring_profile(scoring_profile)
    now_utc = _ensure_utc(now or datetime.now(UTC))
    credibility = determine_credibility(item)
    base_channel = map_channel(item.category_hint)
    offer_type = _classify_offer_type_fallback(item, base_channel)
    channel = _refine_channel_fallback(item, offer_type)
    deadline_at, expiring_24h = detect_deadline_and_expiry(item, now_utc)
    summary = build_plain_summary(item, credibility)
    value_score = _score_value_fallback(
        item,
        offer_type=offer_type,
        credibility=credibility,
        expiring_24h=expiring_24h,
        channel=channel,
        now=now_utc,
        scoring_profile=profile,
    )
    return GradeResult(
        value_score=value_score,
        offer_type=offer_type,
        channel=channel,
        credibility=credibility,
        summary=summary,
        expiring_24h=expiring_24h,
        deadline_at=deadline_at,
        graded_at=now_utc.isoformat(),
        grade_model=None,
        grade_source="fallback",
    )


def _build_chat_completions_url(base_url: str) -> str:
    cleaned = base_url.rstrip("/")
    if cleaned.endswith("/chat/completions"):
        return cleaned
    return f"{cleaned}/chat/completions"


def _strip_json_fences(content: str) -> str:
    text = content.strip()
    if text.startswith("```"):
        text = re.sub(r"^```(?:json)?\s*", "", text, flags=re.IGNORECASE)
        text = re.sub(r"\s*```$", "", text)
    return text.strip()


def _build_system_prompt(scoring_profile: str = DEFAULT_SCORING_PROFILE) -> str:
    profile = normalize_scoring_profile(scoring_profile)
    offer_list = "、".join(OFFER_TYPES)
    channel_list = "、".join(CHANNELS)
    if profile == SCORING_PROFILE_LEGACY_DEAL_FIRST:
        score_guidance = "- value_score: 0 到 100 的整数，评估对技术用户/羊毛党的实用价值。\n"
    else:
        score_guidance = (
            "- value_score: 0 到 100 的整数。当前采用 fresh_news_first 策略："
            "优先高分评估 24 小时内的新鲜 AI/科技情报、模型动态与开源项目发布；"
            "对羊毛/优惠讨论帖、求助提问帖、高评论水贴及超过 24 小时的陈旧优惠降权打分，"
            "不要仅因免费或评论多而虚高评分。\n"
        )
    return (
        "你是 DealIntel Center 情报分级助手。请严格根据提供的真实元数据返回单个 JSON 对象，"
        "不得编造链接、价格、截止时间或未核实结论。\n"
        "JSON 字段要求：\n"
        f"{score_guidance}"
        f"- offer_type: 必须严格为以下五选一：{offer_list}。\n"
        f"- channel: 必须严格为以下六选一：{channel_list}。\n"
        f"- credibility: 必须为「{CREDIBILITY_VERIFIED}」或「{CREDIBILITY_UNVERIFIED}」。"
        "信息不足或未核实必须标「待核实」。\n"
        "- summary: 一句话中文人话解释（<=180字），只基于已知事实。\n"
        "- expiring_24h: 布尔值，24小时内截止或明确当日/限时临期时为 true。\n"
        "- deadline_at: ISO-8601 UTC 时间字符串（如 2026-12-30T23:59:59+00:00），"
        "无明确截止时间则为 null。\n"
        "只输出合法 JSON 对象，不要包含额外说明。"
    )


def _build_user_payload(item: Item, now_iso: str) -> str:
    raw_excerpt: dict[str, Any] = {}
    for key in (
        "description",
        "platform",
        "rank",
        "hot_label",
        "hot_value",
        "comments",
        "language",
        "stars",
        "stars_today",
        "verified_source",
        *_DEADLINE_RAW_KEYS,
    ):
        if key in (item.raw or {}):
            val = item.raw[key]
            if isinstance(val, str) and len(val) > 400:
                val = val[:400] + "…"
            raw_excerpt[key] = val

    payload = {
        "now_utc": now_iso,
        "title": item.title,
        "url": item.url,
        "source": item.source,
        "category_hint": item.category_hint,
        "published_at": item.published_at,
        "metadata": raw_excerpt,
    }
    return json.dumps(payload, ensure_ascii=False)


class ItemGrader:
    """Inline OpenAI-compatible item grader with strict schema validation and fallback."""

    def __init__(self, config: GraderConfig | None = None) -> None:
        self.config = config or GraderConfig()
        self.ai_calls_attempted = 0

    def build_request(self, item: Item, *, now: datetime) -> urllib.request.Request:
        """Build an OpenAI-compatible chat completions HTTP request."""
        if not self.config.api_key:
            raise ValueError("API key is required to build an AI grading request")
        now_utc = _ensure_utc(now)
        endpoint = _build_chat_completions_url(self.config.base_url)
        body = {
            "model": self.config.model,
            "temperature": 0.1,
            "response_format": {"type": "json_object"},
            "messages": [
                {
                    "role": "system",
                    "content": _build_system_prompt(self.config.scoring_profile),
                },
                {"role": "user", "content": _build_user_payload(item, now_utc.isoformat())},
            ],
        }
        encoded = json.dumps(body, ensure_ascii=False).encode("utf-8")
        return urllib.request.Request(
            endpoint,
            data=encoded,
            headers={
                "Authorization": f"Bearer {self.config.api_key}",
                "Content-Type": "application/json",
                "Accept": "application/json",
                "User-Agent": "DealIntel-Center/0.1",
            },
            method="POST",
        )

    def _parse_and_validate_response(
        self,
        raw_response: bytes,
        *,
        item: Item,
        now_utc: datetime,
    ) -> GradeResult:
        envelope = json.loads(raw_response.decode("utf-8"))
        if not isinstance(envelope, dict):
            raise ValueError("Response envelope is not a JSON object")
        choices = envelope.get("choices")
        if not isinstance(choices, list) or not choices:
            raise ValueError("Response missing choices")
        first = choices[0]
        if not isinstance(first, dict):
            raise ValueError("Invalid choice entry")
        message = first.get("message")
        if not isinstance(message, dict) or not isinstance(message.get("content"), str):
            raise ValueError("Choice missing message content")

        content_text = _strip_json_fences(message["content"])
        parsed = json.loads(content_text)
        if not isinstance(parsed, dict):
            raise ValueError("Model output is not a JSON object")

        value_score = parsed.get("value_score")
        if not _is_int(value_score) or not (0 <= value_score <= 100):
            raise ValueError("value_score must be an integer in 0..100")

        offer_type = parsed.get("offer_type")
        if not isinstance(offer_type, str) or offer_type not in OFFER_TYPES:
            raise ValueError(f"Invalid offer_type: {offer_type!r}")

        channel = parsed.get("channel")
        if not isinstance(channel, str) or channel not in CHANNELS:
            raise ValueError(f"Invalid channel: {channel!r}")

        credibility = parsed.get("credibility")
        if not isinstance(credibility, str) or credibility not in _VALID_CREDIBILITIES:
            raise ValueError(f"Invalid credibility: {credibility!r}")

        # Guardrail: never allow AI to upgrade an unverified item to verified.
        baseline_credibility = determine_credibility(item)
        if baseline_credibility == CREDIBILITY_UNVERIFIED:
            credibility = CREDIBILITY_UNVERIFIED

        summary = parsed.get("summary")
        if not isinstance(summary, str) or not summary.strip():
            raise ValueError("summary must be a non-empty string")
        cleaned_summary = " ".join(summary.strip().split())
        if len(cleaned_summary) > 240:
            cleaned_summary = cleaned_summary[:239] + "…"
        if credibility == CREDIBILITY_UNVERIFIED and "待核实" not in cleaned_summary:
            cleaned_summary = f"{cleaned_summary}（待核实）"

        expiring_24h = parsed.get("expiring_24h")
        if not isinstance(expiring_24h, bool):
            raise ValueError("expiring_24h must be a boolean")

        deadline_raw = parsed.get("deadline_at")
        deadline_at: str | None = None
        if deadline_raw is not None:
            deadline_dt = parse_iso_datetime(deadline_raw)
            if deadline_dt is None:
                raise ValueError("deadline_at must be null or a valid ISO-8601 datetime")
            deadline_at = deadline_dt.isoformat()
            if (deadline_dt - now_utc) <= timedelta(hours=24):
                expiring_24h = True

        # Merge deterministic deadline detection if AI omitted an explicit deadline.
        det_deadline, det_expiring = detect_deadline_and_expiry(item, now_utc)
        if deadline_at is None and det_deadline is not None:
            deadline_at = det_deadline
        if det_expiring:
            expiring_24h = True

        return GradeResult(
            value_score=value_score,
            offer_type=offer_type,
            channel=channel,
            credibility=credibility,
            summary=cleaned_summary,
            expiring_24h=expiring_24h,
            deadline_at=deadline_at,
            graded_at=now_utc.isoformat(),
            grade_model=self.config.model,
            grade_source="ai",
        )

    def grade(self, item: Item, *, now: datetime | None = None) -> GradeResult:
        """Grade an item via OpenAI-compatible API, falling back deterministically on any issue."""
        now_utc = _ensure_utc(now or datetime.now(UTC))
        if not self.config.ai_enabled or self.ai_calls_attempted >= self.config.max_items:
            return grade_item_fallback(
                item,
                now=now_utc,
                scoring_profile=self.config.scoring_profile,
            )

        self.ai_calls_attempted += 1
        try:
            req = self.build_request(item, now=now_utc)
            with urllib.request.urlopen(req, timeout=self.config.timeout) as resp:
                raw_bytes = resp.read()
            return self._parse_and_validate_response(raw_bytes, item=item, now_utc=now_utc)
        except (
            urllib.error.URLError,
            urllib.error.HTTPError,
            TimeoutError,
            OSError,
            UnicodeDecodeError,
            json.JSONDecodeError,
            ValueError,
            KeyError,
            TypeError,
        ):
            return grade_item_fallback(
                item,
                now=now_utc,
                scoring_profile=self.config.scoring_profile,
            )
