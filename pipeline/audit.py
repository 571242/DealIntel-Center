from __future__ import annotations

import json
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any


@dataclass(slots=True)
class RunAudit:
    """Structured per-run audit metrics required by DESIGN.md and AGENTS.md."""

    run_at: str
    hits: int
    candidates: int
    stored: int
    duplicates: int
    filtered: int
    added: int
    total_sources: int
    succeeded_sources: int
    source_coverage: float
    failed_sources: list[str] = field(default_factory=list)
    failed_source_errors: dict[str, str] = field(default_factory=dict)
    added_by_source: dict[str, int] = field(default_factory=dict)
    archived_expired: int = 0
    cached_sources: list[str] = field(default_factory=list)
    source_effective_ttls: dict[str, int] = field(default_factory=dict)
    degraded_sources: list[str] = field(default_factory=list)
    degraded_source_reasons: dict[str, str] = field(default_factory=dict)
    blockword_filtered: int = 0
    ai_graded: int = 0
    ai_cache_hits: int = 0
    cache_reused: int = 0
    fallback_graded: int = 0
    expiring_soon: int = 0
    expiring_24h_count: int = 0
    status: str = "ok"

    def __post_init__(self) -> None:
        if self.ai_cache_hits == 0 and self.cache_reused > 0:
            self.ai_cache_hits = self.cache_reused
        elif self.cache_reused == 0 and self.ai_cache_hits > 0:
            self.cache_reused = self.ai_cache_hits

        if self.expiring_soon == 0 and self.expiring_24h_count > 0:
            self.expiring_soon = self.expiring_24h_count
        elif self.expiring_24h_count == 0 and self.expiring_soon > 0:
            self.expiring_24h_count = self.expiring_soon

    def to_dict(self) -> dict[str, Any]:
        return {
            "run_at": self.run_at,
            "status": self.status,
            "hits": self.hits,
            "candidates": self.candidates,
            "stored": self.stored,
            "duplicates": self.duplicates,
            "filtered": self.filtered,
            "blockword_filtered": self.blockword_filtered,
            "added": self.added,
            "archived_expired": self.archived_expired,
            "ai_graded": self.ai_graded,
            "ai_cache_hits": self.ai_cache_hits,
            "cache_reused": self.cache_reused,
            "fallback_graded": self.fallback_graded,
            "expiring_soon": self.expiring_soon,
            "expiring_24h_count": self.expiring_24h_count,
            "total_sources": self.total_sources,
            "succeeded_sources": self.succeeded_sources,
            "source_coverage": round(self.source_coverage, 4),
            "failed_sources": self.failed_sources,
            "failed_source_errors": self.failed_source_errors,
            "degraded_sources": self.degraded_sources,
            "degraded_source_reasons": self.degraded_source_reasons,
            "source_effective_ttls": self.source_effective_ttls,
            "added_by_source": self.added_by_source,
            "cached_sources": self.cached_sources,
        }

    def to_markdown(self) -> str:
        coverage_pct = f"{self.source_coverage * 100:.1f}%"
        failed_label = ", ".join(self.failed_sources) if self.failed_sources else "None"
        degraded_label = ", ".join(self.degraded_sources) if self.degraded_sources else "None"
        lines = [
            f"# DealIntel Run Audit ({self.run_at})",
            "",
            f"- **Status**: `{self.status}`",
            (
                f"- **Source Coverage**: "
                f"`{self.succeeded_sources}/{self.total_sources}` ({coverage_pct})"
            ),
            f"- **Failed Sources**: {failed_label}",
            f"- **Degraded Sources (Login Wall)**: {degraded_label}",
            f"- **Expired & Archived**: `{self.archived_expired}`",
            "",
            "## Pipeline Metrics",
            "",
            "| Metric | Count |",
            "| --- | ---: |",
            f"| hits | {self.hits} |",
            f"| candidates | {self.candidates} |",
            f"| stored | {self.stored} |",
            f"| duplicates | {self.duplicates} |",
            f"| filtered | {self.filtered} |",
            f"| blockword_filtered | {self.blockword_filtered} |",
            f"| added | {self.added} |",
            f"| ai_graded | {self.ai_graded} |",
            f"| ai_cache_hits | {self.ai_cache_hits} |",
            f"| cache_reused | {self.cache_reused} |",
            f"| fallback_graded | {self.fallback_graded} |",
            f"| expiring_soon | {self.expiring_soon} |",
            f"| expiring_24h_count | {self.expiring_24h_count} |",
            "",
            "## Added By Source",
            "",
        ]
        if self.added_by_source:
            for source, count in sorted(self.added_by_source.items()):
                lines.append(f"- `{source}`: {count}")
        else:
            lines.append("- None")

        if self.source_effective_ttls:
            lines.extend(["", "## Effective Source TTLs", ""])
            for source, ttl in sorted(self.source_effective_ttls.items()):
                lines.append(f"- `{source}`: {ttl}s")

        if self.degraded_source_reasons:
            lines.extend(["", "## Degraded Sources (Login Wall)", ""])
            for source, reason in sorted(self.degraded_source_reasons.items()):
                lines.append(f"- `{source}`: {reason}")

        if self.failed_source_errors:
            lines.extend(["", "## Failure Details", ""])
            for source, err in sorted(self.failed_source_errors.items()):
                lines.append(f"- `{source}`: {err}")

        return "\n".join(lines) + "\n"


def write_audit_logs(audit: RunAudit, audit_dir: Path) -> tuple[Path, Path]:
    """Write timestamped and latest JSON + Markdown audit logs."""
    audit_dir.mkdir(parents=True, exist_ok=True)
    safe_stamp = audit.run_at.replace(":", "-").replace("+", "_")

    json_payload = json.dumps(audit.to_dict(), ensure_ascii=False, indent=2) + "\n"
    md_payload = audit.to_markdown()

    dated_json = audit_dir / f"run-{safe_stamp}.json"
    dated_md = audit_dir / f"run-{safe_stamp}.md"
    latest_json = audit_dir / "latest-run.json"
    latest_md = audit_dir / "latest-run.md"

    dated_json.write_text(json_payload, encoding="utf-8")
    dated_md.write_text(md_payload, encoding="utf-8")
    latest_json.write_text(json_payload, encoding="utf-8")
    latest_md.write_text(md_payload, encoding="utf-8")

    return latest_json, latest_md
