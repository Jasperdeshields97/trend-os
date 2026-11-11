"""Template candidates: hook shapes and sounds that pass every gate."""
from __future__ import annotations

import datetime as dt
import re
from dataclasses import dataclass
from typing import Iterable

from .baseline import Scored
from .records import Record, parse_time

RATIO_GATE = 3.0
MIN_CREATORS = 2
HOOK_WORDS = 5
GROWTH_WINDOW_DAYS = 7
MIN_GROWTH_SPAN_DAYS = 0.5
GENERIC_SOUND = "original sound"


@dataclass(frozen=True)
class Candidate:
    kind: str
    shape: str
    creators: tuple[str, ...]
    best_ratio: float
    urls: tuple[str, ...]
    examples: tuple[str, ...]
    first_seen: str


@dataclass(frozen=True)
class SoundGrowth:
    item_id: str
    label: str
    url: str
    uses: float
    per_day: float


def hook_shape(text: str) -> str:
    """Reduce a title to its opening shape: numbers become #, punctuation and hashtags go."""
    cleaned = re.sub(r"#\w+", " ", text.lower())
    cleaned = re.sub(r"\d+", "#", cleaned)
    cleaned = re.sub(r"[^\w#' ]+", " ", cleaned)
    return " ".join(cleaned.split()[:HOOK_WORDS])


def identity(creator: str) -> str:
    """One person across platforms: case and a leading @ do not make a second creator."""
    return creator.lower().lstrip("@")


def _build(kind: str, key: str, posts: list[Scored]) -> Candidate:
    ranked = sorted(posts, key=lambda s: s.ratio, reverse=True)
    return Candidate(kind, key, tuple(sorted({identity(s.creator) for s in posts})), ranked[0].ratio,
                     tuple(s.url for s in ranked[:5]), tuple(s.text[:200] for s in ranked[:3]),
                     min(s.first_seen for s in posts))


def candidates(scored: Iterable[Scored]) -> list[Candidate]:
    """Group passing posts by hook shape and by sound. A shape needs at least two separate creators."""
    passing = [s for s in scored if s.ratio >= RATIO_GATE and s.mature]
    groups: dict[tuple[str, str], list[Scored]] = {}
    for post in passing:
        shape = hook_shape(post.text)
        if len(shape.split()) >= 3:
            groups.setdefault(("hook", shape), []).append(post)
        if post.sound and post.sound.lower() != GENERIC_SOUND:
            groups.setdefault(("sound", post.sound), []).append(post)
    found = [_build(kind, key, posts) for (kind, key), posts in groups.items()
             if len({identity(p.creator) for p in posts}) >= MIN_CREATORS]
    return sorted(found, key=lambda c: c.best_ratio, reverse=True)


def rounding_step(uses: float) -> float:
    """Instagram shows counts like 152K or 1.2M. A change of one step may be rounding, not growth."""
    return 100_000 if uses >= 1_000_000 else 1_000 if uses >= 10_000 else 100 if uses >= 1_000 else 0


def sound_growth(records: Iterable[Record]) -> list[SoundGrowth]:
    """Uses per day over the last week, for sounds with two counts at least 12 hours apart."""
    series: dict[str, list[Record]] = {}
    for record in records:
        if record.source == "instagram_audio" and "uses" in record.metrics:
            series.setdefault(record.item_id, []).append(record)
    out = []
    for item_id, rows in series.items():
        rows.sort(key=lambda r: r.observed_at)
        last = rows[-1]
        cutoff = parse_time(last.observed_at) - dt.timedelta(days=GROWTH_WINDOW_DAYS)
        first = next(r for r in rows if parse_time(r.observed_at) >= cutoff)
        days = (parse_time(last.observed_at) - parse_time(first.observed_at)).total_seconds() / 86400
        if days >= MIN_GROWTH_SPAN_DAYS and last.metrics["uses"] - first.metrics["uses"] > rounding_step(last.metrics["uses"]):
            out.append(SoundGrowth(item_id, last.text, last.url, last.metrics["uses"],
                                   (last.metrics["uses"] - first.metrics["uses"]) / days))
    return sorted(out, key=lambda s: s.per_day / max(s.uses, 1), reverse=True)


def rising(growth: list[SoundGrowth]) -> list[SoundGrowth]:
    """The top quarter by relative growth, and only sounds that actually grew."""
    positive = [g for g in growth if g.per_day > 0]
    return positive[: max(1, len(growth) // 4)] if positive else []
