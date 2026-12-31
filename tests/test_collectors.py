from __future__ import annotations

from pathlib import Path
from urllib.request import Request

import pytest

from collectors.github_trending import GitHubTrendingCollector, parse_github_trending_html
from collectors.http_client import RateLimitedCachedHttpClient
from collectors.rss import RssCollector, RssFeedConfig, parse_feed_xml, parse_rss_feeds_env

FIXTURES = Path(__file__).parent / "fixtures"


def test_parse_github_trending_html_fixture() -> None:
    html = (FIXTURES / "github_trending.html").read_text(encoding="utf-8")
    items = parse_github_trending_html(html, fetched_at="2026-12-30T00:30:00+00:00")

    assert len(items) == 3
    assert items[0].url == "https://github.com/astral-sh/uv"
    assert items[0].source == "github_trending"
    assert items[0].category_hint == "开源项目"
    assert items[0].raw["language"] == "Rust"
    assert items[0].raw["stars"] == 45120
    assert items[0].raw["stars_today"] == 320
    assert items[2].url == "https://github.com/python/cpython"


def test_parse_rss_and_atom_fixtures() -> None:
    rss_xml = (FIXTURES / "sample_rss.xml").read_text(encoding="utf-8")
    rss_feed = RssFeedConfig(
        name="rss_hn",
        url="https://hnrss.org/frontpage",
        category_hint="AI·科技情报",
    )
    rss_items = parse_feed_xml(rss_xml, rss_feed)
    assert len(rss_items) == 3
    assert rss_items[0].url.startswith("https://docs.python.org/3.12/whatsnew/3.12.html")
    assert rss_items[0].published_at == "2026-12-30T08:00:00+00:00"
    assert rss_items[2].published_at is None
    assert rss_items[2].raw["description"] == ""

    atom_xml = (FIXTURES / "sample_atom.xml").read_text(encoding="utf-8")
    atom_feed = RssFeedConfig(
        name="rss_github_blog",
        url="https://github.blog/feed/",
        category_hint="开源项目",
    )
    atom_items = parse_feed_xml(atom_xml, atom_feed)
    assert len(atom_items) == 2
    assert atom_items[0].url == "https://github.blog/news-insights/product-news/actions-update/"
    assert atom_items[0].published_at == "2026-12-30T09:15:00+00:00"


def test_http_client_rate_limit_ttl_and_etag_304(tmp_path: Path) -> None:
    calls: list[dict[str, str]] = []
    sleeps: list[float] = []
    monotonic_time = [100.0]
    wall_time = [1_700_000_000.0]

    def fake_clock() -> float:
        return monotonic_time[0]

    def fake_sleep(seconds: float) -> None:
        sleeps.append(seconds)
        monotonic_time[0] += seconds

    def fake_wall() -> float:
        return wall_time[0]

    def fake_opener(request: Request, timeout: float) -> tuple[int, dict[str, str], bytes]:
        headers_lower = {k.lower(): v for k, v in request.header_items()}
        calls.append(headers_lower)
        if headers_lower.get("if-none-match") == '"v1"':
            return 304, {"etag": '"v1"'}, b""
        return 200, {"etag": '"v1"', "content-type": "text/html"}, b"<html>ok</html>"

    client = RateLimitedCachedHttpClient(
        cache_dir=tmp_path / "cache",
        min_interval_seconds=2.0,
        default_ttl_seconds=60,
        sleep_fn=fake_sleep,
        clock_fn=fake_clock,
        wall_clock_fn=fake_wall,
        opener=fake_opener,
    )

    # First fetch hits network.
    r1 = client.get("https://github.com/trending")
    assert r1.from_cache is False
    assert len(calls) == 1

    # Second fetch within TTL serves directly from local cache without network call.
    r2 = client.get("https://github.com/trending")
    assert r2.from_cache is True
    assert len(calls) == 1

    # Expire TTL; conditional GET sends If-None-Match and enforces per-host rate limit.
    wall_time[0] += 120.0
    monotonic_time[0] += 0.5  # Only 0.5s since first request -> must sleep 1.5s.
    r3 = client.get("https://github.com/trending")
    assert r3.from_cache is True
    assert r3.text == "<html>ok</html>"
    assert len(calls) == 2
    assert calls[1].get("if-none-match") == '"v1"'
    assert sleeps == [pytest.approx(1.5)]


def test_collectors_end_to_end_with_cached_fixtures(tmp_path: Path) -> None:
    trending_html = (FIXTURES / "github_trending.html").read_bytes()
    rss_bytes = (FIXTURES / "sample_rss.xml").read_bytes()

    def fake_opener(request: Request, timeout: float) -> tuple[int, dict[str, str], bytes]:
        if "github.com/trending" in request.full_url:
            return 200, {"etag": '"gh-1"'}, trending_html
        return 200, {"etag": '"rss-1"'}, rss_bytes

    client = RateLimitedCachedHttpClient(
        cache_dir=tmp_path / "cache",
        min_interval_seconds=0.0,
        opener=fake_opener,
    )
    gh = GitHubTrendingCollector(http_client=client)
    rss = RssCollector(
        http_client=client,
        feed=RssFeedConfig(name="rss_sample", url="https://hnrss.org/frontpage?token=secret123"),
    )

    gh_res = gh.collect()
    rss_res = rss.collect()
    assert gh_res.ok and len(gh_res.items) == 3
    assert rss_res.ok and len(rss_res.items) == 3

    # Second run hits local cache.
    assert gh.collect().from_cache is True
    assert rss.collect().from_cache is True


def test_parse_rss_feeds_env_and_redacted_error(tmp_path: Path) -> None:
    feeds = parse_rss_feeds_env(
        "my_feed|https://github.blog/feed/?secret=xyz|开源项目|unverified"
    )
    assert len(feeds) == 1
    assert feeds[0].name == "my_feed"
    assert feeds[0].category_hint == "开源项目"
    assert feeds[0].verified_source is False

    def failing_opener(request: Request, timeout: float) -> tuple[int, dict[str, str], bytes]:
        raise RuntimeError("boom")

    client = RateLimitedCachedHttpClient(
        cache_dir=tmp_path / "cache",
        min_interval_seconds=0.0,
        opener=failing_opener,
    )
    res = RssCollector(http_client=client, feed=feeds[0]).collect()
    assert res.ok is False
    assert res.error is not None
    assert "secret=xyz" not in res.error
