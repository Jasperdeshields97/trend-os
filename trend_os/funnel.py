"""Tags trends by funnel stage with plain rules. Anything the rules cannot place stays untagged."""
from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Iterable, Sequence

from .baseline import Scored
from .records import Record, parse_time

TOP, MIDDLE, BOTTOM = "top", "middle", "bottom"
VAULT_STAGE = {TOP: "Get found", MIDDLE: "Build trust", BOTTOM: "Ask"}
BROAD_SOURCES = frozenset({"google_trends", "tiktok_discover_us", "apple_charts"})
BOTTOM_RE = re.compile(r"\b(best|worth it|worth buying|\bvs\.?\b|versus|review|should i (buy|get)|recommend(ation)?s?|alternative to)\b", re.I)
MIDDLE_RE = re.compile(r"\b(how (do|to|can|should)|why (do|does|is|am|are|can)|what (is|are|should)|tips?|guide|explained|beginner|mistakes?|help)\b", re.I)
FEEDERS = {
    TOP: ("google_trends", "tiktok_discover_us", "apple_charts", "tiktok_creators", "youtube_shorts", "x_syndication",
          "instagram_audio", "substack_archive", "linkedin_pages", "threads_tags", "browser_threads",
          "instagram_embed"),
    MIDDLE: ("reddit_rss", "youtube_search"),
    BOTTOM: ("reddit_rss", "youtube_search"),
}
OUTLIER_RATIO = 3.0
TAG_GROWTH = 0.10
TAG_MIN_SPAN_HOURS = 12


@dataclass(frozen=True)
class Trend:
    stage: str
    text: str
    url: str
    seen_on: str
    source: str
    reason: str
    niche: bool


def stage_for(record: Record) -> tuple[str, str] | None:
    """Return (stage, reason) or None when no rule fits."""
    if record.source in BROAD_SOURCES:
        return TOP, f"on the {record.source} list"
    if record.source not in ("reddit_rss", "youtube_search"):
        return None
    if BOTTOM_RE.search(record.text):
        return BOTTOM, "buying language"
    if MIDDLE_RE.search(record.text):
        return MIDDLE, "learning language"
    return None


def is_niche(text: str, terms: Sequence[str]) -> bool:
    lowered = text.lower()
    return any(term.lower() in lowered for term in terms)


def tag_records(records: Iterable[Record], terms: Sequence[str]) -> list[Trend]:
    """One trend per link, kept at its newest sighting."""
    newest: dict[str, Trend] = {}
    for record in sorted(records, key=lambda r: r.observed_at):
        placed = stage_for(record)
        if placed:
            niche = record.source in ("reddit_rss", "youtube_search") or is_niche(record.text, terms)
            newest[record.url] = Trend(placed[0], record.text, record.url, record.observed_at[:10], record.source, placed[1], niche)
    return list(newest.values())


def rising_tags(records: Iterable[Record], seen_on: str) -> list[Trend]:
    """Threads tags whose recent-thread count grew by more than the display can round away."""
    series: dict[str, list[Record]] = {}
    for record in records:
        if record.source == "threads_tags" and "recent_threads" in record.metrics:
            series.setdefault(record.item_id, []).append(record)
    out = []
    for rows in series.values():
        rows.sort(key=lambda r: r.observed_at)
        first, last = rows[0], rows[-1]
        hours = (parse_time(last.observed_at) - parse_time(first.observed_at)).total_seconds() / 3600
        before = first.metrics["recent_threads"]
        if last.observed_at[:10] == seen_on and hours >= TAG_MIN_SPAN_HOURS and before > 0:
            growth = last.metrics["recent_threads"] / before - 1
            if growth > TAG_GROWTH:
                out.append(Trend(TOP, last.text, last.url, seen_on, "threads_tags", f"recent threads up {growth:.0%}", True))
    return out


def outlier_trends(scored: Iterable[Scored], seen_on: str) -> list[Trend]:
    """Posts far above their creator's norm and seen today are top-of-funnel signals. Watchlist creators are in the niche."""
    return [Trend(TOP, s.text, s.url, seen_on, f"{s.platform}_baseline", f"{s.ratio:.1f}x its creator's median", True)
            for s in scored if s.ratio >= OUTLIER_RATIO and s.mature and s.last_seen[:10] == seen_on]
