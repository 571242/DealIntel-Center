from __future__ import annotations

from dataclasses import dataclass

from collectors.hotlist.baidu import BaiduHotlistCollector
from collectors.hotlist.base import BaseHotlistCollector
from collectors.hotlist.bilibili import BilibiliHotlistCollector
from collectors.hotlist.douyin import DouyinHotlistCollector
from collectors.hotlist.hackernews import HackerNewsHotlistCollector
from collectors.hotlist.juejin import JuejinHotlistCollector
from collectors.hotlist.sspai import SspaiHotlistCollector
from collectors.hotlist.toutiao import ToutiaoHotlistCollector
from collectors.hotlist.v2ex import V2exHotlistCollector
from collectors.hotlist.weibo import WeiboHotlistCollector
from collectors.hotlist.zhihu import ZhihuHotlistCollector
from collectors.http_client import RateLimitedCachedHttpClient

DEFAULT_HOTLIST_LIMIT = 15


@dataclass(frozen=True, slots=True)
class HotlistSourceSpec:
    """Declarative metadata for a registered hot-list platform."""

    key: str
    source_name: str
    display_name: str
    tier: int
    default_enabled: bool
    collector_cls: type[BaseHotlistCollector]
    default_ttl_seconds: int = 1800
    notes: str = ""


HOTLIST_REGISTRY: tuple[HotlistSourceSpec, ...] = (
    # Tier-1: reliable public JSON endpoints enabled by default for daily CI runs.
    HotlistSourceSpec(
        key="hackernews",
        source_name="hotlist_hackernews",
        display_name="Hacker News",
        tier=1,
        default_enabled=True,
        collector_cls=HackerNewsHotlistCollector,
        notes="Algolia public front_page JSON API",
    ),
    HotlistSourceSpec(
        key="v2ex",
        source_name="hotlist_v2ex",
        display_name="V2EX",
        tier=1,
        default_enabled=True,
        collector_cls=V2exHotlistCollector,
        notes="Public hot topics JSON API",
    ),
    HotlistSourceSpec(
        key="juejin",
        source_name="hotlist_juejin",
        display_name="掘金",
        tier=1,
        default_enabled=True,
        collector_cls=JuejinHotlistCollector,
        notes="Public hot article rank JSON API",
    ),
    HotlistSourceSpec(
        key="sspai",
        source_name="hotlist_sspai",
        display_name="少数派",
        tier=1,
        default_enabled=True,
        collector_cls=SspaiHotlistCollector,
        notes="Public hot articles JSON API",
    ),
    HotlistSourceSpec(
        key="baidu",
        source_name="hotlist_baidu",
        display_name="百度热搜",
        tier=1,
        default_enabled=True,
        collector_cls=BaiduHotlistCollector,
        notes="Public realtime hot-search board JSON API",
    ),
    HotlistSourceSpec(
        key="toutiao",
        source_name="hotlist_toutiao",
        display_name="今日头条",
        tier=1,
        default_enabled=True,
        collector_cls=ToutiaoHotlistCollector,
        notes="Public PC hot-board JSON API",
    ),
    HotlistSourceSpec(
        key="bilibili",
        source_name="hotlist_bilibili",
        display_name="哔哩哔哩",
        tier=1,
        default_enabled=True,
        collector_cls=BilibiliHotlistCollector,
        notes="Public hotword endpoint; handles 412/-352 without WBI forging",
    ),
    # Tier-2: login-sensitive opt-in platforms with strict login-wall guards.
    HotlistSourceSpec(
        key="weibo",
        source_name="hotlist_weibo",
        display_name="微博热搜",
        tier=2,
        default_enabled=False,
        collector_cls=WeiboHotlistCollector,
        notes="Opt-in Tier-2; degrades cleanly on 401/403 or login redirect",
    ),
    HotlistSourceSpec(
        key="zhihu",
        source_name="hotlist_zhihu",
        display_name="知乎热榜",
        tier=2,
        default_enabled=False,
        collector_cls=ZhihuHotlistCollector,
        notes="Opt-in Tier-2; degrades cleanly on 401/403 or login redirect",
    ),
    HotlistSourceSpec(
        key="douyin",
        source_name="hotlist_douyin",
        display_name="抖音热榜",
        tier=2,
        default_enabled=False,
        collector_cls=DouyinHotlistCollector,
        notes="Opt-in Tier-2; degrades cleanly on 401/403 or login redirect",
    ),
)

_SPEC_BY_KEY: dict[str, HotlistSourceSpec] = {spec.key: spec for spec in HOTLIST_REGISTRY}
_SPEC_BY_SOURCE_NAME: dict[str, HotlistSourceSpec] = {
    spec.source_name: spec for spec in HOTLIST_REGISTRY
}


def get_tier_specs(tier: int) -> list[HotlistSourceSpec]:
    """Return all registered hot-list specs matching the requested tier."""
    return [spec for spec in HOTLIST_REGISTRY if spec.tier == tier]


def _lookup_spec(token: str) -> HotlistSourceSpec | None:
    return _SPEC_BY_KEY.get(token) or _SPEC_BY_SOURCE_NAME.get(token)


def resolve_hotlist_sources(raw_spec: str | None = None) -> list[HotlistSourceSpec]:
    """Resolve DEALINTEL_HOTLIST_SOURCES / --hotlist-sources into ordered specs.

    Supported tokens (comma-separated, case-insensitive):
    - empty / None / 'default' / 'tier1': all Tier-1 default-enabled platforms
    - 'tier2': all Tier-2 opt-in platforms
    - 'all': all Tier-1 and Tier-2 platforms
    - 'none' / 'off' / 'disabled': no hot-list collectors
    - individual platform keys (e.g. 'hackernews', 'weibo') or source names ('hotlist_weibo')
    - negation prefix '-key' (e.g. 'tier1,-bilibili') to exclude a platform
    """
    if raw_spec is None or not raw_spec.strip():
        return [spec for spec in HOTLIST_REGISTRY if spec.default_enabled]

    tokens = [tok.strip().lower() for tok in raw_spec.split(",") if tok.strip()]
    if not tokens:
        return [spec for spec in HOTLIST_REGISTRY if spec.default_enabled]

    if tokens in (["none"], ["off"], ["disabled"]):
        return []

    selected: list[HotlistSourceSpec] = []
    selected_keys: set[str] = set()
    excluded_keys: set[str] = set()
    unknown: list[str] = []

    def _add(specs: list[HotlistSourceSpec]) -> None:
        for spec in specs:
            if spec.key not in selected_keys:
                selected.append(spec)
                selected_keys.add(spec.key)

    for token in tokens:
        if token.startswith("-"):
            target = token[1:].strip()
            spec = _lookup_spec(target)
            if spec is None:
                unknown.append(token)
            else:
                excluded_keys.add(spec.key)
            continue

        if token in {"default", "tier1"}:
            _add([spec for spec in HOTLIST_REGISTRY if spec.default_enabled])
        elif token == "tier2":
            _add(get_tier_specs(2))
        elif token == "all":
            _add(list(HOTLIST_REGISTRY))
        elif token in {"none", "off", "disabled"}:
            selected.clear()
            selected_keys.clear()
        else:
            spec = _lookup_spec(token)
            if spec is None:
                unknown.append(token)
            else:
                _add([spec])

    if unknown:
        valid = ", ".join(spec.key for spec in HOTLIST_REGISTRY)
        raise ValueError(
            f"Unknown hot-list source(s): {', '.join(unknown)}. Valid keys: {valid}"
        )

    return [spec for spec in selected if spec.key not in excluded_keys]


def parse_hotlist_limit_env(raw_limit: str | None, default: int = DEFAULT_HOTLIST_LIMIT) -> int:
    """Parse DEALINTEL_HOTLIST_LIMIT into a positive integer."""
    if raw_limit is None or not raw_limit.strip():
        return max(1, default)
    try:
        parsed = int(raw_limit.strip())
    except ValueError as exc:
        raise ValueError(f"Invalid DEALINTEL_HOTLIST_LIMIT value: {raw_limit!r}") from exc
    return max(1, parsed)


def build_hotlist_collectors(
    http_client: RateLimitedCachedHttpClient,
    *,
    sources_spec: str | None = None,
    limit: int = DEFAULT_HOTLIST_LIMIT,
    ttl_seconds: int | None = None,
) -> list[BaseHotlistCollector]:
    """Instantiate configured hot-list collectors from the declarative registry."""
    specs = resolve_hotlist_sources(sources_spec)
    safe_limit = max(1, limit)
    collectors: list[BaseHotlistCollector] = []
    for spec in specs:
        collectors.append(
            spec.collector_cls(
                http_client=http_client,
                source_name=spec.source_name,
                ttl_seconds=spec.default_ttl_seconds if ttl_seconds is None else ttl_seconds,
                limit=safe_limit,
            )
        )
    return collectors
