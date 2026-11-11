"""Named lists of creators to follow. They add to the daily run, inside a budget each platform can bear."""
from __future__ import annotations

import fcntl
import json
import logging
import re
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Iterator

SOURCE_FOR = {"tiktok": "tiktok_creators", "youtube": "youtube_shorts", "x": "x_syndication", "substack": "substack_archive",
              "linkedin": "linkedin_pages", "threads": "browser_threads", "instagram": "browser_instagram_profile"}
# X allows only a few calls per run, all used by its probes and one configured account, so it cannot carry watched accounts.
MAX_PER_PLATFORM = {"tiktok": 15, "youtube": 15, "x": 0, "substack": 30, "linkedin": 4, "threads": 15, "instagram": 30}
HANDLE_RES = {"tiktok": re.compile(r"[A-Za-z0-9_.]{1,40}"), "youtube": re.compile(r"[A-Za-z0-9_.-]{1,40}"),
              "x": re.compile(r"[A-Za-z0-9_]{1,30}"), "substack": re.compile(r"[a-z0-9][a-z0-9.-]{0,80}\.[a-z]{2,}"),
              "linkedin": re.compile(r"(company|in)/[A-Za-z0-9_%-]{1,100}"), "threads": re.compile(r"[A-Za-z0-9_.]{1,40}"), "instagram": re.compile(r"[A-Za-z0-9_.]{1,30}")}
log = logging.getLogger(__name__)
LIST_RE = re.compile(r"[a-z0-9][a-z0-9-]{0,40}")


class WatchError(ValueError):
    """The request cannot be applied. The message says why."""


def _path(root: Path) -> Path:
    return root / "state" / "watchlist.json"


def load(root: Path) -> dict[str, list[dict[str, str]]]:
    try:
        data = json.loads(_path(root).read_text(encoding="utf-8"))
    except FileNotFoundError:
        return {}
    except ValueError as exc:
        raise WatchError(f"the watch list file is corrupt: {exc}") from exc
    if not isinstance(data, dict) or not all(isinstance(rows, list) for rows in data.values()):
        raise WatchError("the watch list file has the wrong shape")
    return data


@contextmanager
def _locked(root: Path) -> Iterator[None]:
    _path(root).parent.mkdir(parents=True, exist_ok=True)
    with open(_path(root).with_suffix(".lock"), "w", encoding="utf-8") as handle:
        fcntl.flock(handle, fcntl.LOCK_EX)
        yield


def _save(root: Path, data: dict) -> None:
    tmp = _path(root).with_suffix(".tmp")
    tmp.write_text(json.dumps(data, indent=1), encoding="utf-8")
    tmp.replace(_path(root))


def normalise(handle: str) -> str:
    return handle.strip().lstrip("@")


def _check(list_name: str, platform: str, handle: str) -> None:
    if not LIST_RE.fullmatch(list_name):
        raise WatchError("a list name is lowercase letters, numbers and hyphens")
    if platform not in SOURCE_FOR:
        raise WatchError(f"platform must be one of {', '.join(sorted(SOURCE_FOR))}")
    if not HANDLE_RES[platform].fullmatch(handle):
        raise WatchError(f"not a handle: {handle[:50]!r}")


def add(root: Path, list_name: str, platform: str, handle: str) -> dict[str, list[dict[str, str]]]:
    """Add a creator to a list. Raises WatchError on bad input or when the platform's budget is full."""
    handle = normalise(handle)
    _check(list_name, platform, handle)
    with _locked(root):
        data = load(root)
        members = data.get(list_name, [])
        entry = {"platform": platform, "handle": handle}
        if any(_same(m, entry) for m in members):
            return data
        watched = {m["handle"].lower() for rows in data.values() for m in rows if m["platform"] == platform}
        if handle.lower() not in watched and len(watched) >= MAX_PER_PLATFORM[platform]:
            raise WatchError(f"{platform} is full at {MAX_PER_PLATFORM[platform]} creators: its rate limit cannot carry more")
        updated = {**data, list_name: [*members, entry]}
        _save(root, updated)
        return updated


def _same(a: dict[str, str], b: dict[str, str]) -> bool:
    return a["platform"] == b["platform"] and a["handle"].lower() == b["handle"].lower()


def remove(root: Path, list_name: str, platform: str, handle: str) -> dict[str, list[dict[str, str]]]:
    handle = normalise(handle)
    _check(list_name, platform, handle)
    with _locked(root):
        data = load(root)
        if list_name not in data:
            raise WatchError(f"no list named {list_name}")
        target = {"platform": platform, "handle": handle}
        kept = [m for m in data[list_name] if not _same(m, target)]
        if len(kept) == len(data[list_name]):
            raise WatchError(f"{handle} is not on {list_name}")
        updated = {**data, list_name: kept}
        _save(root, updated)
        return updated


def effective_targets(targets: dict[str, tuple[str, ...]], root: Path) -> dict[str, tuple[str, ...]]:
    """Configured targets plus watched creators, without duplicates. A bad file or row cannot stop the daily run."""
    try:
        data = load(root)
    except WatchError as exc:
        log.warning("ignoring the watch list: %s", exc)
        return dict(targets)
    extra: dict[str, list[str]] = {}
    for rows in data.values():
        for member in rows:
            if _usable(member) and len(extra.get(SOURCE_FOR[member["platform"]], [])) < MAX_PER_PLATFORM[member["platform"]]:
                extra.setdefault(SOURCE_FOR[member["platform"]], []).append(member["handle"])
    merged = dict(targets)
    for source, handles in extra.items():
        seen = {t.lower() for t in merged.get(source, ())}
        fresh = []
        for handle in handles:
            if handle.lower() not in seen:
                seen.add(handle.lower())
                fresh.append(handle)
        merged[source] = (*merged.get(source, ()), *fresh)
    return merged


def _usable(member: Any) -> bool:
    """Files can be edited by hand, so every row is checked again before it reaches a URL."""
    platform = member.get("platform") if isinstance(member, dict) else None
    if not isinstance(platform, str) or platform not in SOURCE_FOR or not isinstance(member.get("handle"), str):
        log.warning("ignoring a bad watch list row")
        return False
    return HANDLE_RES[member["platform"]].fullmatch(member["handle"]) is not None


def members(root: Path, list_name: str) -> set[tuple[str, str]]:
    """(platform, lowercase handle) pairs for a list. Raises WatchError if it does not exist."""
    data = load(root)
    if list_name not in data:
        raise WatchError(f"no list named {list_name}")
    return {(m["platform"], m["handle"].lower()) for m in data[list_name] if _usable(m)}
