from __future__ import annotations

import json
import sqlite3
from datetime import UTC, datetime
from pathlib import Path

import pytest

from collectors.base import BaseCollector
from collectors.models import CollectorResult, Item
from pipeline.blockwords import (
    DEFAULT_BLOCKWORDS,
    compile_blockword_rule,
    load_blockword_filter,
)
from pipeline.cli import _build_parser, main
from pipeline.normalize import normalize_title, title_fingerprint
from pipeline.runner import PipelineConfig, run_pipeline
from pipeline.site_generator import generate_static_site
from storage.db import SQLiteStorage, StoredItem


class _StaticCollector(BaseCollector):
    def __init__(self, source_name: str, items: list[Item]) -> None:
        self.source_name = source_name
        self._items = items

    def collect(self) -> CollectorResult:
        return CollectorResult(
            source_name=self.source_name,
            items=list(self._items),
            fetched_at="2026-12-31T08:30:00+00:00",
        )


def test_title_fingerprint_determinism_unicode_and_empty_guard() -> None:
    assert normalize_title("OpenAI Releases GPT-5!") == "openai releases gpt 5"
    assert normalize_title("  ＯｐｅｎＡＩ　releases　ＧＰＴ－５  ") == "openai releases gpt 5"

    fp1 = title_fingerprint("OpenAI Releases GPT-5!")
    fp2 = title_fingerprint("  ＯｐｅｎＡＩ　releases　ＧＰＴ－５  ")
    fp3 = title_fingerprint("OpenAI releases GPT 5")
    assert len(fp1) == 16
    assert fp1 == fp2 == fp3

    # CJK titles with fullwidth/halfwidth punctuation match deterministically.
    cn1 = title_fingerprint("【重磅】DeepSeek 发布开源新模型！")
    cn2 = title_fingerprint("DeepSeek 发布开源新模型")
    cn3 = title_fingerprint("重磅：DeepSeek发布开源新模型")
    assert cn1 != cn2  # exact normalized identity, not fuzzy similarity
    assert cn1 == title_fingerprint("「重磅」deepseek 发布开源新模型?")
    assert len(cn3) == 16

    # Empty or punctuation-only titles must return empty fingerprint to avoid collisions.
    assert title_fingerprint("") == ""
    assert title_fingerprint("   ") == ""
    assert title_fingerprint("!!!---???") == ""


def test_blockword_filter_defaults_env_file_and_regex(tmp_path: Path) -> None:
    rules_file = tmp_path / "blockwords.txt"
    rules_file.write_text(
        "# Comment line should be ignored\n"
        "\n"
        "  推广广告  \n"
        "re:limited\\s+time\\s+casino\n"
        "/\\bfree\\s+crypto\\s+giveaway\\b/\n",
        encoding="utf-8",
    )

    bw = load_blockword_filter(
        terms_spec="spam-offer, 低价代充\n# ignored comment",
        file_path=rules_file,
    )

    # Default blockwords are loaded.
    default_item = Item(
        title=f"限时{DEFAULT_BLOCKWORDS[0]}联系",
        url="https://news.ycombinator.com/item?id=1",
        source="hotlist_hackernews",
        category_hint="AI·科技情报",
        published_at=None,
        raw={},
    )
    assert bw.is_blocked(default_item) is True

    # Env term match (case-insensitive).
    env_item = Item(
        title="Hot SPAM-OFFER today",
        url="https://v2ex.com/t/1",
        source="hotlist_v2ex",
        category_hint="真免费羊毛",
        published_at=None,
        raw={},
    )
    assert bw.is_blocked(env_item) is True

    # File plain term match inside raw description.
    file_plain_item = Item(
        title="Normal Title",
        url="https://v2ex.com/t/2",
        source="hotlist_v2ex",
        category_hint="AI·科技情报",
        published_at=None,
        raw={"description": "这是一条推广广告内容"},
    )
    assert bw.is_blocked(file_plain_item) is True

    # File regex rules (`re:` and `/.../`).
    regex_item_1 = Item(
        title="Limited   Time   Casino Bonus",
        url="https://v2ex.com/t/3",
        source="hotlist_v2ex",
        category_hint="真免费羊毛",
        published_at=None,
        raw={},
    )
    regex_item_2 = Item(
        title="Claim your Free Crypto Giveaway now",
        url="https://v2ex.com/t/4",
        source="hotlist_v2ex",
        category_hint="真免费羊毛",
        published_at=None,
        raw={},
    )
    assert bw.is_blocked(regex_item_1) is True
    assert bw.is_blocked(regex_item_2) is True

    # Legitimate tech item is allowed.
    clean_item = Item(
        title="Python 3.13 released with free-threaded mode",
        url="https://docs.python.org/3.13/whatsnew/",
        source="hotlist_hackernews",
        category_hint="开源项目",
        published_at=None,
        raw={"description": "Official Python release notes."},
    )
    assert bw.is_blocked(clean_item) is False

    # Invalid regex raises ValueError.
    with pytest.raises(ValueError, match="Invalid regex"):
        compile_blockword_rule("re:[unclosed")


def test_pipeline_cross_source_dedup_and_blockword_prefilter(tmp_path: Path) -> None:
    hn_items = [
        # Event 1: matched by canonical URL across HN and V2EX
        Item(
            title="Astral releases uv 1.0",
            url="https://astral.sh/blog/uv-1-0?utm_source=hn",
            source="hotlist_hackernews",
            category_hint="开源项目",
            published_at="2026-12-31T08:00:00+00:00",
            raw={"description": "Fast Python package manager release"},
        ),
        # Event 2: matched by normalized title fingerprint across HN and V2EX (different URLs)
        Item(
            title="OpenAI Announces GPT-5!",
            url="https://news.ycombinator.com/item?id=999001",
            source="hotlist_hackernews",
            category_hint="AI·科技情报",
            published_at="2026-12-31T08:10:00+00:00",
            raw={"description": "HN discussion thread"},
        ),
        # Blocked by custom keyword
        Item(
            title="Super Promo VIP Discount",
            url="https://promo.test/vip",
            source="hotlist_hackernews",
            category_hint="付费优惠",
            published_at="2026-12-31T08:15:00+00:00",
            raw={"description": "Buy now"},
        ),
    ]
    v2ex_items = [
        # Same canonical URL as HN Event 1, different title
        Item(
            title="uv 1.0 正式发布了",
            url="https://astral.sh/blog/uv-1-0/",
            source="hotlist_v2ex",
            category_hint="开源项目",
            published_at="2026-12-31T08:05:00+00:00",
            raw={"description": "V2EX discussion"},
        ),
        # Same normalized title fingerprint as HN Event 2, completely different URL
        Item(
            title="  openai announces gpt 5  ",
            url="https://v2ex.com/t/888001",
            source="hotlist_v2ex",
            category_hint="AI·科技情报",
            published_at="2026-12-31T08:12:00+00:00",
            raw={"description": "V2EX discussion thread"},
        ),
        # Blocked by regex rule
        Item(
            title="Click here to earn 5000 USD daily",
            url="https://v2ex.com/t/888002",
            source="hotlist_v2ex",
            category_hint="真免费羊毛",
            published_at="2026-12-31T08:20:00+00:00",
            raw={"description": "spam"},
        ),
    ]

    config = PipelineConfig(
        db_path=tmp_path / "storage" / "dealintel.db",
        cache_dir=tmp_path / "storage" / "cache",
        audit_dir=tmp_path / "storage" / "runs",
        site_dir=tmp_path / "site",
        blockwords_env="vip discount, re:earn\\s+\\d+\\s+usd",
    )

    audit = run_pipeline(
        config,
        collectors=[
            _StaticCollector("hotlist_hackernews", hn_items),
            _StaticCollector("hotlist_v2ex", v2ex_items),
        ],
        now=datetime(2026, 12, 31, 8, 30, tzinfo=UTC),
    )

    assert audit.hits == 6
    assert audit.filtered == 2
    assert audit.duplicates == 2
    assert audit.candidates == 2
    assert audit.added == 2
    assert audit.stored == 2

    storage = SQLiteStorage(config.db_path)
    active = storage.list_items(status="active")
    assert len(active) == 2

    by_title = {item.title: item for item in active}
    uv_item = by_title["Astral releases uv 1.0"]
    assert uv_item.sources == ["hotlist_hackernews", "hotlist_v2ex"]
    assert set(uv_item.source_urls.keys()) == {"hotlist_hackernews", "hotlist_v2ex"}

    gpt_item = by_title["OpenAI Announces GPT-5!"]
    assert gpt_item.sources == ["hotlist_hackernews", "hotlist_v2ex"]
    assert gpt_item.source_urls == {
        "hotlist_hackernews": "https://news.ycombinator.com/item?id=999001",
        "hotlist_v2ex": "https://v2ex.com/t/888001",
    }

    # Blocked items must not appear in site/index.html or SQLite.
    html = (config.site_dir / "index.html").read_text(encoding="utf-8")
    assert "Super Promo VIP Discount" not in html
    assert "earn 5000 USD daily" not in html
    assert "hotlist_hackernews + hotlist_v2ex" in html
    assert "2 源合并" in html

    # Second run: a third source ("hotlist_juejin") reports Event 2 -> merges across runs!
    juejin_items = [
        Item(
            title="OpenAI Announces GPT-5",
            url="https://juejin.cn/post/777001",
            source="hotlist_juejin",
            category_hint="AI·科技情报",
            published_at="2026-12-31T09:00:00+00:00",
            raw={"description": "Juejin article"},
        ),
    ]
    audit2 = run_pipeline(
        config,
        collectors=[_StaticCollector("hotlist_juejin", juejin_items)],
        now=datetime(2026, 12, 31, 9, 30, tzinfo=UTC),
    )
    assert audit2.hits == 1
    assert audit2.candidates == 1
    assert audit2.added == 0
    assert audit2.duplicates == 1
    assert audit2.stored == 2

    refreshed = {item.title: item for item in storage.list_items(status="active")}
    gpt_refreshed = refreshed["OpenAI Announces GPT-5!"]
    assert gpt_refreshed.sources == ["hotlist_hackernews", "hotlist_v2ex", "hotlist_juejin"]
    assert gpt_refreshed.source_urls["hotlist_juejin"] == "https://juejin.cn/post/777001"


def test_sqlite_in_place_m2_to_m3_migration_is_idempotent_and_preserves_lifecycle(
    tmp_path: Path,
) -> None:
    db_path = tmp_path / "legacy_m2.db"

    # Build a legacy M2 database with ONLY the original 15 columns.
    with sqlite3.connect(db_path) as conn:
        conn.executescript(
            """
            PRAGMA foreign_keys = ON;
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
            CREATE TABLE runs (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                run_at TEXT NOT NULL,
                hits INTEGER NOT NULL,
                candidates INTEGER NOT NULL,
                stored INTEGER NOT NULL,
                duplicates INTEGER NOT NULL,
                filtered INTEGER NOT NULL,
                added INTEGER NOT NULL,
                source_coverage REAL NOT NULL,
                failed_sources_json TEXT NOT NULL,
                status TEXT NOT NULL
            );
            """
        )
        conn.execute(
            """
            INSERT INTO items (
                source, canonical_url, url, title, category_hint, channel,
                summary, credibility, published_at, raw_json,
                first_seen, last_seen, expire_at, status
            ) VALUES (
                'hotlist_hackernews',
                'https://example-tech.org/launch',
                'https://example-tech.org/launch',
                'Legacy M2 Launch!',
                'AI·科技情报',
                'AI·科技情报',
                'Legacy summary',
                '来源直采',
                '2026-12-28T00:00:00+00:00',
                '{"score": 120}',
                '2026-12-28T00:30:00+00:00',
                '2026-12-28T00:30:00+00:00',
                '2027-01-05T00:30:00+00:00',
                'active'
            )
            """
        )
        conn.execute(
            """
            INSERT INTO item_lifecycle_events (item_id, from_status, to_status, occurred_at, note)
            VALUES (1, NULL, 'active', '2026-12-28T00:30:00+00:00', 'first_seen')
            """
        )

    # First initialization runs migration + backfill.
    storage1 = SQLiteStorage(db_path)
    # Repeated initialization must be completely idempotent.
    storage2 = SQLiteStorage(db_path)

    with sqlite3.connect(db_path) as conn:
        cols = {row[1] for row in conn.execute("PRAGMA table_info(items)").fetchall()}
        indexes = {row[1] for row in conn.execute("PRAGMA index_list(items)").fetchall()}

    assert {"title_fingerprint", "sources_json", "source_urls_json"}.issubset(cols)
    assert "idx_items_canonical_url" in indexes
    assert "idx_items_title_fingerprint" in indexes

    items = storage2.list_items(status="active")
    assert len(items) == 1
    migrated = items[0]
    assert migrated.id == 1
    assert migrated.title_fingerprint == title_fingerprint("Legacy M2 Launch!")
    assert migrated.sources == ["hotlist_hackernews"]
    assert migrated.source_urls == {"hotlist_hackernews": "https://example-tech.org/launch"}

    # Lifecycle events must be completely untouched.
    events = storage1.get_lifecycle_events(1)
    assert events == [
        {
            "from_status": None,
            "to_status": "active",
            "occurred_at": "2026-12-28T00:30:00+00:00",
            "note": "first_seen",
        }
    ]

    # Cross-source upsert matching backfilled legacy row by title_fingerprint merges cleanly.
    outcome = storage2.upsert_item(
        source="hotlist_v2ex",
        canonical_url="https://v2ex.com/t/legacy-launch",
        url="https://v2ex.com/t/legacy-launch",
        title="legacy m2 launch",
        category_hint="AI·科技情报",
        channel="AI·科技情报",
        summary="V2EX mirror",
        credibility="来源直采",
        published_at="2026-12-31T08:00:00+00:00",
        raw={},
        now=datetime(2026, 12, 31, 8, 30, tzinfo=UTC),
    )
    assert outcome.is_new is False
    assert outcome.item_id == 1

    merged = storage2.list_items(status="active")[0]
    assert merged.sources == ["hotlist_hackernews", "hotlist_v2ex"]
    assert merged.source_urls == {
        "hotlist_hackernews": "https://example-tech.org/launch",
        "hotlist_v2ex": "https://v2ex.com/t/legacy-launch",
    }


def test_site_generator_displays_merged_and_single_source_cards(tmp_path: Path) -> None:
    single = StoredItem(
        id=1,
        source="github_trending",
        canonical_url="https://github.com/org/single",
        url="https://github.com/org/single",
        title="Single Source Repo",
        category_hint="开源项目",
        channel="开源项目",
        summary="Single source summary.",
        credibility="来源直采",
        published_at="2026-12-31T00:00:00+00:00",
        raw={},
        first_seen="2026-12-31T00:00:00+00:00",
        last_seen="2026-12-31T00:00:00+00:00",
        expire_at="2027-01-03T00:00:00+00:00",
        status="active",
    )
    merged = StoredItem(
        id=2,
        source="hotlist_hackernews",
        canonical_url="https://news.ycombinator.com/item?id=42",
        url="https://news.ycombinator.com/item?id=42",
        title="Multi-Source Tech Launch",
        category_hint="AI·科技情报",
        channel="AI·科技情报",
        summary="Appeared on both HN and V2EX.",
        credibility="来源直采",
        published_at="2026-12-31T01:00:00+00:00",
        raw={},
        first_seen="2026-12-31T01:00:00+00:00",
        last_seen="2026-12-31T02:00:00+00:00",
        expire_at="2027-01-03T02:00:00+00:00",
        status="active",
        title_fingerprint=title_fingerprint("Multi-Source Tech Launch"),
        sources=["hotlist_hackernews", "hotlist_v2ex"],
        source_urls={
            "hotlist_hackernews": "https://news.ycombinator.com/item?id=42",
            "hotlist_v2ex": "https://v2ex.com/t/42",
        },
    )

    site_dir = tmp_path / "site"
    index_path = generate_static_site(items=[single, merged], site_dir=site_dir)
    html = index_path.read_text(encoding="utf-8")

    assert "hotlist_hackernews + hotlist_v2ex" in html
    assert "2 源合并" in html
    assert "https://v2ex.com/t/42" in html
    assert 'data-source="github_trending"' in html
    assert 'data-source="hotlist_hackernews,hotlist_v2ex"' in html

    data = json.loads((site_dir / "data.json").read_text(encoding="utf-8"))
    merged_json = next(row for row in data["items"] if row["id"] == 2)
    assert merged_json["sources"] == ["hotlist_hackernews", "hotlist_v2ex"]
    assert merged_json["source_urls"]["hotlist_v2ex"] == "https://v2ex.com/t/42"


def test_cli_blockword_flags_and_empty_env_defaults(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("DEALINTEL_BLOCKWORDS", "")
    monkeypatch.setenv("DEALINTEL_BLOCKWORDS_FILE", "")
    parser = _build_parser()
    args = parser.parse_args(["run"])
    assert args.blockwords == ""
    assert args.blockwords_file == ""

    bw_file = tmp_path / "bw.txt"
    bw_file.write_text("secret-ad\n", encoding="utf-8")
    captured: list[PipelineConfig] = []

    def _fake_run_pipeline(config: PipelineConfig) -> object:
        captured.append(config)

        class _FakeAudit:
            status = "ok"
            failed_sources: list[str] = []

            def to_dict(self) -> dict[str, object]:
                return {"status": "ok"}

        return _FakeAudit()

    monkeypatch.setattr("pipeline.cli.run_pipeline", _fake_run_pipeline)

    exit_code = main(
        [
            "run",
            "--db-path",
            str(tmp_path / "dealintel.db"),
            "--blockwords",
            "promo,re:spam\\d+",
            "--blockwords-file",
            str(bw_file),
        ]
    )
    assert exit_code == 0
    assert len(captured) == 1
    assert captured[0].blockwords_env == "promo,re:spam\\d+"
    assert captured[0].blockwords_file == bw_file

    # Empty env vars should translate to blockwords_file=None without failing.
    exit_code_empty = main(["run", "--db-path", str(tmp_path / "dealintel.db")])
    assert exit_code_empty == 0
    assert captured[1].blockwords_file is None
