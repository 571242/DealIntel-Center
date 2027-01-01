from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

from collectors.base import BaseCollector
from collectors.models import CollectorResult, Item
from pipeline.channels import CHANNELS, CREDIBILITY_VERIFIED
from pipeline.cli import _build_parser
from pipeline.grader import (
    DEFAULT_SCORING_PROFILE,
    NEWS_CHANNELS,
    SCORING_PROFILE_FRESH_NEWS_FIRST,
    SCORING_PROFILE_LEGACY_DEAL_FIRST,
    GraderConfig,
    ItemGrader,
    _build_system_prompt,
    _score_value_fallback,
    grade_item_fallback,
    is_deal_discussion,
    normalize_scoring_profile,
)
from pipeline.runner import PipelineConfig, run_pipeline
from pipeline.site_generator import (
    BRIEF_EXPIRING_24H_BOOST,
    FRESH_DEAL_DECAY_24H,
    FRESH_DEAL_DECAY_48H,
    FRESH_DEAL_DISCUSSION_PENALTY,
    FRESH_EXPIRING_24H_BOOST,
    FRESH_NEWS_BOOST_6H,
    FRESH_NEWS_BOOST_24H,
    FRESH_NEWS_DECAY_24H,
    FRESH_NEWS_DECAY_48H,
    compute_brief_composite_score,
    generate_static_site,
    select_brief_items,
)
from storage.db import StoredItem

BENCHMARK_NOW = datetime(2026, 12, 31, 8, 30, tzinfo=UTC)


def _iso_hours_ago(hours: float, now: datetime = BENCHMARK_NOW) -> str:
    return (now - timedelta(hours=hours)).isoformat()


def _build_12_item_benchmark_fixture(now: datetime = BENCHMARK_NOW) -> list[Item]:
    """Build a deterministic 12-item mixed benchmark (6 fresh 1-6h news + 6 36-60h deals)."""
    return [
        # --- 6 fresh news items (1-6h old) ---
        Item(
            title="DeepSeek releases open-weights reasoning model R2",
            url="https://github.com/deepseek-ai/DeepSeek-R2",
            source="github_trending",
            category_hint="模型动态",
            published_at=_iso_hours_ago(1.5, now),
            raw={"description": "New open-weights reasoning model release", "stars": 2500},
        ),
        Item(
            title="Anthropic ships Claude 4.5 tool-use update for developers",
            url="https://www.anthropic.com/news/claude-4-5-tools",
            source="rss_anthropic",
            category_hint="模型动态",
            published_at=_iso_hours_ago(2.0, now),
            raw={"description": "Improved structured outputs and lower latency"},
        ),
        Item(
            title="astral-sh/uv 0.7 adds workspace lockfile acceleration",
            url="https://github.com/astral-sh/uv/releases/tag/0.7.0",
            source="github_trending",
            category_hint="开源项目",
            published_at=_iso_hours_ago(3.0, now),
            raw={"description": "Fast Python package manager release", "stars": 1500},
        ),
        Item(
            title="Linux 6.14 kernel lands major scheduler improvements",
            url="https://lwn.net/Articles/999001/",
            source="hotlist_hackernews",
            category_hint="AI·科技情报",
            published_at=_iso_hours_ago(3.5, now),
            raw={
                "description": "Kernel scheduler throughput benchmarks",
                "rank": 8,
                "comments": 45,
            },
        ),
        Item(
            title="OpenAI publishes new eval benchmark for coding agents",
            url="https://openai.com/index/coding-agent-evals/",
            source="rss_openai",
            category_hint="AI·科技情报",
            published_at=_iso_hours_ago(4.5, now),
            raw={"description": "Reproducible coding benchmark suite"},
        ),
        Item(
            title="vLLM 0.8 cuts FP8 inference memory overhead by 30%",
            url="https://github.com/vllm-project/vllm/releases/tag/v0.8.0",
            source="hotlist_juejin",
            category_hint="开源项目",
            published_at=_iso_hours_ago(5.5, now),
            raw={"description": "Open-source inference engine update", "rank": 9},
        ),
        # --- 6 older deals & deal discussions (36-60h old, expiring_24h + high comments) ---
        Item(
            title="某云新人免费额度讨论帖：大家还能领吗？今日截止",
            url="https://v2ex.com/t/100001",
            source="hotlist_v2ex",
            category_hint="真免费羊毛",
            published_at=_iso_hours_ago(36.0, now),
            raw={
                "description": "讨论帖：免费领取最后一天，大家怎么看？",
                "rank": 4,
                "comments": 140,
            },
        ),
        Item(
            title="双十一云服务器特价值得买吗？限时24小时讨论",
            url="https://v2ex.com/t/100002",
            source="hotlist_v2ex",
            category_hint="付费优惠",
            published_at=_iso_hours_ago(40.0, now),
            raw={
                "description": "求助：这个 50% off 优惠券靠谱吗？即将截止",
                "rank": 6,
                "comments": 180,
            },
        ),
        Item(
            title="Epic Games 喜加一免费领取：旧款独立游戏今日截止",
            url="https://store.epicgames.com/en-US/p/old-indie-game",
            source="rss_deals",
            category_hint="游戏限免",
            published_at=_iso_hours_ago(44.0, now),
            raw={"description": "直接免费领取，24小时内截止", "comments": 110},
        ),
        Item(
            title="Should I buy this $5/yr VPS deal? Ends today megathread",
            url="https://lowendtalk.com/discussion/9001",
            source="rss_deals",
            category_hint="付费优惠",
            published_at=_iso_hours_ago(48.0, now),
            raw={"description": "Deal discussion thread, flash sale ends today", "comments": 160},
        ),
        Item(
            title="AI 会员合租拼车求助：免费白嫖额度怎么领？最后一天",
            url="https://linux.do/t/topic/8001",
            source="hotlist_sspai",
            category_hint="真免费羊毛",
            published_at=_iso_hours_ago(54.0, now),
            raw={"description": "求拼车，24h内过期，有人买过吗？", "rank": 5, "comments": 130},
        ),
        Item(
            title="老牌网盘限免直领：免费领取 100GB 空间今晚截止",
            url="https://sspai.com/post/90002",
            source="hotlist_sspai",
            category_hint="真免费羊毛",
            published_at=_iso_hours_ago(60.0, now),
            raw={"description": "直接免费领取，今晚截止", "rank": 7, "comments": 120},
        ),
    ]


def _grade_to_stored_items(
    items: list[Item],
    *,
    now: datetime,
    scoring_profile: str,
) -> list[StoredItem]:
    stored: list[StoredItem] = []
    for idx, item in enumerate(items, start=1):
        grade = grade_item_fallback(item, now=now, scoring_profile=scoring_profile)
        pub = item.published_at or now.isoformat()
        stored.append(
            StoredItem(
                id=idx,
                source=item.source,
                canonical_url=item.url,
                url=item.url,
                title=item.title,
                category_hint=item.category_hint,
                channel=grade.channel,
                summary=grade.summary,
                credibility=grade.credibility,
                published_at=pub,
                raw=dict(item.raw),
                first_seen=pub,
                last_seen=pub,
                expire_at=(now + timedelta(hours=72)).isoformat(),
                status="active",
                value_score=grade.value_score,
                offer_type=grade.offer_type,
                expiring_24h=grade.expiring_24h,
                deadline_at=grade.deadline_at,
                graded_at=grade.graded_at,
                grade_model=grade.grade_model,
                grade_source=grade.grade_source,
            )
        )
    return stored


def test_12_item_benchmark_fresh_news_first_vs_legacy_deal_first() -> None:
    fixture = _build_12_item_benchmark_fixture(BENCHMARK_NOW)

    # fresh_news_first must place at least 6 of 8 top brief slots on fresh news (<= 24h)
    fresh_stored = _grade_to_stored_items(
        fixture,
        now=BENCHMARK_NOW,
        scoring_profile=SCORING_PROFILE_FRESH_NEWS_FIRST,
    )
    fresh_brief = select_brief_items(
        fresh_stored,
        max_items=8,
        now=BENCHMARK_NOW,
        scoring_profile=SCORING_PROFILE_FRESH_NEWS_FIRST,
    )
    assert len(fresh_brief) == 8
    fresh_news_count = sum(1 for item in fresh_brief if item.channel in NEWS_CHANNELS)
    assert fresh_news_count >= 6
    # All 6 fresh news items should occupy the top 6 slots ahead of older deals/discussions.
    assert all(item.channel in NEWS_CHANNELS for item in fresh_brief[:6])

    # legacy_deal_first must reproduce the 2-of-8 fresh-news baseline
    legacy_stored = _grade_to_stored_items(
        fixture,
        now=BENCHMARK_NOW,
        scoring_profile=SCORING_PROFILE_LEGACY_DEAL_FIRST,
    )
    legacy_brief = select_brief_items(
        legacy_stored,
        max_items=8,
        now=BENCHMARK_NOW,
        scoring_profile=SCORING_PROFILE_LEGACY_DEAL_FIRST,
    )
    assert len(legacy_brief) == 8
    legacy_news_count = sum(1 for item in legacy_brief if item.channel in NEWS_CHANNELS)
    assert legacy_news_count == 2


def test_time_decay_tiers_in_composite_score() -> None:
    def _news_item(idx: int, hours_ago: float) -> StoredItem:
        pub = _iso_hours_ago(hours_ago, BENCHMARK_NOW)
        return StoredItem(
            id=idx,
            source="rss_tech",
            canonical_url=f"https://news.example.org/{idx}",
            url=f"https://news.example.org/{idx}",
            title=f"Tech release {idx}",
            category_hint="AI·科技情报",
            channel="AI·科技情报",
            summary="New release summary.",
            credibility=CREDIBILITY_VERIFIED,
            published_at=pub,
            raw={},
            first_seen=pub,
            last_seen=pub,
            expire_at=(BENCHMARK_NOW + timedelta(hours=72)).isoformat(),
            status="active",
            value_score=70,
            graded_at=BENCHMARK_NOW.isoformat(),
            grade_source="fallback",
        )

    news_3h = _news_item(1, 3.0)
    news_12h = _news_item(2, 12.0)
    news_36h = _news_item(3, 36.0)
    news_60h = _news_item(4, 60.0)

    assert (
        compute_brief_composite_score(
            news_3h, now=BENCHMARK_NOW, scoring_profile=SCORING_PROFILE_FRESH_NEWS_FIRST
        )
        == 70 + FRESH_NEWS_BOOST_6H
    )
    assert (
        compute_brief_composite_score(
            news_12h, now=BENCHMARK_NOW, scoring_profile=SCORING_PROFILE_FRESH_NEWS_FIRST
        )
        == 70 + FRESH_NEWS_BOOST_24H
    )
    assert (
        compute_brief_composite_score(
            news_36h, now=BENCHMARK_NOW, scoring_profile=SCORING_PROFILE_FRESH_NEWS_FIRST
        )
        == 70 + FRESH_NEWS_DECAY_24H
    )
    assert (
        compute_brief_composite_score(
            news_60h, now=BENCHMARK_NOW, scoring_profile=SCORING_PROFILE_FRESH_NEWS_FIRST
        )
        == 70 + FRESH_NEWS_DECAY_48H
    )

    # Old deal decays past 24h and 48h, and expiring_24h boost is capped at FRESH_EXPIRING_24H_BOOST
    deal_36h = StoredItem(
        id=5,
        source="rss_deals",
        canonical_url="https://deals.example.org/5",
        url="https://deals.example.org/5",
        title="Cloud storage 50% off",
        category_hint="付费优惠",
        channel="付费优惠",
        summary="Direct vendor discount.",
        credibility=CREDIBILITY_VERIFIED,
        published_at=_iso_hours_ago(36.0, BENCHMARK_NOW),
        raw={},
        first_seen=_iso_hours_ago(36.0, BENCHMARK_NOW),
        last_seen=_iso_hours_ago(36.0, BENCHMARK_NOW),
        expire_at=(BENCHMARK_NOW + timedelta(hours=12)).isoformat(),
        status="active",
        value_score=70,
        expiring_24h=True,
        graded_at=BENCHMARK_NOW.isoformat(),
        grade_source="fallback",
    )
    deal_60h = StoredItem(
        id=6,
        source="rss_deals",
        canonical_url="https://deals.example.org/6",
        url="https://deals.example.org/6",
        title="Cloud storage 50% off older",
        category_hint="付费优惠",
        channel="付费优惠",
        summary="Direct vendor discount.",
        credibility=CREDIBILITY_VERIFIED,
        published_at=_iso_hours_ago(60.0, BENCHMARK_NOW),
        raw={},
        first_seen=_iso_hours_ago(60.0, BENCHMARK_NOW),
        last_seen=_iso_hours_ago(60.0, BENCHMARK_NOW),
        expire_at=(BENCHMARK_NOW + timedelta(hours=12)).isoformat(),
        status="active",
        value_score=70,
        expiring_24h=True,
        graded_at=BENCHMARK_NOW.isoformat(),
        grade_source="fallback",
    )
    assert (
        compute_brief_composite_score(
            deal_36h, now=BENCHMARK_NOW, scoring_profile=SCORING_PROFILE_FRESH_NEWS_FIRST
        )
        == 70 + FRESH_EXPIRING_24H_BOOST + FRESH_DEAL_DECAY_24H
    )
    assert (
        compute_brief_composite_score(
            deal_60h, now=BENCHMARK_NOW, scoring_profile=SCORING_PROFILE_FRESH_NEWS_FIRST
        )
        == 70 + FRESH_EXPIRING_24H_BOOST + FRESH_DEAL_DECAY_48H
    )
    assert (
        compute_brief_composite_score(
            deal_36h, now=BENCHMARK_NOW, scoring_profile=SCORING_PROFILE_LEGACY_DEAL_FIRST
        )
        == 70 + BRIEF_EXPIRING_24H_BOOST
    )


def test_deal_discussion_detection_and_penalty() -> None:
    # Positive detections
    assert is_deal_discussion(
        title="双十一云服务器值得买吗？",
        channel="付费优惠",
    )
    assert is_deal_discussion(
        title="Should I buy this VPS promo?",
        channel="付费优惠",
    )
    assert is_deal_discussion(
        title="某云免费额度",
        description="讨论帖：大家还能领吗",
        channel="真免费羊毛",
    )
    assert is_deal_discussion(
        title="Direct deal post",
        channel="真免费羊毛",
        raw={"comments": 80},
    )
    assert is_deal_discussion(
        title="Community chatter",
        channel="AI·科技情报",
        raw={"is_discussion": True},
    )

    # Negative detections (must not false-positive on tech news or clean direct deals)
    assert not is_deal_discussion(
        title="Why is Rust faster than C++?",
        description="Compiler architecture deep dive",
        channel="AI·科技情报",
        raw={"comments": 220},
    )
    assert not is_deal_discussion(
        title="Epic Games: Hades 限时免费领取",
        description="官方限免直领",
        channel="游戏限免",
        raw={"comments": 12},
    )

    # Deal discussion gets penalized and receives zero expiring_24h boost
    discussion_item = StoredItem(
        id=10,
        source="hotlist_v2ex",
        canonical_url="https://v2ex.com/t/555",
        url="https://v2ex.com/t/555",
        title="这个云服务器优惠值得买吗？",
        category_hint="付费优惠",
        channel="付费优惠",
        summary="求助讨论。",
        credibility=CREDIBILITY_VERIFIED,
        published_at=_iso_hours_ago(3.0, BENCHMARK_NOW),
        raw={"comments": 90},
        first_seen=_iso_hours_ago(3.0, BENCHMARK_NOW),
        last_seen=_iso_hours_ago(3.0, BENCHMARK_NOW),
        expire_at=(BENCHMARK_NOW + timedelta(hours=10)).isoformat(),
        status="active",
        value_score=75,
        expiring_24h=True,
        graded_at=BENCHMARK_NOW.isoformat(),
        grade_source="ai",
    )
    fresh_news_item = StoredItem(
        id=11,
        source="rss_tech",
        canonical_url="https://openai.com/index/new-release",
        url="https://openai.com/index/new-release",
        title="OpenAI releases new model weights",
        category_hint="模型动态",
        channel="模型动态",
        summary="New model release.",
        credibility=CREDIBILITY_VERIFIED,
        published_at=_iso_hours_ago(3.0, BENCHMARK_NOW),
        raw={},
        first_seen=_iso_hours_ago(3.0, BENCHMARK_NOW),
        last_seen=_iso_hours_ago(3.0, BENCHMARK_NOW),
        expire_at=(BENCHMARK_NOW + timedelta(hours=72)).isoformat(),
        status="active",
        value_score=75,
        expiring_24h=False,
        graded_at=BENCHMARK_NOW.isoformat(),
        grade_source="ai",
    )

    disc_score = compute_brief_composite_score(
        discussion_item,
        now=BENCHMARK_NOW,
        scoring_profile=SCORING_PROFILE_FRESH_NEWS_FIRST,
    )
    news_score = compute_brief_composite_score(
        fresh_news_item,
        now=BENCHMARK_NOW,
        scoring_profile=SCORING_PROFILE_FRESH_NEWS_FIRST,
    )
    assert disc_score == 75 - FRESH_DEAL_DISCUSSION_PENALTY
    assert news_score == 75 + FRESH_NEWS_BOOST_6H
    assert news_score > disc_score


def test_fallback_value_score_comment_capping_and_recency() -> None:
    deal_low_comments = Item(
        title="Cloud credit freebie",
        url="https://deals.example.org/1",
        source="rss_deals",
        category_hint="真免费羊毛",
        published_at=_iso_hours_ago(3.0, BENCHMARK_NOW),
        raw={"description": "直接免费领取", "comments": 5},
    )
    deal_high_comments = Item(
        title="Cloud credit freebie",
        url="https://deals.example.org/2",
        source="rss_deals",
        category_hint="真免费羊毛",
        published_at=_iso_hours_ago(3.0, BENCHMARK_NOW),
        raw={"description": "直接免费领取", "comments": 150},
    )

    # Under legacy_deal_first, 150 comments adds +6 over 5 comments
    legacy_low = _score_value_fallback(
        deal_low_comments,
        offer_type="直接免费",
        credibility=CREDIBILITY_VERIFIED,
        expiring_24h=True,
        channel="真免费羊毛",
        now=BENCHMARK_NOW,
        scoring_profile=SCORING_PROFILE_LEGACY_DEAL_FIRST,
    )
    legacy_high = _score_value_fallback(
        deal_high_comments,
        offer_type="直接免费",
        credibility=CREDIBILITY_VERIFIED,
        expiring_24h=True,
        channel="真免费羊毛",
        now=BENCHMARK_NOW,
        scoring_profile=SCORING_PROFILE_LEGACY_DEAL_FIRST,
    )
    assert legacy_high - legacy_low == 6

    # Under fresh_news_first, high-comment deal chatter does NOT inflate score (it penalizes)
    fresh_low = _score_value_fallback(
        deal_low_comments,
        offer_type="直接免费",
        credibility=CREDIBILITY_VERIFIED,
        expiring_24h=True,
        channel="真免费羊毛",
        now=BENCHMARK_NOW,
        scoring_profile=SCORING_PROFILE_FRESH_NEWS_FIRST,
    )
    fresh_high = _score_value_fallback(
        deal_high_comments,
        offer_type="直接免费",
        credibility=CREDIBILITY_VERIFIED,
        expiring_24h=True,
        channel="真免费羊毛",
        now=BENCHMARK_NOW,
        scoring_profile=SCORING_PROFILE_FRESH_NEWS_FIRST,
    )
    assert fresh_high < fresh_low
    assert fresh_low < legacy_low


def test_ai_system_prompt_switches_by_profile_with_same_schema() -> None:
    fresh_prompt = _build_system_prompt(SCORING_PROFILE_FRESH_NEWS_FIRST)
    legacy_prompt = _build_system_prompt(SCORING_PROFILE_LEGACY_DEAL_FIRST)

    assert "fresh_news_first" in fresh_prompt
    assert "fresh_news_first" not in legacy_prompt

    for required_field in (
        "value_score",
        "offer_type",
        "channel",
        "credibility",
        "summary",
        "expiring_24h",
        "deadline_at",
    ):
        assert required_field in fresh_prompt
        assert required_field in legacy_prompt

    item = Item(
        title="New LLM release",
        url="https://openai.com/news/llm",
        source="rss_openai",
        category_hint="模型动态",
        published_at=BENCHMARK_NOW.isoformat(),
        raw={"description": "Release notes"},
    )
    grader_fresh = ItemGrader(
        GraderConfig(api_key="sk-test", scoring_profile=SCORING_PROFILE_FRESH_NEWS_FIRST)
    )
    grader_legacy = ItemGrader(
        GraderConfig(api_key="sk-test", scoring_profile=SCORING_PROFILE_LEGACY_DEAL_FIRST)
    )
    req_fresh = json.loads(grader_fresh.build_request(item, now=BENCHMARK_NOW).data.decode("utf-8"))
    req_legacy = json.loads(
        grader_legacy.build_request(item, now=BENCHMARK_NOW).data.decode("utf-8")
    )
    assert req_fresh["messages"][0]["content"] == fresh_prompt
    assert req_legacy["messages"][0]["content"] == legacy_prompt


def test_cli_and_config_scoring_profile_wiring(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("DEALINTEL_SCORING_PROFILE", raising=False)
    parser = _build_parser()
    assert parser.parse_args(["run"]).scoring_profile == DEFAULT_SCORING_PROFILE
    assert parser.parse_args(["render"]).scoring_profile == DEFAULT_SCORING_PROFILE

    assert (
        parser.parse_args(["run", "--scoring-profile", "legacy_deal_first"]).scoring_profile
        == SCORING_PROFILE_LEGACY_DEAL_FIRST
    )
    assert (
        parser.parse_args(["render", "--scoring-profile", "legacy_deal_first"]).scoring_profile
        == SCORING_PROFILE_LEGACY_DEAL_FIRST
    )

    monkeypatch.setenv("DEALINTEL_SCORING_PROFILE", "legacy_deal_first")
    parser_env = _build_parser()
    assert parser_env.parse_args(["run"]).scoring_profile == SCORING_PROFILE_LEGACY_DEAL_FIRST
    assert parser_env.parse_args(["render"]).scoring_profile == SCORING_PROFILE_LEGACY_DEAL_FIRST

    with pytest.raises(ValueError, match="Invalid scoring_profile"):
        normalize_scoring_profile("unknown_profile")


def test_low_news_day_backfills_real_deals_and_records_profile_metadata(tmp_path: Path) -> None:
    class _StaticCollector(BaseCollector):
        def __init__(self, source_name: str, items: list[Item]) -> None:
            self.source_name = source_name
            self._items = items

        def collect(self) -> CollectorResult:
            return CollectorResult(
                source_name=self.source_name,
                items=list(self._items),
                fetched_at=BENCHMARK_NOW.isoformat(),
            )

    # Only 2 fresh news items + 6 older deal items -> brief must return 8 real items (no fake items)
    items = [
        Item(
            title="Breaking open-source compiler release",
            url="https://github.com/org/compiler-v2",
            source="github_trending",
            category_hint="开源项目",
            published_at=_iso_hours_ago(2.0, BENCHMARK_NOW),
            raw={"description": "New compiler release", "stars": 1200},
        ),
        Item(
            title="New multimodal model API launch",
            url="https://openai.com/news/multimodal-v2",
            source="rss_openai",
            category_hint="模型动态",
            published_at=_iso_hours_ago(4.0, BENCHMARK_NOW),
            raw={"description": "Model update"},
        ),
        *[
            Item(
                title=f"Cloud deal offer #{idx} 50% off",
                url=f"https://deals.example.org/offer-{idx}",
                source=f"rss_deals_{idx % 3}",
                category_hint="付费优惠" if idx % 2 == 0 else "真免费羊毛",
                published_at=_iso_hours_ago(36.0 + idx, BENCHMARK_NOW),
                raw={"description": f"Discount deal #{idx}"},
            )
            for idx in range(1, 7)
        ],
    ]

    config = PipelineConfig(
        db_path=tmp_path / "storage" / "dealintel.db",
        cache_dir=tmp_path / "storage" / "cache",
        audit_dir=tmp_path / "storage" / "runs",
        site_dir=tmp_path / "site",
        scoring_profile=SCORING_PROFILE_FRESH_NEWS_FIRST,
    )
    run_pipeline(
        config,
        collectors=[_StaticCollector("mixed_source", items)],
        now=BENCHMARK_NOW,
    )

    data = json.loads((config.site_dir / "data.json").read_text(encoding="utf-8"))
    assert data["scoring_profile"] == SCORING_PROFILE_FRESH_NEWS_FIRST
    assert data["brief_count"] == 8
    assert len(data["brief"]) == 8
    # Both fresh news items rank at the very top, followed by 6 backfilled real deals.
    assert {entry["channel"] for entry in data["brief"][:2]} == {"开源项目", "模型动态"}

    # All 6 channels remain rendered in the static site HTML.
    html_text = (config.site_dir / "index.html").read_text(encoding="utf-8")
    for channel in CHANNELS:
        assert channel in html_text


def test_generate_static_site_records_scoring_profile_in_data_json(tmp_path: Path) -> None:
    fixture = _build_12_item_benchmark_fixture(BENCHMARK_NOW)
    stored = _grade_to_stored_items(
        fixture,
        now=BENCHMARK_NOW,
        scoring_profile=SCORING_PROFILE_FRESH_NEWS_FIRST,
    )
    site_dir = tmp_path / "site"
    generate_static_site(
        items=stored,
        site_dir=site_dir,
        generated_at=BENCHMARK_NOW.isoformat(),
        now=BENCHMARK_NOW,
        scoring_profile=SCORING_PROFILE_FRESH_NEWS_FIRST,
    )
    data: dict[str, Any] = json.loads((site_dir / "data.json").read_text(encoding="utf-8"))
    assert data["scoring_profile"] == SCORING_PROFILE_FRESH_NEWS_FIRST
    assert data["brief_count"] == 8
    assert sum(1 for row in data["brief"] if row["channel"] in NEWS_CHANNELS) >= 6
