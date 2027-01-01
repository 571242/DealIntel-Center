from __future__ import annotations

import argparse
import json
import os
import sys
from datetime import UTC, datetime
from pathlib import Path

from collectors.adaptive import (
    DEFAULT_BASE_TTL_SECONDS,
    DEFAULT_GROWTH_FACTOR,
    DEFAULT_MAX_TTL_SECONDS,
    DEFAULT_MIN_TTL_SECONDS,
)
from collectors.hotlist import parse_hotlist_limit_env
from pipeline.brief_exporter import export_daily_brief
from pipeline.grader import (
    DEFAULT_AI_BASE_URL,
    DEFAULT_AI_MAX_ITEMS,
    DEFAULT_AI_MODEL,
    DEFAULT_AI_TIMEOUT,
    DEFAULT_SCORING_PROFILE,
    VALID_SCORING_PROFILES,
)
from pipeline.runner import PipelineConfig, run_pipeline
from pipeline.site_generator import generate_static_site
from storage.db import SQLiteStorage


def _env_str(name: str, default: str) -> str:
    value = os.environ.get(name)
    if value is None or not value.strip():
        return default
    return value.strip()


def _env_float(name: str, default: float) -> float:
    value = os.environ.get(name)
    if value is None or not value.strip():
        return default
    try:
        return float(value.strip())
    except ValueError:
        return default


def _env_int(name: str, default: int) -> int:
    value = os.environ.get(name)
    if value is None or not value.strip():
        return default
    try:
        return int(value.strip())
    except ValueError:
        return default


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="dealintel",
        description=(
            "DealIntel Center M3 CLI: collect, dedupe, grade, store, audit, and render static site."
        ),
    )
    sub = parser.add_subparsers(dest="command", required=True)

    run_cmd = sub.add_parser(
        "run",
        help="Run collectors, update SQLite, archive expired items, and render site.",
    )
    run_cmd.add_argument(
        "--db-path",
        default=os.environ.get("DEALINTEL_DB_PATH", "storage/dealintel.db"),
        help="Path to SQLite database file.",
    )
    run_cmd.add_argument(
        "--cache-dir",
        default=os.environ.get("DEALINTEL_CACHE_DIR", "storage/cache"),
        help="Directory for local HTTP response cache.",
    )
    run_cmd.add_argument(
        "--audit-dir",
        default=os.environ.get("DEALINTEL_AUDIT_DIR", "storage/runs"),
        help="Directory for JSON/Markdown per-run audit logs.",
    )
    run_cmd.add_argument(
        "--site-dir",
        default=os.environ.get("DEALINTEL_SITE_DIR", "site"),
        help="Output directory for generated static site.",
    )
    run_cmd.add_argument(
        "--brief-dir",
        default=os.environ.get("DEALINTEL_BRIEF_DIR"),
        help=(
            "Optional directory for versioned daily brief JSON exports "
            "(brief-YYYY-MM-DD.json and latest.json; env: DEALINTEL_BRIEF_DIR)."
        ),
    )
    run_cmd.add_argument(
        "--min-interval",
        type=float,
        default=float(os.environ.get("DEALINTEL_MIN_INTERVAL", "1.0")),
        help="Per-host minimum request interval in seconds.",
    )
    run_cmd.add_argument(
        "--cache-ttl",
        type=int,
        default=int(os.environ.get("DEALINTEL_HTTP_CACHE_TTL", str(DEFAULT_BASE_TTL_SECONDS))),
        help="Base local HTTP cache TTL in seconds.",
    )
    run_cmd.add_argument(
        "--min-cache-ttl",
        type=int,
        default=int(os.environ.get("DEALINTEL_MIN_CACHE_TTL", str(DEFAULT_MIN_TTL_SECONDS))),
        help="Minimum adaptive HTTP cache TTL in seconds.",
    )
    run_cmd.add_argument(
        "--max-cache-ttl",
        type=int,
        default=int(os.environ.get("DEALINTEL_MAX_CACHE_TTL", str(DEFAULT_MAX_TTL_SECONDS))),
        help="Maximum adaptive HTTP cache TTL and cooldown ceiling in seconds.",
    )
    run_cmd.add_argument(
        "--adaptive-ttl-growth",
        type=float,
        default=float(os.environ.get("DEALINTEL_ADAPTIVE_TTL_GROWTH", str(DEFAULT_GROWTH_FACTOR))),
        help="TTL growth multiplier applied on unchanged or HTTP 304 responses.",
    )
    run_cmd.add_argument(
        "--item-ttl-hours",
        type=int,
        default=int(os.environ.get("DEALINTEL_ITEM_TTL_HOURS", "72")),
        help="Active item expiry TTL in hours before automatic archiving.",
    )
    run_cmd.add_argument(
        "--hotlist-sources",
        default=os.environ.get("DEALINTEL_HOTLIST_SOURCES"),
        help=(
            "Comma-separated hot-list sources or tiers (default/tier1, tier2, all, none, "
            "or keys like hackernews,v2ex,weibo; prefix with - to exclude)."
        ),
    )
    run_cmd.add_argument(
        "--hotlist-limit",
        type=int,
        default=parse_hotlist_limit_env(os.environ.get("DEALINTEL_HOTLIST_LIMIT")),
        help="Maximum items to keep per hot-list collector (default: 15).",
    )
    run_cmd.add_argument(
        "--ai-base-url",
        default=_env_str("DEALINTEL_AI_BASE_URL", DEFAULT_AI_BASE_URL),
        help="OpenAI-compatible API base URL (env: DEALINTEL_AI_BASE_URL).",
    )
    run_cmd.add_argument(
        "--ai-model",
        default=_env_str("DEALINTEL_AI_MODEL", DEFAULT_AI_MODEL),
        help="OpenAI-compatible model name (env: DEALINTEL_AI_MODEL).",
    )
    run_cmd.add_argument(
        "--ai-timeout",
        type=float,
        default=_env_float("DEALINTEL_AI_TIMEOUT", DEFAULT_AI_TIMEOUT),
        help="AI grading HTTP request timeout in seconds (env: DEALINTEL_AI_TIMEOUT).",
    )
    run_cmd.add_argument(
        "--ai-max-items",
        type=int,
        default=_env_int("DEALINTEL_AI_MAX_ITEMS", DEFAULT_AI_MAX_ITEMS),
        help="Maximum new items to grade via AI per run (env: DEALINTEL_AI_MAX_ITEMS).",
    )
    run_cmd.add_argument(
        "--scoring-profile",
        choices=VALID_SCORING_PROFILES,
        default=_env_str("DEALINTEL_SCORING_PROFILE", DEFAULT_SCORING_PROFILE).lower(),
        help=(
            "Scoring and brief ranking profile: fresh_news_first (default) or "
            "legacy_deal_first (env: DEALINTEL_SCORING_PROFILE)."
        ),
    )
    run_cmd.add_argument(
        "--blockwords",
        default=os.environ.get("DEALINTEL_BLOCKWORDS"),
        help=(
            "Comma- or newline-separated blockword terms or regex rules (re:<pattern> or "
            "/<pattern>/) dropped before deduplication and storage."
        ),
    )
    run_cmd.add_argument(
        "--blockwords-file",
        default=os.environ.get("DEALINTEL_BLOCKWORDS_FILE"),
        help="Path to a UTF-8 blockword rules file (one rule per line; # comments ignored).",
    )
    run_cmd.add_argument(
        "--fail-on-source-error",
        action="store_true",
        default=os.environ.get("DEALINTEL_FAIL_ON_SOURCE_ERROR", "1") == "1",
        help="Exit non-zero if any collector fails (default: enabled for non-silent alerting).",
    )
    run_cmd.add_argument(
        "--allow-partial",
        action="store_true",
        help="Only exit non-zero if all collectors fail.",
    )

    render_cmd = sub.add_parser(
        "render",
        help="Render the static site from existing SQLite storage without network requests.",
    )
    render_cmd.add_argument(
        "--db-path",
        default=os.environ.get("DEALINTEL_DB_PATH", "storage/dealintel.db"),
    )
    render_cmd.add_argument(
        "--site-dir",
        default=os.environ.get("DEALINTEL_SITE_DIR", "site"),
    )
    render_cmd.add_argument(
        "--brief-dir",
        default=os.environ.get("DEALINTEL_BRIEF_DIR"),
        help=(
            "Optional directory for versioned daily brief JSON exports "
            "(brief-YYYY-MM-DD.json and latest.json; env: DEALINTEL_BRIEF_DIR)."
        ),
    )
    render_cmd.add_argument(
        "--scoring-profile",
        choices=VALID_SCORING_PROFILES,
        default=_env_str("DEALINTEL_SCORING_PROFILE", DEFAULT_SCORING_PROFILE).lower(),
        help=(
            "Brief ranking profile: fresh_news_first (default) or "
            "legacy_deal_first (env: DEALINTEL_SCORING_PROFILE)."
        ),
    )

    return parser


def main(argv: list[str] | None = None) -> int:
    parser = _build_parser()
    args = parser.parse_args(argv)
    brief_dir_arg = (args.brief_dir or "").strip()
    brief_dir = Path(brief_dir_arg) if brief_dir_arg else None

    if args.command == "render":
        storage = SQLiteStorage(Path(args.db_path))
        storage.archive_expired_items()
        active_items = storage.list_items(status="active")
        render_dt = datetime.now(UTC)
        render_ts = render_dt.isoformat()
        index_path = generate_static_site(
            items=active_items,
            site_dir=Path(args.site_dir),
            generated_at=render_ts,
            now=render_dt,
            scoring_profile=args.scoring_profile,
        )
        print(f"Rendered static site to {index_path} ({len(active_items)} active items)")
        if brief_dir is not None:
            result = export_daily_brief(
                items=active_items,
                brief_dir=brief_dir,
                audit=None,
                generated_at=render_ts,
                now=render_dt,
                scoring_profile=args.scoring_profile,
            )
            print(
                f"Exported daily brief to {result.dated_path} and {result.latest_path} "
                f"({result.brief_count} brief / {result.total_active} active items)"
            )
        return 0

    blockwords_file_arg = (args.blockwords_file or "").strip()
    config = PipelineConfig(
        db_path=Path(args.db_path),
        cache_dir=Path(args.cache_dir),
        audit_dir=Path(args.audit_dir),
        site_dir=Path(args.site_dir),
        brief_dir=brief_dir,
        min_request_interval=args.min_interval,
        http_cache_ttl=args.cache_ttl,
        min_cache_ttl=args.min_cache_ttl,
        max_cache_ttl=args.max_cache_ttl,
        adaptive_ttl_growth=args.adaptive_ttl_growth,
        item_ttl_hours=args.item_ttl_hours,
        rss_feeds_env=os.environ.get("DEALINTEL_RSS_FEEDS"),
        hotlist_sources_env=args.hotlist_sources,
        hotlist_limit=max(1, args.hotlist_limit),
        ai_api_key=os.environ.get("DEALINTEL_AI_API_KEY"),
        ai_base_url=args.ai_base_url,
        ai_model=args.ai_model,
        ai_timeout=max(1.0, args.ai_timeout),
        ai_max_items=max(0, args.ai_max_items),
        scoring_profile=args.scoring_profile,
        blockwords_env=args.blockwords,
        blockwords_file=Path(blockwords_file_arg) if blockwords_file_arg else None,
    )
    audit = run_pipeline(config)
    print(json.dumps(audit.to_dict(), ensure_ascii=False, indent=2))

    if audit.status == "failed":
        return 1
    if audit.failed_sources and args.fail_on_source_error and not args.allow_partial:
        return 2
    return 0


if __name__ == "__main__":
    sys.exit(main())
