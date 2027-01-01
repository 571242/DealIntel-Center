from __future__ import annotations

import io
import json
from datetime import UTC, datetime
from email.message import Message
from pathlib import Path
from urllib.error import HTTPError
from urllib.request import Request

import pytest

from collectors.hotlist import (
    HOTLIST_REGISTRY,
    BaiduHotlistCollector,
    BilibiliHotlistCollector,
    DouyinHotlistCollector,
    HackerNewsHotlistCollector,
    JuejinHotlistCollector,
    SspaiHotlistCollector,
    ToutiaoHotlistCollector,
    V2exHotlistCollector,
    WeiboHotlistCollector,
    ZhihuHotlistCollector,
    build_hotlist_collectors,
    parse_baidu_json,
    parse_bilibili_json,
    parse_douyin_json,
    parse_hackernews_json,
    parse_hotlist_limit_env,
    parse_juejin_json,
    parse_sspai_json,
    parse_toutiao_json,
    parse_v2ex_json,
    parse_weibo_json,
    parse_zhihu_json,
    resolve_hotlist_sources,
)
from collectors.http_client import RateLimitedCachedHttpClient
from collectors.models import Item
from pipeline.channels import (
    CREDIBILITY_UNVERIFIED,
    CREDIBILITY_VERIFIED,
    build_plain_summary,
    determine_credibility,
)
from pipeline.cli import _build_parser
from pipeline.normalize import normalize_url
from pipeline.runner import PipelineConfig, build_default_collectors, run_pipeline

HOTLIST_FIXTURES = Path(__file__).parent / "fixtures" / "hotlist"


@pytest.mark.parametrize(
    ("fixture_name", "parser_fn", "expected_source", "expected_platform", "expected_count"),
    [
        ("hackernews.json", parse_hackernews_json, "hotlist_hackernews", "Hacker News", 2),
        ("v2ex.json", parse_v2ex_json, "hotlist_v2ex", "V2EX", 2),
        ("juejin.json", parse_juejin_json, "hotlist_juejin", "掘金", 2),
        ("sspai.json", parse_sspai_json, "hotlist_sspai", "少数派", 2),
        ("baidu.json", parse_baidu_json, "hotlist_baidu", "百度热搜", 2),
        ("toutiao.json", parse_toutiao_json, "hotlist_toutiao", "今日头条", 2),
        ("bilibili_hotword.json", parse_bilibili_json, "hotlist_bilibili", "哔哩哔哩", 2),
        ("bilibili_popular.json", parse_bilibili_json, "hotlist_bilibili", "哔哩哔哩", 1),
        ("weibo.json", parse_weibo_json, "hotlist_weibo", "微博热搜", 2),
        ("zhihu.json", parse_zhihu_json, "hotlist_zhihu", "知乎热榜", 2),
        ("douyin.json", parse_douyin_json, "hotlist_douyin", "抖音热榜", 2),
    ],
)
def test_all_hotlist_parsers_produce_valid_items(
    fixture_name: str,
    parser_fn,
    expected_source: str,
    expected_platform: str,
    expected_count: int,
) -> None:
    raw_text = (HOTLIST_FIXTURES / fixture_name).read_text(encoding="utf-8")
    items = parser_fn(raw_text, fetched_at="2026-12-30T00:30:00+00:00")

    assert len(items) == expected_count
    for idx, item in enumerate(items, start=1):
        assert item.title
        assert normalize_url(item.url) is not None
        assert item.source == expected_source
        assert item.category_hint == "AI·科技情报"
        assert item.raw["platform"] == expected_platform
        assert item.raw["rank"] == idx
        assert item.raw["verified_source"] is True
        assert (
            item.raw.get("hot_value") is not None
            or item.raw.get("hot_label")
            or item.raw.get("comments") is not None
        )


def test_specific_parser_edge_cases() -> None:
    # HN Ask HN falls back to news.ycombinator.com discussion URL
    hn_items = parse_hackernews_json((HOTLIST_FIXTURES / "hackernews.json").read_text("utf-8"))
    assert hn_items[1].url == "https://news.ycombinator.com/item?id=42560002"
    assert hn_items[0].raw["hot_value"] == 318
    assert hn_items[0].raw["comments"] == 94

    # Weibo skips is_ad=1 entries
    wb_items = parse_weibo_json((HOTLIST_FIXTURES / "weibo.json").read_text("utf-8"))
    assert all("广告" not in item.title for item in wb_items)

    # Zhihu maps api.zhihu.com/questions/{id} -> www.zhihu.com/question/{id} and parses 万热度
    zh_items = parse_zhihu_json((HOTLIST_FIXTURES / "zhihu.json").read_text("utf-8"))
    assert zh_items[0].url == "https://www.zhihu.com/question/681234567"
    assert zh_items[0].raw["hot_value"] == 12_500_000
    assert zh_items[0].raw["hot_label"] == "1250 万热度"
    assert zh_items[0].raw["comments"] == 412

    # Baidu skips isTop=true entries and generates search URL when rawUrl is absent
    bd_items = parse_baidu_json((HOTLIST_FIXTURES / "baidu.json").read_text("utf-8"))
    assert all("置顶" not in item.title for item in bd_items)
    assert bd_items[1].url.startswith("https://www.baidu.com/s?wd=")


@pytest.mark.parametrize("mode", ["http_412_status", "http_412_exc", "code_minus_352"])
def test_bilibili_handles_risk_control_without_wbi_forging(tmp_path: Path, mode: str) -> None:
    def fake_opener(request: Request, timeout: float) -> tuple[int, dict[str, str], bytes]:
        if mode == "http_412_status":
            return (
                412,
                {"content-type": "application/json"},
                b'{"code": -412, "message": "blocked"}',
            )
        if mode == "http_412_exc":
            raise HTTPError(
                request.full_url, 412, "Precondition Failed", Message(), io.BytesIO(b"")
            )
        return 200, {"content-type": "application/json"}, b'{"code": -352, "message": "risk"}'

    client = RateLimitedCachedHttpClient(
        cache_dir=tmp_path / "cache",
        min_interval_seconds=0.0,
        opener=fake_opener,
    )
    collector = BilibiliHotlistCollector(http_client=client)
    res = collector.collect()

    assert res.ok is False
    assert res.items == []
    assert res.error is not None
    assert "WBI signature forging is disabled" in res.error


@pytest.mark.parametrize(
    "collector_cls",
    [WeiboHotlistCollector, ZhihuHotlistCollector, DouyinHotlistCollector],
)
@pytest.mark.parametrize(
    "scenario",
    ["http_401_exc", "http_403_exc", "http_401_status", "html_login_redirect", "location_login"],
)
def test_tier2_login_wall_guards_degrade_cleanly(
    tmp_path: Path,
    collector_cls,
    scenario: str,
) -> None:
    calls = [0]

    def fake_opener(request: Request, timeout: float) -> tuple[int, dict[str, str], bytes]:
        calls[0] += 1
        if scenario == "http_401_exc":
            raise HTTPError(request.full_url, 401, "Unauthorized", Message(), io.BytesIO(b""))
        if scenario == "http_403_exc":
            raise HTTPError(request.full_url, 403, "Forbidden", Message(), io.BytesIO(b""))
        if scenario == "http_401_status":
            return 401, {"content-type": "application/json"}, b'{"error": "unauthorized"}'
        if scenario == "html_login_redirect":
            html = "<!doctype html><html><body><h1>请先登录 passport</h1></body></html>"
            return 200, {"content-type": "text/html; charset=utf-8"}, html.encode("utf-8")
        return (
            302,
            {"location": "https://passport.weibo.com/signin", "content-type": "text/html"},
            b"",
        )

    client = RateLimitedCachedHttpClient(
        cache_dir=tmp_path / "cache",
        min_interval_seconds=0.0,
        opener=fake_opener,
    )
    collector = collector_cls(http_client=client)
    res = collector.collect()

    assert res.ok is False
    assert res.items == []
    assert res.error is not None
    assert "login" in res.error.lower() or "401" in res.error or "403" in res.error
    # Non-2xx / login-wall responses must not be falsely served as successful items.
    if scenario == "http_401_status":
        # Verify 401 response was not cached by calling again.
        collector.collect()
        assert calls[0] == 2


def test_collector_redacts_query_params_in_errors(tmp_path: Path) -> None:
    def failing_opener(request: Request, timeout: float) -> tuple[int, dict[str, str], bytes]:
        raise RuntimeError(f"failed fetching {request.full_url}")

    client = RateLimitedCachedHttpClient(
        cache_dir=tmp_path / "cache",
        min_interval_seconds=0.0,
        opener=failing_opener,
    )
    collector = HackerNewsHotlistCollector(
        http_client=client,
        url="https://hn.algolia.com/api/v1/search?api_key=super_secret_token",
    )
    res = collector.collect()
    assert res.ok is False
    assert res.error is not None
    assert "super_secret_token" not in res.error
    assert "https://hn.algolia.com/api/v1/search" in res.error


def test_registry_filtering_and_limit_parsing() -> None:
    default_specs = resolve_hotlist_sources(None)
    assert len(default_specs) == 7
    assert all(spec.tier == 1 for spec in default_specs)
    assert resolve_hotlist_sources("") == default_specs
    assert resolve_hotlist_sources("tier1") == default_specs

    tier2_specs = resolve_hotlist_sources("tier2")
    assert [spec.key for spec in tier2_specs] == ["weibo", "zhihu", "douyin"]

    all_specs = resolve_hotlist_sources("all")
    assert len(all_specs) == len(HOTLIST_REGISTRY) == 10

    assert resolve_hotlist_sources("none") == []
    assert resolve_hotlist_sources("off") == []

    custom = resolve_hotlist_sources("hackernews,hotlist_weibo,v2ex")
    assert [spec.key for spec in custom] == ["hackernews", "weibo", "v2ex"]

    excluded = resolve_hotlist_sources("tier1,-bilibili,-baidu")
    assert "bilibili" not in [s.key for s in excluded]
    assert "baidu" not in [s.key for s in excluded]
    assert len(excluded) == 5

    with pytest.raises(ValueError, match="Unknown hot-list source"):
        resolve_hotlist_sources("hackernews,nonexistent_platform")

    assert parse_hotlist_limit_env(None) == 15
    assert parse_hotlist_limit_env("25") == 25
    assert parse_hotlist_limit_env("0") == 1
    with pytest.raises(ValueError, match="Invalid DEALINTEL_HOTLIST_LIMIT"):
        parse_hotlist_limit_env("abc")


def test_build_default_collectors_and_hn_rss_coordination(tmp_path: Path) -> None:
    config = PipelineConfig(cache_dir=tmp_path / "cache")
    collectors = build_default_collectors(config)
    names = [c.source_name for c in collectors]

    assert "github_trending" in names
    assert "rss_github_blog" in names
    # rss_hn_frontpage is omitted by default when hotlist_hackernews is active.
    assert "rss_hn_frontpage" not in names
    assert "hotlist_hackernews" in names

    hotlist_names = [n for n in names if n.startswith("hotlist_")]
    assert len(hotlist_names) == 7
    assert "hotlist_weibo" not in names
    assert "hotlist_zhihu" not in names
    assert "hotlist_douyin" not in names

    # When hackernews hot-list is disabled, default rss_hn_frontpage remains active.
    no_hn_config = PipelineConfig(
        cache_dir=tmp_path / "cache",
        hotlist_sources_env="v2ex,juejin",
    )
    no_hn_names = [c.source_name for c in build_default_collectors(no_hn_config)]
    assert "rss_hn_frontpage" in no_hn_names
    assert "hotlist_hackernews" not in no_hn_names
    assert "hotlist_v2ex" in no_hn_names
    assert "hotlist_juejin" in no_hn_names


def test_credibility_and_plain_summary_for_hotlist_items() -> None:
    # Hot-list item with NO description and NO published_at still earns 来源直采.
    hot_item = Item(
        title="多家云厂商推出年末开发者免费额度",
        url="https://www.baidu.com/s?wd=cloud",
        source="hotlist_baidu",
        category_hint="AI·科技情报",
        published_at=None,
        raw={
            "platform": "百度热搜",
            "rank": 2,
            "hot_value": 3651200,
            "hot_label": "热搜指数 3,651,200",
            "comments": 45,
            "verified_source": True,
        },
    )
    credibility = determine_credibility(hot_item)
    assert credibility == CREDIBILITY_VERIFIED

    summary = build_plain_summary(hot_item, credibility)
    assert "平台：百度热搜" in summary
    assert "排名：#2" in summary
    assert "热搜指数 3,651,200" in summary
    assert "讨论：45" in summary
    assert "待核实" not in summary

    # Unverified hot-list item stays 待核实.
    unverified_hot = Item(
        title="未核实热榜传闻",
        url="https://www.baidu.com/s?wd=rumor",
        source="hotlist_baidu",
        category_hint="AI·科技情报",
        published_at=None,
        raw={"platform": "百度热搜", "rank": 5, "hot_value": 1000, "verified_source": False},
    )
    assert determine_credibility(unverified_hot) == CREDIBILITY_UNVERIFIED


def test_cli_hotlist_flags_and_env(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("DEALINTEL_HOTLIST_SOURCES", "tier1,weibo")
    monkeypatch.setenv("DEALINTEL_HOTLIST_LIMIT", "12")
    parser = _build_parser()

    args_env = parser.parse_args(["run"])
    assert args_env.hotlist_sources == "tier1,weibo"
    assert args_env.hotlist_limit == 12

    args_cli = parser.parse_args(
        ["run", "--hotlist-sources", "hackernews,v2ex", "--hotlist-limit", "5"]
    )
    assert args_cli.hotlist_sources == "hackernews,v2ex"
    assert args_cli.hotlist_limit == 5


def test_end_to_end_m2_pipeline_with_offline_hotlist_fixtures(tmp_path: Path) -> None:
    fixture_map = {
        "hn.algolia.com": "hackernews.json",
        "v2ex.com": "v2ex.json",
        "api.juejin.cn": "juejin.json",
        "sspai.com": "sspai.json",
        "top.baidu.com": "baidu.json",
        "toutiao.com": "toutiao.json",
        "s.search.bilibili.com": "bilibili_hotword.json",
    }

    def fake_opener(request: Request, timeout: float) -> tuple[int, dict[str, str], bytes]:
        for host_key, filename in fixture_map.items():
            if host_key in request.full_url:
                return (
                    200,
                    {"content-type": "application/json"},
                    (HOTLIST_FIXTURES / filename).read_bytes(),
                )
        raise AssertionError(f"Unexpected network URL: {request.full_url}")

    http_client = RateLimitedCachedHttpClient(
        cache_dir=tmp_path / "cache",
        min_interval_seconds=0.0,
        opener=fake_opener,
    )
    collectors = build_hotlist_collectors(http_client, sources_spec="tier1", limit=10)
    assert len(collectors) == 7
    assert {
        type(c)
        for c in collectors
    } == {
        HackerNewsHotlistCollector,
        V2exHotlistCollector,
        JuejinHotlistCollector,
        SspaiHotlistCollector,
        BaiduHotlistCollector,
        ToutiaoHotlistCollector,
        BilibiliHotlistCollector,
    }

    config = PipelineConfig(
        db_path=tmp_path / "storage" / "dealintel.db",
        cache_dir=tmp_path / "cache",
        audit_dir=tmp_path / "storage" / "runs",
        site_dir=tmp_path / "site",
    )
    audit = run_pipeline(
        config,
        collectors=collectors,
        now=datetime(2026, 12, 30, 0, 30, tzinfo=UTC),
    )

    assert audit.status == "ok"
    assert audit.total_sources == 7
    assert audit.succeeded_sources == 7
    assert audit.source_coverage == 1.0
    assert audit.failed_sources == []
    assert audit.added == 14
    assert audit.stored == 14

    html_content = (config.site_dir / "index.html").read_text(encoding="utf-8")
    assert "M2 热榜层" in html_content
    assert "微博 / 知乎 / 抖音热榜（Tier-2 登录敏感源，默认关闭）" in html_content
    assert "来源直采" in html_content
    assert "排名：#1" in html_content
    assert "计划在 M2 热榜层接入 6+ 平台热榜" not in html_content

    data = json.loads((config.site_dir / "data.json").read_text(encoding="utf-8"))
    assert data["total_active"] == 14
    assert all(item["credibility"] == CREDIBILITY_VERIFIED for item in data["items"])
