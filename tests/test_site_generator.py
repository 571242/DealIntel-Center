from __future__ import annotations

import json
from pathlib import Path

from pipeline.audit import RunAudit
from pipeline.channels import CHANNELS, CREDIBILITY_UNVERIFIED, CREDIBILITY_VERIFIED
from pipeline.site_generator import (
    compute_brief_composite_score,
    generate_static_site,
    select_brief_items,
)
from storage.db import StoredItem


def _make_item(idx: int, *, source: str, channel: str, credibility: str) -> StoredItem:
    return StoredItem(
        id=idx,
        source=source,
        canonical_url=f"https://github.com/org/repo-{idx}",
        url=f"https://github.com/org/repo-{idx}",
        title=f"Project {idx}",
        category_hint=channel,
        channel=channel,
        summary=f"Plain-language explanation for item {idx}.",
        credibility=credibility,
        published_at="2026-12-30T00:30:00+00:00",
        raw={},
        first_seen="2026-12-30T00:30:00+00:00",
        last_seen="2026-12-30T00:30:00+00:00",
        expire_at="2027-01-02T00:30:00+00:00",
        status="active",
    )


def test_generate_static_site_brief_channels_and_uncovered_notices(tmp_path: Path) -> None:
    items = [
        _make_item(
            i,
            source="github_trending" if i % 2 == 0 else "rss_github_blog",
            channel="开源项目" if i % 2 == 0 else "AI·科技情报",
            credibility=CREDIBILITY_UNVERIFIED if i == 1 else CREDIBILITY_VERIFIED,
        )
        for i in range(1, 11)
    ]
    audit = RunAudit(
        run_at="2026-12-30T00:30:00+00:00",
        hits=10,
        candidates=10,
        stored=10,
        duplicates=0,
        filtered=0,
        added=10,
        total_sources=2,
        succeeded_sources=2,
        source_coverage=1.0,
        failed_sources=[],
        added_by_source={"github_trending": 5, "rss_github_blog": 5},
    )

    site_dir = tmp_path / "site"
    index_path = generate_static_site(items=items, site_dir=site_dir, audit=audit)

    assert index_path.exists()
    assert (site_dir / "styles.css").exists()
    assert (site_dir / "app.js").exists()
    assert (site_dir / ".nojekyll").exists()
    assert (site_dir / "data.json").exists()
    assert (site_dir / "audit.json").exists()

    html_content = index_path.read_text(encoding="utf-8")
    # Brief is capped at 8 items (target 6-8).
    assert html_content.count('class="brief-card"') == 8
    # Credibility tags including 待核实 appear.
    assert CREDIBILITY_UNVERIFIED in html_content
    assert CREDIBILITY_VERIFIED in html_content
    # Real source URLs appear.
    assert "https://github.com/org/repo-1" in html_content
    # All six channels are rendered.
    for channel in CHANNELS:
        assert channel in html_content
    # Honest uncovered source notices for M2 & M4 are rendered.
    assert "未覆盖源说明" in html_content
    assert "[M2]" in html_content
    assert "[M4]" in html_content

    data = json.loads((site_dir / "data.json").read_text(encoding="utf-8"))
    assert data["brief_count"] == 8
    assert data["total_active"] == 10


def _make_m3_item(
    idx: int,
    *,
    source: str,
    channel: str = "AI·科技情报",
    credibility: str = CREDIBILITY_VERIFIED,
    value_score: int = 50,
    offer_type: str = "直接免费",
    expiring_24h: bool = False,
    graded_at: str | None = "2026-12-30T08:00:00+00:00",
    grade_source: str | None = "ai",
    sources: list[str] | None = None,
    source_urls: dict[str, str] | None = None,
    published_at: str = "2026-12-30T00:30:00+00:00",
) -> StoredItem:
    return StoredItem(
        id=idx,
        source=source,
        canonical_url=f"https://github.com/org/m3-{idx}",
        url=f"https://github.com/org/m3-{idx}",
        title=f"M3 Item {idx}",
        category_hint=channel,
        channel=channel,
        summary=f"Summary for M3 item {idx}.",
        credibility=credibility,
        published_at=published_at,
        raw={},
        first_seen=published_at,
        last_seen=published_at,
        expire_at="2027-01-02T00:30:00+00:00",
        status="active",
        value_score=value_score,
        offer_type=offer_type,
        expiring_24h=expiring_24h,
        graded_at=graded_at,
        grade_source=grade_source,
        sources=sources if sources is not None else [source],
        source_urls=source_urls if source_urls is not None else {},
    )


def test_select_brief_items_composite_score_and_diversity_cap() -> None:
    # Composite score = value_score + (25 if expiring_24h) + min(extra_sources, 3) * 8
    expiring_deal = _make_m3_item(
        1, source="rss_deals", value_score=75, expiring_24h=True
    )  # 75 + 25 = 100
    corroborated = _make_m3_item(
        2,
        source="hotlist_hackernews",
        value_score=82,
        sources=["hotlist_hackernews", "hotlist_v2ex", "hotlist_juejin"],
    )  # 82 + 16 = 98
    single_high = _make_m3_item(
        3, source="github_trending", value_score=92
    )  # 92

    assert (
        compute_brief_composite_score(expiring_deal, scoring_profile="legacy_deal_first") == 100
    )
    assert compute_brief_composite_score(corroborated, scoring_profile="legacy_deal_first") == 98
    assert compute_brief_composite_score(single_high, scoring_profile="legacy_deal_first") == 92

    # Dominant source has 6 very high-scoring items; diversity cap (2) must prevent crowding out.
    items = [
        expiring_deal,
        corroborated,
        single_high,
        _make_m3_item(4, source="github_trending", value_score=91),
        _make_m3_item(5, source="github_trending", value_score=90),
        _make_m3_item(6, source="github_trending", value_score=89),
        _make_m3_item(7, source="github_trending", value_score=88),
        _make_m3_item(8, source="rss_deals", value_score=72),
        _make_m3_item(9, source="hotlist_hackernews", value_score=70),
        _make_m3_item(10, source="hotlist_v2ex", value_score=68),
        _make_m3_item(11, source="hotlist_v2ex", value_score=66),
    ]

    selected = select_brief_items(items, max_items=8, scoring_profile="legacy_deal_first")
    assert len(selected) == 8
    # Top 3 ordered by composite score: expiring (100) > corroborated (98) > single_high (92)
    assert [item.id for item in selected[:3]] == [1, 2, 3]
    # Per-source cap of 2 prevents github_trending from taking more than 2 slots.
    gh_count = sum(1 for item in selected if item.source == "github_trending")
    assert gh_count == 2
    # All 4 sources are represented.
    assert {item.source for item in selected} == {
        "rss_deals",
        "hotlist_hackernews",
        "github_trending",
        "hotlist_v2ex",
    }

    # When only 2 sources exist with 10 items, Pass 2 backfills up to 8 without fabricating.
    two_source_items = [
        _make_m3_item(i, source="src_a", value_score=95 - i) for i in range(1, 8)
    ] + [_make_m3_item(i, source="src_b", value_score=70 - (i - 8)) for i in range(8, 11)]
    backfilled = select_brief_items(two_source_items, max_items=8)
    assert len(backfilled) == 8
    assert sum(1 for item in backfilled if item.source == "src_b") >= 2


def test_select_brief_items_legacy_fallback_round_robin_by_recency() -> None:
    # Legacy items have no M3 grading metadata, default score 50, not expiring, single source.
    items = [
        _make_m3_item(
            1,
            source="src_a",
            graded_at=None,
            grade_source=None,
            published_at="2026-12-30T01:00:00+00:00",
        ),
        _make_m3_item(
            2,
            source="src_a",
            graded_at=None,
            grade_source=None,
            published_at="2026-12-30T05:00:00+00:00",
        ),
        _make_m3_item(
            3,
            source="src_b",
            graded_at=None,
            grade_source=None,
            published_at="2026-12-30T04:00:00+00:00",
        ),
        _make_m3_item(
            4,
            source="src_b",
            graded_at=None,
            grade_source=None,
            published_at="2026-12-30T02:00:00+00:00",
        ),
        _make_m3_item(
            5,
            source="src_a",
            graded_at=None,
            grade_source=None,
            published_at="2026-12-30T03:00:00+00:00",
        ),
    ]
    selected = select_brief_items(items, max_items=4)
    # Round-robin by recency: newest from src_a (id=2), newest from src_b (id=3),
    # next from src_a (id=5), next from src_b (id=4).
    assert [item.id for item in selected] == [2, 3, 5, 4]


def test_generate_static_site_m3_badges_legacy_guard_and_m3_copy(tmp_path: Path) -> None:
    graded_merged = _make_m3_item(
        1,
        source="hotlist_hackernews",
        channel="真免费羊毛",
        value_score=91,
        offer_type="条件免费",
        expiring_24h=True,
        sources=["hotlist_hackernews", "hotlist_v2ex"],
        source_urls={
            "hotlist_hackernews": "https://news.ycombinator.com/item?id=101",
            "hotlist_v2ex": "https://v2ex.com/t/101",
        },
    )
    legacy_ungraded = _make_m3_item(
        2,
        source="github_trending",
        channel="开源项目",
        credibility=CREDIBILITY_UNVERIFIED,
        value_score=50,
        offer_type="直接免费",
        expiring_24h=False,
        graded_at=None,
        grade_source=None,
    )

    audit = RunAudit(
        run_at="2026-12-30T08:30:00+00:00",
        hits=20,
        candidates=12,
        stored=2,
        duplicates=4,
        filtered=4,
        blockword_filtered=3,
        added=2,
        ai_graded=1,
        ai_cache_hits=2,
        fallback_graded=1,
        expiring_soon=1,
        total_sources=3,
        succeeded_sources=3,
        source_coverage=1.0,
    )

    site_dir = tmp_path / "site"
    index_path = generate_static_site(
        items=[legacy_ungraded, graded_merged],
        site_dir=site_dir,
        audit=audit,
        scoring_profile="legacy_deal_first",
    )
    html_text = index_path.read_text(encoding="utf-8")

    # Graded & merged item renders all M3 badges in brief and channel sections.
    assert "条件免费" in html_text
    assert "价值 91" in html_text
    assert "24h 临期" in html_text
    assert "2 源合并" in html_text
    assert "https://v2ex.com/t/101" in html_text

    # Legacy ungraded item must NOT fabricate default score 50 or default offer_type 直接免费.
    assert "价值 50" not in html_text
    assert '<span class="badge badge-offer">直接免费</span>' not in html_text
    assert CREDIBILITY_UNVERIFIED in html_text

    # M3 copy, health bar pills, empty states, uncovered notice, and footer.
    assert "屏蔽词：3" in html_text
    assert "24h 临期：1" in html_text
    assert "分级：AI 1 / 缓存 2 / 规则 1" in html_text
    assert "本轮 M3 采集与分级后暂无该频道条目" in html_text
    assert "当前为 M3 处理层阶段" in html_text
    assert "M2 热榜层" in html_text
    assert "未覆盖源说明" in html_text
    assert "DealIntel Center · M3 静态情报站" in html_text

    # data.json & audit.json are additive and backward-compatible.
    data = json.loads((site_dir / "data.json").read_text(encoding="utf-8"))
    assert data["scoring_profile"] == "legacy_deal_first"
    assert data["expiring_24h_count"] == 1
    assert data["expiring_soon"] == 1
    assert data["brief"][0]["id"] == 1
    assert data["brief"][0]["composite_score"] == 91 + 25 + 8

    audit_json = json.loads((site_dir / "audit.json").read_text(encoding="utf-8"))
    assert audit_json["blockword_filtered"] == 3
    assert audit_json["ai_graded"] == 1
    assert audit_json["ai_cache_hits"] == 2
    assert audit_json["cache_reused"] == 2
    assert audit_json["expiring_soon"] == 1
    assert audit_json["expiring_24h_count"] == 1

