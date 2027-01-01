from __future__ import annotations

import contextlib
import hashlib
import json
import os
import tempfile
import time
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC
from email.utils import parsedate_to_datetime
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

DEFAULT_STATE_FILENAME = "adaptive_ttl_state.json"
DEFAULT_MIN_TTL_SECONDS = 300
DEFAULT_BASE_TTL_SECONDS = 1800
DEFAULT_MAX_TTL_SECONDS = 21600
DEFAULT_GROWTH_FACTOR = 1.5
DEFAULT_SHRINK_FACTOR = 0.5

COOLDOWN_ERROR_KINDS = frozenset({"login_wall", "rate_limit", "risk_control"})


def sanitize_source_key(key: str) -> str:
    """Normalize a source identifier and strip any URL query string or fragment.

    Ensures private tokens or credentials in query parameters are never persisted.
    """
    cleaned = key.strip()
    if "://" in cleaned:
        parsed = urlparse(cleaned)
        if parsed.scheme and parsed.netloc:
            return f"{parsed.scheme.lower()}://{parsed.netloc.lower()}{parsed.path}"
    if "?" in cleaned or "#" in cleaned:
        return cleaned.split("?", 1)[0].split("#", 1)[0]
    return cleaned


def compute_content_hash(payload: str | bytes) -> str:
    """Return a stable SHA-256 hex digest for response payload change detection."""
    data = payload.encode("utf-8") if isinstance(payload, str) else payload
    return hashlib.sha256(data).hexdigest()


def parse_retry_after(header_value: str | None, now_wall: float) -> float | None:
    """Parse an HTTP Retry-After header (numeric seconds or IMF-fixdate HTTP-date).

    Returns non-negative delay seconds, or None if the header is absent or invalid.
    """
    if header_value is None:
        return None
    raw = header_value.strip()
    if not raw:
        return None

    try:
        seconds = float(raw)
    except ValueError:
        seconds = None

    if seconds is not None:
        return max(0.0, seconds)

    try:
        dt = parsedate_to_datetime(raw)
    except (TypeError, ValueError, IndexError, OverflowError):
        return None

    if dt is None:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=UTC)
    return max(0.0, dt.timestamp() - now_wall)


@dataclass(slots=True)
class AdaptiveSourceState:
    """Persistent per-source adaptive TTL and cooldown state."""

    current_ttl_seconds: int
    last_content_hash: str | None = None
    consecutive_unchanged: int = 0
    consecutive_failures: int = 0
    cooldown_until: float | None = None
    last_error_kind: str | None = None
    updated_at: float | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "current_ttl_seconds": self.current_ttl_seconds,
            "last_content_hash": self.last_content_hash,
            "consecutive_unchanged": self.consecutive_unchanged,
            "consecutive_failures": self.consecutive_failures,
            "cooldown_until": self.cooldown_until,
            "last_error_kind": self.last_error_kind,
            "updated_at": self.updated_at,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any], *, default_ttl: int) -> AdaptiveSourceState:
        raw_ttl = data.get("current_ttl_seconds", default_ttl)
        try:
            ttl = max(0, int(raw_ttl))
        except (TypeError, ValueError):
            ttl = default_ttl

        raw_hash = data.get("last_content_hash")
        content_hash = str(raw_hash) if isinstance(raw_hash, str) and raw_hash else None

        try:
            unchanged = max(0, int(data.get("consecutive_unchanged", 0)))
        except (TypeError, ValueError):
            unchanged = 0

        try:
            failures = max(0, int(data.get("consecutive_failures", 0)))
        except (TypeError, ValueError):
            failures = 0

        raw_cooldown = data.get("cooldown_until")
        cooldown_until: float | None = None
        if raw_cooldown is not None:
            try:
                cooldown_until = float(raw_cooldown)
            except (TypeError, ValueError):
                cooldown_until = None

        raw_err_kind = data.get("last_error_kind")
        err_kind = str(raw_err_kind) if isinstance(raw_err_kind, str) and raw_err_kind else None

        raw_updated = data.get("updated_at")
        updated_at: float | None = None
        if raw_updated is not None:
            try:
                updated_at = float(raw_updated)
            except (TypeError, ValueError):
                updated_at = None

        return cls(
            current_ttl_seconds=ttl,
            last_content_hash=content_hash,
            consecutive_unchanged=unchanged,
            consecutive_failures=failures,
            cooldown_until=cooldown_until,
            last_error_kind=err_kind,
            updated_at=updated_at,
        )


class AdaptiveTTLPolicy:
    """Disk-backed adaptive TTL and cooldown policy stored inside storage/cache/.

    Standalone and decoupled from storage/db.py so collectors remain independently
    testable with tmp_path and injected clock hooks.
    """

    def __init__(
        self,
        cache_dir: Path,
        *,
        min_ttl_seconds: int = DEFAULT_MIN_TTL_SECONDS,
        base_ttl_seconds: int = DEFAULT_BASE_TTL_SECONDS,
        max_ttl_seconds: int = DEFAULT_MAX_TTL_SECONDS,
        growth_factor: float = DEFAULT_GROWTH_FACTOR,
        shrink_factor: float = DEFAULT_SHRINK_FACTOR,
        state_filename: str = DEFAULT_STATE_FILENAME,
        wall_clock_fn: Callable[[], float] = time.time,
    ) -> None:
        self.cache_dir = Path(cache_dir)
        self.cache_dir.mkdir(parents=True, exist_ok=True)
        self.state_path = self.cache_dir / state_filename

        safe_base = max(0, int(base_ttl_seconds))
        safe_min = max(0, min(int(min_ttl_seconds), safe_base))
        safe_max = max(safe_base, int(max_ttl_seconds))

        self.min_ttl_seconds = safe_min
        self.base_ttl_seconds = safe_base
        self.max_ttl_seconds = safe_max
        self.growth_factor = max(1.0, float(growth_factor))
        self.shrink_factor = min(1.0, max(0.1, float(shrink_factor)))
        self._wall_clock = wall_clock_fn
        self._states: dict[str, AdaptiveSourceState] = {}
        self._load_state()

    def _clamp_ttl(self, value: int) -> int:
        return max(self.min_ttl_seconds, min(self.max_ttl_seconds, value))

    def _load_state(self) -> None:
        if not self.state_path.exists():
            self._states = {}
            return
        try:
            raw_text = self.state_path.read_text(encoding="utf-8")
            parsed = json.loads(raw_text)
        except (OSError, ValueError):
            self._states = {}
            return

        if not isinstance(parsed, dict):
            self._states = {}
            return

        sources_map = parsed.get("sources")
        if not isinstance(sources_map, dict):
            self._states = {}
            return

        loaded: dict[str, AdaptiveSourceState] = {}
        for raw_key, raw_entry in sources_map.items():
            if not isinstance(raw_key, str) or not isinstance(raw_entry, dict):
                continue
            safe_key = sanitize_source_key(raw_key)
            if not safe_key:
                continue
            state = AdaptiveSourceState.from_dict(raw_entry, default_ttl=self.base_ttl_seconds)
            state.current_ttl_seconds = self._clamp_ttl(state.current_ttl_seconds)
            loaded[safe_key] = state
        self._states = loaded

    def _save_state(self) -> None:
        self.cache_dir.mkdir(parents=True, exist_ok=True)
        payload = {
            "version": 1,
            "min_ttl_seconds": self.min_ttl_seconds,
            "base_ttl_seconds": self.base_ttl_seconds,
            "max_ttl_seconds": self.max_ttl_seconds,
            "sources": {
                key: state.to_dict() for key, state in sorted(self._states.items())
            },
        }
        serialized = json.dumps(payload, ensure_ascii=False, indent=2) + "\n"

        tmp_path: Path | None = None
        try:
            with tempfile.NamedTemporaryFile(
                mode="w",
                encoding="utf-8",
                dir=self.cache_dir,
                prefix=".adaptive_ttl_",
                suffix=".tmp",
                delete=False,
            ) as tmp_file:
                tmp_file.write(serialized)
                tmp_file.flush()
                os.fsync(tmp_file.fileno())
                tmp_path = Path(tmp_file.name)
            os.replace(tmp_path, self.state_path)
        finally:
            if tmp_path is not None and tmp_path.exists():
                with contextlib.suppress(OSError):
                    tmp_path.unlink()

    def get_state(self, source_key: str) -> AdaptiveSourceState | None:
        safe_key = sanitize_source_key(source_key)
        return self._states.get(safe_key)

    def get_effective_ttl(self, source_key: str, *, default_ttl: int | None = None) -> int:
        safe_key = sanitize_source_key(source_key)
        state = self._states.get(safe_key)
        if state is not None:
            return self._clamp_ttl(state.current_ttl_seconds)
        if default_ttl is not None:
            return self._clamp_ttl(max(0, int(default_ttl)))
        return self.base_ttl_seconds

    def get_active_cooldown(
        self,
        source_key: str,
        *,
        now_wall: float | None = None,
    ) -> tuple[float, str] | None:
        """Return (remaining_seconds, error_kind) if source is currently in cooldown."""
        safe_key = sanitize_source_key(source_key)
        state = self._states.get(safe_key)
        if state is None or state.cooldown_until is None:
            return None
        now = self._wall_clock() if now_wall is None else now_wall
        remaining = state.cooldown_until - now
        if remaining > 0:
            return remaining, state.last_error_kind or "cooldown"
        return None

    def record_success(
        self,
        source_key: str,
        *,
        content_hash: str | None = None,
        not_modified: bool = False,
        base_ttl_override: int | None = None,
        now_wall: float | None = None,
    ) -> tuple[int, bool]:
        """Update per-source TTL after a successful upstream fetch or HTTP 304.

        Returns (new_effective_ttl_seconds, content_changed).
        """
        safe_key = sanitize_source_key(source_key)
        now = self._wall_clock() if now_wall is None else now_wall
        base_ttl = (
            self._clamp_ttl(max(0, int(base_ttl_override)))
            if base_ttl_override is not None
            else self.base_ttl_seconds
        )

        state = self._states.get(safe_key)
        if state is None:
            state = AdaptiveSourceState(current_ttl_seconds=base_ttl)
            self._states[safe_key] = state

        unchanged = not_modified or (
            content_hash is not None
            and state.last_content_hash is not None
            and content_hash == state.last_content_hash
        )

        if unchanged:
            state.consecutive_unchanged += 1
            grown = int(round(state.current_ttl_seconds * self.growth_factor))
            if self.growth_factor > 1.0 and state.current_ttl_seconds > 0:
                grown = max(state.current_ttl_seconds + 1, grown)
            state.current_ttl_seconds = self._clamp_ttl(grown)
            content_changed = False
        elif state.last_content_hash is None:
            # First observed payload establishes the baseline content hash.
            state.last_content_hash = content_hash
            state.consecutive_unchanged = 0
            state.current_ttl_seconds = self._clamp_ttl(min(state.current_ttl_seconds, base_ttl))
            content_changed = True
        else:
            # Content changed compared to the last observed hash: step TTL back down.
            state.last_content_hash = content_hash
            state.consecutive_unchanged = 0
            if state.current_ttl_seconds > base_ttl:
                state.current_ttl_seconds = base_ttl
            else:
                shrunk = int(round(state.current_ttl_seconds * self.shrink_factor))
                state.current_ttl_seconds = self._clamp_ttl(shrunk)
            content_changed = True

        state.consecutive_failures = 0
        state.cooldown_until = None
        state.last_error_kind = None
        state.updated_at = now
        self._save_state()
        return state.current_ttl_seconds, content_changed

    def record_failure(
        self,
        source_key: str,
        *,
        error_kind: str,
        retry_after_seconds: float | None = None,
        now_wall: float | None = None,
    ) -> AdaptiveSourceState:
        """Record a source failure and apply exponential or Retry-After cooldown windows."""
        safe_key = sanitize_source_key(source_key)
        now = self._wall_clock() if now_wall is None else now_wall

        state = self._states.get(safe_key)
        if state is None:
            state = AdaptiveSourceState(current_ttl_seconds=self.base_ttl_seconds)
            self._states[safe_key] = state

        state.consecutive_failures += 1
        state.consecutive_unchanged = 0
        state.last_error_kind = error_kind
        state.updated_at = now

        if error_kind in COOLDOWN_ERROR_KINDS:
            if retry_after_seconds is not None and retry_after_seconds > 0:
                cooldown_seconds = min(float(self.max_ttl_seconds), float(retry_after_seconds))
            else:
                base_window = max(self.min_ttl_seconds, self.base_ttl_seconds, 60)
                exponent = min(state.consecutive_failures - 1, 10)
                cooldown_seconds = min(
                    float(self.max_ttl_seconds),
                    float(base_window * (2**exponent)),
                )
            state.cooldown_until = now + cooldown_seconds
            state.current_ttl_seconds = self._clamp_ttl(
                max(state.current_ttl_seconds, int(round(cooldown_seconds)))
            )

        self._save_state()
        return state
