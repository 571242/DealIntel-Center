from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path

from collectors.adaptive import (
    DEFAULT_BASE_TTL_SECONDS,
    DEFAULT_GROWTH_FACTOR,
    DEFAULT_MAX_TTL_SECONDS,
    DEFAULT_MIN_TTL_SECONDS,
    AdaptiveTTLPolicy,
)
from collectors.base import BaseCollector
from collectors.github_trending import GitHubTrendingCollector
from collectors.hotlist import (
    DEFAULT_HOTLIST_LIMIT,
    build_hotlist_collectors,
    resolve_hotlist_sources,
)
from collectors.http_client import RateLimitedCachedHttpClient
from collectors.models import CollectorResult, Item
from collectors.rss import (
    RssCollector,
    filter_overlapping_rss_feeds,
    parse_rss_feeds_env,
)
from pipeline.audit import RunAudit, write_audit_logs
from pipeline.blockwords import load_blockword_filter
from pipeline.brief_exporter import export_daily_brief
from pipeline.grader import (
    DEFAULT_AI_BASE_URL,
    DEFAULT_AI_MAX_ITEMS,
    DEFAULT_AI_MODEL,
    DEFAULT_AI_TIMEOUT,
    DEFAULT_SCORING_PROFILE,
    GraderConfig,
    ItemGrader,
    compute_expire_at,
    is_expiring_within_24h,
    normalize_scoring_profile,
)
from pipeline.normalize import normalize_url, title_fingerprint
from pipeline.site_generator import generate_static_site
from storage.db import SQLiteStorage


@dataclass(slots=True)
class _BatchCandidate:
    item: Item
    canonical_url: str
    title_fingerprint: str
    sources: list[str]
    source_urls: dict[str, str]


@dataclass(slots=True)
class PipelineConfig:
    db_path: Path = Path("storage/dealintel.db")
    cache_dir: Path = Path("storage/cache")
    audit_dir: Path = Path("storage/runs")
    site_dir: Path = Path("site")
    brief_dir: Path | None = None
    min_request_interval: float = 1.0
    http_cache_ttl: int = DEFAULT_BASE_TTL_SECONDS
    min_cache_ttl: int = DEFAULT_MIN_TTL_SECONDS
    max_cache_ttl: int = DEFAULT_MAX_TTL_SECONDS
    adaptive_ttl_growth: float = DEFAULT_GROWTH_FACTOR
    item_ttl_hours: int = 72
    rss_feeds_env: str | None = None
    hotlist_sources_env: str | None = None
    hotlist_limit: int = DEFAULT_HOTLIST_LIMIT
    blockwords_env: str | None = None
    blockwords_file: Path | None = None
    allow_localhost_urls: bool = False
    ai_api_key: str | None = None
    ai_base_url: str = DEFAULT_AI_BASE_URL
    ai_model: str = DEFAULT_AI_MODEL
    ai_timeout: float = DEFAULT_AI_TIMEOUT
    ai_max_items: int = DEFAULT_AI_MAX_ITEMS
    scoring_profile: str = DEFAULT_SCORING_PROFILE

    def __post_init__(self) -> None:
        self.scoring_profile = normalize_scoring_profile(self.scoring_profile)


def build_default_collectors(config: PipelineConfig) -> list[BaseCollector]:
    adaptive_policy = AdaptiveTTLPolicy(
        cache_dir=config.cache_dir,
        min_ttl_seconds=config.min_cache_ttl,
        base_ttl_seconds=config.http_cache_ttl,
        max_ttl_seconds=config.max_cache_ttl,
        growth_factor=config.adaptive_ttl_growth,
    )
    http_client = RateLimitedCachedHttpClient(
        cache_dir=config.cache_dir,
        min_interval_seconds=config.min_request_interval,
        default_ttl_seconds=config.http_cache_ttl,
        adaptive_policy=adaptive_policy,
    )
    active_hotlist_specs = resolve_hotlist_sources(config.hotlist_sources_env)
    active_hotlist_keys = {spec.key for spec in active_hotlist_specs}
    is_custom_rss = bool(config.rss_feeds_env and config.rss_feeds_env.strip())
    rss_feeds = filter_overlapping_rss_feeds(
        parse_rss_feeds_env(config.rss_feeds_env),
        active_hotlist_keys=active_hotlist_keys,
        is_custom_env=is_custom_rss,
    )

    collectors: list[BaseCollector] = [
        GitHubTrendingCollector(http_client=http_client, ttl_seconds=config.http_cache_ttl),
    ]
    for feed in rss_feeds:
        collectors.append(RssCollector(http_client=http_client, feed=feed))
    collectors.extend(
        build_hotlist_collectors(
            http_client=http_client,
            sources_spec=config.hotlist_sources_env,
            limit=config.hotlist_limit,
            ttl_seconds=config.http_cache_ttl,
        )
    )
    return collectors


def run_pipeline(
    config: PipelineConfig,
    *,
    collectors: Sequence[BaseCollector] | None = None,
    now: datetime | None = None,
) -> RunAudit:
    """Execute M3 pipeline: collect, filter/dedupe, grade, store, render site, and audit."""
    run_dt = now or datetime.now(UTC)
    run_at = (
        run_dt.astimezone(UTC).isoformat()
        if run_dt.tzinfo
        else run_dt.replace(tzinfo=UTC).isoformat()
    )

    active_collectors = (
        list(collectors) if collectors is not None else build_default_collectors(config)
    )
    storage = SQLiteStorage(config.db_path, default_ttl_hours=config.item_ttl_hours)

    collector_results: list[tuple[BaseCollector, CollectorResult]] = []
    for collector in active_collectors:
        try:
            res = collector.collect()
        except Exception as exc:  # noqa: BLE001
            res = CollectorResult(
                source_name=getattr(collector, "source_name", collector.__class__.__name__),
                items=[],
                error=str(exc),
                fetched_at=run_at,
                error_kind="collector_error",
            )
        collector_results.append((collector, res))

    failed_sources: list[str] = []
    failed_source_errors: dict[str, str] = {}
    degraded_sources: list[str] = []
    degraded_source_reasons: dict[str, str] = {}
    source_effective_ttls: dict[str, int] = {}
    cached_sources: list[str] = []
    raw_items: list[Item] = []

    for collector, res in collector_results:
        if res.effective_ttl_seconds is not None:
            source_effective_ttls[res.source_name] = res.effective_ttl_seconds

        if not res.ok:
            is_optional = bool(getattr(collector, "optional", False)) or (
                getattr(collector, "tier", 1) >= 2
            )
            if is_optional and res.error_kind == "login_wall":
                degraded_sources.append(res.source_name)
                degraded_source_reasons[res.source_name] = res.error or "login wall detected"
            else:
                failed_sources.append(res.source_name)
                failed_source_errors[res.source_name] = res.error or "unknown error"
        else:
            if res.from_cache:
                cached_sources.append(res.source_name)
            raw_items.extend(res.items)

    hits = len(raw_items)
    filtered = 0
    blockword_filtered = 0
    duplicates = 0
    candidates = 0
    added = 0
    added_by_source: dict[str, int] = {}

    blockword_filter = load_blockword_filter(
        config.blockwords_env,
        config.blockwords_file,
    )

    seen_by_url: dict[str, int] = {}
    seen_by_fp: dict[str, int] = {}
    normalized_batch: list[_BatchCandidate] = []

    for item in raw_items:
        if not item.title or not item.source:
            filtered += 1
            continue
        if blockword_filter.is_blocked(item):
            filtered += 1
            blockword_filtered += 1
            continue
        canonical = normalize_url(item.url, allow_localhost=config.allow_localhost_urls)
        if canonical is None:
            filtered += 1
            continue
        fp = title_fingerprint(item.title)

        matched_idx = seen_by_url.get(canonical)
        if matched_idx is None and fp:
            matched_idx = seen_by_fp.get(fp)

        if matched_idx is not None:
            candidate = normalized_batch[matched_idx]
            if item.source not in candidate.sources:
                candidate.sources.append(item.source)
            candidate.source_urls.setdefault(item.source, item.url)
            seen_by_url.setdefault(canonical, matched_idx)
            if fp:
                seen_by_fp.setdefault(fp, matched_idx)
            duplicates += 1
            continue

        idx = len(normalized_batch)
        normalized_batch.append(
            _BatchCandidate(
                item=item,
                canonical_url=canonical,
                title_fingerprint=fp,
                sources=[item.source],
                source_urls={item.source: item.url},
            )
        )
        seen_by_url[canonical] = idx
        if fp:
            seen_by_fp[fp] = idx

    candidates = len(normalized_batch)
    grader = ItemGrader(
        GraderConfig(
            api_key=config.ai_api_key,
            base_url=config.ai_base_url,
            model=config.ai_model,
            timeout=config.ai_timeout,
            max_items=config.ai_max_items,
            scoring_profile=config.scoring_profile,
        )
    )
    ai_graded = 0
    cache_reused = 0
    fallback_graded = 0

    for entry in normalized_batch:
        item = entry.item
        existing = storage.get_item_by_identity(
            source=item.source,
            canonical_url=entry.canonical_url,
            title_fingerprint=entry.title_fingerprint,
        )
        if existing is not None and existing.graded_at is not None:
            channel = existing.channel
            credibility = existing.credibility
            summary = existing.summary
            value_score = existing.value_score
            offer_type = existing.offer_type
            deadline_at = existing.deadline_at
            graded_at = existing.graded_at
            grade_model = existing.grade_model
            grade_source = existing.grade_source
            expire_dt = compute_expire_at(run_dt, config.item_ttl_hours, deadline_at)
            expiring_24h = is_expiring_within_24h(
                run_dt,
                expire_dt,
                flagged_expiring_24h=existing.expiring_24h,
            )
            cache_reused += 1
        else:
            grade = grader.grade(item, now=run_dt)
            channel = grade.channel
            credibility = grade.credibility
            summary = grade.summary
            value_score = grade.value_score
            offer_type = grade.offer_type
            deadline_at = grade.deadline_at
            graded_at = grade.graded_at
            grade_model = grade.grade_model
            grade_source = grade.grade_source
            expire_dt = compute_expire_at(run_dt, config.item_ttl_hours, deadline_at)
            expiring_24h = is_expiring_within_24h(
                run_dt,
                expire_dt,
                flagged_expiring_24h=grade.expiring_24h,
            )
            if grade.grade_source == "ai":
                ai_graded += 1
            else:
                fallback_graded += 1

        outcome = storage.upsert_item(
            source=item.source,
            canonical_url=entry.canonical_url,
            url=item.url,
            title=item.title,
            category_hint=item.category_hint,
            channel=channel,
            summary=summary,
            credibility=credibility,
            published_at=item.published_at,
            raw=item.raw,
            now=run_dt,
            expire_at=expire_dt,
            value_score=value_score,
            offer_type=offer_type,
            expiring_24h=expiring_24h,
            deadline_at=deadline_at,
            graded_at=graded_at,
            grade_model=grade_model,
            grade_source=grade_source,
            title_fingerprint=entry.title_fingerprint,
            sources=entry.sources,
            source_urls=entry.source_urls,
        )
        if outcome.is_new:
            added += 1
            added_by_source[item.source] = added_by_source.get(item.source, 0) + 1
        else:
            duplicates += 1

    expiry_outcome = storage.archive_expired_items(now=run_dt)
    active_items = storage.list_items(status="active")
    stored = len(active_items)
    expiring_24h_count = sum(1 for item in active_items if item.expiring_24h)

    total_sources = len(collector_results)
    succeeded_sources = sum(1 for _, res in collector_results if res.ok)
    source_coverage = (succeeded_sources / total_sources) if total_sources > 0 else 0.0

    if total_sources == 0 or succeeded_sources == 0:
        status = "failed"
    elif failed_sources:
        status = "partial_failure"
    elif degraded_sources:
        status = "degraded"
    else:
        status = "ok"

    audit = RunAudit(
        run_at=run_at,
        hits=hits,
        candidates=candidates,
        stored=stored,
        duplicates=duplicates,
        filtered=filtered,
        added=added,
        total_sources=total_sources,
        succeeded_sources=succeeded_sources,
        source_coverage=source_coverage,
        failed_sources=failed_sources,
        failed_source_errors=failed_source_errors,
        degraded_sources=degraded_sources,
        degraded_source_reasons=degraded_source_reasons,
        source_effective_ttls=source_effective_ttls,
        added_by_source=added_by_source,
        archived_expired=expiry_outcome.archived_count,
        cached_sources=cached_sources,
        blockword_filtered=blockword_filtered,
        ai_graded=ai_graded,
        ai_cache_hits=cache_reused,
        cache_reused=cache_reused,
        fallback_graded=fallback_graded,
        expiring_soon=expiring_24h_count,
        expiring_24h_count=expiring_24h_count,
        status=status,
    )

    storage.record_run(
        run_at=audit.run_at,
        hits=audit.hits,
        candidates=audit.candidates,
        stored=audit.stored,
        duplicates=audit.duplicates,
        filtered=audit.filtered,
        added=audit.added,
        source_coverage=audit.source_coverage,
        failed_sources=audit.failed_sources,
        status=audit.status,
    )

    write_audit_logs(audit, config.audit_dir)
    generate_static_site(
        items=active_items,
        site_dir=config.site_dir,
        audit=audit,
        generated_at=run_at,
        now=run_dt,
        scoring_profile=config.scoring_profile,
    )
    if config.brief_dir is not None:
        export_daily_brief(
            items=active_items,
            brief_dir=config.brief_dir,
            audit=audit,
            generated_at=run_at,
            now=run_dt,
            scoring_profile=config.scoring_profile,
        )

    return audit
