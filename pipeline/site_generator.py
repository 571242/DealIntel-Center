from __future__ import annotations

import html
import json
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from pipeline.audit import RunAudit
from pipeline.channels import CHANNELS, CREDIBILITY_UNVERIFIED
from pipeline.grader import (
    DEFAULT_SCORING_PROFILE,
    NEWS_CHANNELS,
    SCORING_PROFILE_FRESH_NEWS_FIRST,
    is_deal_discussion,
    normalize_scoring_profile,
    parse_iso_datetime,
)
from storage.db import StoredItem

BRIEF_MIN_TARGET = 6
BRIEF_MAX_ITEMS = 8
BRIEF_MAX_PER_SOURCE = 2
BRIEF_EXPIRING_24H_BOOST = 25
BRIEF_CORROBORATION_BONUS_PER_SOURCE = 8
BRIEF_CORROBORATION_MAX_EXTRA_SOURCES = 3
FRESH_NEWS_BOOST_6H = 24
FRESH_NEWS_BOOST_24H = 14
FRESH_NEWS_DECAY_24H = -6
FRESH_NEWS_DECAY_48H = -12
FRESH_DEAL_DECAY_24H = -10
FRESH_DEAL_DECAY_48H = -16
FRESH_EXPIRING_24H_BOOST = 6
FRESH_DEAL_DISCUSSION_PENALTY = 22
_DEFAULT_LEGACY_SCORE = 50
_DEFAULT_LEGACY_OFFER_TYPE = "直接免费"


@dataclass(frozen=True, slots=True)
class UncoveredSourceNotice:
    name: str
    milestone: str
    reason: str


UNCOVERED_SOURCES: tuple[UncoveredSourceNotice, ...] = (
    UncoveredSourceNotice(
        name="微博 / 知乎 / 抖音热榜（Tier-2 登录敏感源，默认关闭）",
        milestone="M2",
        reason=(
            "受登录墙或地区风控限制，默认未启用；可通过 DEALINTEL_HOTLIST_SOURCES 手动开启，"
            "遇 401/403 或登录跳转自动优雅降级，绝不绕过登录墙。"
        ),
    ),
    UncoveredSourceNotice(
        name="LINUX DO 福利·AI·开源板块 / Reddit / 官网活动页",
        milestone="M4",
        reason="计划在 M4 定向源接入，遵守源站限速与登录边界。",
    ),
    UncoveredSourceNotice(
        name="X（Twitter）闪电信号",
        milestone="M4",
        reason="计划在 M4 通过关键词与合规镜像源间接采集并标注可信度，不假装直读。",
    ),
)


def _item_sources(item: StoredItem) -> list[str]:
    sources = [s for s in item.sources if s]
    return sources if sources else [item.source]


def _recency_timestamp(item: StoredItem) -> float:
    raw_ts = item.published_at or item.first_seen or item.last_seen
    if not raw_ts:
        return 0.0
    try:
        dt = datetime.fromisoformat(raw_ts.replace("Z", "+00:00"))
    except ValueError:
        return 0.0
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=UTC)
    return dt.timestamp()


def _has_value_score(item: StoredItem) -> bool:
    if item.value_score is None:
        return False
    return (
        item.graded_at is not None
        or item.grade_source is not None
        or item.value_score != _DEFAULT_LEGACY_SCORE
    )


def _has_offer_type(item: StoredItem) -> bool:
    if not item.offer_type or not item.offer_type.strip():
        return False
    return (
        item.graded_at is not None
        or item.grade_source is not None
        or item.offer_type != _DEFAULT_LEGACY_OFFER_TYPE
        or item.value_score != _DEFAULT_LEGACY_SCORE
    )


def _has_m3_ranking_signal(item: StoredItem) -> bool:
    return (
        _has_value_score(item)
        or item.expiring_24h
        or len(_item_sources(item)) > 1
    )


def _ensure_utc(dt: datetime) -> datetime:
    if dt.tzinfo is None:
        return dt.replace(tzinfo=UTC)
    return dt.astimezone(UTC)


def _item_age_hours(item: StoredItem, now: datetime) -> float | None:
    raw_ts = item.published_at or item.first_seen or item.last_seen
    pub_dt = parse_iso_datetime(raw_ts)
    if pub_dt is None:
        return None
    now_utc = _ensure_utc(now)
    return max(0.0, (now_utc - pub_dt).total_seconds() / 3600.0)


def compute_brief_composite_score(
    item: StoredItem,
    *,
    now: datetime | None = None,
    scoring_profile: str = DEFAULT_SCORING_PROFILE,
) -> int:
    """Compute deterministic composite M3 priority score for brief ranking."""
    profile = normalize_scoring_profile(scoring_profile)
    base_score = (
        max(0, min(100, int(item.value_score)))
        if item.value_score is not None
        else _DEFAULT_LEGACY_SCORE
    )
    extra_sources = max(0, len(_item_sources(item)) - 1)
    corroboration_bonus = (
        min(extra_sources, BRIEF_CORROBORATION_MAX_EXTRA_SOURCES)
        * BRIEF_CORROBORATION_BONUS_PER_SOURCE
    )
    if profile != SCORING_PROFILE_FRESH_NEWS_FIRST:
        expiry_boost = BRIEF_EXPIRING_24H_BOOST if item.expiring_24h else 0
        return base_score + expiry_boost + corroboration_bonus

    now_utc = _ensure_utc(now or datetime.now(UTC))
    raw = item.raw or {}
    description = str(raw.get("description") or item.summary or "")
    discussion = is_deal_discussion(
        title=item.title,
        description=description,
        channel=item.channel,
        raw=raw,
    )
    expiry_boost = FRESH_EXPIRING_24H_BOOST if (item.expiring_24h and not discussion) else 0
    discussion_penalty = FRESH_DEAL_DISCUSSION_PENALTY if discussion else 0

    freshness_delta = 0
    age_hours = _item_age_hours(item, now_utc)
    if age_hours is not None:
        if item.channel in NEWS_CHANNELS:
            if age_hours <= 6.0:
                freshness_delta = FRESH_NEWS_BOOST_6H
            elif age_hours <= 24.0:
                freshness_delta = FRESH_NEWS_BOOST_24H
            elif age_hours <= 48.0:
                freshness_delta = FRESH_NEWS_DECAY_24H
            else:
                freshness_delta = FRESH_NEWS_DECAY_48H
        else:
            if age_hours > 48.0:
                freshness_delta = FRESH_DEAL_DECAY_48H
            elif age_hours > 24.0:
                freshness_delta = FRESH_DEAL_DECAY_24H

    return base_score + expiry_boost + corroboration_bonus + freshness_delta - discussion_penalty


def _rank_key(
    item: StoredItem,
    *,
    now: datetime | None = None,
    scoring_profile: str = DEFAULT_SCORING_PROFILE,
) -> tuple[int, float, int, int, float, int]:
    profile = normalize_scoring_profile(scoring_profile)
    composite = compute_brief_composite_score(
        item,
        now=now,
        scoring_profile=profile,
    )
    if profile == SCORING_PROFILE_FRESH_NEWS_FIRST:
        return (
            -composite,
            -_recency_timestamp(item),
            0 if item.channel in NEWS_CHANNELS else 1,
            -len(_item_sources(item)),
            float(-(item.value_score if item.value_score is not None else 0)),
            item.id,
        )
    return (
        -composite,
        0.0 if item.expiring_24h else 1.0,
        -len(_item_sources(item)),
        -(item.value_score if item.value_score is not None else 0),
        -_recency_timestamp(item),
        item.id,
    )


def _select_round_robin_by_recency(
    items: list[StoredItem],
    max_items: int,
) -> list[StoredItem]:
    recency_sorted = sorted(items, key=lambda item: (-_recency_timestamp(item), item.id))
    if len(recency_sorted) <= max_items:
        return recency_sorted

    selected: list[StoredItem] = []
    seen_ids: set[int] = set()
    by_source: dict[str, list[StoredItem]] = {}
    for item in recency_sorted:
        by_source.setdefault(item.source, []).append(item)

    source_order = list(by_source.keys())
    idx = 0
    while len(selected) < max_items and source_order:
        progressed = False
        for src in source_order:
            bucket = by_source[src]
            if idx < len(bucket):
                candidate = bucket[idx]
                if candidate.id not in seen_ids:
                    selected.append(candidate)
                    seen_ids.add(candidate.id)
                    progressed = True
                    if len(selected) >= max_items:
                        break
        if not progressed:
            break
        idx += 1

    return selected


def select_brief_items(
    items: list[StoredItem],
    max_items: int = BRIEF_MAX_ITEMS,
    max_per_source: int = BRIEF_MAX_PER_SOURCE,
    *,
    now: datetime | None = None,
    scoring_profile: str = DEFAULT_SCORING_PROFILE,
) -> list[StoredItem]:
    """Select up to 8 diverse, high-value items for the homepage brief without fabricating."""
    profile = normalize_scoring_profile(scoring_profile)
    if not items or max_items <= 0:
        return []

    if not any(_has_m3_ranking_signal(item) for item in items):
        return _select_round_robin_by_recency(items, max_items=max_items)

    ref_now = _ensure_utc(now or datetime.now(UTC))

    def _key(candidate: StoredItem) -> tuple[int, float, int, int, float, int]:
        return _rank_key(candidate, now=ref_now, scoring_profile=profile)

    ranked = sorted(items, key=_key)
    if len(ranked) <= max_items:
        return ranked

    # Pass 1: select in composite M3 priority order while enforcing per-source diversity cap.
    selected: list[StoredItem] = []
    selected_ids: set[int] = set()
    source_counts: dict[str, int] = {}
    per_source_cap = max(1, max_per_source)
    for item in ranked:
        if source_counts.get(item.source, 0) < per_source_cap:
            selected.append(item)
            selected_ids.add(item.id)
            source_counts[item.source] = source_counts.get(item.source, 0) + 1
            if len(selected) >= max_items:
                break

    # Pass 2: if few distinct sources exist, backfill remaining slots without fabricating.
    if len(selected) < max_items:
        for item in ranked:
            if item.id not in selected_ids:
                selected.append(item)
                selected_ids.add(item.id)
                if len(selected) >= max_items:
                    break
        selected.sort(key=_key)

    return selected


def _esc(value: str) -> str:
    return html.escape(value, quote=True)


def _badge_class(credibility: str) -> str:
    if credibility == CREDIBILITY_UNVERIFIED:
        return "badge badge-warn"
    return "badge badge-ok"


def _render_brief_card(item: StoredItem) -> str:
    pub_label = item.published_at[:10] if item.published_at else item.first_seen[:10]
    offer_badge = (
        f'    <span class="badge badge-offer">{_esc(item.offer_type)}</span>\n'
        if _has_offer_type(item)
        else ""
    )
    score_badge = (
        f'    <span class="badge badge-score">价值 {item.value_score}</span>\n'
        if _has_value_score(item)
        else ""
    )
    urgent_badge = (
        '    <span class="badge badge-urgent">24h 临期</span>\n' if item.expiring_24h else ""
    )
    card_cls = "brief-card is-expiring" if item.expiring_24h else "brief-card"
    sources = _item_sources(item)
    source_label = " + ".join(sources)
    merged_badge = (
        f'    <span class="badge badge-merged">{len(sources)} 源合并</span>\n'
        if len(sources) > 1
        else ""
    )
    source_class = "meta-source meta-source-merged" if len(sources) > 1 else "meta-source"
    offer_attr = item.offer_type if _has_offer_type(item) else ""

    extra_links_html = ""
    if len(sources) > 1 and item.source_urls:
        extra_links: list[str] = []
        seen_urls = {item.url}
        for src in sources:
            src_url = item.source_urls.get(src)
            if src_url and src_url not in seen_urls:
                seen_urls.add(src_url)
                extra_links.append(
                    f'<a class="alt-source-link" href="{_esc(src_url)}" target="_blank" '
                    f'rel="noopener noreferrer">{_esc(src)}</a>'
                )
        if extra_links:
            extra_links_html = (
                f'    <span class="alt-source-links">更多来源：{" · ".join(extra_links)}</span>\n'
            )

    return (
        f'<article class="{card_cls}" data-channel="{_esc(item.channel)}" '
        f'data-source="{_esc(",".join(sources))}" data-offer-type="{_esc(offer_attr)}" '
        f'data-expiring-24h="{str(item.expiring_24h).lower()}">\n'
        f'  <div class="card-meta">\n'
        f'    <span class="chip">{_esc(item.channel)}</span>\n'
        f"{offer_badge}"
        f"{score_badge}"
        f"{urgent_badge}"
        f'    <span class="{_badge_class(item.credibility)}">{_esc(item.credibility)}</span>\n'
        f"{merged_badge}"
        f'    <span class="{source_class}">{_esc(source_label)}</span>\n'
        f'    <time datetime="{_esc(item.published_at or item.first_seen)}">'
        f"{_esc(pub_label)}</time>\n"
        f"  </div>\n"
        f'  <h3><a href="{_esc(item.url)}" target="_blank" rel="noopener noreferrer">'
        f"{_esc(item.title)}</a></h3>\n"
        f'  <p class="card-summary">{_esc(item.summary)}</p>\n'
        f'  <div class="card-footer">\n'
        f'    <a class="source-link" href="{_esc(item.url)}" target="_blank" '
        f'rel="noopener noreferrer">查看原链接 &rarr;</a>\n'
        f"{extra_links_html}"
        f"  </div>\n"
        f"</article>"
    )


def _render_channel_item(item: StoredItem) -> str:
    pub_label = item.published_at[:10] if item.published_at else item.first_seen[:10]
    sources = _item_sources(item)
    source_label = " + ".join(sources)
    merged_suffix = f"（{len(sources)} 源合并）" if len(sources) > 1 else ""
    offer_attr = item.offer_type if _has_offer_type(item) else ""

    badges: list[str] = []
    if _has_offer_type(item):
        badges.append(f'      <span class="badge badge-offer">{_esc(item.offer_type)}</span>')
    if _has_value_score(item):
        badges.append(f'      <span class="badge badge-score">价值 {item.value_score}</span>')
    if item.expiring_24h:
        badges.append('      <span class="badge badge-urgent">24h 临期</span>')
    if len(sources) > 1:
        badges.append(f'      <span class="badge badge-merged">{len(sources)} 源合并</span>')
    badges.append(
        f'      <span class="{_badge_class(item.credibility)}">{_esc(item.credibility)}</span>'
    )
    badges_html = "\n".join(badges)

    return (
        f'<li class="channel-item" data-title="{_esc(item.title.lower())}" '
        f'data-summary="{_esc(item.summary.lower())}" '
        f'data-source="{_esc(",".join(sources).lower())}" '
        f'data-offer-type="{_esc(offer_attr)}" '
        f'data-expiring-24h="{str(item.expiring_24h).lower()}">\n'
        f'  <div class="item-row">\n'
        f'    <a class="item-title" href="{_esc(item.url)}" target="_blank" '
        f'rel="noopener noreferrer">{_esc(item.title)}</a>\n'
        f'    <div class="item-badges">\n'
        f"{badges_html}\n"
        f"    </div>\n"
        f"  </div>\n"
        f'  <p class="item-summary">{_esc(item.summary)}</p>\n'
        f'  <div class="item-meta">来源：{_esc(source_label)}{merged_suffix} · '
        f"日期：{_esc(pub_label)}</div>\n"
        f"</li>"
    )


def _build_css() -> str:
    return """\
:root {
  --bg: #f6f8fb;
  --surface: #ffffff;
  --surface-muted: #eef2f7;
  --text: #0f172a;
  --text-muted: #475569;
  --border: #dbe3ee;
  --accent: #1d4ed8;
  --accent-soft: #eff6ff;
  --ok-bg: #ecfdf5;
  --ok-text: #047857;
  --warn-bg: #fffbeb;
  --warn-text: #b45309;
  --err-bg: #fef2f2;
  --err-text: #b91c1c;
  --radius: 12px;
  --shadow: 0 1px 3px rgba(15, 23, 42, 0.06);
}

* {
  box-sizing: border-box;
}

body {
  margin: 0;
  font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", "PingFang SC", "Hiragino Sans GB",
    "Microsoft YaHei", sans-serif;
  background: var(--bg);
  color: var(--text);
  line-height: 1.6;
}

.container {
  max-width: 1120px;
  margin: 0 auto;
  padding: 24px 16px 56px;
}

.site-header {
  display: flex;
  flex-wrap: wrap;
  justify-content: space-between;
  align-items: flex-end;
  gap: 16px;
  padding-bottom: 20px;
  border-bottom: 1px solid var(--border);
  margin-bottom: 24px;
}

.site-header h1 {
  margin: 0;
  font-size: 1.75rem;
  letter-spacing: -0.02em;
}

.subtitle {
  margin: 6px 0 0;
  color: var(--text-muted);
  font-size: 0.95rem;
}

.run-health {
  display: flex;
  flex-wrap: wrap;
  gap: 10px;
  background: var(--surface);
  border: 1px solid var(--border);
  border-radius: var(--radius);
  padding: 12px 16px;
  margin-bottom: 24px;
  box-shadow: var(--shadow);
  font-size: 0.875rem;
}

.health-pill {
  background: var(--surface-muted);
  padding: 4px 10px;
  border-radius: 999px;
  color: var(--text);
}

.health-pill.alert {
  background: var(--err-bg);
  color: var(--err-text);
  font-weight: 600;
}

section {
  margin-bottom: 32px;
}

.section-head {
  display: flex;
  flex-wrap: wrap;
  justify-content: space-between;
  align-items: center;
  gap: 12px;
  margin-bottom: 14px;
}

.section-head h2 {
  margin: 0;
  font-size: 1.25rem;
}

.section-note {
  color: var(--text-muted);
  font-size: 0.875rem;
}

.brief-grid {
  display: grid;
  grid-template-columns: repeat(auto-fill, minmax(300px, 1fr));
  gap: 16px;
}

.brief-card {
  background: var(--surface);
  border: 1px solid var(--border);
  border-radius: var(--radius);
  padding: 16px;
  box-shadow: var(--shadow);
  display: flex;
  flex-direction: column;
  gap: 10px;
}

.card-meta {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  gap: 6px;
  font-size: 0.78rem;
  color: var(--text-muted);
}

.chip {
  background: var(--accent-soft);
  color: var(--accent);
  padding: 2px 8px;
  border-radius: 999px;
  font-weight: 600;
  white-space: nowrap;
  flex-shrink: 0;
}

.badge {
  padding: 2px 8px;
  border-radius: 999px;
  font-weight: 600;
  font-size: 0.75rem;
  white-space: nowrap;
  flex-shrink: 0;
}

.badge-ok {
  background: var(--ok-bg);
  color: var(--ok-text);
}

.badge-warn {
  background: var(--warn-bg);
  color: var(--warn-text);
}

.badge-offer {
  background: #f3e8ff;
  color: #6b21a8;
}

.badge-score {
  background: var(--surface-muted);
  color: var(--text);
}

.badge-urgent {
  background: var(--err-bg);
  color: var(--err-text);
}

.brief-card.is-expiring {
  border-color: #fca5a5;
}

.item-badges {
  display: flex;
  flex-wrap: wrap;
  justify-content: flex-start;
  gap: 4px;
}

.badge-merged {
  background: #ede9fe;
  color: #5b21b6;
}

.meta-source-merged {
  font-weight: 600;
  color: var(--text);
}
.brief-card h3 {
  margin: 0;
  font-size: 1rem;
  line-height: 1.45;
  word-break: break-word;
}

.brief-card h3 a,
.item-title {
  color: var(--text);
  text-decoration: none;
}

.brief-card h3 a:hover,
.item-title:hover {
  color: var(--accent);
  text-decoration: underline;
}

.card-summary,
.item-summary {
  margin: 0;
  color: var(--text-muted);
  font-size: 0.9rem;
  word-break: break-word;
}

.card-footer {
  margin-top: auto;
  padding-top: 6px;
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  justify-content: space-between;
  gap: 8px;
}

.alt-source-links {
  font-size: 0.78rem;
  color: var(--text-muted);
}

.alt-source-link {
  color: var(--accent);
  text-decoration: none;
}

.alt-source-link:hover {
  text-decoration: underline;
}

.source-link {
  font-size: 0.85rem;
  color: var(--accent);
  text-decoration: none;
  font-weight: 600;
}

.toolbar {
  display: flex;
  flex-wrap: wrap;
  gap: 8px;
  margin-bottom: 16px;
  align-items: center;
}

.filter-btn {
  border: 1px solid var(--border);
  background: var(--surface);
  color: var(--text);
  padding: 6px 12px;
  border-radius: 999px;
  cursor: pointer;
  font-size: 0.85rem;
}

.filter-btn.active {
  background: var(--accent);
  border-color: var(--accent);
  color: #ffffff;
}

.search-input {
  margin-left: auto;
  min-width: 220px;
  padding: 7px 12px;
  border: 1px solid var(--border);
  border-radius: 8px;
  font-size: 0.9rem;
}

.channel-grid {
  display: grid;
  grid-template-columns: repeat(auto-fit, minmax(320px, 1fr));
  gap: 16px;
}

.channel-card {
  background: var(--surface);
  border: 1px solid var(--border);
  border-radius: var(--radius);
  padding: 16px;
  box-shadow: var(--shadow);
}

.channel-card h3 {
  margin: 0 0 12px;
  font-size: 1.05rem;
  display: flex;
  justify-content: space-between;
  align-items: center;
}

.channel-count {
  font-size: 0.8rem;
  color: var(--text-muted);
  font-weight: 500;
}

.channel-list {
  list-style: none;
  padding: 0;
  margin: 0;
  display: flex;
  flex-direction: column;
  gap: 12px;
}

.channel-item {
  border-top: 1px solid var(--surface-muted);
  padding-top: 10px;
}

.channel-item:first-child {
  border-top: none;
  padding-top: 0;
}

.item-row {
  display: flex;
  flex-direction: column;
  align-items: flex-start;
  gap: 6px;
}

.item-title {
  font-weight: 600;
  font-size: 0.92rem;
  word-break: break-word;
}

.item-meta {
  font-size: 0.78rem;
  color: var(--text-muted);
  margin-top: 4px;
}

.empty-state {
  color: var(--text-muted);
  font-size: 0.875rem;
  margin: 0;
}

.uncovered-box {
  background: var(--surface);
  border: 1px dashed var(--border);
  border-radius: var(--radius);
  padding: 16px 20px;
}

.uncovered-list {
  margin: 8px 0 0;
  padding-left: 20px;
  color: var(--text-muted);
  font-size: 0.9rem;
}

.uncovered-list li {
  margin-bottom: 6px;
}

.site-footer {
  margin-top: 32px;
  padding-top: 16px;
  border-top: 1px solid var(--border);
  color: var(--text-muted);
  font-size: 0.82rem;
  display: flex;
  flex-wrap: wrap;
  justify-content: space-between;
  gap: 8px;
}

.hidden {
  display: none !important;
}
"""


def _build_js() -> str:
    return """\
(function () {
  const buttons = Array.from(document.querySelectorAll(".filter-btn"));
  const channelCards = Array.from(document.querySelectorAll(".channel-card"));
  const searchInput = document.getElementById("channel-search");
  let activeChannel = "ALL";

  function applyFilters() {
    const query = (searchInput ? searchInput.value : "").trim().toLowerCase();
    channelCards.forEach((card) => {
      const channel = card.getAttribute("data-channel") || "";
      const channelMatch = activeChannel === "ALL" || channel === activeChannel;
      if (!channelMatch) {
        card.classList.add("hidden");
        return;
      }
      card.classList.remove("hidden");

      const items = Array.from(card.querySelectorAll(".channel-item"));
      items.forEach((item) => {
        const title = item.getAttribute("data-title") || "";
        const summary = item.getAttribute("data-summary") || "";
        const textMatch = !query || title.includes(query) || summary.includes(query);
        item.classList.toggle("hidden", !textMatch);
      });
    });
  }

  buttons.forEach((btn) => {
    btn.addEventListener("click", () => {
      activeChannel = btn.getAttribute("data-filter") || "ALL";
      buttons.forEach((b) => b.classList.toggle("active", b === btn));
      applyFilters();
    });
  });

  if (searchInput) {
    searchInput.addEventListener("input", applyFilters);
  }
})();
"""


def generate_static_site(
    *,
    items: list[StoredItem],
    site_dir: Path,
    audit: RunAudit | None = None,
    generated_at: str | None = None,
    now: datetime | None = None,
    scoring_profile: str = DEFAULT_SCORING_PROFILE,
) -> Path:
    """Render framework-free HTML, CSS, JS, and JSON data files into site_dir."""
    profile = normalize_scoring_profile(scoring_profile)
    site_dir = Path(site_dir)
    site_dir.mkdir(parents=True, exist_ok=True)
    if now is not None:
        ref_now = _ensure_utc(now)
    elif generated_at is not None:
        ref_now = parse_iso_datetime(generated_at) or datetime.now(UTC)
    else:
        ref_now = datetime.now(UTC)
    ts = generated_at or ref_now.isoformat()

    brief_items = select_brief_items(
        items,
        max_items=BRIEF_MAX_ITEMS,
        now=ref_now,
        scoring_profile=profile,
    )
    by_channel: dict[str, list[StoredItem]] = {channel: [] for channel in CHANNELS}
    for item in sorted(
        items,
        key=lambda candidate: _rank_key(candidate, now=ref_now, scoring_profile=profile),
    ):
        by_channel.setdefault(item.channel, []).append(item)
    expiring_24h_count = sum(1 for item in items if item.expiring_24h)

    if brief_items:
        brief_html = "\n".join(_render_brief_card(item) for item in brief_items)
    else:
        brief_html = (
            '<p class="empty-state">当前暂无可展示的活跃情报条目（不编造占位内容）。'
            "请检查源站连通性或查看运行审计日志。</p>"
        )

    channel_buttons = ['<button class="filter-btn active" data-filter="ALL">全部频道</button>']
    for channel in CHANNELS:
        channel_buttons.append(
            f'<button class="filter-btn" data-filter="{_esc(channel)}">{_esc(channel)}</button>'
        )

    channel_sections: list[str] = []
    for channel in CHANNELS:
        channel_items = by_channel.get(channel, [])
        if channel_items:
            list_html = (
                '<ul class="channel-list">\n'
                + "\n".join(_render_channel_item(item) for item in channel_items)
                + "\n</ul>"
            )
        else:
            list_html = (
                '<p class="empty-state">本轮 M3 采集与分级后暂无该频道条目'
                "（更多定向源将在 M4 接入）。</p>"
            )
        channel_sections.append(
            f'<section class="channel-card" data-channel="{_esc(channel)}">\n'
            f"  <h3><span>{_esc(channel)}</span>"
            f'<span class="channel-count">{len(channel_items)} 条</span></h3>\n'
            f"  {list_html}\n"
            f"</section>"
        )

    uncovered_html = "\n".join(
        f"<li><strong>[{_esc(notice.milestone)}] {_esc(notice.name)}</strong>"
        f"：{ _esc(notice.reason) }</li>"
        for notice in UNCOVERED_SOURCES
    )

    if audit is not None:
        coverage_pct = f"{audit.source_coverage * 100:.0f}%"
        failed_names = _esc(", ".join(audit.failed_sources))
        failed_pill = (
            f'<span class="health-pill alert">失败源：{failed_names}</span>'
            if audit.failed_sources
            else '<span class="health-pill">失败源：无</span>'
        )
        health_html = (
            '<div class="run-health" aria-label="最近一次运行健康状态">\n'
            f'  <span class="health-pill">源覆盖率：{audit.succeeded_sources}/{audit.total_sources}'
            f" ({coverage_pct})</span>\n"
            f'  <span class="health-pill">Hits：{audit.hits}</span>\n'
            f'  <span class="health-pill">候选：{audit.candidates}</span>\n'
            f'  <span class="health-pill">新增：{audit.added}</span>\n'
            f'  <span class="health-pill">在库活跃：{audit.stored}</span>\n'
            f'  <span class="health-pill">去重：{audit.duplicates}</span>\n'
            f'  <span class="health-pill">过滤：{audit.filtered}</span>\n'
            f'  <span class="health-pill">屏蔽词：{audit.blockword_filtered}</span>\n'
            f'  <span class="health-pill">24h 临期：{audit.expiring_soon}</span>\n'
            f'  <span class="health-pill">分级：AI {audit.ai_graded} / '
            f"缓存 {audit.ai_cache_hits} / 规则 {audit.fallback_graded}</span>\n"
            f"  {failed_pill}\n"
            "</div>"
        )
    else:
        health_html = (
            '<div class="run-health" aria-label="站点状态">\n'
            f'  <span class="health-pill">在库活跃条目：{len(items)}</span>\n'
            f'  <span class="health-pill">24h 临期：{expiring_24h_count}</span>\n'
            '  <span class="health-pill">模式：离线静态渲染</span>\n'
            "</div>"
        )

    index_html = f"""<!doctype html>
<html lang="zh-CN">
<head>
  <meta charset="utf-8">
  <meta name="viewport" content="width=device-width, initial-scale=1">
  <title>羊毛情报中心 · DealIntel Center</title>
  <link rel="stylesheet" href="styles.css">
</head>
<body>
  <main class="container">
    <header class="site-header">
      <div>
        <h1>羊毛情报中心 · DealIntel Center</h1>
        <p class="subtitle">每日 08:30 CST 自动更新 · 真实来源直达 · 未核实诚实标注「待核实」</p>
      </div>
      <div class="section-note">最近生成：{_esc(ts)}</div>
    </header>

    {health_html}

    <section aria-labelledby="brief-heading">
      <div class="section-head">
        <h2 id="brief-heading">今日精选简报（{len(brief_items)} 条，目标 6–8 条）</h2>
        <span class="section-note">复合评分排序 · 价值分/临期/多源徽章 · 来源直达</span>
      </div>
      <div class="brief-grid">
        {brief_html}
      </div>
    </section>

    <section aria-labelledby="channels-heading">
      <div class="section-head">
        <h2 id="channels-heading">分区详情</h2>
        <span class="section-note">按频道筛选或输入关键词快速检索</span>
      </div>
      <div class="toolbar">
        {"".join(channel_buttons)}
        <input id="channel-search" class="search-input" type="search"
               placeholder="筛选标题或摘要关键词…">
      </div>
      <div class="channel-grid">
        {"".join(channel_sections)}
      </div>
    </section>

    <section class="uncovered-box" aria-labelledby="uncovered-heading">
      <h2 id="uncovered-heading">未覆盖源说明（诚实标注）</h2>
      <p class="section-note">
        当前为 M3 处理层阶段（在 M2 热榜层已默认接入的 GitHub Trending、RSS/Atom 与
        Hacker News / V2EX / 掘金 / 少数派 / 百度热搜 / 今日头条 / B站 7 个公开热榜平台基础上，
        新增跨源去重、屏蔽词初筛与 AI/规则价值分级），以下来源尚未默认覆盖，不伪造数据：
      </p>
      <ul class="uncovered-list">
        {uncovered_html}
      </ul>
    </section>

    <footer class="site-footer">
      <span>DealIntel Center · M3 静态情报站（纯 HTML/CSS/JS）</span>
      <span><a href="audit.json">运行审计 JSON</a> · <a href="data.json">条目数据 JSON</a></span>
    </footer>
  </main>
  <script src="app.js" defer></script>
</body>
</html>
"""

    index_path = site_dir / "index.html"
    index_path.write_text(index_html, encoding="utf-8")
    (site_dir / "styles.css").write_text(_build_css(), encoding="utf-8")
    (site_dir / "app.js").write_text(_build_js(), encoding="utf-8")
    (site_dir / ".nojekyll").write_text("", encoding="utf-8")

    data_payload: dict[str, Any] = {
        "generated_at": ts,
        "scoring_profile": profile,
        "brief_count": len(brief_items),
        "total_active": len(items),
        "expiring_24h_count": expiring_24h_count,
        "expiring_soon": expiring_24h_count,
        "brief": [
            {
                **item.to_dict(),
                "composite_score": compute_brief_composite_score(
                    item,
                    now=ref_now,
                    scoring_profile=profile,
                ),
            }
            for item in brief_items
        ],
        "items": [item.to_dict() for item in items],
        "uncovered_sources": [
            {"name": n.name, "milestone": n.milestone, "reason": n.reason}
            for n in UNCOVERED_SOURCES
        ],
    }
    (site_dir / "data.json").write_text(
        json.dumps(data_payload, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )

    audit_payload = (
        audit.to_dict() if audit is not None else {"generated_at": ts, "status": "render_only"}
    )
    (site_dir / "audit.json").write_text(
        json.dumps(audit_payload, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )

    return index_path
