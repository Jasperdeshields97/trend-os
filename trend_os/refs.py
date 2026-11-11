"""Manual command: save small measurement copies of the top outlier videos so an editor can study them.

Files are for measurement only and are never reposted. Logged out, one try per post, no retries. A block stops that platform."""
from __future__ import annotations

import datetime as dt
import json
import re
import shutil
from dataclasses import dataclass
from enum import Enum
from pathlib import Path
from typing import Callable

from . import feed, watchlist
from .baseline import Scored, score_posts
from .limiter import Limiter
from .states import LimiterRefused, SourceError, State
from .store import Store
from .sources.video import YtDlpSource, check_pin, classify
from .transport import Runner

DEFAULT_LIMIT, MAX_LIMIT = 6, 10
DEFAULT_SINCE_DAYS, DEFAULT_MIN_RATIO = 14, 3.0
DEFAULT_MAX_SECONDS, DEFAULT_MAX_MB, DEFAULT_HEIGHT = 90, 25, 480
MAX_FOLDER_BYTES = 2 * 1024**3
MIN_FREE_BYTES = 5 * 1024**3
DOWNLOAD_TIMEOUT_S = 300
PLATFORM_HOST = {"tiktok": "www.tiktok.com", "youtube": "www.youtube.com", "instagram": "www.instagram.com"}
FILTERED_RE = re.compile(r"does not pass filter|larger than max-filesize|file is larger")
SAFE_ID_RE = re.compile(r"[A-Za-z0-9_-]{1,64}")
DAY_RE = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}")
LEFTOVER_SUFFIXES = (".part", ".ytdl", ".temp")  # yt-dlp work files, never a finished video
REFS_DIR = "refs"
MANIFEST = "manifest.jsonl"


class RefState(str, Enum):
    """What happened to one pick. Kept apart from State, which describes whole sources in run reports."""

    OK = "OK"
    BLOCKED = "BLOCKED"
    SKIPPED = "SKIPPED"
    SHAPE_CHANGED = "SHAPE_CHANGED"


class RefsError(ValueError):
    """The command refused to start or has nothing to do. The message says why."""


@dataclass(frozen=True)
class Request:
    limit: int = DEFAULT_LIMIT
    platform: str = ""
    lens: str = ""
    list_name: str = ""
    since_days: float = DEFAULT_SINCE_DAYS
    min_ratio: float = DEFAULT_MIN_RATIO
    max_seconds: int = DEFAULT_MAX_SECONDS
    max_mb: int = DEFAULT_MAX_MB
    height: int = DEFAULT_HEIGHT


def _validate(req: Request) -> None:
    if not 1 <= req.limit <= MAX_LIMIT:
        raise RefsError(f"limit must be 1 to {MAX_LIMIT}")
    if req.platform and req.platform not in PLATFORM_HOST:
        raise RefsError(f"platform must be one of {', '.join(PLATFORM_HOST)}")
    if min(req.max_seconds, req.max_mb, req.height) < 1:
        raise RefsError("max-seconds, max-mb and height must be at least 1")


def folder_bytes(folder: Path) -> int:
    return sum(p.stat().st_size for p in folder.rglob("*") if p.is_file()) if folder.exists() else 0


def _check_brakes(root: Path, free_bytes: Callable[[Path], int]) -> None:
    if folder_bytes(root / REFS_DIR) > MAX_FOLDER_BYTES:
        raise RefsError(f"the refs folder holds more than {MAX_FOLDER_BYTES // 1024**3} GB; a person must clear it. Nothing was deleted")
    root.mkdir(parents=True, exist_ok=True)
    if free_bytes(root) < MIN_FREE_BYTES:
        raise RefsError(f"the disk has under {MIN_FREE_BYTES // 1024**3} GB free")


def read_manifest(root: Path, day: str) -> list[dict]:
    path = root / REFS_DIR / day / MANIFEST
    if not path.exists():
        return []
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]


def list_day(root: Path, day: str) -> dict:
    """Manifest rows for one day. Reads only; it downloads nothing."""
    if not DAY_RE.fullmatch(day):
        raise RefsError("day must look like 2026-11-10")
    return {"day": day, "rows": read_manifest(root, day)}


def _done_urls(root: Path) -> set[str]:
    folder = root / REFS_DIR
    days = sorted(p.name for p in folder.iterdir() if DAY_RE.fullmatch(p.name)) if folder.exists() else []
    return {r["url"] for d in days for r in read_manifest(root, d) if r.get("state") == RefState.OK.value}


def _candidates(root: Path, req: Request, now: dt.datetime) -> list[Scored]:
    if feed.latest_report(root) is None:
        raise RefsError("there is no run report, so there is nothing to pick from. Run the daily run first")
    query = feed.Query(platforms=(req.platform,) if req.platform else tuple(PLATFORM_HOST), min_ratio=req.min_ratio, lens=req.lens,
                       list_name=req.list_name, since_days=req.since_days, limit=feed.MAX_LIMIT)
    listed = watchlist.members(root, req.list_name) if req.list_name else None
    scored = score_posts(Store(root).read(now, feed.ANALYSIS_DAYS))
    posts = feed.filter_posts(scored, query, now.timestamp(), listed)
    if not posts:
        raise RefsError("the feed has no posts that match, so nothing was saved")
    return posts


def _argv(post: Scored, req: Request, out_dir: Path) -> list[str]:
    template = out_dir / f"{post.platform}_{post.item_id}.%(ext)s"
    return ["yt-dlp", "--ignore-config", "--no-cache-dir", "--no-warnings", "--no-playlist", "--retries", "0",
            "--extractor-retries", "0", "--max-filesize", f"{req.max_mb}M", "--match-filter", f"duration<={req.max_seconds}",
            "-f", f"best[height<={req.height}]/worst", "-o", str(template), "--", post.url]


def _row(post: Scored, lens: str, state: RefState, reason: str = "", file: str = "", size: int = 0) -> dict:
    posted = dt.datetime.fromtimestamp(post.posted_ts, dt.timezone.utc).isoformat() if post.posted_ts is not None else None
    return {"url": post.url, "platform": post.platform, "creator": post.creator, "followers": post.followers,
            "ratio": round(post.ratio, 1), "views": post.value if post.metric == "views" else None, "posted": posted,
            "lens": lens, "state": state.value, "reason": reason, "file": file, "bytes": size}


def _fetch(post: Scored, req: Request, out_dir: Path, limiter: Limiter, runner: Runner) -> dict:
    """One yt-dlp call. A block is recorded and also stops the host, so the existing backoff sees it."""
    host = PLATFORM_HOST[post.platform]
    if not SAFE_ID_RE.fullmatch(post.item_id):
        return _row(post, req.lens, RefState.SKIPPED, "post id is not safe for a file name")
    try:
        with limiter.slot(host):
            done = runner.run(_argv(post, req, out_dir), DOWNLOAD_TIMEOUT_S)
    except LimiterRefused as exc:
        stopped = exc.state in (State.BLOCKED, State.RATE_LIMITED)
        return _row(post, req.lens, RefState.BLOCKED if stopped else RefState.SKIPPED, exc.detail)
    except SourceError as exc:
        return _row(post, req.lens, RefState.SKIPPED, exc.detail)
    if done.returncode != 0:
        error = classify(done.stderr)
        if error.state in (State.BLOCKED, State.RATE_LIMITED):
            limiter.stop(host, error.state)
            return _row(post, req.lens, RefState.BLOCKED, error.detail)
        state = RefState.SKIPPED if error.state is State.EMPTY else RefState.SHAPE_CHANGED
        return _row(post, req.lens, state, error.detail)
    return _saved(post, req.lens, out_dir, done.stdout + done.stderr)


def _saved(post: Scored, lens: str, out_dir: Path, output: str) -> dict:
    files = sorted(f for f in out_dir.glob(f"{post.platform}_{post.item_id}.*") if f.suffix not in LEFTOVER_SUFFIXES)
    if files:
        return _row(post, lens, RefState.OK, "", files[0].name, files[0].stat().st_size)
    if FILTERED_RE.search(output.lower()):
        return _row(post, lens, RefState.SKIPPED, "filtered by the length or size limit, so yt-dlp saved nothing")
    return _row(post, lens, RefState.SHAPE_CHANGED, "yt-dlp exited 0 but wrote no file")


def run(root: Path, limiter: Limiter, runner: Runner, req: Request, now: dt.datetime,
        free_bytes: Callable[[Path], int] = lambda p: shutil.disk_usage(p).free) -> dict:
    """Pick the top outliers, save one copy of each, and write one manifest row per pick."""
    _validate(req)
    _check_brakes(root, free_bytes)
    candidates = _candidates(root, req, now)
    done = _done_urls(root)
    fresh = [p for p in candidates if p.url not in done]
    picks = fresh[: req.limit]
    try:
        check_pin(runner, YtDlpSource.pinned)
    except SourceError as exc:
        raise RefsError(f"yt-dlp is not at the pinned version: {exc.detail}") from exc
    out_dir = root / REFS_DIR / now.strftime("%Y-%m-%d")
    out_dir.mkdir(parents=True, exist_ok=True)
    rows: list[dict] = []
    stopped: set[str] = set()
    for post in picks:
        if post.platform in stopped:
            row = _row(post, req.lens, RefState.SKIPPED, "platform stopped earlier in this run after a block")
        else:
            row = _fetch(post, req, out_dir, limiter, runner)
            if row["state"] == RefState.BLOCKED.value:
                stopped.add(post.platform)
        rows.append(row)
        with (out_dir / MANIFEST).open("a", encoding="utf-8") as handle:
            handle.write(json.dumps(row, ensure_ascii=False) + "\n")
    count = lambda state: sum(r["state"] == state.value for r in rows)  # noqa: E731
    return {"picked": len(picks), "ok": count(RefState.OK), "blocked": count(RefState.BLOCKED),
            "skipped": count(RefState.SKIPPED) + len(candidates) - len(fresh), "bytes": sum(r["bytes"] for r in rows),
            "manifest": str(out_dir / MANIFEST)}
