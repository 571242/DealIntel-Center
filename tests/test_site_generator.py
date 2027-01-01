from __future__ import annotations

import json
from pathlib import Path

from pipeline.audit import RunAudit
from pipeline.channels import CHANNELS, CREDIBILITY_UNVERIFIED, CREDIBILITY_VERIFIED
from pipeline.site_generator import generate_static_site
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
