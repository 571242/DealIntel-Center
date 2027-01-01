from __future__ import annotations

import re
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path

from collectors.models import Item

# Conservative default spam/low-signal promotional terms that avoid false positives
# on legitimate tech, open-source, and deal intelligence items.
DEFAULT_BLOCKWORDS: tuple[str, ...] = (
    "代开发票",
    "刷单兼职",
    "博彩平台",
    "外挂代练",
    "高仿名表",
    "casino spam",
)


@dataclass(frozen=True, slots=True)
class BlockwordRule:
    """A single plain-substring or regular-expression blockword rule."""

    raw: str
    is_regex: bool = False
    needle: str = ""
    regex: re.Pattern[str] | None = None

    def matches(self, text: str, text_casefolded: str) -> bool:
        if self.is_regex:
            return self.regex is not None and self.regex.search(text) is not None
        return bool(self.needle) and self.needle in text_casefolded


def compile_blockword_rule(raw_rule: str) -> BlockwordRule | None:
    """Parse a raw rule line/token into a BlockwordRule.

    Supports:
    - Plain case-insensitive substring terms (e.g. ``promo``)
    - Regex rules prefixed with ``re:`` (e.g. ``re:buy\\s+now``)
    - Regex rules wrapped in slashes (e.g. ``/free\\s+casino/``)
    """
    cleaned = raw_rule.strip()
    if not cleaned:
        return None

    pattern_text: str | None = None
    if cleaned.lower().startswith("re:"):
        pattern_text = cleaned[3:].strip()
    elif len(cleaned) >= 2 and cleaned.startswith("/") and cleaned.endswith("/"):
        pattern_text = cleaned[1:-1].strip()

    if pattern_text is not None:
        if not pattern_text:
            raise ValueError(f"Empty regex blockword rule: {raw_rule!r}")
        try:
            compiled = re.compile(pattern_text, re.IGNORECASE)
        except re.error as exc:
            raise ValueError(f"Invalid regex blockword rule {raw_rule!r}: {exc}") from exc
        return BlockwordRule(raw=cleaned, is_regex=True, regex=compiled)

    return BlockwordRule(raw=cleaned, is_regex=False, needle=cleaned.casefold())


def parse_blockword_terms(spec: str | None) -> list[str]:
    """Parse comma- or newline-separated blockword rules from an env var or CLI option."""
    if not spec or not spec.strip():
        return []
    terms: list[str] = []
    for line in spec.splitlines():
        stripped_line = line.strip()
        if not stripped_line or stripped_line.startswith("#"):
            continue
        for token in stripped_line.split(","):
            term = token.strip()
            if term:
                terms.append(term)
    return terms


def load_blockword_file(path: Path | str) -> list[str]:
    """Load UTF-8 blockword rules from a file, ignoring blank lines and `#` comments."""
    file_path = Path(path)
    content = file_path.read_text(encoding="utf-8")
    terms: list[str] = []
    for line in content.splitlines():
        stripped = line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        terms.append(stripped)
    return terms


class BlockwordFilter:
    """Zero-dependency rule-based pre-filter for suppressing spam/low-signal items."""

    def __init__(self, rules: Sequence[BlockwordRule] = ()) -> None:
        seen: set[str] = set()
        deduped: list[BlockwordRule] = []
        for rule in rules:
            key = rule.raw.casefold()
            if key not in seen:
                seen.add(key)
                deduped.append(rule)
        self.rules: tuple[BlockwordRule, ...] = tuple(deduped)

    def match_text(self, text: str) -> str | None:
        """Return the matched rule string if text hits any rule, else None."""
        if not text or not self.rules:
            return None
        text_cf = text.casefold()
        for rule in self.rules:
            if rule.matches(text, text_cf):
                return rule.raw
        return None

    def match_item(self, item: Item) -> str | None:
        """Check item title, URL, and optional raw description/summary fields."""
        if not self.rules:
            return None
        fields: list[str] = [item.title, item.url]
        if isinstance(item.raw, dict):
            for key in ("description", "summary", "content"):
                val = item.raw.get(key)
                if isinstance(val, str) and val.strip():
                    fields.append(val)
        haystack = "\n".join(part for part in fields if part)
        return self.match_text(haystack)

    def is_blocked(self, item: Item) -> bool:
        return self.match_item(item) is not None


def load_blockword_filter(
    terms_spec: str | None = None,
    file_path: Path | str | None = None,
    *,
    extra_terms: Sequence[str] = (),
    include_defaults: bool = True,
) -> BlockwordFilter:
    """Build a BlockwordFilter from defaults, env/CLI terms, and an optional UTF-8 file."""
    raw_terms: list[str] = []
    if include_defaults:
        raw_terms.extend(DEFAULT_BLOCKWORDS)
    if terms_spec and terms_spec.strip():
        raw_terms.extend(parse_blockword_terms(terms_spec))
    if file_path is not None:
        file_str = str(file_path).strip()
        if file_str:
            raw_terms.extend(load_blockword_file(file_str))
    for term in extra_terms:
        if term and term.strip():
            raw_terms.append(term.strip())

    compiled: list[BlockwordRule] = []
    for raw in raw_terms:
        rule = compile_blockword_rule(raw)
        if rule is not None:
            compiled.append(rule)
    return BlockwordFilter(compiled)
