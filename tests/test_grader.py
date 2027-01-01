from __future__ import annotations

import json
import sqlite3
import urllib.error
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

from collectors.base import BaseCollector
from collectors.models import CollectorResult, Item
from pipeline.channels import CREDIBILITY_UNVERIFIED, CREDIBILITY_VERIFIED
from pipeline.cli import _build_parser
from pipeline.grader import (
    DEFAULT_AI_BASE_URL,
    DEFAULT_AI_MAX_ITEMS,
    DEFAULT_AI_MODEL,
    DEFAULT_AI_TIMEOUT,
    OFFER_TYPES,
    GraderConfig,
    ItemGrader,
    compute_expire_at,
    detect_deadline_and_expiry,
    grade_item_fallback,
    is_expiring_within_24h,
)
from pipeline.runner import PipelineConfig, run_pipeline
from pipeline.site_generator import generate_static_site
from storage.db import SQLiteStorage, StoredItem


class _MockHTTPResponse:
    def __init__(self, payload: bytes) -> None:
        self._payload = payload

    def read(self) -> bytes:
        return self._payload

    def __enter__(self) -> _MockHTTPResponse:
        return self

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        return None


class _StaticCollector(BaseCollector):
    def __init__(self, source_name: str, items: list[Item]) -> None:
        self.source_name = source_name
        self._items = items

    def collect(self) -> CollectorResult:
        return CollectorResult(
            source_name=self.source_name,
            items=list(self._items),
            fetched_at="2026-12-30T08:00:00+00:00",
        )


def _sample_item(**overrides: Any) -> Item:
    data: dict[str, Any] = {
        "title": "Epic Games: Hades 限时免费领取",
        "url": "https://store.epicgames.com/en-US/p/hades",
        "source": "rss_deals",
        "category_hint": "游戏限免",
        "published_at": "2026-12-30T08:00:00+00:00",
        "raw": {"description": "限时免费领取，24小时内截止", "verified_source": True},
    }
    data.update(overrides)
    return Item(**data)


def test_openai_request_formatting_and_valid_response(monkeypatch: pytest.MonkeyPatch) -> None:
    captured: dict[str, Any] = {}
    ai_json = {
        "value_score": 92,
        "offer_type": "直接免费",
        "channel": "游戏限免",
        "credibility": CREDIBILITY_VERIFIED,
        "summary": "Epic 限时免费领取 Hades，24 小时内有效。",
        "expiring_24h": True,
        "deadline_at": "2026-12-30T20:00:00Z",
    }
    envelope = json.dumps({"choices": [{"message": {"content": json.dumps(ai_json)}}]}).encode(
        "utf-8"
    )

    def _fake_urlopen(req: Any, timeout: float = 0) -> _MockHTTPResponse:
        captured["url"] = req.full_url
        captured["method"] = req.get_method()
        captured["auth"] = req.get_header("Authorization")
        captured["content_type"] = req.get_header("Content-type")
        captured["timeout"] = timeout
        captured["body"] = json.loads(req.data.decode("utf-8"))
        return _MockHTTPResponse(envelope)

    monkeypatch.setattr("urllib.request.urlopen", _fake_urlopen)

    grader = ItemGrader(
        GraderConfig(
            api_key="sk-test-secret-123",
            base_url="https://api.example.invalid/v1/",
            model="gpt-4o-mini",
            timeout=12.5,
            max_items=5,
        )
    )
    now = datetime(2026, 12, 30, 8, 0, tzinfo=UTC)
    result = grader.grade(_sample_item(), now=now)

    assert captured["url"] == "https://api.example.invalid/v1/chat/completions"
    assert captured["method"] == "POST"
    assert captured["auth"] == "Bearer sk-test-secret-123"
    assert captured["content_type"] == "application/json"
    assert captured["timeout"] == 12.5
    assert captured["body"]["model"] == "gpt-4o-mini"
    assert captured["body"]["response_format"] == {"type": "json_object"}
    assert len(captured["body"]["messages"]) == 2

    assert result.grade_source == "ai"
    assert result.grade_model == "gpt-4o-mini"
    assert result.value_score == 92
    assert result.offer_type == "直接免费"
    assert result.channel == "游戏限免"
    assert result.credibility == CREDIBILITY_VERIFIED
    assert result.expiring_24h is True
    assert result.deadline_at == "2026-12-30T20:00:00+00:00"


@pytest.mark.parametrize(
    "bad_payload",
    [
        b"not-json",
        json.dumps({"choices": []}).encode("utf-8"),
        json.dumps(
            {
                "choices": [
                    {
                        "message": {
                            "content": json.dumps(
                                {
                                    "value_score": 80,
                                    "offer_type": "免费白嫖",  # invalid enum
                                    "channel": "真免费羊毛",
                                    "credibility": CREDIBILITY_VERIFIED,
                                    "summary": "bad offer type",
                                    "expiring_24h": False,
                                    "deadline_at": None,
                                }
                            )
                        }
                    }
                ]
            }
        ).encode("utf-8"),
        json.dumps(
            {
                "choices": [
                    {
                        "message": {
                            "content": json.dumps(
                                {
                                    "value_score": 150,  # out of bounds
                                    "offer_type": "直接免费",
                                    "channel": "真免费羊毛",
                                    "credibility": CREDIBILITY_VERIFIED,
                                    "summary": "bad score",
                                    "expiring_24h": False,
                                    "deadline_at": None,
                                }
                            )
                        }
                    }
                ]
            }
        ).encode("utf-8"),
        json.dumps(
            {
                "choices": [
                    {
                        "message": {
                            "content": json.dumps(
                                {
                                    "value_score": 70,
                                    "offer_type": "直接免费",
                                    "channel": "不存在的频道",  # invalid channel
                                    "credibility": CREDIBILITY_VERIFIED,
                                    "summary": "bad channel",
                                    "expiring_24h": False,
                                    "deadline_at": None,
                                }
                            )
                        }
                    }
                ]
            }
        ).encode("utf-8"),
    ],
)
def test_malformed_or_invalid_ai_response_falls_back(
    monkeypatch: pytest.MonkeyPatch,
    bad_payload: bytes,
) -> None:
    monkeypatch.setattr(
        "urllib.request.urlopen",
        lambda req, timeout=0: _MockHTTPResponse(bad_payload),
    )
    grader = ItemGrader(GraderConfig(api_key="sk-test", model="test-model"))
    result = grader.grade(_sample_item(), now=datetime(2026, 12, 30, 8, 0, tzinfo=UTC))

    assert result.grade_source == "fallback"
    assert result.grade_model is None
    assert result.offer_type in OFFER_TYPES
    assert 0 <= result.value_score <= 100


def test_ai_cannot_upgrade_unverified_credibility_and_network_error_falls_back(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    unverified_item = Item(
        title="Unverified deal rumor",
        url="https://github.blog/post/",
        source="rss_custom",
        category_hint="真免费羊毛",
        published_at="2026-12-30T08:00:00+00:00",
        raw={"description": "Might be free", "verified_source": False},
    )
    ai_json = {
        "value_score": 85,
        "offer_type": "直接免费",
        "channel": "真免费羊毛",
        "credibility": CREDIBILITY_VERIFIED,  # attempted upgrade
        "summary": "据称限时免费。",
        "expiring_24h": False,
        "deadline_at": None,
    }
    envelope = json.dumps({"choices": [{"message": {"content": json.dumps(ai_json)}}]}).encode(
        "utf-8"
    )
    monkeypatch.setattr(
        "urllib.request.urlopen",
        lambda req, timeout=0: _MockHTTPResponse(envelope),
    )

    grader = ItemGrader(GraderConfig(api_key="sk-test"))
    res = grader.grade(unverified_item, now=datetime(2026, 12, 30, 8, 0, tzinfo=UTC))
    assert res.grade_source == "ai"
    assert res.credibility == CREDIBILITY_UNVERIFIED
    assert "待核实" in res.summary

    def _raise_url_error(req: Any, timeout: float = 0) -> Any:
        raise urllib.error.URLError("connection refused")

    monkeypatch.setattr("urllib.request.urlopen", _raise_url_error)
    res_err = grader.grade(_sample_item(), now=datetime(2026, 12, 30, 8, 0, tzinfo=UTC))
    assert res_err.grade_source == "fallback"


def test_offline_fallback_separates_all_five_offer_types_and_enforces_cap(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    now = datetime(2026, 12, 30, 8, 0, tzinfo=UTC)
    cases = [
        ("喜加一：独立游戏免费领取", "真免费羊毛", "直接免费"),
        ("GitHub Student Pack 学生免费领云额度", "真免费羊毛", "条件免费"),
        ("JetBrains IDE 30-day free trial", "AI·科技情报", "试用"),
        ("转发抽奖送年度会员 Giveaway", "真免费羊毛", "抽奖"),
        ("Cloud VPS 50% off 史低特价优惠码", "付费优惠", "付费"),
    ]
    for title, hint, expected_offer in cases:
        item = _sample_item(title=title, category_hint=hint, raw={"description": title})
        grade = grade_item_fallback(item, now=now)
        assert grade.offer_type == expected_offer
        assert grade.grade_source == "fallback"
        assert 0 <= grade.value_score <= 100

    # Verify max_items cap stops AI calls after cap is reached.
    calls = 0
    ai_json = {
        "value_score": 75,
        "offer_type": "直接免费",
        "channel": "开源项目",
        "credibility": CREDIBILITY_VERIFIED,
        "summary": "开源工具。",
        "expiring_24h": False,
        "deadline_at": None,
    }
    envelope = json.dumps({"choices": [{"message": {"content": json.dumps(ai_json)}}]}).encode(
        "utf-8"
    )

    def _counting_urlopen(req: Any, timeout: float = 0) -> _MockHTTPResponse:
        nonlocal calls
        calls += 1
        return _MockHTTPResponse(envelope)

    monkeypatch.setattr("urllib.request.urlopen", _counting_urlopen)
    grader = ItemGrader(GraderConfig(api_key="sk-test", max_items=1))
    first = grader.grade(_sample_item(title="Item 1"), now=now)
    second = grader.grade(_sample_item(title="Item 2"), now=now)
    assert calls == 1
    assert first.grade_source == "ai"
    assert second.grade_source == "fallback"


def test_24h_expiry_detection_explicit_relative_and_default_72h() -> None:
    now = datetime(2026, 12, 30, 8, 0, tzinfo=UTC)

    # 1. Explicit ISO deadline within 24h
    urgent_iso = _sample_item(
        title="Flash API credits",
        raw={"description": "Valid until 2026-12-30T20:00:00Z"},
    )
    deadline_1, exp_1 = detect_deadline_and_expiry(urgent_iso, now)
    assert deadline_1 == "2026-12-30T20:00:00+00:00"
    assert exp_1 is True
    expire_1 = compute_expire_at(now, 72, deadline_1)
    assert expire_1 == datetime(2026, 12, 30, 20, 0, tzinfo=UTC)
    assert is_expiring_within_24h(now, expire_1, flagged_expiring_24h=exp_1) is True

    # 2. Explicit ISO deadline beyond 24h (48h away) -> not expiring_24h, expire_at == deadline
    later_iso = _sample_item(
        title="Weekend deal",
        raw={"deadline_at": "2027-01-01T08:00:00+00:00"},
    )
    deadline_2, exp_2 = detect_deadline_and_expiry(later_iso, now)
    assert deadline_2 == "2027-01-01T08:00:00+00:00"
    assert exp_2 is False
    expire_2 = compute_expire_at(now, 72, deadline_2)
    assert expire_2 == datetime(2027, 1, 1, 8, 0, tzinfo=UTC)
    assert is_expiring_within_24h(now, expire_2, flagged_expiring_24h=exp_2) is False

    # 3. Explicit ISO deadline beyond 72h -> capped by default_ttl_hours (72h)
    far_iso = _sample_item(
        title="Month-long promo",
        raw={"deadline_at": "2027-01-10T08:00:00+00:00"},
    )
    deadline_3, exp_3 = detect_deadline_and_expiry(far_iso, now)
    assert exp_3 is False
    expire_3 = compute_expire_at(now, 72, deadline_3)
    assert expire_3 == now + timedelta(hours=72)

    # 4. Relative countdown cues (English & Chinese)
    rel_en = _sample_item(title="Cloud credits ends in 6 hours", raw={"description": ""})
    deadline_en, exp_en = detect_deadline_and_expiry(rel_en, now)
    assert deadline_en == (now + timedelta(hours=6)).isoformat()
    assert exp_en is True

    rel_zh = _sample_item(title="会员限免仅剩 4 小时", raw={"description": ""})
    deadline_zh, exp_zh = detect_deadline_and_expiry(rel_zh, now)
    assert deadline_zh == (now + timedelta(hours=4)).isoformat()
    assert exp_zh is True

    urgent_cue = _sample_item(title="今日截止：免费字体包", raw={"description": ""})
    deadline_cue, exp_cue = detect_deadline_and_expiry(urgent_cue, now)
    assert deadline_cue is None
    assert exp_cue is True

    # 5. Default 72h item without deadline cues
    normal = _sample_item(
        title="astral-sh/uv",
        category_hint="开源项目",
        raw={"description": "Fast Python package manager", "stars": 50000},
    )
    deadline_n, exp_n = detect_deadline_and_expiry(normal, now)
    assert deadline_n is None
    assert exp_n is False
    expire_n = compute_expire_at(now, 72, deadline_n)
    assert expire_n == now + timedelta(hours=72)
    assert is_expiring_within_24h(now, expire_n, flagged_expiring_24h=exp_n) is False


def test_sqlite_idempotent_migration_preserves_rows_and_lifecycle_events(tmp_path: Path) -> None:
    db_path = tmp_path / "legacy.db"
    # Create pre-M3 schema without grading columns.
    with sqlite3.connect(db_path) as conn:
        conn.executescript(
            """
            CREATE TABLE items (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                source TEXT NOT NULL,
                canonical_url TEXT NOT NULL,
                url TEXT NOT NULL,
                title TEXT NOT NULL,
                category_hint TEXT NOT NULL,
                channel TEXT NOT NULL,
                summary TEXT NOT NULL,
                credibility TEXT NOT NULL,
                published_at TEXT,
                raw_json TEXT NOT NULL,
                first_seen TEXT NOT NULL,
                last_seen TEXT NOT NULL,
                expire_at TEXT NOT NULL,
                status TEXT NOT NULL CHECK(status IN ('active', 'expired', 'archived')),
                UNIQUE(source, canonical_url)
            );
            CREATE TABLE item_lifecycle_events (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                item_id INTEGER NOT NULL,
                from_status TEXT,
                to_status TEXT NOT NULL CHECK(to_status IN ('active', 'expired', 'archived')),
                occurred_at TEXT NOT NULL,
                note TEXT NOT NULL DEFAULT '',
                FOREIGN KEY(item_id) REFERENCES items(id) ON DELETE CASCADE
            );
            INSERT INTO items (
                source, canonical_url, url, title, category_hint, channel, summary,
                credibility, published_at, raw_json, first_seen, last_seen, expire_at, status
            ) VALUES (
                'github_trending', 'https://github.com/astral-sh/uv',
                'https://github.com/astral-sh/uv', 'astral-sh/uv', '开源项目', '开源项目',
                'Legacy summary', '来源直采', '2026-12-29T00:00:00+00:00', '{}',
                '2026-12-29T00:00:00+00:00', '2026-12-29T00:00:00+00:00',
                '2027-01-01T00:00:00+00:00', 'active'
            );
            INSERT INTO item_lifecycle_events (
                item_id, from_status, to_status, occurred_at, note
            ) VALUES (1, NULL, 'active', '2026-12-29T00:00:00+00:00', 'first_seen');
            """
        )

    # Opening storage twice must migrate idempotently without losing rows or lifecycle events.
    storage1 = SQLiteStorage(db_path)
    storage2 = SQLiteStorage(db_path)

    items = storage2.list_items(status="active")
    assert len(items) == 1
    assert items[0].title == "astral-sh/uv"
    assert items[0].value_score == 50
    assert items[0].offer_type == "直接免费"
    assert items[0].expiring_24h is False
    assert items[0].graded_at is None

    events = storage1.get_lifecycle_events(items[0].id)
    assert len(events) == 1
    assert events[0]["note"] == "first_seen"


def test_pipeline_second_run_reuses_sqlite_cache_with_zero_ai_calls_and_no_secret_leak(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    secret_key = "sk-super-secret-do-not-persist-999"
    ai_calls = 0

    def _fake_urlopen(req: Any, timeout: float = 0) -> _MockHTTPResponse:
        nonlocal ai_calls
        ai_calls += 1
        ai_json = {
            "value_score": 88,
            "offer_type": "直接免费",
            "channel": "游戏限免",
            "credibility": CREDIBILITY_VERIFIED,
            "summary": "AI 摘要：限时 24h 免费领取。",
            "expiring_24h": True,
            "deadline_at": "2026-12-30T20:00:00+00:00",
        }
        return _MockHTTPResponse(
            json.dumps({"choices": [{"message": {"content": json.dumps(ai_json)}}]}).encode(
                "utf-8"
            )
        )

    monkeypatch.setattr("urllib.request.urlopen", _fake_urlopen)

    collectors = [_StaticCollector("rss_deals", [_sample_item()])]
    config = PipelineConfig(
        db_path=tmp_path / "storage" / "dealintel.db",
        cache_dir=tmp_path / "storage" / "cache",
        audit_dir=tmp_path / "storage" / "runs",
        site_dir=tmp_path / "site",
        ai_api_key=secret_key,
        ai_model="gpt-4o-mini",
    )

    t0 = datetime(2026, 12, 30, 8, 0, tzinfo=UTC)
    audit1 = run_pipeline(config, collectors=collectors, now=t0)
    assert ai_calls == 1
    assert audit1.ai_graded == 1
    assert audit1.cache_reused == 0
    assert audit1.fallback_graded == 0
    assert audit1.expiring_24h_count == 1

    # Second run over unchanged item must reuse cached SQLite grade and make ZERO AI requests.
    t1 = datetime(2026, 12, 30, 9, 0, tzinfo=UTC)
    audit2 = run_pipeline(config, collectors=collectors, now=t1)
    assert ai_calls == 1
    assert audit2.ai_graded == 0
    assert audit2.cache_reused == 1
    assert audit2.fallback_graded == 0
    assert audit2.expiring_24h_count == 1

    # Verify API key is never written to SQLite, audit logs, or generated site files.
    for path in (
        config.audit_dir / "latest-run.json",
        config.audit_dir / "latest-run.md",
        config.site_dir / "data.json",
        config.site_dir / "audit.json",
        config.site_dir / "index.html",
    ):
        assert secret_key not in path.read_text(encoding="utf-8")
    assert secret_key.encode("utf-8") not in config.db_path.read_bytes()


def test_site_generator_renders_offer_type_score_and_24h_badges(tmp_path: Path) -> None:
    urgent_item = StoredItem(
        id=1,
        source="rss_deals",
        canonical_url="https://store.epicgames.com/en-US/p/hades",
        url="https://store.epicgames.com/en-US/p/hades",
        title="Hades 限时免费领取",
        category_hint="游戏限免",
        channel="游戏限免",
        summary="24 小时内免费入库。",
        credibility=CREDIBILITY_VERIFIED,
        published_at="2026-12-30T08:00:00+00:00",
        raw={},
        first_seen="2026-12-30T08:00:00+00:00",
        last_seen="2026-12-30T08:00:00+00:00",
        expire_at="2026-12-30T20:00:00+00:00",
        status="active",
        value_score=94,
        offer_type="直接免费",
        expiring_24h=True,
        deadline_at="2026-12-30T20:00:00+00:00",
        graded_at="2026-12-30T08:00:00+00:00",
        grade_model="gpt-4o-mini",
        grade_source="ai",
    )
    normal_item = StoredItem(
        id=2,
        source="github_trending",
        canonical_url="https://github.com/astral-sh/uv",
        url="https://github.com/astral-sh/uv",
        title="Cloud VPS 50% off",
        category_hint="付费优惠",
        channel="付费优惠",
        summary="年度套餐半价优惠。",
        credibility=CREDIBILITY_VERIFIED,
        published_at="2026-12-30T08:00:00+00:00",
        raw={},
        first_seen="2026-12-30T08:00:00+00:00",
        last_seen="2026-12-30T08:00:00+00:00",
        expire_at="2027-01-02T08:00:00+00:00",
        status="active",
        value_score=68,
        offer_type="付费",
        expiring_24h=False,
        deadline_at=None,
        graded_at="2026-12-30T08:00:00+00:00",
        grade_model=None,
        grade_source="fallback",
    )

    site_dir = tmp_path / "site"
    index_path = generate_static_site(items=[normal_item, urgent_item], site_dir=site_dir)
    html_text = index_path.read_text(encoding="utf-8")

    assert "直接免费" in html_text
    assert "付费" in html_text
    assert "价值 94" in html_text
    assert "价值 68" in html_text
    assert "24h 临期" in html_text
    assert html_text.index("Hades 限时免费领取") < html_text.index("Cloud VPS 50% off")

    data = json.loads((site_dir / "data.json").read_text(encoding="utf-8"))
    assert data["expiring_24h_count"] == 1
    assert data["brief"][0]["offer_type"] == "直接免费"
    assert data["brief"][0]["value_score"] == 94
    assert data["brief"][0]["expiring_24h"] is True


def test_cli_handles_empty_ai_env_vars_cleanly(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("DEALINTEL_AI_BASE_URL", "")
    monkeypatch.setenv("DEALINTEL_AI_MODEL", "   ")
    monkeypatch.setenv("DEALINTEL_AI_TIMEOUT", "")
    monkeypatch.setenv("DEALINTEL_AI_MAX_ITEMS", "")

    parser = _build_parser()
    args = parser.parse_args(["run"])
    assert args.ai_base_url == DEFAULT_AI_BASE_URL
    assert args.ai_model == DEFAULT_AI_MODEL
    assert args.ai_timeout == DEFAULT_AI_TIMEOUT
    assert args.ai_max_items == DEFAULT_AI_MAX_ITEMS
