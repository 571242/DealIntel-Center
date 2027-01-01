from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any


@dataclass(slots=True)
class Item:
    """Unified intelligence item produced by every collector."""

    title: str
    url: str
    source: str
    category_hint: str
    published_at: str | None = None
    raw: dict[str, Any] = field(default_factory=dict)

    def __post_init__(self) -> None:
        self.title = self.title.strip()
        self.url = self.url.strip()
        self.source = self.source.strip()
        self.category_hint = self.category_hint.strip()
        if self.published_at is not None:
            cleaned = self.published_at.strip()
            self.published_at = cleaned or None

    def to_dict(self) -> dict[str, Any]:
        return {
            "title": self.title,
            "url": self.url,
            "source": self.source,
            "category_hint": self.category_hint,
            "published_at": self.published_at,
            "raw": self.raw,
        }


@dataclass(slots=True)
class CollectorResult:
    """Outcome of executing a single collector source."""

    source_name: str
    items: list[Item] = field(default_factory=list)
    error: str | None = None
    from_cache: bool = False
    fetched_at: str = ""
    effective_ttl_seconds: int | None = None
    content_changed: bool | None = None
    error_kind: str | None = None

    @property
    def ok(self) -> bool:
        return self.error is None
