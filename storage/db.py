from __future__ import annotations

import json
import sqlite3
from collections.abc import Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from pipeline.normalize import title_fingerprint as compute_title_fingerprint

VALID_STATUSES = ("active", "expired", "archived")


def _merge_source_list(existing: Sequence[str], incoming: Sequence[str]) -> list[str]:
    merged: list[str] = []
    seen: set[str] = set()
    for src in (*existing, *incoming):
        cleaned = src.strip()
        if cleaned and cleaned not in seen:
            seen.add(cleaned)
            merged.append(cleaned)
    return merged


def _parse_sources_json(raw_value: str | None, fallback_source: str) -> list[str]:
    parsed: list[str] = []
    if raw_value:
        try:
            loaded = json.loads(raw_value)
            if isinstance(loaded, list):
                parsed = [str(s) for s in loaded if isinstance(s, str) and s.strip()]
        except json.JSONDecodeError:
            parsed = []
    return _merge_source_list(parsed, [fallback_source] if fallback_source else [])


def _parse_source_urls_json(
    raw_value: str | None,
    fallback_source: str,
    fallback_url: str,
) -> dict[str, str]:
    parsed: dict[str, str] = {}
    if raw_value:
        try:
            loaded = json.loads(raw_value)
            if isinstance(loaded, dict):
                for k, v in loaded.items():
                    if isinstance(k, str) and isinstance(v, str) and k.strip() and v.strip():
                        parsed[k.strip()] = v.strip()
        except json.JSONDecodeError:
            parsed = {}
    if fallback_source and fallback_url and fallback_source not in parsed:
        parsed[fallback_source] = fallback_url
    return parsed


@dataclass(slots=True)
class StoredItem:
    """Representation of a persisted intelligence item with lifecycle metadata."""

    id: int
    source: str
    canonical_url: str
    url: str
    title: str
    category_hint: str
    channel: str
    summary: str
    credibility: str
    published_at: str | None
    raw: dict[str, Any]
    first_seen: str
    last_seen: str
    expire_at: str
    status: str
    value_score: int = 50
    offer_type: str = "直接免费"
    expiring_24h: bool = False
    deadline_at: str | None = None
    graded_at: str | None = None
    grade_model: str | None = None
    grade_source: str | None = None
    title_fingerprint: str = ""
    sources: list[str] = field(default_factory=list)
    source_urls: dict[str, str] = field(default_factory=dict)

    def __post_init__(self) -> None:
        if not self.sources and self.source:
            self.sources = [self.source]
        if not self.source_urls and self.source and self.url:
            self.source_urls = {self.source: self.url}

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "source": self.source,
            "canonical_url": self.canonical_url,
            "url": self.url,
            "title": self.title,
            "category_hint": self.category_hint,
            "channel": self.channel,
            "summary": self.summary,
            "credibility": self.credibility,
            "published_at": self.published_at,
            "raw": self.raw,
            "first_seen": self.first_seen,
            "last_seen": self.last_seen,
            "expire_at": self.expire_at,
            "status": self.status,
            "value_score": self.value_score,
            "offer_type": self.offer_type,
            "expiring_24h": self.expiring_24h,
            "deadline_at": self.deadline_at,
            "graded_at": self.graded_at,
            "grade_model": self.grade_model,
            "grade_source": self.grade_source,
            "title_fingerprint": self.title_fingerprint,
            "sources": list(self.sources),
            "source_urls": dict(self.source_urls),
        }


@dataclass(slots=True)
class UpsertOutcome:
    item_id: int
    is_new: bool
    reactivated: bool


@dataclass(slots=True)
class ExpiryArchiveOutcome:
    expired_count: int
    archived_count: int


class SQLiteStorage:
    """Single-file SQLite storage with lifecycle state tracking and history preservation."""

    def __init__(self, db_path: Path | str, default_ttl_hours: int = 72) -> None:
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self.default_ttl_hours = max(1, default_ttl_hours)
        self._init_schema()

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self.db_path)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA foreign_keys = ON;")
        return conn

    def _init_schema(self) -> None:
        with self._connect() as conn:
            conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS items (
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
                    value_score INTEGER NOT NULL DEFAULT 50,
                    offer_type TEXT NOT NULL DEFAULT '直接免费',
                    expiring_24h INTEGER NOT NULL DEFAULT 0,
                    deadline_at TEXT,
                    graded_at TEXT,
                    grade_model TEXT,
                    grade_source TEXT,
                    title_fingerprint TEXT NOT NULL DEFAULT '',
                    sources_json TEXT NOT NULL DEFAULT '[]',
                    source_urls_json TEXT NOT NULL DEFAULT '{}',
                    UNIQUE(source, canonical_url)
                );

                CREATE INDEX IF NOT EXISTS idx_items_status_expire
                    ON items(status, expire_at);

                CREATE INDEX IF NOT EXISTS idx_items_channel_status
                    ON items(channel, status, last_seen);

                CREATE TABLE IF NOT EXISTS item_lifecycle_events (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    item_id INTEGER NOT NULL,
                    from_status TEXT,
                    to_status TEXT NOT NULL CHECK(to_status IN ('active', 'expired', 'archived')),
                    occurred_at TEXT NOT NULL,
                    note TEXT NOT NULL DEFAULT '',
                    FOREIGN KEY(item_id) REFERENCES items(id) ON DELETE CASCADE
                );

                CREATE TABLE IF NOT EXISTS runs (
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
            self._migrate_schema(conn)
            self._backfill_identity_columns(conn)

    @staticmethod
    def _migrate_schema(conn: sqlite3.Connection) -> None:
        """Idempotently add M3 grading, expiry, and identity columns without rebuilding items."""
        existing_columns = {
            str(row["name"])
            for row in conn.execute("PRAGMA table_info(items)").fetchall()
        }
        migrations: tuple[tuple[str, str], ...] = (
            ("value_score", "INTEGER NOT NULL DEFAULT 50"),
            ("offer_type", "TEXT NOT NULL DEFAULT '直接免费'"),
            ("expiring_24h", "INTEGER NOT NULL DEFAULT 0"),
            ("deadline_at", "TEXT"),
            ("graded_at", "TEXT"),
            ("grade_model", "TEXT"),
            ("grade_source", "TEXT"),
            ("title_fingerprint", "TEXT NOT NULL DEFAULT ''"),
            ("sources_json", "TEXT NOT NULL DEFAULT '[]'"),
            ("source_urls_json", "TEXT NOT NULL DEFAULT '{}'"),
        )
        for col_name, col_def in migrations:
            if col_name not in existing_columns:
                conn.execute(f"ALTER TABLE items ADD COLUMN {col_name} {col_def}")

        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_items_canonical_url ON items(canonical_url)"
        )
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_items_title_fingerprint ON items(title_fingerprint)"
        )

    @staticmethod
    def _backfill_identity_columns(conn: sqlite3.Connection) -> None:
        """Backfill legacy M2 rows without altering item_lifecycle_events."""
        rows = conn.execute(
            """
            SELECT id, source, url, title, title_fingerprint, sources_json, source_urls_json
            FROM items
            WHERE title_fingerprint = ''
               OR sources_json IN ('', '[]')
               OR source_urls_json IN ('', '{}')
            """
        ).fetchall()
        for row in rows:
            item_id = int(row["id"])
            source = str(row["source"])
            url = str(row["url"])
            title = str(row["title"])
            current_fp = str(row["title_fingerprint"] or "")
            current_sources = str(row["sources_json"] or "")
            current_urls = str(row["source_urls_json"] or "")

            new_fp = current_fp or compute_title_fingerprint(title)
            new_sources = json.dumps(
                _parse_sources_json(current_sources, source),
                ensure_ascii=False,
            )
            new_urls = json.dumps(
                _parse_source_urls_json(current_urls, source, url),
                ensure_ascii=False,
                sort_keys=True,
            )

            if (
                new_fp != current_fp
                or new_sources != current_sources
                or new_urls != current_urls
            ):
                conn.execute(
                    """
                    UPDATE items
                    SET title_fingerprint = ?,
                        sources_json = ?,
                        source_urls_json = ?
                    WHERE id = ?
                    """,
                    (new_fp, new_sources, new_urls, item_id),
                )

    @staticmethod
    def _to_iso(dt: datetime) -> str:
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=UTC)
        return dt.astimezone(UTC).isoformat()

    @staticmethod
    def _row_to_item(row: sqlite3.Row) -> StoredItem:
        source = str(row["source"])
        url = str(row["url"])
        keys = set(row.keys())
        fp = str(row["title_fingerprint"]) if "title_fingerprint" in keys else ""
        sources_raw = row["sources_json"] if "sources_json" in keys else None
        source_urls_raw = row["source_urls_json"] if "source_urls_json" in keys else None
        return StoredItem(
            id=int(row["id"]),
            source=source,
            canonical_url=str(row["canonical_url"]),
            url=url,
            title=str(row["title"]),
            category_hint=str(row["category_hint"]),
            channel=str(row["channel"]),
            summary=str(row["summary"]),
            credibility=str(row["credibility"]),
            published_at=row["published_at"],
            raw=json.loads(row["raw_json"]),
            first_seen=str(row["first_seen"]),
            last_seen=str(row["last_seen"]),
            expire_at=str(row["expire_at"]),
            status=str(row["status"]),
            value_score=int(row["value_score"]),
            offer_type=str(row["offer_type"]),
            expiring_24h=bool(row["expiring_24h"]),
            deadline_at=row["deadline_at"],
            graded_at=row["graded_at"],
            grade_model=row["grade_model"],
            grade_source=row["grade_source"],
            title_fingerprint=fp,
            sources=_parse_sources_json(sources_raw, source),
            source_urls=_parse_source_urls_json(source_urls_raw, source, url),
        )

    def get_item_by_identity(
        self,
        *,
        source: str | None = None,
        canonical_url: str,
        title_fingerprint: str | None = None,
    ) -> StoredItem | None:
        with self._connect() as conn:
            row = conn.execute(
                """
                SELECT * FROM items
                WHERE canonical_url = ?
                ORDER BY CASE WHEN status = 'active' THEN 0 ELSE 1 END, id ASC
                LIMIT 1
                """,
                (canonical_url,),
            ).fetchone()
            if row is None and title_fingerprint:
                row = conn.execute(
                    """
                    SELECT * FROM items
                    WHERE title_fingerprint = ?
                    ORDER BY CASE WHEN status = 'active' THEN 0 ELSE 1 END, id ASC
                    LIMIT 1
                    """,
                    (title_fingerprint,),
                ).fetchone()
        return self._row_to_item(row) if row is not None else None

    def upsert_item(
        self,
        *,
        source: str,
        canonical_url: str,
        url: str,
        title: str,
        category_hint: str,
        channel: str,
        summary: str,
        credibility: str,
        published_at: str | None,
        raw: dict[str, Any],
        now: datetime | None = None,
        expire_at: datetime | None = None,
        value_score: int = 50,
        offer_type: str = "直接免费",
        expiring_24h: bool = False,
        deadline_at: str | None = None,
        graded_at: str | None = None,
        grade_model: str | None = None,
        grade_source: str | None = None,
        title_fingerprint: str | None = None,
        sources: Sequence[str] | None = None,
        source_urls: dict[str, str] | None = None,
    ) -> UpsertOutcome:
        now_dt = now or datetime.now(UTC)
        now_iso = self._to_iso(now_dt)
        expire_iso = self._to_iso(expire_at or (now_dt + timedelta(hours=self.default_ttl_hours)))
        raw_json = json.dumps(raw, ensure_ascii=False, sort_keys=True)
        clamped_score = max(0, min(100, int(value_score)))
        expiring_flag = 1 if expiring_24h else 0
        fp = (
            title_fingerprint
            if title_fingerprint is not None
            else compute_title_fingerprint(title)
        )
        incoming_sources = _merge_source_list([source], sources or ())
        incoming_source_urls: dict[str, str] = {source: url}
        if source_urls:
            for src_key, src_url in source_urls.items():
                if src_key and src_url:
                    incoming_source_urls[src_key] = src_url

        with self._connect() as conn:
            existing = conn.execute(
                """
                SELECT id, source, url, title_fingerprint, sources_json, source_urls_json, status
                FROM items
                WHERE canonical_url = ?
                ORDER BY CASE WHEN status = 'active' THEN 0 ELSE 1 END, id ASC
                LIMIT 1
                """,
                (canonical_url,),
            ).fetchone()

            if existing is None and fp:
                existing = conn.execute(
                    """
                    SELECT id, source, url, title_fingerprint, sources_json, source_urls_json,
                           status
                    FROM items
                    WHERE title_fingerprint = ?
                    ORDER BY CASE WHEN status = 'active' THEN 0 ELSE 1 END, id ASC
                    LIMIT 1
                    """,
                    (fp,),
                ).fetchone()

            if existing is None:
                sources_json = json.dumps(incoming_sources, ensure_ascii=False)
                source_urls_json = json.dumps(
                    incoming_source_urls,
                    ensure_ascii=False,
                    sort_keys=True,
                )
                cursor = conn.execute(
                    """
                    INSERT INTO items (
                        source, canonical_url, url, title, category_hint,
                        channel, summary, credibility, published_at, raw_json,
                        first_seen, last_seen, expire_at, status,
                        value_score, offer_type, expiring_24h, deadline_at,
                        graded_at, grade_model, grade_source,
                        title_fingerprint, sources_json, source_urls_json
                    ) VALUES (
                        ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'active',
                        ?, ?, ?, ?, ?, ?, ?,
                        ?, ?, ?
                    )
                    """,
                    (
                        source,
                        canonical_url,
                        url,
                        title,
                        category_hint,
                        channel,
                        summary,
                        credibility,
                        published_at,
                        raw_json,
                        now_iso,
                        now_iso,
                        expire_iso,
                        clamped_score,
                        offer_type,
                        expiring_flag,
                        deadline_at,
                        graded_at,
                        grade_model,
                        grade_source,
                        fp,
                        sources_json,
                        source_urls_json,
                    ),
                )
                item_id = int(cursor.lastrowid)
                conn.execute(
                    """
                    INSERT INTO item_lifecycle_events (
                        item_id, from_status, to_status, occurred_at, note
                    ) VALUES (?, NULL, 'active', ?, 'first_seen')
                    """,
                    (item_id, now_iso),
                )
                return UpsertOutcome(item_id=item_id, is_new=True, reactivated=False)

            item_id = int(existing["id"])
            existing_source = str(existing["source"])
            existing_url = str(existing["url"])
            existing_fp = str(existing["title_fingerprint"] or "")
            prev_status = str(existing["status"])
            reactivated = prev_status != "active"
            merged_sources = _merge_source_list(
                _parse_sources_json(existing["sources_json"], existing_source),
                incoming_sources,
            )
            merged_source_urls = _parse_source_urls_json(
                existing["source_urls_json"],
                existing_source,
                existing_url,
            )
            for src_key, src_url in incoming_source_urls.items():
                if src_key not in merged_source_urls or src_key == source:
                    merged_source_urls[src_key] = src_url

            sources_json = json.dumps(merged_sources, ensure_ascii=False)
            source_urls_json = json.dumps(
                merged_source_urls,
                ensure_ascii=False,
                sort_keys=True,
            )

            if source == existing_source:
                updated_fp = fp or existing_fp
                conn.execute(
                    """
                    UPDATE items
                    SET url = ?,
                        title = ?,
                        category_hint = ?,
                        channel = ?,
                        summary = ?,
                        credibility = ?,
                        published_at = COALESCE(?, published_at),
                        raw_json = ?,
                        last_seen = ?,
                        expire_at = ?,
                        status = 'active',
                        value_score = ?,
                        offer_type = ?,
                        expiring_24h = ?,
                        deadline_at = ?,
                        graded_at = COALESCE(?, graded_at),
                        grade_model = COALESCE(?, grade_model),
                        grade_source = COALESCE(?, grade_source),
                        title_fingerprint = ?,
                        sources_json = ?,
                        source_urls_json = ?
                    WHERE id = ?
                    """,
                    (
                        url,
                        title,
                        category_hint,
                        channel,
                        summary,
                        credibility,
                        published_at,
                        raw_json,
                        now_iso,
                        expire_iso,
                        clamped_score,
                        offer_type,
                        expiring_flag,
                        deadline_at,
                        graded_at,
                        grade_model,
                        grade_source,
                        updated_fp,
                        sources_json,
                        source_urls_json,
                        item_id,
                    ),
                )
            else:
                updated_fp = existing_fp or fp
                conn.execute(
                    """
                    UPDATE items
                    SET published_at = COALESCE(published_at, ?),
                        last_seen = ?,
                        expire_at = ?,
                        status = 'active',
                        expiring_24h = ?,
                        deadline_at = COALESCE(deadline_at, ?),
                        graded_at = COALESCE(graded_at, ?),
                        grade_model = COALESCE(grade_model, ?),
                        grade_source = COALESCE(grade_source, ?),
                        title_fingerprint = ?,
                        sources_json = ?,
                        source_urls_json = ?
                    WHERE id = ?
                    """,
                    (
                        published_at,
                        now_iso,
                        expire_iso,
                        expiring_flag,
                        deadline_at,
                        graded_at,
                        grade_model,
                        grade_source,
                        updated_fp,
                        sources_json,
                        source_urls_json,
                        item_id,
                    ),
                )

            if reactivated:
                conn.execute(
                    """
                    INSERT INTO item_lifecycle_events (
                        item_id, from_status, to_status, occurred_at, note
                    ) VALUES (?, ?, 'active', ?, 'reactivated_on_reappearance')
                    """,
                    (item_id, prev_status, now_iso),
                )
            return UpsertOutcome(item_id=item_id, is_new=False, reactivated=reactivated)

    def archive_expired_items(self, now: datetime | None = None) -> ExpiryArchiveOutcome:
        """Mark items past expire_at as expired, then automatically archive them.

        Rows remain in SQLite with full lifecycle events preserved for topic history.
        """
        now_iso = self._to_iso(now or datetime.now(UTC))
        with self._connect() as conn:
            to_expire = conn.execute(
                """
                SELECT id FROM items
                WHERE status = 'active' AND expire_at <= ?
                """,
                (now_iso,),
            ).fetchall()

            expired_ids = [int(row["id"]) for row in to_expire]
            for item_id in expired_ids:
                conn.execute(
                    "UPDATE items SET status = 'expired' WHERE id = ?",
                    (item_id,),
                )
                conn.execute(
                    """
                    INSERT INTO item_lifecycle_events (
                        item_id, from_status, to_status, occurred_at, note
                    ) VALUES (?, 'active', 'expired', ?, 'expire_at_reached')
                    """,
                    (item_id, now_iso),
                )

            to_archive = conn.execute(
                "SELECT id FROM items WHERE status = 'expired'"
            ).fetchall()
            archived_ids = [int(row["id"]) for row in to_archive]
            for item_id in archived_ids:
                conn.execute(
                    "UPDATE items SET status = 'archived' WHERE id = ?",
                    (item_id,),
                )
                conn.execute(
                    """
                    INSERT INTO item_lifecycle_events (
                        item_id, from_status, to_status, occurred_at, note
                    ) VALUES (?, 'expired', 'archived', ?, 'auto_archived')
                    """,
                    (item_id, now_iso),
                )

        return ExpiryArchiveOutcome(
            expired_count=len(expired_ids),
            archived_count=len(archived_ids),
        )

    def list_items(
        self,
        *,
        status: str | None = "active",
        limit: int | None = None,
    ) -> list[StoredItem]:
        query = "SELECT * FROM items"
        params: list[Any] = []
        if status is not None:
            if status not in VALID_STATUSES:
                raise ValueError(f"Invalid status: {status!r}")
            query += " WHERE status = ?"
            params.append(status)
        query += " ORDER BY last_seen DESC, id DESC"
        if limit is not None:
            query += " LIMIT ?"
            params.append(limit)

        with self._connect() as conn:
            rows = conn.execute(query, params).fetchall()
        return [self._row_to_item(row) for row in rows]

    def count_items(self, status: str | None = None) -> int:
        query = "SELECT COUNT(*) AS cnt FROM items"
        params: list[Any] = []
        if status is not None:
            query += " WHERE status = ?"
            params.append(status)
        with self._connect() as conn:
            row = conn.execute(query, params).fetchone()
        return int(row["cnt"]) if row else 0

    def get_lifecycle_events(self, item_id: int) -> list[dict[str, Any]]:
        with self._connect() as conn:
            rows = conn.execute(
                """
                SELECT from_status, to_status, occurred_at, note
                FROM item_lifecycle_events
                WHERE item_id = ?
                ORDER BY id ASC
                """,
                (item_id,),
            ).fetchall()
        return [dict(row) for row in rows]

    def record_run(
        self,
        *,
        run_at: str,
        hits: int,
        candidates: int,
        stored: int,
        duplicates: int,
        filtered: int,
        added: int,
        source_coverage: float,
        failed_sources: list[str],
        status: str,
    ) -> int:
        with self._connect() as conn:
            cursor = conn.execute(
                """
                INSERT INTO runs (
                    run_at, hits, candidates, stored, duplicates, filtered, added,
                    source_coverage, failed_sources_json, status
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    run_at,
                    hits,
                    candidates,
                    stored,
                    duplicates,
                    filtered,
                    added,
                    source_coverage,
                    json.dumps(failed_sources, ensure_ascii=False),
                    status,
                ),
            )
            return int(cursor.lastrowid)
