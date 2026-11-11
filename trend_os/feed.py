"""The outlier feed: every scored post, filtered and ranked by how far it beat its creator's norm."""
from __future__ import annotations

import datetime as dt
import json
import math
import re
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Callable, Sequence

from . import watchlist
from .baseline import Scored, score_posts
from .records import parse_time
from .store import Store

ANALYSIS_DAYS = 40
MAX_LIMIT = 100
STALE_RUN_DAYS = 2
TIERS = {"1k-20k": (1_000, 20_000), "20k-100k": (20_000, 100_000), "100k-1m": (100_000, 1_000_000),
         "1m-8m": (1_000_000, 8_000_000), "8m+": (8_000_000, float("inf"))}
SORTS = ("outlier", "value", "recent")
PLATFORM_SOURCE = {"tiktok": "tiktok_creators", "youtube": "youtube_shorts", "x": "x_syndication", "substack": "substack_archive",
                   "linkedin": "linkedin_pages", "threads": "browser_threads", "instagram": "browser_instagram"}
DAY_S = 86400


class QueryError(ValueError):
    """The filter is invalid. The message says why."""


@dataclass(frozen=True)
class Query:
    text: str = ""
    platforms: tuple[str, ...] = ()
    min_ratio: float = 0.0
    tier: str = ""
    lens: str = ""
    list_name: str = ""
    creator: str = ""
    since_days: float = 0.0
    sort: str = "outlier"
    limit: int = 20
    mature_only: bool = False


def _age_days(post: Scored, now: float) -> float | None:
    return None if post.posted_ts is None else (now - post.posted_ts) / DAY_S


def _surge(post: Scored, now: float) -> bool:
    return post.ratio >= 5


def _underdog(post: Scored, now: float) -> bool:
    """Unknown audience never counts as small."""
    return post.ratio >= 3 and post.followers is not None and post.followers < 100_000


def _fast_start(post: Scored, now: float) -> bool:
    """Young and already past the median of older posts. No projection: the raw count has to do it."""
    age = _age_days(post, now)
    return age is not None and age <= 3 and post.ratio >= 3


def _long_runner(post: Scored, now: float) -> bool:
    age = _age_days(post, now)
    return age is not None and age >= 180 and post.ratio >= 5


LENSES: dict[str, Callable[[Scored, float], bool]] = {"surge": _surge, "underdog": _underdog, "fast_start": _fast_start,
                                                      "long_runner": _long_runner}


def text_matches(query: str, text: str) -> bool:
    """A quoted phrase must appear whole. Otherwise every word must appear."""
    lowered = text.lower()
    query = query.strip().lower()
    if len(query) >= 2 and query[0] == query[-1] == '"':
        phrase = query[1:-1]
        start = r"(?<!\w)" if phrase[:1].isalnum() else ""
        end = r"(?!\w)" if phrase[-1:].isalnum() else ""
        return re.search(start + re.escape(phrase) + end, lowered) is not None
    return all(re.search(r"(?<!\w)" + re.escape(word), lowered) for word in query.split())


def _validate(query: Query) -> None:
    if query.tier and query.tier not in TIERS:
        raise QueryError(f"tier must be one of {', '.join(TIERS)}")
    if query.lens and query.lens not in LENSES:
        raise QueryError(f"lens must be one of {', '.join(LENSES)}")
    if query.sort not in SORTS:
        raise QueryError(f"sort must be one of {', '.join(SORTS)}")
    unknown = set(query.platforms) - set(PLATFORM_SOURCE)
    if unknown:
        raise QueryError(f"unknown platform: {', '.join(sorted(unknown))}")
    if not 1 <= query.limit <= MAX_LIMIT:
        raise QueryError(f"limit must be 1 to {MAX_LIMIT}")
    if not (math.isfinite(query.min_ratio) and math.isfinite(query.since_days)) or query.min_ratio < 0 or query.since_days < 0:
        raise QueryError("min_ratio and since_days must be finite and not negative")


def _within(post: Scored, query: Query, now: float) -> bool:
    if not query.since_days:
        return True
    return now - _posted_or_seen(post) <= query.since_days * DAY_S


def _posted_or_seen(post: Scored) -> float:
    """Sources with no post date fall back to when the engine first saw the post."""
    return post.posted_ts if post.posted_ts is not None else parse_time(post.first_seen or post.last_seen).timestamp()


def _keep(post: Scored, query: Query, now: float, listed: set[tuple[str, str]] | None) -> bool:
    if query.platforms and post.platform not in query.platforms:
        return False
    if post.ratio < query.min_ratio or (query.mature_only and not post.mature):
        return False
    if query.creator and watchlist.normalise(query.creator).lower() != post.creator.lower():
        return False
    if listed is not None and (post.platform, post.creator.lower()) not in listed:
        return False
    if query.tier:
        low, high = TIERS[query.tier]
        if post.followers is None or not low <= post.followers < high:
            return False
    if query.lens and not LENSES[query.lens](post, now):
        return False
    return _within(post, query, now) and (not query.text or text_matches(query.text, post.text))


def _sort_key(sort: str) -> Callable[[Scored], float]:
    if sort == "value":
        return lambda p: p.value
    if sort == "recent":
        return _posted_or_seen
    return lambda p: p.ratio


def filter_posts(posts: Sequence[Scored], query: Query, now: float, listed: set[tuple[str, str]] | None = None) -> list[Scored]:
    """Apply the query. Raises QueryError on a bad filter."""
    _validate(query)
    kept = [p for p in posts if _keep(p, query, now, listed)]
    return sorted(kept, key=_sort_key(query.sort), reverse=True)[: query.limit]


def latest_report(root: Path) -> dict | None:
    paths = sorted((root / "runs").glob("*.json"))
    report = json.loads(paths[-1].read_text(encoding="utf-8")) if paths else None
    return None if report is None else {**report, "sources": [*report["sources"], *_browse_rows(root, report)]}


def _browse_rows(root: Path, report: dict) -> list[dict]:
    """The separate Instagram run, marked stale if old, and marked NOT RUN if creators are watched but it never ran."""
    try:
        browse = json.loads((root / "state" / "browse_report.json").read_text(encoding="utf-8"))
        rows, observed = browse["sources"], browse.get("observed_at", "")
    except (OSError, ValueError, KeyError, TypeError):
        return [{"name": PLATFORM_SOURCE["instagram"], "state": "NOT RUN"}] if _watches_instagram(root) else []
    if not observed:
        return rows
    age = (parse_time(report["observed_at"]).timestamp() - parse_time(observed).timestamp()) / DAY_S
    return [{**row, "state": "STALE"} for row in rows] if age > STALE_RUN_DAYS else rows


def _watches_instagram(root: Path) -> bool:
    try:
        return any(isinstance(m, dict) and m.get("platform") == "instagram" for rows in watchlist.load(root).values() for m in rows)
    except watchlist.WatchError:
        return False


def coverage(report: dict | None, platforms: Sequence[str], now: float) -> tuple[bool, str]:
    """Return (complete, sentence). Only a complete read may be described as finding nothing."""
    if report is None:
        return False, "No run report exists, so coverage is unknown."
    age = (now - parse_time(report["observed_at"]).timestamp()) / DAY_S
    states = {s["name"]: s["state"] for s in report["sources"]}
    wanted = list(platforms) or [p for p, source in PLATFORM_SOURCE.items() if source in states]
    failed = [f"{p} ({states.get(PLATFORM_SOURCE[p], 'NOT RUN')})" for p in wanted if states.get(PLATFORM_SOURCE[p]) != "OK"]
    stale = age > STALE_RUN_DAYS
    parts = [f"Last run {report['observed_at'][:10]}."]
    if stale:
        parts.append(f"That is {age:.0f} days old, so this data is stale.")
    if failed:
        parts.append(f"Not read: {', '.join(failed)}.")
    return not failed and not stale, " ".join(parts)


def search(root: Path, query: Query, now: float | None = None) -> dict:
    """Run a query against stored data and say how complete the answer is."""
    _validate(query)
    when = now if now is not None else dt.datetime.now(dt.timezone.utc).timestamp()
    report = latest_report(root)
    listed = watchlist.members(root, query.list_name) if query.list_name else None
    records = Store(root).read(dt.datetime.fromtimestamp(when, dt.timezone.utc), ANALYSIS_DAYS)
    scored = score_posts(records)
    posts = filter_posts(scored, query, when, listed)
    complete, note = coverage(report, query.platforms, when)
    gaps = creator_gaps(report, query, listed, scored) + undetermined(scored, query, when, listed)
    if posts:
        status = "matches" if complete and not gaps else "partial"
    else:
        status = "no_match" if complete and not gaps else "unknown"
    return {"status": status, "coverage": " ".join([note, *gaps]), "posts": [as_row(p) for p in posts]}


def _failed_handles(report: dict | None) -> set[str]:
    rows = report["sources"] if report else []
    return {t.rsplit(": ", 1)[0].lower() for s in rows for t in s.get("failed_targets", [])}


def creator_gaps(report: dict | None, query: Query, listed: set[tuple[str, str]] | None, scored: Sequence[Scored]) -> list[str]:
    """Name the asked-for creators who were not read or have too few posts to score."""
    have = {(p.platform, p.creator.lower()) for p in scored}
    failed = _failed_handles(report)
    names: list[str] = []
    if listed is not None:
        names = [f"{handle} on {platform}" for platform, handle in sorted(listed) if (platform, handle) not in have or handle in failed]
    if query.creator:
        wanted = watchlist.normalise(query.creator).lower()
        if wanted in failed or not any(handle == wanted for _, handle in have):
            names.append(wanted)
    return [f"Not read or not yet scored: {', '.join(names)}."] if names else []


def undetermined(scored: Sequence[Scored], query: Query, now: float, listed: set[tuple[str, str]] | None) -> list[str]:
    """Count posts a filter could not test because the audience size or post date is missing."""
    needs_audience = bool(query.tier) or query.lens == "underdog"
    needs_date = query.lens in ("fast_start", "long_runner")
    if not needs_audience and not needs_date:
        return []
    loose = replace(query, tier="", lens="")
    blind = [p for p in scored if _keep(p, loose, now, listed)
             and ((needs_audience and p.followers is None) or (needs_date and p.posted_ts is None))]
    missing = "audience size" if needs_audience else "post date"
    return [f"{len(blind)} posts have no {missing}, so this filter could not test them."] if blind else []


def threads_counts(root: Path) -> dict:
    """Newest Threads tag and profile counts, with coverage."""
    when = dt.datetime.now(dt.timezone.utc)
    report = latest_report(root)
    states = {s["name"]: s["state"] for s in report["sources"]} if report else {}
    latest: dict[str, dict] = {}
    for r in sorted(Store(root).read(when, ANALYSIS_DAYS), key=lambda r: r.observed_at):
        if r.source in ("threads_tags", "threads_profiles"):
            latest[r.key] = {"kind": r.kind, "url": r.url, "scraped_text": r.text, "metrics": r.metrics, "seen": r.observed_at[:10]}
    return {"tags_state": states.get("threads_tags", "NOT RUN"), "profiles_state": states.get("threads_profiles", "NOT RUN"), "items": list(latest.values())}


def as_row(post: Scored) -> dict:
    return {"platform": post.platform, "creator": post.creator, "url": post.url, "scraped_text": post.text[:300], "metric": post.metric,
            "value": post.value, "creator_median": post.median, "ratio": round(post.ratio, 1), "baseline_posts": post.baseline_n,
            "mature": post.mature, "followers": post.followers, "sound": post.sound, "first_seen": post.first_seen}
