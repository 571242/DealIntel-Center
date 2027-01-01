from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path

from collectors.adaptive import (
    DEFAULT_BASE_TTL_SECONDS,
    DEFAULT_GROWTH_FACTOR,
    DEFAULT_MAX_TTL_SECONDS,
    DEFAULT_MIN_TTL_SECONDS,
)
from collectors.hotlist import parse_hotlist_limit_env
from pipeline.runner import PipelineConfig, run_pipeline
from pipeline.site_generator import generate_static_site
from storage.db import SQLiteStorage


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="dealintel",
        description=(
            "DealIntel Center M2 CLI: collect, store, archive, audit, and render static site."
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

    return parser


def main(argv: list[str] | None = None) -> int:
    parser = _build_parser()
    args = parser.parse_args(argv)

    if args.command == "render":
        storage = SQLiteStorage(Path(args.db_path))
        storage.archive_expired_items()
        active_items = storage.list_items(status="active")
        index_path = generate_static_site(items=active_items, site_dir=Path(args.site_dir))
        print(f"Rendered static site to {index_path} ({len(active_items)} active items)")
        return 0

    blockwords_file_arg = (args.blockwords_file or "").strip()
    config = PipelineConfig(
        db_path=Path(args.db_path),
        cache_dir=Path(args.cache_dir),
        audit_dir=Path(args.audit_dir),
        site_dir=Path(args.site_dir),
        min_request_interval=args.min_interval,
        http_cache_ttl=args.cache_ttl,
        min_cache_ttl=args.min_cache_ttl,
        max_cache_ttl=args.max_cache_ttl,
        adaptive_ttl_growth=args.adaptive_ttl_growth,
        item_ttl_hours=args.item_ttl_hours,
        rss_feeds_env=os.environ.get("DEALINTEL_RSS_FEEDS"),
        hotlist_sources_env=args.hotlist_sources,
        hotlist_limit=max(1, args.hotlist_limit),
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
