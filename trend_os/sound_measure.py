"""Measure a song's public 30-second preview and keep the numbers, never the audio. Standard library only.

The preview comes from Apple's public iTunes search (no token). ffmpeg decodes it to a temporary file that is deleted
as soon as the numbers are taken. A preview is an excerpt, so the numbers describe that excerpt, not the whole song.

What each number means:
- mean_level_db: level of the whole clip, in dB below full scale.
- range_db: 90th minus 10th percentile of the level in 0.4 s windows. The edit refuses a track under 6 dB.
- centroid_hz: median spectral centroid of the frames that are not silent. Low is dark, high is bright.
- low_share: share of the energy under 150 Hz.
- onsets_per_s: sudden rises in level per second.
- tempo_bpm: the strongest repeat of those rises between 60 and 200 BPM. It can be half or double the felt tempo.
- step_up, step_db, step_time_s: the largest rise between one 2 s stretch and the next; a step is 6 dB or more.
"""
from __future__ import annotations

import array
import cmath
import datetime as dt
import json
import math
import re
import sys
import uuid
from pathlib import Path
from typing import Any, Sequence
from urllib.parse import quote_plus

from .sources.base import Context
from .sources.charts import sound_key
from .states import LimiterRefused, SourceError, State
from .transport import USER_AGENT

RATE = 22050
BLOCK = RATE // 100  # 10 ms
FRAME = 2048
FULL_SCALE = 32768.0
FLOOR_DB = -70.0
SILENT_DB = -50.0
WINDOW_BLOCKS, HOP_BLOCKS = 40, 10  # level windows: 0.4 s every 0.1 s
STEP_WINDOWS = 20  # 2 s of level windows on each side of a step
STEP_DB = 6.0
LOW_HZ = 150.0
MIN_SECONDS, MAX_SECONDS = 5, 35
ONSET_SPREAD = 1.5  # an onset rises this many standard deviations above the mean rise
ONSET_GAP = 8  # blocks between onsets, 80 ms
MIN_LAG, MAX_LAG = 30, 100  # 200 BPM and 60 BPM in 10 ms blocks
SEARCH_HOST, PREVIEW_HOST = "itunes.apple.com", "itunes:preview"
PREVIEW_RE = re.compile(r"https://audio-ssl\.itunes\.apple\.com/[A-Za-z0-9/_.\-]{10,300}\.m4a")
RETRY_DAYS = 14
NAME_MAX = 200
FFMPEG_TIMEOUT_S = 60
STOP_STATES = (State.BLOCKED, State.RATE_LIMITED)

_REVERSED = [int(format(i, "011b")[::-1], 2) for i in range(FRAME)]
_TWIDDLE = [cmath.exp(-2j * cmath.pi * k / FRAME) for k in range(FRAME // 2)]
_HANN = [0.5 - 0.5 * math.cos(2 * math.pi * i / (FRAME - 1)) for i in range(FRAME)]


def _db(power: float) -> float:
    return max(FLOOR_DB, 10 * math.log10(power)) if power > 0 else FLOOR_DB


def _percentile(ordered: Sequence[float], share: float) -> float:
    spot = share * (len(ordered) - 1)
    low = int(spot)
    high = min(low + 1, len(ordered) - 1)
    return ordered[low] + (ordered[high] - ordered[low]) * (spot - low)


def _power_spectrum(frame: Sequence[int]) -> list[float]:
    """Power in each bin from 0 Hz up to half the rate, for one Hann-windowed frame."""
    out: list[complex] = [frame[i] * _HANN[i] for i in _REVERSED]
    size = 2
    while size <= FRAME:
        half, step = size // 2, FRAME // size
        for start in range(0, FRAME, size):
            for k in range(half):
                a, b = out[start + k], out[start + k + half] * _TWIDDLE[k * step]
                out[start + k], out[start + k + half] = a + b, a - b
        size *= 2
    return [abs(value) ** 2 for value in out[: FRAME // 2 + 1]]


def _spectrum_numbers(samples: Sequence[int]) -> tuple[float, float]:
    """Median centroid of the frames that are not silent, and the share of all energy under 150 Hz."""
    centroids, low, total = [], 0.0, 0.0
    low_bins = int(LOW_HZ * FRAME / RATE) + 1
    for start in range(0, len(samples) - FRAME + 1, FRAME * 2):
        frame = samples[start:start + FRAME]
        if _db(sum(x * x for x in frame) / (FRAME * FULL_SCALE ** 2)) < SILENT_DB:
            continue
        power = _power_spectrum(frame)
        energy = sum(power[1:])
        if energy <= 0:
            continue
        centroids.append(sum(k * p for k, p in enumerate(power)) / energy * RATE / FRAME)
        low += sum(power[1:low_bins])
        total += energy
    if not centroids:
        raise SourceError(State.EMPTY, "the clip is silent")
    centroids.sort()
    return _percentile(centroids, 0.5), low / total


def _onsets(block_db: Sequence[float]) -> tuple[list[int], list[float]]:
    """Blocks where the level jumps, and the rise at every block."""
    rise = [0.0] + [max(0.0, block_db[i] - block_db[i - 1]) for i in range(1, len(block_db))]
    mean = sum(rise) / len(rise)
    spread = math.sqrt(sum((r - mean) ** 2 for r in rise) / len(rise))
    if spread == 0:
        return [], rise
    threshold, found = mean + ONSET_SPREAD * spread, []
    for i, value in enumerate(rise):
        if value >= threshold and value == max(rise[max(0, i - 5):i + 6]) and (not found or i - found[-1] >= ONSET_GAP):
            found.append(i)
    return found, rise


def _tempo(rise: Sequence[float]) -> float | None:
    """The strongest repeat of the rises between 60 and 200 BPM, or None when nothing repeats."""
    mean = sum(rise) / len(rise)
    centred = [r - mean for r in rise]
    if len(centred) <= MAX_LAG * 2 or not any(centred):
        return None
    scores = {lag: sum(centred[i] * centred[i + lag] for i in range(len(centred) - lag)) for lag in range(MIN_LAG - 1, MAX_LAG + 2)}
    best = max(range(MIN_LAG, MAX_LAG + 1), key=lambda lag: scores[lag])
    if scores[best] <= 0:
        return None
    before, here, after = scores[best - 1], scores[best], scores[best + 1]
    curve = before - 2 * here + after
    shift = 0.5 * (before - after) / curve if curve else 0.0
    return round(60 * RATE / (BLOCK * (best + max(-0.5, min(0.5, shift)))), 1)


def _step(levels: Sequence[float]) -> tuple[float, float | None]:
    """The largest rise from one 2 s stretch to the next, and when the louder stretch starts."""
    best, at = 0.0, None
    for i in range(STEP_WINDOWS, len(levels) - STEP_WINDOWS + 1):
        rise = sum(levels[i:i + STEP_WINDOWS]) / STEP_WINDOWS - sum(levels[i - STEP_WINDOWS:i]) / STEP_WINDOWS
        if rise > best:
            best, at = rise, i
    # The window starting at i covers 0.4 s, so the louder stretch begins near the end of the window before it.
    return best, (round((at * HOP_BLOCKS + WINDOW_BLOCKS - HOP_BLOCKS) * BLOCK / RATE, 1) if at is not None else None)


def measure(samples: Sequence[int]) -> dict[str, Any]:
    """Numbers for one mono clip at RATE. Raises SourceError for a clip that is too short or silent."""
    if len(samples) < MIN_SECONDS * RATE:
        raise SourceError(State.EMPTY, f"the clip is under {MIN_SECONDS} s")
    samples = samples[: MAX_SECONDS * RATE]
    energies = [sum(x * x for x in samples[i:i + BLOCK]) for i in range(0, len(samples) - BLOCK + 1, BLOCK)]
    total = sum(energies)
    if _db(total / (len(energies) * BLOCK * FULL_SCALE ** 2)) <= SILENT_DB:
        raise SourceError(State.EMPTY, "the clip is silent")
    scale = BLOCK * FULL_SCALE ** 2
    levels = [_db(sum(energies[i:i + WINDOW_BLOCKS]) / (WINDOW_BLOCKS * scale))
              for i in range(0, len(energies) - WINDOW_BLOCKS + 1, HOP_BLOCKS)]
    sorted_levels = sorted(levels)
    pairs = [_db((energies[i] + energies[i + 1]) / (2 * scale)) for i in range(len(energies) - 1)]
    onsets, rise = _onsets(pairs)
    centroid, low_share = _spectrum_numbers(samples)
    step_db, step_time = _step(levels)
    step_up = step_db >= STEP_DB
    return {"seconds": round(len(samples) / RATE, 1), "mean_level_db": round(_db(total / (len(energies) * scale)), 1),
            "range_db": round(_percentile(sorted_levels, 0.9) - _percentile(sorted_levels, 0.1), 1), "centroid_hz": round(centroid),
            "low_share": round(low_share, 3), "onsets_per_s": round(len(onsets) / (len(pairs) * BLOCK / RATE), 2),
            "tempo_bpm": _tempo(rise), "step_up": step_up, "step_db": round(step_db, 1), "step_time_s": step_time if step_up else None}


def _clean(text: str) -> str:
    """Apple's text on one line with no control characters, so it cannot forge a line in a printed list."""
    return " ".join("".join(ch if ch.isprintable() else " " for ch in text).split())[:NAME_MAX]


def preview_url(ctx: Context, artist: str, title: str) -> dict[str, Any] | None:
    """Apple's preview for the song: its link, Apple's own name for the track, and how it was matched. None when nothing matches.

    A post that names only the song is matched on the title alone, so the track can be a different song of the same
    name. `same_title` counts the search results that share the title, and the caller stores Apple's name to show it.
    """
    url = f"https://{SEARCH_HOST}/search?term={quote_plus(f'{artist} {title}'[:200])}&entity=song&limit=5&country=US"
    by_title = not artist.strip()
    try:
        results = json.loads(ctx.client.get(SEARCH_HOST, url).body)["results"]
    except (ValueError, KeyError, TypeError) as exc:
        raise SourceError(State.SHAPE_CHANGED, f"the song search changed: {exc!r}") from exc
    if not isinstance(results, list):
        raise SourceError(State.SHAPE_CHANGED, "the song search gave no result list")
    named = [(_clean(found["artistName"]), _clean(found["trackName"]), found.get("previewUrl")) for found in results
             if isinstance(found, dict) and isinstance(found.get("artistName"), str) and isinstance(found.get("trackName"), str)]
    if results and not named:  # one odd row is skipped; no readable row at all is a changed page
        raise SourceError(State.SHAPE_CHANGED, "no song search result has an artist and a track name")
    wanted = sound_key("" if by_title else artist, title)
    same = [(a, t, link) for a, t, link in named if sound_key("" if by_title else a, t) == wanted]
    for found_artist, found_title, link in same:
        if isinstance(link, str) and PREVIEW_RE.fullmatch(link):
            return {"link": link, "preview_of": f"{found_title} - {found_artist}"[:NAME_MAX],
                    "matched_on": "title" if by_title else "artist and title", "same_title": len({sound_key(a, t) for a, t, _ in same})}
    return None


def decode(ctx: Context, root: Path, url: str) -> array.array:
    """Decode the preview to mono samples through a temporary file that never outlives this call."""
    if not PREVIEW_RE.fullmatch(url):
        raise SourceError(State.SHAPE_CHANGED, "the preview link is not on Apple's preview host")
    folder = root / "tmp"
    folder.mkdir(parents=True, exist_ok=True)
    path = folder / f"preview-{uuid.uuid4().hex}.pcm"
    args = ["ffmpeg", "-nostdin", "-v", "error", "-user_agent", USER_AGENT, "-protocol_whitelist", "https,tls,tcp", "-t", str(MAX_SECONDS),
            "-i", url, "-vn", "-ac", "1", "-ar", str(RATE), "-f", "s16le", "-y", str(path)]
    try:
        with ctx.client.limiter.slot(PREVIEW_HOST):
            done = ctx.runner.run(args, FFMPEG_TIMEOUT_S)
        if done.returncode != 0 or not path.exists():
            raise SourceError(State.UNREACHABLE, f"ffmpeg could not read the preview: {done.stderr.strip()[:120]}")
        samples = array.array("h")
        raw = path.read_bytes()[: MAX_SECONDS * RATE * 2]
        samples.frombytes(raw[: len(raw) // 2 * 2])
        if sys.byteorder == "big":
            samples.byteswap()
        return samples
    finally:
        path.unlink(missing_ok=True)


def _load(path: Path) -> dict[str, dict[str, Any]]:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return {key: entry for key, entry in data.items() if isinstance(entry, dict)} if isinstance(data, dict) else {}
    except (FileNotFoundError, ValueError):
        return {}


def load(root: Path) -> dict[str, dict[str, Any]]:
    """Stored measurements by sound key."""
    return _load(root / "state" / "sound_measures.json")


def _due(entry: dict[str, Any] | None, day: str) -> bool:
    if entry is None:
        return True
    if "none" not in entry:
        return "matched_on" not in entry  # measured before the track's own name was stored: measure again
    return str(entry.get("retry_on", "")) <= day


def fill(root: Path, ctx: Context, listed: Sequence[dict[str, Any]], limit: int, day: str) -> dict[str, dict[str, Any]]:
    """Measure up to `limit` listed sounds that have no numbers yet. A block ends the pass; what was measured is kept."""
    path = root / "state" / "sound_measures.json"
    stored = load(root)
    retry_on = _add_days(day, RETRY_DAYS)
    done = 0
    try:
        for sound in listed:
            if done >= limit:
                break
            key, artist, title = str(sound["key"]), str(sound.get("artist", "")), str(sound.get("title", ""))
            if not title or not _due(stored.get(key), day):
                continue
            done += 1
            try:
                found = preview_url(ctx, artist, title)
                if found is None:
                    stored[key] = {"measured_on": day, "none": "no matching preview", "retry_on": retry_on}
                else:
                    link = str(found.pop("link"))
                    stored[key] = {"measured_on": day, **found, **measure(decode(ctx, root, link))}
            except LimiterRefused:
                break
            except SourceError as exc:
                if exc.state in STOP_STATES:
                    break
                stored[key] = {"measured_on": day, "none": f"{exc.state.value}: {exc.detail}"[:160], "retry_on": retry_on}
            except (ValueError, OSError, ArithmeticError) as exc:  # one bad clip must not cost the rest of the pass
                stored[key] = {"measured_on": day, "none": f"could not measure: {exc!r}"[:160], "retry_on": retry_on}
    finally:
        if done:
            path.parent.mkdir(parents=True, exist_ok=True)
            tmp = path.with_suffix(".tmp")
            tmp.write_text(json.dumps(stored, sort_keys=True, ensure_ascii=False), encoding="utf-8")
            tmp.replace(path)
    return stored


def _add_days(day: str, days: int) -> str:
    return (dt.date.fromisoformat(day) + dt.timedelta(days=days)).isoformat()

