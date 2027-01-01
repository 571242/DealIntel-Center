from __future__ import annotations

import json
from datetime import UTC, datetime
from pathlib import Path

from collectors.base import BaseCollector
from collectors.models import CollectorResult, Item
from pipeline.channels import CREDIBILITY_UNVERIFIED, determine_credibility
from pipeline.normalize import normalize_url
from pipeline.runner import PipelineConfig, run_pipeline
from storage.db import SQLiteStorage


class _StaticCollector(BaseCollector):
    def __init__(self, source_name: str, items: list[Item], error: str | None = None) -> None:
        self.source_name = source_name
        self._items = items
        self._error = error

    def collect(self) -> CollectorResult:
        return CollectorResult(
            source_name=self.source_name,
            items=list(self._items),
            error=self._error,
            fetched_at="2026-12-30T00:30:00+00:00",
        )


def test_normalize_url_strips_tracking_and_rejects_invalid() -> None:
    assert (
        normalize_url("HTTPS://Docs.Python.Org/3.12/whatsnew/?utm_source=hn&b=2&a=1&ref=x#top")
        == "https://docs.python.org/3.12/whatsnew?a=1&b=2"
    )
    assert normalize_url("javascript:alert(1)") is None
    assert normalize_url("https://example.com/fake") is None
    assert normalize_url("") is None


def test_credibility_marks_incomplete_or_unverified_items() -> None:
    incomplete = Item(
        title="No details",
        url="https://github.blog/changelog/",
        source="rss_test",
        category_hint="AI·科技情报",
        published_at=None,
        raw={"description": "", "verified_source": True},
    )
    assert determine_credibility(incomplete) == CREDIBILITY_UNVERIFIED

    unverified_source = Item(
        title="Unverified rumor",
        url="https://github.blog/post/",
        source="rss_custom",
        category_hint="真免费羊毛",
        published_at="2026-12-30T00:00:00+00:00",
        raw={"description": "Might be free", "verified_source": False},
    )
    assert determine_credibility(unverified_source) == CREDIBILITY_UNVERIFIED


def test_run_pipeline_metrics_dedup_audit_and_partial_failure(tmp_path: Path) -> None:
    items_ok = [
        Item(
            title="astral-sh/uv",
            url="https://github.com/astral-sh/uv?utm_source=trending",
            source="github_trending",
            category_hint="开源项目",
            published_at="2026-12-30T00:30:00+00:00",
            raw={"description": "Fast Python package manager", "stars": 45120},
        ),
        # Duplicate of above after canonical URL normalization
        Item(
            title="astral-sh/uv duplicate",
            url="https://github.com/astral-sh/uv/",
            source="github_trending",
            category_hint="开源项目",
            published_at="2026-12-30T00:30:00+00:00",
            raw={"description": "Duplicate entry"},
        ),
        # Invalid placeholder URL -> filtered
        Item(
            title="Fake link",
            url="https://example.com/fake-deal",
            source="github_trending",
            category_hint="真免费羊毛",
            published_at="2026-12-30T00:30:00+00:00",
            raw={"description": "Should be filtered"},
        ),
    ]

    collectors = [
        _StaticCollector("github_trending", items_ok),
        _StaticCollector("rss_broken", [], error="HTTP error 503 fetching feed.invalid"),
    ]
    config = PipelineConfig(
        db_path=tmp_path / "storage" / "dealintel.db",
        cache_dir=tmp_path / "storage" / "cache",
        audit_dir=tmp_path / "storage" / "runs",
        site_dir=tmp_path / "site",
    )

    audit = run_pipeline(
        config,
        collectors=collectors,
        now=datetime(2026, 12, 30, 0, 30, tzinfo=UTC),
    )

    assert audit.status == "partial_failure"
    assert audit.hits == 3
    assert audit.filtered == 1
    assert audit.duplicates == 1
    assert audit.candidates == 1
    assert audit.added == 1
    assert audit.stored == 1
    assert audit.source_coverage == 0.5
    assert audit.failed_sources == ["rss_broken"]
    assert audit.added_by_source == {"github_trending": 1}

    latest_json = json.loads((config.audit_dir / "latest-run.json").read_text(encoding="utf-8"))
    required_keys = (
        "hits",
        "candidates",
        "stored",
        "duplicates",
        "filtered",
        "added",
        "source_coverage",
        "failed_sources",
    )
    for key in required_keys:
        assert key in latest_json

    latest_md = (config.audit_dir / "latest-run.md").read_text(encoding="utf-8")
    assert "| hits | 3 |" in latest_md
    assert "rss_broken" in latest_md

    # Second identical run should mark the stored item as duplicate and added == 0.
    audit2 = run_pipeline(
        config,
        collectors=collectors,
        now=datetime(2026, 12, 30, 1, 30, tzinfo=UTC),
    )
    assert audit2.added == 0
    assert audit2.duplicates == 2
    assert audit2.stored == 1

    storage = SQLiteStorage(config.db_path)
    assert storage.count_items("active") == 1
