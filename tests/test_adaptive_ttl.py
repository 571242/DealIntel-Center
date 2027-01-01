from __future__ import annotations

import gzip
import io
import json
from datetime import UTC, datetime, timedelta
from email.message import Message
from email.utils import format_datetime
from pathlib import Path
from urllib.error import HTTPError
from urllib.request import Request

import pytest

from collectors.adaptive import AdaptiveTTLPolicy, parse_retry_after
from collectors.hotlist import HackerNewsHotlistCollector, WeiboHotlistCollector
from collectors.http_client import (
    CooldownActiveError,
    LoginWallHttpError,
    RateLimitedCachedHttpClient,
    RateLimitHttpError,
)
from pipeline.audit import RunAudit
from pipeline.cli import _build_parser
from pipeline.cli import main as cli_main
from pipeline.runner import PipelineConfig, run_pipeline

HOTLIST_FIXTURES = Path(__file__).parent / "fixtures" / "hotlist"


def test_adaptive_ttl_grows_on_unchanged_and_304_and_resets_on_change(tmp_path: Path) -> None:
    wall_time = [1_700_000_000.0]
    payloads = [
        (200, {"etag": '"v1"', "content-type": "application/json"}, b'{"items": [1]}'),
        (304, {"etag": '"v1"'}, b""),
        (200, {"etag": '"v1"', "content-type": "application/json"}, b'{"items": [1]}'),
        (200, {"etag": '"v2"', "content-type": "application/json"}, b'{"items": [1, 2]}'),
        (200, {"etag": '"v3"', "content-type": "application/json"}, b'{"items": [1, 2, 3]}'),
    ]
    call_idx = [0]

    def fake_opener(request: Request, timeout: float) -> tuple[int, dict[str, str], bytes]:
        resp = payloads[call_idx[0]]
        call_idx[0] += 1
        return resp

    policy = AdaptiveTTLPolicy(
        cache_dir=tmp_path / "cache",
        min_ttl_seconds=300,
        base_ttl_seconds=600,
        max_ttl_seconds=1200,
        growth_factor=1.5,
        shrink_factor=0.5,
        wall_clock_fn=lambda: wall_time[0],
    )
    client = RateLimitedCachedHttpClient(
        cache_dir=tmp_path / "cache",
        min_interval_seconds=0.0,
        default_ttl_seconds=600,
        adaptive_policy=policy,
        wall_clock_fn=lambda: wall_time[0],
        opener=fake_opener,
    )

    # 1. Initial fetch establishes baseline hash and base TTL (600s).
    r1 = client.get("https://api.example.org/hot", source_key="src_demo")
    assert r1.from_cache is False
    assert r1.effective_ttl_seconds == 600
    assert r1.content_changed is True

    # 2. Expire TTL -> HTTP 304 grows TTL by 1.5x (600 -> 900).
    wall_time[0] += 601.0
    r2 = client.get("https://api.example.org/hot", source_key="src_demo")
    assert r2.from_cache is True
    assert r2.effective_ttl_seconds == 900
    assert r2.content_changed is False

    # 3. Expire TTL -> 200 with identical payload hash grows TTL to max_ttl_seconds (1200).
    wall_time[0] += 901.0
    r3 = client.get("https://api.example.org/hot", source_key="src_demo")
    assert r3.from_cache is False
    assert r3.effective_ttl_seconds == 1200
    assert r3.content_changed is False

    # 4. Expire TTL -> changed payload resets TTL back down to base_ttl_seconds (600).
    wall_time[0] += 1201.0
    r4 = client.get("https://api.example.org/hot", source_key="src_demo")
    assert r4.from_cache is False
    assert r4.effective_ttl_seconds == 600
    assert r4.content_changed is True

    # 5. Another changed payload steps TTL further down toward min_ttl_seconds (300).
    wall_time[0] += 601.0
    r5 = client.get("https://api.example.org/hot", source_key="src_demo")
    assert r5.effective_ttl_seconds == 300
    assert r5.content_changed is True


def test_adaptive_ttl_persists_and_reloads_across_client_instances(tmp_path: Path) -> None:
    cache_dir = tmp_path / "cache"
    wall_time = [1_700_000_000.0]
    calls = [0]

    def opener_1(request: Request, timeout: float) -> tuple[int, dict[str, str], bytes]:
        calls[0] += 1
        return 200, {"content-type": "application/json"}, b'{"k": "v1"}'

    policy_1 = AdaptiveTTLPolicy(
        cache_dir=cache_dir,
        min_ttl_seconds=300,
        base_ttl_seconds=600,
        max_ttl_seconds=3600,
        wall_clock_fn=lambda: wall_time[0],
    )
    client_1 = RateLimitedCachedHttpClient(
        cache_dir=cache_dir,
        min_interval_seconds=0.0,
        default_ttl_seconds=600,
        adaptive_policy=policy_1,
        wall_clock_fn=lambda: wall_time[0],
        opener=opener_1,
    )
    client_1.get("https://api.example.org/feed", source_key="persisted_src")
    wall_time[0] += 601.0
    r2 = client_1.get("https://api.example.org/feed", source_key="persisted_src")
    assert r2.effective_ttl_seconds == 900
    assert calls[0] == 2
    assert (cache_dir / "adaptive_ttl_state.json").exists()

    # Construct brand-new policy and HTTP client reading from the same storage/cache dir.
    policy_2 = AdaptiveTTLPolicy(
        cache_dir=cache_dir,
        min_ttl_seconds=300,
        base_ttl_seconds=600,
        max_ttl_seconds=3600,
        wall_clock_fn=lambda: wall_time[0],
    )
    client_2 = RateLimitedCachedHttpClient(
        cache_dir=cache_dir,
        min_interval_seconds=0.0,
        default_ttl_seconds=600,
        adaptive_policy=policy_2,
        wall_clock_fn=lambda: wall_time[0],
        opener=opener_1,
    )
    # 700s later is past base 600s, but still inside persisted adaptive TTL of 900s!
    wall_time[0] += 700.0
    r3 = client_2.get("https://api.example.org/feed", source_key="persisted_src")
    assert r3.from_cache is True
    assert r3.effective_ttl_seconds == 900
    assert calls[0] == 2


def test_adaptive_ttl_corrupted_state_file_recovery(tmp_path: Path) -> None:
    cache_dir = tmp_path / "cache"
    cache_dir.mkdir(parents=True, exist_ok=True)
    state_file = cache_dir / "adaptive_ttl_state.json"

    # Case 1: truncated/corrupted JSON
    state_file.write_text("{broken json", encoding="utf-8")
    policy = AdaptiveTTLPolicy(cache_dir=cache_dir, base_ttl_seconds=1800)
    assert policy.get_effective_ttl("any_source") == 1800

    # Case 2: valid JSON but wrong top-level shape
    state_file.write_text('["not", "a", "dict"]', encoding="utf-8")
    policy2 = AdaptiveTTLPolicy(cache_dir=cache_dir, base_ttl_seconds=1200)
    assert policy2.get_effective_ttl("any_source") == 1200

    # Subsequent write atomically repairs state file.
    ttl, changed = policy2.record_success("any_source", content_hash="abc123")
    assert ttl == 1200
    assert changed is True
    reloaded = json.loads(state_file.read_text(encoding="utf-8"))
    assert reloaded["sources"]["any_source"]["last_content_hash"] == "abc123"


def test_adaptive_ttl_secret_hygiene_strips_query_tokens(tmp_path: Path) -> None:
    cache_dir = tmp_path / "cache"
    policy = AdaptiveTTLPolicy(cache_dir=cache_dir)
    client = RateLimitedCachedHttpClient(
        cache_dir=cache_dir,
        min_interval_seconds=0.0,
        adaptive_policy=policy,
        opener=lambda req, timeout: (200, {"content-type": "application/json"}, b'{"ok": true}'),
    )
    client.get("https://api.example.org/items?api_key=TOP_SECRET_999&token=abc")

    state_text = (cache_dir / "adaptive_ttl_state.json").read_text(encoding="utf-8")
    assert "TOP_SECRET_999" not in state_text
    assert "token=abc" not in state_text
    assert "https://api.example.org/items" in state_text

    for meta_file in cache_dir.glob("*.meta.json"):
        meta_text = meta_file.read_text(encoding="utf-8")
        assert "TOP_SECRET_999" not in meta_text


def test_http_client_per_host_intervals_with_fallback(tmp_path: Path) -> None:
    sleeps: list[float] = []
    mono = [10.0]

    def fake_sleep(sec: float) -> None:
        sleeps.append(sec)
        mono[0] += sec

    client = RateLimitedCachedHttpClient(
        cache_dir=tmp_path / "cache",
        min_interval_seconds=1.0,
        per_host_intervals={"slow.example.org": 3.5},
        default_ttl_seconds=0,
        sleep_fn=fake_sleep,
        clock_fn=lambda: mono[0],
        opener=lambda req, timeout: (200, {"content-type": "text/plain"}, b"ok"),
    )

    client.get("https://slow.example.org/a")
    mono[0] += 0.5
    client.get("https://slow.example.org/b")  # needs 3.0s sleep

    client.get("https://default.example.org/a")
    mono[0] += 0.25
    client.get("https://default.example.org/b")  # falls back to 1.0s -> needs 0.75s sleep

    assert sleeps == [pytest.approx(3.0), pytest.approx(0.75)]


def test_http_client_get_json_gzip_and_accept_header(tmp_path: Path) -> None:
    seen_headers: list[dict[str, str]] = []
    compressed = gzip.compress(json.dumps({"hello": "world", "count": 42}).encode("utf-8"))

    def fake_opener(request: Request, timeout: float) -> tuple[int, dict[str, str], bytes]:
        seen_headers.append({k.lower(): v for k, v in request.header_items()})
        return (
            200,
            {"Content-Type": "application/json", "Content-Encoding": "gzip"},
            compressed,
        )

    client = RateLimitedCachedHttpClient(
        cache_dir=tmp_path / "cache",
        min_interval_seconds=0.0,
        default_ttl_seconds=600,
        opener=fake_opener,
    )
    payload = client.get_json("https://api.example.org/gzip-feed", source_key="gzip_src")
    assert payload == {"hello": "world", "count": 42}
    assert seen_headers[0]["accept"] == "application/json"
    assert "gzip" in seen_headers[0].get("accept-encoding", "")

    # Cached read returns parsed JSON without hitting network again.
    payload_cached = client.get_json("https://api.example.org/gzip-feed", source_key="gzip_src")
    assert payload_cached == {"hello": "world", "count": 42}
    assert len(seen_headers) == 1


def test_http_client_get_json_detects_html_login_redirect_and_records_cooldown(
    tmp_path: Path,
) -> None:
    wall_time = [1_700_000_000.0]
    calls = [0]

    def fake_opener(request: Request, timeout: float) -> tuple[int, dict[str, str], bytes]:
        calls[0] += 1
        html = "<!doctype html><html><body><h1>请先登录</h1><form>passport</form></body></html>"
        return 200, {"content-type": "text/html; charset=utf-8"}, html.encode("utf-8")

    policy = AdaptiveTTLPolicy(
        cache_dir=tmp_path / "cache",
        min_ttl_seconds=300,
        base_ttl_seconds=600,
        max_ttl_seconds=3600,
        wall_clock_fn=lambda: wall_time[0],
    )
    client = RateLimitedCachedHttpClient(
        cache_dir=tmp_path / "cache",
        min_interval_seconds=0.0,
        adaptive_policy=policy,
        wall_clock_fn=lambda: wall_time[0],
        opener=fake_opener,
    )

    with pytest.raises(LoginWallHttpError) as exc_info:
        client.get_json("https://weibo.com/ajax/side/hotSearch", source_key="hotlist_weibo")
    assert exc_info.value.error_kind == "login_wall"
    assert calls[0] == 1

    # Immediate retry is blocked by disk-backed cooldown without making a network request.
    with pytest.raises(CooldownActiveError) as cd_exc:
        client.get_json("https://weibo.com/ajax/side/hotSearch", source_key="hotlist_weibo")
    assert cd_exc.value.error_kind == "login_wall"
    assert calls[0] == 1


def test_http_429_honors_numeric_and_http_date_retry_after_and_exponential_backoff(
    tmp_path: Path,
) -> None:
    wall_time = [1_700_000_000.0]
    calls = [0]

    # Verify HTTP-date Retry-After parsing helper directly.
    future_dt = datetime.fromtimestamp(wall_time[0], tz=UTC) + timedelta(seconds=240)
    http_date = format_datetime(future_dt, usegmt=True)
    assert parse_retry_after("120", wall_time[0]) == pytest.approx(120.0)
    assert parse_retry_after(http_date, wall_time[0]) == pytest.approx(240.0, abs=1.0)
    assert parse_retry_after("invalid", wall_time[0]) is None

    def opener_numeric_429(request: Request, timeout: float) -> tuple[int, dict[str, str], bytes]:
        calls[0] += 1
        hdrs = Message()
        hdrs["Retry-After"] = "120"
        raise HTTPError(request.full_url, 429, "Too Many Requests", hdrs, io.BytesIO(b""))

    policy = AdaptiveTTLPolicy(
        cache_dir=tmp_path / "cache",
        min_ttl_seconds=60,
        base_ttl_seconds=300,
        max_ttl_seconds=1200,
        wall_clock_fn=lambda: wall_time[0],
    )
    client = RateLimitedCachedHttpClient(
        cache_dir=tmp_path / "cache",
        min_interval_seconds=0.0,
        adaptive_policy=policy,
        wall_clock_fn=lambda: wall_time[0],
        opener=opener_numeric_429,
    )

    with pytest.raises(RateLimitHttpError) as exc_info:
        client.get("https://api.example.org/rate", source_key="src_429")
    assert exc_info.value.retry_after_seconds == pytest.approx(120.0)
    assert calls[0] == 1

    # Within 120s cooldown -> blocked without hitting network.
    wall_time[0] += 60.0
    with pytest.raises(CooldownActiveError) as cd_exc:
        client.get("https://api.example.org/rate", source_key="src_429")
    assert cd_exc.value.error_kind == "rate_limit"
    assert calls[0] == 1

    # After 120s passes -> network call resumes; test HTTP-date 429 returned directly.
    wall_time[0] += 65.0
    future_dt2 = datetime.fromtimestamp(wall_time[0], tz=UTC) + timedelta(seconds=180)
    client._opener = lambda req, timeout: (
        429,
        {"Retry-After": format_datetime(future_dt2, usegmt=True)},
        b"slow down",
    )
    with pytest.raises(RateLimitHttpError) as exc2:
        client.get("https://api.example.org/rate", source_key="src_429")
    assert exc2.value.retry_after_seconds == pytest.approx(180.0, abs=1.0)
    assert calls[0] == 1  # opener_numeric_429 was not called again

    # Without Retry-After, exponential backoff applies up to max_ttl_seconds.
    state1 = policy.record_failure("src_exp", error_kind="login_wall", now_wall=wall_time[0])
    assert state1.cooldown_until == pytest.approx(wall_time[0] + 300.0)
    state2 = policy.record_failure("src_exp", error_kind="login_wall", now_wall=wall_time[0])
    assert state2.cooldown_until == pytest.approx(wall_time[0] + 600.0)
    state3 = policy.record_failure("src_exp", error_kind="login_wall", now_wall=wall_time[0])
    assert state3.cooldown_until == pytest.approx(wall_time[0] + 1200.0)  # capped at max_ttl


def test_run_audit_and_pipeline_graceful_degradation_on_optional_login_wall(
    tmp_path: Path,
) -> None:
    hn_bytes = (HOTLIST_FIXTURES / "hackernews.json").read_bytes()

    def fake_opener(request: Request, timeout: float) -> tuple[int, dict[str, str], bytes]:
        if "hn.algolia.com" in request.full_url:
            return 200, {"content-type": "application/json"}, hn_bytes
        if "weibo.com" in request.full_url:
            html = "<!doctype html><html><body>请先登录 passport</body></html>"
            return 200, {"content-type": "text/html"}, html.encode("utf-8")
        raise AssertionError(f"Unexpected URL: {request.full_url}")

    policy = AdaptiveTTLPolicy(cache_dir=tmp_path / "cache", base_ttl_seconds=900)
    http_client = RateLimitedCachedHttpClient(
        cache_dir=tmp_path / "cache",
        min_interval_seconds=0.0,
        default_ttl_seconds=900,
        adaptive_policy=policy,
        opener=fake_opener,
    )
    collectors = [
        HackerNewsHotlistCollector(http_client=http_client, ttl_seconds=900),
        WeiboHotlistCollector(http_client=http_client, ttl_seconds=900),
    ]
    config = PipelineConfig(
        db_path=tmp_path / "storage" / "dealintel.db",
        cache_dir=tmp_path / "cache",
        audit_dir=tmp_path / "storage" / "runs",
        site_dir=tmp_path / "site",
    )

    audit = run_pipeline(
        config,
        collectors=collectors,
        now=datetime(2026, 12, 31, 0, 30, tzinfo=UTC),
    )

    assert audit.status == "degraded"
    assert audit.failed_sources == []
    assert audit.degraded_sources == ["hotlist_weibo"]
    assert "hotlist_weibo" in audit.degraded_source_reasons
    assert audit.source_effective_ttls["hotlist_hackernews"] == 900
    assert audit.source_effective_ttls["hotlist_weibo"] == 900
    assert audit.succeeded_sources == 1
    assert audit.total_sources == 2

    latest_json = json.loads((config.audit_dir / "latest-run.json").read_text(encoding="utf-8"))
    assert latest_json["status"] == "degraded"
    assert latest_json["degraded_sources"] == ["hotlist_weibo"]
    assert latest_json["source_effective_ttls"]["hotlist_hackernews"] == 900

    latest_md = (config.audit_dir / "latest-run.md").read_text(encoding="utf-8")
    assert "## Effective Source TTLs" in latest_md
    assert "## Degraded Sources (Login Wall)" in latest_md
    assert "`hotlist_weibo`" in latest_md


def test_cli_adaptive_ttl_flags_and_exit_code_zero_on_optional_degradation(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("DEALINTEL_MIN_CACHE_TTL", "120")
    monkeypatch.setenv("DEALINTEL_MAX_CACHE_TTL", "7200")
    monkeypatch.setenv("DEALINTEL_ADAPTIVE_TTL_GROWTH", "2.0")
    parser = _build_parser()

    args_env = parser.parse_args(["run"])
    assert args_env.min_cache_ttl == 120
    assert args_env.max_cache_ttl == 7200
    assert args_env.adaptive_ttl_growth == pytest.approx(2.0)

    args_cli = parser.parse_args(
        [
            "run",
            "--min-cache-ttl",
            "60",
            "--max-cache-ttl",
            "3600",
            "--adaptive-ttl-growth",
            "1.75",
        ]
    )
    assert args_cli.min_cache_ttl == 60
    assert args_cli.max_cache_ttl == 3600
    assert args_cli.adaptive_ttl_growth == pytest.approx(1.75)

    # Mock run_pipeline to verify CLI exit code 0 on degraded optional login-wall run.
    degraded_audit = RunAudit(
        run_at="2026-12-31T00:30:00+00:00",
        hits=2,
        candidates=2,
        stored=2,
        duplicates=0,
        filtered=0,
        added=2,
        total_sources=2,
        succeeded_sources=1,
        source_coverage=0.5,
        failed_sources=[],
        degraded_sources=["hotlist_weibo"],
        degraded_source_reasons={"hotlist_weibo": "LoginWallHttpError: login wall"},
        source_effective_ttls={"hotlist_hackernews": 1800, "hotlist_weibo": 1800},
        status="degraded",
    )
    monkeypatch.setattr("pipeline.cli.run_pipeline", lambda cfg: degraded_audit)
    exit_code = cli_main(
        [
            "run",
            "--db-path",
            str(tmp_path / "db.sqlite"),
            "--cache-dir",
            str(tmp_path / "cache"),
            "--audit-dir",
            str(tmp_path / "runs"),
            "--site-dir",
            str(tmp_path / "site"),
            "--fail-on-source-error",
        ]
    )
    assert exit_code == 0

    # Verify required source failure still exits with code 2.
    failed_req_audit = RunAudit(
        run_at="2026-12-31T00:30:00+00:00",
        hits=2,
        candidates=2,
        stored=2,
        duplicates=0,
        filtered=0,
        added=2,
        total_sources=2,
        succeeded_sources=1,
        source_coverage=0.5,
        failed_sources=["github_trending"],
        failed_source_errors={"github_trending": "HTTP error 503"},
        status="partial_failure",
    )
    monkeypatch.setattr("pipeline.cli.run_pipeline", lambda cfg: failed_req_audit)
    exit_code_fail = cli_main(
        [
            "run",
            "--db-path",
            str(tmp_path / "db.sqlite"),
            "--fail-on-source-error",
        ]
    )
    assert exit_code_fail == 2
