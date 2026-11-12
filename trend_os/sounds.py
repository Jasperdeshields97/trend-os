"""The ranked sound list: what is popular on public charts, which way it is moving, and what the collected reels use.

A chart position says a song is popular. The niche count says the reels Trend OS already collects use it. The list
shows both, so a sound can be picked from measured numbers and not by ear.
"""
from __future__ import annotations

import datetime as dt
import json
import math
import re
from pathlib import Path
from typing import Any, Iterable, Sequence

from . import sound_measure, watchlist
from .baseline import score_posts
from .records import Record, parse_time
from .sources.base import Context
from .sources.charts import ShazamCharts, SpotifyDaily, norm, sound_key
from .states import SourceError, State
from .store import Store

HISTORY_DAYS = 30
WEEK_MOVE = 0.05  # a 7-day stream change of 5 % or more is a direction
RANK_MOVE = 3  # places moved since the chart's previous day
SAVED_PER_LIST = 50
# Early signals weigh more: Shazam's discovery chart and TikTok's own list move before the big charts do.
WEIGHTS = {"shazam discovery": 1.5, "tiktok": 1.5, "shazam top-200": 1.0, "spotify": 1.0, "apple": 1.0}
SOURCE_CHART = {"sounds_spotify": "spotify", "apple_charts": "apple", "tiktok_discover_us": "tiktok", "tiktok_discover": "tiktok"}
ORIGINAL_RE = re.compile(r"\b(original (sound|audio)|sonido original|son original|originalton|suara asli|som original)\b", re.I)
RANGE_FLOOR_DB = 6.0


def _chart_of(record: Record) -> str | None:
    if record.kind != "sound":
        return None
    if record.source == "sounds_shazam":
        return f"shazam {record.attrs.get('chart', '').split('/')[0]}"
    return SOURCE_CHART.get(record.source)


def _names(record: Record) -> tuple[str, str]:
    """Artist and title. Chart sources store both; older sources store 'Title - Artist' in the text."""
    if record.attrs.get("title"):
        return record.attrs.get("artist", ""), record.attrs["title"]
    title, _, artist = record.text.rpartition(" - ")
    return (artist, title) if title else ("", record.text)


def _by_chart(records: Iterable[Record]) -> dict[str, dict[str, dict[str, Record]]]:
    """chart -> day -> sound key -> the record."""
    charts: dict[str, dict[str, dict[str, Record]]] = {}
    for record in records:
        chart = _chart_of(record)
        if chart in WEIGHTS and "position" in record.metrics:
            artist, title = _names(record)
            charts.setdefault(chart, {}).setdefault(record.observed_at[:10], {})[sound_key(artist, title)] = record
    return charts


def _direction(chart: str, key: str, days: dict[str, dict[str, Record]]) -> str:
    ordered = sorted(days)
    record = days[ordered[-1]][key]
    week, change = record.metrics.get("week_streams"), record.metrics.get("week_change")
    if week is not None and change is not None and week - change > 0:
        moved = change / (week - change)
        return "rising" if moved >= WEEK_MOVE else "falling" if moved <= -WEEK_MOVE else "steady"
    if record.attrs.get("entry") == "new":
        return "rising"
    if len(ordered) < 2:
        return "unknown"
    before = days[ordered[-2]].get(key)
    if before is None:
        return "rising"
    moved = before.metrics["position"] - record.metrics["position"]
    return "rising" if moved >= RANK_MOVE else "falling" if moved <= -RANK_MOVE else "steady"


def _overall(directions: Sequence[str]) -> str:
    known = [d for d in directions if d != "unknown"]
    if not known:
        return "unknown"
    if "rising" in known and "falling" not in known:
        return "rising"
    if "falling" in known and "rising" not in known:
        return "falling"
    return "steady"


def _niche_posts(records: Iterable[Record], niche: Sequence[str] | None) -> list[Record]:
    """The latest reading of each collected post that names a sound, kept when it matches the niche words."""
    latest: dict[str, Record] = {}
    for record in records:
        if record.kind == "post" and record.attrs.get("sound") and record.observed_at >= latest.get(record.key, record).observed_at:
            latest[record.key] = record
    if niche is None:
        return list(latest.values())
    words = re.compile(r"(?<!\w)(" + "|".join(re.escape(w) for w in niche) + r")(?!\w)", re.I) if niche else None
    return [r for r in latest.values() if words and words.search(f"{r.text} {r.creator}")]


def _is_original(post: Record) -> bool:
    return post.attrs.get("sound_original") == "1" or bool(ORIGINAL_RE.search(post.attrs["sound"]))


def _match(post: Record, by_title: dict[str, list[str]]) -> str:
    """The chart key this post's sound belongs to, or a key of its own when no chart lists it."""
    title, artist = post.attrs["sound"], post.attrs.get("sound_artist", "")
    own = sound_key(artist, title)
    same_title = by_title.get(norm(title), [])
    if own in same_title or not same_title:
        return own
    return same_title[0] if not artist and len(same_title) == 1 else own


def build(records: Iterable[Record], *, niche: Sequence[str] | None) -> dict[str, Any]:
    """The ranked list. With niche words, sounds the niche's reels use come first."""
    records = list(records)
    charts = _by_chart(records)
    sounds: dict[str, dict[str, Any]] = {}
    for chart, days in charts.items():
        latest = days[max(days)]
        size = max(r.metrics["position"] for r in latest.values())
        for key, record in latest.items():
            artist, title = _names(record)
            entry = sounds.setdefault(key, {"key": key, "title": title, "artist": artist, "link": record.url, "positions": {}, "score": 0.0,
                                            "popularity": None, "popularity_unit": "", "directions": [], "niche_used": 0})
            entry["positions"][chart] = int(record.metrics["position"])
            entry["score"] += WEIGHTS[chart] * (1 - (record.metrics["position"] - 1) / max(size, 1))
            entry["directions"].append(_direction(chart, key, days))
            if "streams" in record.metrics:
                entry["popularity"], entry["popularity_unit"] = int(record.metrics["streams"]), "Spotify US streams a day"
    by_title: dict[str, list[str]] = {}
    for key in sounds:
        by_title.setdefault(key.split("|")[0], []).append(key)
    posts = _niche_posts(records, niche)
    ratios = {(s.platform, s.item_id): s for s in score_posts(records)}
    for post in posts:
        if _is_original(post):
            continue
        key = _match(post, by_title)
        entry = sounds.setdefault(key, {"key": key, "title": post.attrs["sound"], "artist": post.attrs.get("sound_artist", ""), "link": post.url,
                                        "positions": {}, "score": 0.0, "popularity": None, "popularity_unit": "", "directions": [], "niche_used": 0})
        entry["niche_used"] += 1
        scored = ratios.get((post.platform, post.item_id))
        # A post counts once, or as many times as it beat its creator's usual number. An outlier's sound is the one to take.
        entry["niche_heat"] = entry.get("niche_heat", 0.0) + max(1.0, scored.ratio if scored else 1.0)
        if scored and scored.ratio > (entry.get("best_ratio") or 0.0):
            entry.update(best_ratio=round(scored.ratio, 1), best_views=int(scored.value), best_metric=scored.metric, best_url=post.url)
    listed = [{"niche_heat": 0.0, "best_ratio": None, "best_views": None, "best_metric": "", "best_url": "",
               **{k: v for k, v in s.items() if k != "directions"}, "score": round(s["score"], 3), "direction": _overall(s["directions"]),
               "platforms": sorted(s["positions"])} for s in sounds.values()]
    for sound in listed:
        sound["niche_heat"] = round(sound["niche_heat"], 2)
    listed.sort(key=lambda s: ((-s["niche_heat"] if niche is not None else 0), -s["score"], s["title"].lower()))
    days = [day for chart in charts.values() for day in chart] + [p.observed_at[:10] for p in posts]
    return {"day": max(days) if days else "", "niche": list(niche) if niche is not None else None, "niche_posts": len(posts), "sounds": listed}


def _measure_text(numbers: dict[str, Any] | None) -> str:
    if not numbers:
        return "not measured"
    if "none" in numbers:
        return f"no preview ({numbers['none']})"
    flag = " UNDER 6 dB, the edit refuses it" if numbers["range_db"] < RANGE_FLOOR_DB else ""
    tempo = f"{numbers['tempo_bpm']:.0f} BPM" if numbers.get("tempo_bpm") else "no tempo"
    step = f"step +{numbers['step_db']} dB at {numbers['step_time_s']} s" if numbers.get("step_up") else "no step"
    return (f"{_measured_track(numbers)}range {numbers['range_db']} dB{flag}; level {numbers['mean_level_db']} dB; centroid {numbers['centroid_hz']:.0f} Hz; "
            f"under 150 Hz {numbers['low_share'] * 100:.0f} %; {numbers['onsets_per_s']} onsets/s; {tempo}; {step}")


def _measured_track(numbers: dict[str, Any]) -> str:
    """Which Apple track the numbers describe, with a warning when only the title was matched."""
    name = numbers.get("preview_of")
    if not isinstance(name, str) or not name:
        return ""
    name = " ".join("".join(ch if ch.isprintable() else " " for ch in name).split())  # the state file is read as data
    if numbers.get("matched_on") != "title":
        return f"measured: {name}; "
    count = numbers.get("same_title")
    others = count - 1 if isinstance(count, int) and not isinstance(count, bool) else 0
    doubt = f", {others} other song{'s' if others != 1 else ''} with this title in the search" if others > 0 else ""
    return f"measured: {name} (TITLE-ONLY MATCH, may be a different song{doubt}); "


def render(listing: dict[str, Any], measures: dict[str, dict[str, Any]], top: int) -> str:
    """Plain text, one sound per block, with the numbers behind its place."""
    scope = f"niche words: {', '.join(listing['niche'])}" if listing["niche"] is not None else "all collected posts"
    lines = [f"Sounds, {listing['day'] or 'no data'} ({scope}; {listing['niche_posts']} collected posts name a sound)"]
    if not listing["sounds"]:
        lines.append("No chart was read and no collected post names a sound, so there is nothing to rank.")
    for place, sound in enumerate(listing["sounds"][:top], start=1):
        where = ", ".join(f"{chart} {position}" for chart, position in sorted(sound["positions"].items())) or "on no chart, niche only"
        popularity = f"; {sound['popularity']:,} {sound['popularity_unit']}" if sound["popularity"] is not None else ""
        best = (f"; best use {sound['best_ratio']}x its creator's usual, {sound['best_views']:,} {sound['best_metric']}"
                if sound.get("best_ratio") else "")
        lines += [f"{place}. {sound['title']} - {sound['artist'] or 'unknown artist'}",
                  f"   {where}{popularity}; {sound['direction']}; used by {sound['niche_used']} of {listing['niche_posts']}{best}",
                  f"   {_measure_text(measures.get(sound['key']))}", f"   {sound['link']}"]
    return "\n".join(lines)


def listing_for(root: Path, niches: dict[str, tuple[str, ...]], niche: str, now: dt.datetime) -> dict[str, Any]:
    """Build from stored records. An unknown niche name is an error, not an empty list."""
    if niche and niche not in niches:
        raise ValueError(f"no niche named {niche!r} in config/sources.toml; known: {', '.join(sorted(niches)) or 'none'}")
    return build(Store(root).read(now, HISTORY_DAYS), niche=niche_words(root, niches, niche) if niche else None)


def niche_words(root: Path, niches: dict[str, tuple[str, ...]], niche: str) -> tuple[str, ...]:
    """The niche's words from the config, plus every creator on a watch list with the niche's name."""
    try:
        watched = tuple(str(member.get("handle", "")) for member in watchlist.load(root).get(niche, []) if isinstance(member, dict))
    except watchlist.WatchError:
        watched = ()
    return (*niches[niche], *(handle for handle in watched if handle.strip()))


def write(root: Path, niches: dict[str, tuple[str, ...]], now_iso: str, ctx: Context | None = None, measure_limit: int = 0) -> Path:
    """Save today's lists to out/<day>/sounds.json. With a context, measure up to measure_limit sounds that have no numbers."""
    now = parse_time(now_iso)
    records = list(Store(root).read(now, HISTORY_DAYS))
    lists = {"all": build(records, niche=None), "niches": {name: build(records, niche=niche_words(root, niches, name)) for name in sorted(niches)}}
    if ctx is not None and measure_limit > 0:
        wanted = [s for listing in (*lists["niches"].values(), lists["all"]) for s in listing["sounds"][:measure_limit]]
        sound_measure.fill(root, ctx, wanted, measure_limit, now_iso[:10])
    measures = sound_measure.load(root)
    for listing in (lists["all"], *lists["niches"].values()):
        listing["sounds"] = [{**s, "measure": measures.get(s["key"])} for s in listing["sounds"][:SAVED_PER_LIST]]
    path = root / "out" / now_iso[:10] / "sounds.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps({"written_at": now_iso, **lists}, indent=1, ensure_ascii=False), encoding="utf-8")
    tmp.replace(path)
    return path


def _planted_probe(source: SpotifyDaily | ShazamCharts, body: str, target: str, ctx: Context) -> bool:
    """True when the parser refuses the planted body."""
    try:
        return not source.parse(ctx, body, target)
    except SourceError as exc:
        return exc.state is not State.OK


def selftest(ctx: Context | None = None) -> list[tuple[str, str, bool]]:
    """Prove the sound checks can say no: planted bad chart pages and planted audio. (name, what happened, caught)."""
    now = ctx.now if ctx is not None else dt.datetime.now(dt.timezone.utc).replace(microsecond=0).isoformat()
    fake = Context(None, None, now)  # type: ignore[arg-type]  # parse never touches the network
    results = [("sounds_spotify planted block page", "refused", _planted_probe(SpotifyDaily(), "<html>Access denied</html>", "us_daily", fake)),
               ("sounds_shazam planted html in place of the chart file", "refused",
                _planted_probe(ShazamCharts(), "<html>Just a moment</html>", "top-200/united-states", fake))]
    rate = sound_measure.RATE
    flat = [int(16000 * math.sin(2 * math.pi * 440 * i / rate)) for i in range(6 * rate)]
    numbers = sound_measure.measure(flat)
    results.append(("planted flat tone", f"range {numbers['range_db']} dB, step {numbers['step_up']}",
                    numbers["range_db"] < RANGE_FLOOR_DB and not numbers["step_up"]))
    stepped = [int((1000 if i < 6 * rate else 20000) * math.sin(2 * math.pi * 440 * i / rate)) for i in range(12 * rate)]
    numbers = sound_measure.measure(stepped)
    results.append(("planted quiet-then-loud clip", f"step +{numbers['step_db']} dB at {numbers['step_time_s']} s",
                    bool(numbers["step_up"]) and abs((numbers["step_time_s"] or 0) - 6.0) <= 0.5))
    try:
        sound_measure.measure([0] * (6 * rate))
        results.append(("planted silence", "measured, which is wrong", False))
    except SourceError as exc:
        results.append(("planted silence", f"refused: {exc.detail}", True))
    return results
