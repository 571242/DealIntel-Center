from __future__ import annotations

import json
from dataclasses import dataclass
from datetime import UTC, datetime, tzinfo
from pathlib import Path
from typing import TYPE_CHECKING, Any

from pipeline.audit import RunAudit
from pipeline.grader import DEFAULT_SCORING_PROFILE, normalize_scoring_profile
from pipeline.site_generator import (
    BRIEF_MAX_ITEMS,
    BRIEF_MAX_PER_SOURCE,
    compute_brief_composite_score,
    select_brief_items,
)

if TYPE_CHECKING:
    from storage.db import StoredItem

BRIEF_SCHEMA_VERSION = "1.0"


@dataclass(frozen=True, slots=True)
class BriefExportResult:
    """Paths and summary counts produced by a daily brief export."""

    brief_date: str
    dated_path: Path
    latest_path: Path
    brief_count: int
    total_active: int


def _resolve_timestamp_and_date(
    generated_at: str | None = None,
    *,
    tz: tzinfo = UTC,
) -> tuple[str, str]:
    """Return (generated_at_iso_utc, brief_date_yyyy_mm_dd)."""
    if generated_at is None:
        dt = datetime.now(UTC)
    else:
        dt = datetime.fromisoformat(generated_at.replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=UTC)

    utc_dt = dt.astimezone(UTC)
    local_dt = utc_dt.astimezone(tz)
    return utc_dt.isoformat(), local_dt.strftime("%Y-%m-%d")


def _build_run_health(audit: RunAudit | None) -> dict[str, Any]:
    """Build compact run health metadata for downstream read-only consumers."""
    if audit is None:
        return {"status": "render_only"}

    return {
        "added": audit.added,
        "archived_expired": audit.archived_expired,
        "candidates": audit.candidates,
        "degraded_sources": sorted(audit.degraded_sources),
        "failed_sources": sorted(audit.failed_sources),
        "hits": audit.hits,
        "run_at": audit.run_at,
        "source_coverage": round(audit.source_coverage, 4),
        "status": audit.status,
        "stored": audit.stored,
        "succeeded_sources": audit.succeeded_sources,
        "total_sources": audit.total_sources,
    }


def serialize_brief_item(
    item: StoredItem,
    *,
    now: datetime | None = None,
    scoring_profile: str = DEFAULT_SCORING_PROFILE,
) -> dict[str, Any]:
    """Serialize a StoredItem into the slim consumer contract without raw payloads."""
    profile = normalize_scoring_profile(scoring_profile)
    return {
        "canonical_url": item.canonical_url,
        "channel": item.channel,
        "composite_score": compute_brief_composite_score(
            item,
            now=now,
            scoring_profile=profile,
        ),
        "credibility": item.credibility,
        "deadline_at": item.deadline_at,
        "expire_at": item.expire_at,
        "expiring_24h": item.expiring_24h,
        "first_seen": item.first_seen,
        "id": item.id,
        "last_seen": item.last_seen,
        "offer_type": item.offer_type,
        "published_at": item.published_at,
        "source": item.source,
        "source_urls": dict(item.source_urls),
        "sources": list(item.sources),
        "summary": item.summary,
        "title": item.title,
        "url": item.url,
        "value_score": item.value_score,
    }


def build_daily_brief_payload(
    items: list[StoredItem],
    *,
    audit: RunAudit | None = None,
    generated_at: str | None = None,
    tz: tzinfo = UTC,
    max_items: int = BRIEF_MAX_ITEMS,
    max_per_source: int = BRIEF_MAX_PER_SOURCE,
    now: datetime | None = None,
    scoring_profile: str = DEFAULT_SCORING_PROFILE,
) -> tuple[str, dict[str, Any]]:
    """Build the versioned daily brief JSON payload and return (brief_date, payload)."""
    profile = normalize_scoring_profile(scoring_profile)
    ref_now = now or datetime.now(UTC)
    ts, brief_date = _resolve_timestamp_and_date(generated_at, tz=tz)
    brief_items = select_brief_items(
        items,
        max_items=max_items,
        max_per_source=max_per_source,
        now=ref_now,
        scoring_profile=profile,
    )
    expiring_24h_count = sum(1 for item in items if item.expiring_24h)

    payload: dict[str, Any] = {
        "schema_version": BRIEF_SCHEMA_VERSION,
        "brief_date": brief_date,
        "generated_at": ts,
        "brief_count": len(brief_items),
        "total_active": len(items),
        "expiring_24h_count": expiring_24h_count,
        "run": _build_run_health(audit),
        "brief": [
            serialize_brief_item(item, now=ref_now, scoring_profile=profile)
            for item in brief_items
        ],
    }
    return brief_date, payload


def _dump_deterministic_json(payload: dict[str, Any]) -> str:
    return json.dumps(payload, ensure_ascii=False, indent=2, sort_keys=True) + "\n"


def export_daily_brief(
    items: list[StoredItem],
    brief_dir: Path,
    *,
    audit: RunAudit | None = None,
    generated_at: str | None = None,
    tz: tzinfo = UTC,
    max_items: int = BRIEF_MAX_ITEMS,
    max_per_source: int = BRIEF_MAX_PER_SOURCE,
    now: datetime | None = None,
    scoring_profile: str = DEFAULT_SCORING_PROFILE,
) -> BriefExportResult:
    """Write deterministic brief-YYYY-MM-DD.json and latest.json into brief_dir."""
    brief_dir.mkdir(parents=True, exist_ok=True)
    brief_date, dated_payload = build_daily_brief_payload(
        items=items,
        audit=audit,
        generated_at=generated_at,
        tz=tz,
        max_items=max_items,
        max_per_source=max_per_source,
        now=now,
        scoring_profile=scoring_profile,
    )

    dated_filename = f"brief-{brief_date}.json"
    dated_path = brief_dir / dated_filename
    latest_path = brief_dir / "latest.json"

    latest_payload: dict[str, Any] = {
        **dated_payload,
        "brief_file": dated_filename,
    }

    dated_path.write_text(_dump_deterministic_json(dated_payload), encoding="utf-8")
    latest_path.write_text(_dump_deterministic_json(latest_payload), encoding="utf-8")

    return BriefExportResult(
        brief_date=brief_date,
        dated_path=dated_path,
        latest_path=latest_path,
        brief_count=dated_payload["brief_count"],
        total_active=dated_payload["total_active"],
    )
