"""Scores a post against its own creator's norm, never raw views."""
from __future__ import annotations

import datetime as dt
import statistics
from dataclasses import dataclass
from typing import Iterable

from .records import Record, parse_time

WINDOW = 30
MIN_BASELINE = 12
# Public pages show few posts (LinkedIn about 10, Threads about 5, Instagram 12), so 12 others could never be reached there.
MIN_BASELINE_BY_PLATFORM = {"linkedin": 6, "threads": 4, "instagram": 5}
MIN_SPAN_HOURS = 12
MIN_BASELINE_AGE_S = 72 * 3600
SCORE_METRICS = ("views", "likes")


@dataclass(frozen=True)
class Scored:
    platform: str
    creator: str
    item_id: str
    url: str
    text: str
    metric: str
    value: float
    median: float
    ratio: float
    baseline_n: int
    mature: bool
    sound: str
    first_seen: str
    last_seen: str = ""
    followers: float | None = None
    posted_ts: float | None = None


def group_snapshots(records: Iterable[Record]) -> dict[str, list[Record]]:
    """All observations of each post, oldest first."""
    groups: dict[str, list[Record]] = {}
    for record in records:
        if record.kind == "post" and record.creator and any(m in record.metrics for m in SCORE_METRICS):
            groups.setdefault(record.key, []).append(record)
    return {key: sorted(rows, key=lambda r: r.observed_at) for key, rows in groups.items()}


def _metric(record: Record) -> str | None:
    return next((m for m in SCORE_METRICS if m in record.metrics), None)


def _old_enough(record: Record, observed: float) -> bool:
    """A post a few hours old would drag the median down. Sources with no post date (YouTube Shorts) cannot be filtered."""
    posted = record.metrics.get("posted_ts")
    return posted is None or observed - posted >= MIN_BASELINE_AGE_S


def _is_mature(rows: list[Record]) -> bool:
    span = parse_time(rows[-1].observed_at) - parse_time(rows[0].observed_at)
    return span >= dt.timedelta(hours=MIN_SPAN_HOURS)


def score_posts(records: Iterable[Record]) -> list[Scored]:
    """Score every post whose creator has enough other posts to form a baseline. Highest ratio first."""
    by_creator: dict[tuple[str, str], list[list[Record]]] = {}
    for rows in group_snapshots(records).values():
        by_creator.setdefault((rows[-1].platform, rows[-1].creator), []).append(rows)
    scored: list[Scored] = []
    for posts in by_creator.values():
        ordered = sorted(posts, key=lambda rows: (rows[0].first_seen, -rows[-1].metrics.get("position", 0)), reverse=True)
        for index, rows in enumerate(ordered):
            scored.extend(_score_one(rows, ordered[:index] + ordered[index + 1:]))
    return sorted(scored, key=lambda s: s.ratio, reverse=True)


def _score_one(rows: list[Record], others: list[list[Record]]) -> list[Scored]:
    latest = rows[-1]
    metric = _metric(latest)
    if metric is None:
        return []
    observed = parse_time(latest.observed_at).timestamp()
    usable = [o[-1] for o in others if metric in o[-1].metrics and _old_enough(o[-1], observed)]
    values = [r.metrics[metric] for r in usable[:WINDOW]]
    if len(values) < MIN_BASELINE_BY_PLATFORM.get(latest.platform, MIN_BASELINE):
        return []
    median = statistics.median(values)
    if median <= 0:
        return []
    value = latest.metrics[metric]
    return [Scored(latest.platform, latest.creator, latest.item_id, latest.url, latest.text, metric, value, median,
                   value / median, len(values), _is_mature(rows), latest.attrs.get("sound", ""), latest.first_seen,
                   latest.observed_at, latest.metrics.get("followers"), latest.metrics.get("posted_ts"))]
