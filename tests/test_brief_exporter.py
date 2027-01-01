from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import pytest

from collectors.base import BaseCollector
from collectors.models import CollectorResult, Item
from pipeline import cli
from pipeline.audit import RunAudit
from pipeline.brief_exporter import (
    BRIEF_SCHEMA_VERSION,
    export_daily_brief,
    serialize_brief_item,
)
from pipeline.channels import CREDIBILITY_UNVERIFIED, CREDIBILITY_VERIFIED
from pipeline.runner import PipelineConfig, run_pipeline
from pipeline.site_generator import compute_brief_composite_score, select_brief_items
from storage.db import SQLiteStorage, StoredItem

EXPECTED_BRIEF_ITEM_KEYS = {
    "id",
    "title",
    "summary",
    "url",
    "canonical_url",
    "channel",
    "source",
    "sources",
    "source_urls",
    "credibility",
    "offer_type",
    "value_score",
    "composite_score",
    "expiring_24h",
    "published_at",
    "first_seen",
    "last_seen",
    "expire_at",
    "deadline_at",
}


class _StaticCollector(BaseCollector):
    def __init__(self, source_name: str, items: list[Item], error: str | None = None) -> None:
        self.source_name = source_name
        self._items = items
        self._error = error

    def collect(self) -> CollectorResult:
        return CollectorResult(
            source_name=self.source_name,
            items=list(self._items),
            error=self._error,
            fetched_at="2026-12-30T08:00:00+00:00",
        )


def _make_stored_item(
    idx: int,
    *,
    source: str = "github_trending",
    channel: str = "开源项目",
    credibility: str = CREDIBILITY_VERIFIED,
    value_score: int = 75,
    offer_type: str = "直接免费",
    expiring_24h: bool = False,
    deadline_at: str | None = None,
    sources: list[str] | None = None,
    source_urls: dict[str, str] | None = None,
    published_at: str | None = "2026-12-30T08:00:00+00:00",
) -> StoredItem:
    item_sources = sources if sources is not None else [source]
    item_source_urls = (
        source_urls
        if source_urls is not None
        else {src: f"https://github.com/org/project-{idx}?src={src}" for src in item_sources}
    )
    return StoredItem(
        id=idx,
        source=source,
        canonical_url=f"https://github.com/org/project-{idx}",
        url=f"https://github.com/org/project-{idx}",
        title=f"开源项目 {idx}",
        category_hint=channel,
        channel=channel,
        summary=f"面向开发者的简洁摘要 {idx}",
        credibility=credibility,
        published_at=published_at,
        raw={
            "huge_html": "<div>" + ("x" * 2048) + "</div>",
            "nested": {"raw": "must_never_leak", "stars": 9999},
        },
        first_seen="2026-12-30T08:00:00+00:00",
        last_seen="2026-12-30T08:00:00+00:00",
        expire_at="2027-01-02T08:00:00+00:00",
        status="active",
        value_score=value_score,
        offer_type=offer_type,
        expiring_24h=expiring_24h,
        deadline_at=deadline_at,
        graded_at="2026-12-30T08:00:00+00:00",
        grade_model="gpt-4o-mini",
        grade_source="ai",
        title_fingerprint=f"fp-{idx}",
        sources=item_sources,
        source_urls=item_source_urls,
    )


def _assert_no_raw_key(obj: Any) -> None:
    if isinstance(obj, dict):
        assert "raw" not in obj
        for value in obj.values():
            _assert_no_raw_key(value)
    elif isinstance(obj, list):
        for entry in obj:
            _assert_no_raw_key(entry)


def test_export_daily_brief_schema_omits_raw_and_is_deterministic(tmp_path: Path) -> None:
    items = [
        _make_stored_item(
            1,
            source="github_trending",
            value_score=80,
            expiring_24h=True,
            deadline_at="2026-12-31T00:00:00+00:00",
            sources=["github_trending", "hotlist_hackernews"],
        ),
        _make_stored_item(
            2,
            source="rss_github_blog",
            channel="AI·科技情报",
            credibility=CREDIBILITY_UNVERIFIED,
            value_score=90,
            offer_type="限时免费",
        ),
        _make_stored_item(
            3,
            source="hotlist_v2ex",
            channel="真免费羊毛",
            value_score=65,
        ),
    ]
    audit = RunAudit(
        run_at="2026-12-30T08:00:00+00:00",
        hits=10,
        candidates=5,
        stored=3,
        duplicates=2,
        filtered=3,
        added=3,
        total_sources=4,
        succeeded_sources=3,
        source_coverage=0.75,
        failed_sources=["rss_b", "rss_a"],
        degraded_sources=["hotlist_weibo"],
        archived_expired=1,
        expiring_24h_count=1,
        status="partial_failure",
    )

    brief_dir = tmp_path / "data"
    result1 = export_daily_brief(
        items=items,
        brief_dir=brief_dir,
        audit=audit,
        generated_at="2026-12-30T08:00:00+00:00",
    )

    assert result1.brief_date == "2026-12-30"
    assert result1.dated_path == brief_dir / "brief-2026-12-30.json"
    assert result1.latest_path == brief_dir / "latest.json"
    assert result1.brief_count == 3
    assert result1.total_active == 3

    dated_text = result1.dated_path.read_text(encoding="utf-8")
    latest_text = result1.latest_path.read_text(encoding="utf-8")

    # Deterministic formatting: trailing newline, unescaped UTF-8 Chinese text, sorted keys.
    assert dated_text.endswith("\n")
    assert latest_text.endswith("\n")
    assert "开源项目 1" in dated_text
    assert "\\u5f00" not in dated_text

    dated_data = json.loads(dated_text)
    latest_data = json.loads(latest_text)

    assert dated_text == json.dumps(dated_data, ensure_ascii=False, indent=2, sort_keys=True) + "\n"
    assert (
        latest_text
        == json.dumps(latest_data, ensure_ascii=False, indent=2, sort_keys=True) + "\n"
    )

    # Zero raw keys anywhere in either exported file.
    _assert_no_raw_key(dated_data)
    _assert_no_raw_key(latest_data)

    # Contract top-level fields.
    assert dated_data["schema_version"] == BRIEF_SCHEMA_VERSION
    assert dated_data["brief_date"] == "2026-12-30"
    assert dated_data["generated_at"] == "2026-12-30T08:00:00+00:00"
    assert dated_data["brief_count"] == 3
    assert dated_data["total_active"] == 3
    assert dated_data["expiring_24h_count"] == 1
    assert dated_data["run"]["status"] == "partial_failure"
    assert dated_data["run"]["failed_sources"] == ["rss_a", "rss_b"]
    assert dated_data["run"]["degraded_sources"] == ["hotlist_weibo"]
    assert dated_data["run"]["source_coverage"] == 0.75

    # latest.json points to brief-YYYY-MM-DD.json and mirrors brief summary + items.
    assert latest_data["schema_version"] == BRIEF_SCHEMA_VERSION
    assert latest_data["brief_date"] == "2026-12-30"
    assert latest_data["brief_file"] == "brief-2026-12-30.json"
    assert latest_data["generated_at"] == dated_data["generated_at"]
    assert latest_data["brief_count"] == dated_data["brief_count"]
    assert latest_data["total_active"] == dated_data["total_active"]
    assert latest_data["expiring_24h_count"] == dated_data["expiring_24h_count"]
    assert latest_data["brief"] == dated_data["brief"]

    # Selection and composite scores align with site_generator helpers.
    expected_selected = select_brief_items(items)
    assert [entry["id"] for entry in dated_data["brief"]] == [item.id for item in expected_selected]
    for entry, expected_item in zip(dated_data["brief"], expected_selected, strict=True):
        assert set(entry.keys()) == EXPECTED_BRIEF_ITEM_KEYS
        assert entry["composite_score"] == compute_brief_composite_score(expected_item)

    # Re-running with identical inputs produces byte-for-byte identical output.
    export_daily_brief(
        items=items,
        brief_dir=brief_dir,
        audit=audit,
        generated_at="2026-12-30T08:00:00+00:00",
    )
    assert result1.dated_path.read_text(encoding="utf-8") == dated_text
    assert result1.latest_path.read_text(encoding="utf-8") == latest_text


def test_export_daily_brief_supports_custom_timezone_and_empty_state(tmp_path: Path) -> None:
    cst = timezone(timedelta(hours=8))
    brief_dir = tmp_path / "data"

    result = export_daily_brief(
        items=[],
        brief_dir=brief_dir,
        audit=None,
        generated_at="2026-12-30T18:30:00+00:00",
        tz=cst,
    )

    assert result.brief_date == "2026-12-31"
    assert result.dated_path == brief_dir / "brief-2026-12-31.json"
    assert result.brief_count == 0
    assert result.total_active == 0

    dated_data = json.loads(result.dated_path.read_text(encoding="utf-8"))
    latest_data = json.loads(result.latest_path.read_text(encoding="utf-8"))

    assert dated_data["schema_version"] == BRIEF_SCHEMA_VERSION
    assert dated_data["brief_date"] == "2026-12-31"
    assert dated_data["generated_at"] == "2026-12-30T18:30:00+00:00"
    assert dated_data["brief"] == []
    assert dated_data["brief_count"] == 0
    assert dated_data["total_active"] == 0
    assert dated_data["expiring_24h_count"] == 0
    assert dated_data["run"] == {"status": "render_only"}

    assert latest_data["brief_file"] == "brief-2026-12-31.json"
    assert latest_data["brief"] == []


def test_serialize_brief_item_exact_contract() -> None:
    item = _make_stored_item(42, source="github_trending", value_score=88)
    serialized = serialize_brief_item(item)
    assert set(serialized.keys()) == EXPECTED_BRIEF_ITEM_KEYS
    assert "raw" not in serialized
    assert serialized["composite_score"] == compute_brief_composite_score(item)


def test_run_pipeline_with_and_without_brief_dir(tmp_path: Path) -> None:
    items = [
        Item(
            title="astral-sh/uv",
            url="https://github.com/astral-sh/uv",
            source="github_trending",
            category_hint="开源项目",
            published_at="2026-12-30T08:00:00+00:00",
            raw={"description": "Fast Python package manager", "stars": 50000},
        )
    ]
    collectors = [_StaticCollector("github_trending", items)]
    run_dt = datetime(2026, 12, 30, 8, 0, tzinfo=UTC)

    # 1. Backward compatibility: brief_dir omitted writes nothing to data/.
    default_brief_dir = tmp_path / "unused_data"
    config_no_brief = PipelineConfig(
        db_path=tmp_path / "s1" / "dealintel.db",
        cache_dir=tmp_path / "s1" / "cache",
        audit_dir=tmp_path / "s1" / "runs",
        site_dir=tmp_path / "site1",
    )
    run_pipeline(config_no_brief, collectors=collectors, now=run_dt)
    assert not default_brief_dir.exists()
    assert (config_no_brief.site_dir / "data.json").exists()
    assert (config_no_brief.site_dir / "audit.json").exists()

    # 2. With brief_dir set: writes dated brief + latest.json alongside unchanged site files.
    brief_dir = tmp_path / "data"
    config_with_brief = PipelineConfig(
        db_path=tmp_path / "s2" / "dealintel.db",
        cache_dir=tmp_path / "s2" / "cache",
        audit_dir=tmp_path / "s2" / "runs",
        site_dir=tmp_path / "site2",
        brief_dir=brief_dir,
    )
    run_pipeline(config_with_brief, collectors=collectors, now=run_dt)

    dated_path = brief_dir / "brief-2026-12-30.json"
    latest_path = brief_dir / "latest.json"
    assert dated_path.exists()
    assert latest_path.exists()

    # Existing site/data.json still retains raw payloads for site consumers.
    site_data = json.loads((config_with_brief.site_dir / "data.json").read_text(encoding="utf-8"))
    assert "raw" in site_data["items"][0]
    assert (config_with_brief.site_dir / "audit.json").exists()

    # Exported brief omits raw payloads.
    brief_data = json.loads(dated_path.read_text(encoding="utf-8"))
    _assert_no_raw_key(brief_data)
    assert brief_data["schema_version"] == BRIEF_SCHEMA_VERSION
    assert brief_data["brief_date"] == "2026-12-30"
    assert brief_data["brief_count"] == 1
    assert brief_data["brief"][0]["title"] == "astral-sh/uv"


def test_cli_render_and_run_brief_dir_flag_and_env(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    db_path = tmp_path / "storage" / "dealintel.db"
    site_dir = tmp_path / "site"
    brief_dir = tmp_path / "data"

    storage = SQLiteStorage(db_path)
    storage.upsert_item(
        source="github_trending",
        canonical_url="https://github.com/org/render-tool",
        url="https://github.com/org/render-tool",
        title="Render Tool",
        category_hint="开源项目",
        channel="开源项目",
        summary="Offline render verification tool",
        credibility=CREDIBILITY_VERIFIED,
        published_at=datetime.now(UTC).isoformat(),
        raw={"secret_blob": "should_not_export"},
        now=datetime.now(UTC),
    )

    # 1. render without --brief-dir or env writes only site/ (backward compatible).
    monkeypatch.delenv("DEALINTEL_BRIEF_DIR", raising=False)
    rc = cli.main(["render", "--db-path", str(db_path), "--site-dir", str(site_dir)])
    assert rc == 0
    assert (site_dir / "data.json").exists()
    assert not brief_dir.exists()

    # 2. render with blank DEALINTEL_BRIEF_DIR writes nothing to data/.
    monkeypatch.setenv("DEALINTEL_BRIEF_DIR", "   ")
    rc = cli.main(["render", "--db-path", str(db_path), "--site-dir", str(site_dir)])
    assert rc == 0
    assert not brief_dir.exists()

    # 3. render with --brief-dir exports dated brief and latest.json without network calls.
    monkeypatch.delenv("DEALINTEL_BRIEF_DIR", raising=False)
    rc = cli.main(
        [
            "render",
            "--db-path",
            str(db_path),
            "--site-dir",
            str(site_dir),
            "--brief-dir",
            str(brief_dir),
        ]
    )
    assert rc == 0
    latest_path = brief_dir / "latest.json"
    assert latest_path.exists()
    latest_data = json.loads(latest_path.read_text(encoding="utf-8"))
    _assert_no_raw_key(latest_data)
    assert latest_data["schema_version"] == BRIEF_SCHEMA_VERSION
    assert latest_data["run"] == {"status": "render_only"}
    assert (brief_dir / latest_data["brief_file"]).exists()
    assert latest_data["brief_count"] == 1
    assert latest_data["brief"][0]["title"] == "Render Tool"

    # 4. render picks up DEALINTEL_BRIEF_DIR env var.
    env_brief_dir = tmp_path / "env_data"
    monkeypatch.setenv("DEALINTEL_BRIEF_DIR", str(env_brief_dir))
    rc = cli.main(["render", "--db-path", str(db_path), "--site-dir", str(site_dir)])
    assert rc == 0
    assert (env_brief_dir / "latest.json").exists()

    # 5. run parses --brief-dir and DEALINTEL_BRIEF_DIR into PipelineConfig.
    captured_configs: list[PipelineConfig] = []

    def _fake_run_pipeline(config: PipelineConfig) -> RunAudit:
        captured_configs.append(config)
        return RunAudit(
            run_at="2026-12-30T08:00:00+00:00",
            hits=0,
            candidates=0,
            stored=0,
            duplicates=0,
            filtered=0,
            added=0,
            total_sources=1,
            succeeded_sources=1,
            source_coverage=1.0,
            status="ok",
        )

    monkeypatch.setattr(cli, "run_pipeline", _fake_run_pipeline)

    monkeypatch.setenv("DEALINTEL_BRIEF_DIR", str(tmp_path / "run_env_data"))
    rc = cli.main(["run"])
    assert rc == 0
    assert captured_configs[-1].brief_dir == tmp_path / "run_env_data"

    rc = cli.main(["run", "--brief-dir", str(tmp_path / "run_flag_data")])
    assert rc == 0
    assert captured_configs[-1].brief_dir == tmp_path / "run_flag_data"

    monkeypatch.setenv("DEALINTEL_BRIEF_DIR", "")
    rc = cli.main(["run"])
    assert rc == 0
    assert captured_configs[-1].brief_dir is None
