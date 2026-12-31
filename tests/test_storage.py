from __future__ import annotations

from datetime import UTC, datetime, timedelta
from pathlib import Path

from storage.db import SQLiteStorage


def test_sqlite_upsert_dedup_and_expiry_archiving(tmp_path: Path) -> None:
    db_path = tmp_path / "dealintel.db"
    storage = SQLiteStorage(db_path, default_ttl_hours=24)

    t0 = datetime(2026, 12, 28, 8, 30, tzinfo=UTC)
    first = storage.upsert_item(
        source="github_trending",
        canonical_url="https://github.com/astral-sh/uv",
        url="https://github.com/astral-sh/uv",
        title="astral-sh/uv",
        category_hint="开源项目",
        channel="开源项目",
        summary="Fast Python package manager.",
        credibility="来源直采",
        published_at=t0.isoformat(),
        raw={"stars": 45000},
        now=t0,
        expire_at=t0 + timedelta(hours=12),
    )
    assert first.is_new is True
    assert first.reactivated is False

    # Same (source, canonical_url) updates last_seen while preserving first_seen.
    t1 = t0 + timedelta(hours=4)
    second = storage.upsert_item(
        source="github_trending",
        canonical_url="https://github.com/astral-sh/uv",
        url="https://github.com/astral-sh/uv",
        title="astral-sh/uv (updated)",
        category_hint="开源项目",
        channel="开源项目",
        summary="Fast Python package manager.",
        credibility="来源直采",
        published_at=t0.isoformat(),
        raw={"stars": 45120},
        now=t1,
        expire_at=t0 + timedelta(hours=12),
    )
    assert second.is_new is False
    assert second.item_id == first.item_id

    active_items = storage.list_items(status="active")
    assert len(active_items) == 1
    assert active_items[0].first_seen == t0.isoformat()
    assert active_items[0].last_seen == t1.isoformat()
    assert active_items[0].status == "active"

    # Once expire_at passes, archive_expired_items marks expired -> archived
    # while preserving lifecycle history.
    t2 = t0 + timedelta(hours=13)
    outcome = storage.archive_expired_items(now=t2)
    assert outcome.expired_count == 1
    assert outcome.archived_count == 1
    assert storage.list_items(status="active") == []

    archived_items = storage.list_items(status="archived")
    assert len(archived_items) == 1
    assert archived_items[0].id == first.item_id
    assert archived_items[0].status == "archived"

    events = storage.get_lifecycle_events(first.item_id)
    assert [e["to_status"] for e in events] == ["active", "expired", "archived"]

    # Reappearance reactivates archived item while preserving original first_seen and history.
    t3 = t2 + timedelta(hours=24)
    reactivated = storage.upsert_item(
        source="github_trending",
        canonical_url="https://github.com/astral-sh/uv",
        url="https://github.com/astral-sh/uv",
        title="astral-sh/uv",
        category_hint="开源项目",
        channel="开源项目",
        summary="Back on trending.",
        credibility="来源直采",
        published_at=t3.isoformat(),
        raw={"stars": 46000},
        now=t3,
    )
    assert reactivated.is_new is False
    assert reactivated.reactivated is True
    assert storage.count_items("active") == 1
    events_after = storage.get_lifecycle_events(first.item_id)
    assert [e["to_status"] for e in events_after] == ["active", "expired", "archived", "active"]
