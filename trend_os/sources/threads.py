"""Threads, logged out. Public pages give tag volume and profile size. They give no post lists or like counts."""
from __future__ import annotations

import html
import re
from urllib.parse import quote

from ..records import Record
from ..states import SourceError, State
from .base import Context, Source

OG_RE = re.compile(r'og:(title|description)" content="([^"]{0,600})')
TAG_RE = re.compile(r"[A-Za-z0-9_]{1,60}")
HANDLE_RE = re.compile(r"[A-Za-z0-9_.]{1,40}")
TOTAL_RE = re.compile(r"([\d.,]+)\s*([KkMmBb]?)\s+threads")
RECENT_RE = re.compile(r"([\d.,]+)\s*([KkMmBb]?)\s+recent threads")
FOLLOWERS_RE = re.compile(r"([\d.,]+)\s*([KkMmBb]?)\s+Followers")
COUNT_RE = re.compile(r"([\d.,]+)\s*([KkMmBb]?)\s+Threads")
SCALE = {"": 1, "k": 1_000, "m": 1_000_000, "b": 1_000_000_000}


def og_tags(body: str) -> dict[str, str]:
    return {name: html.unescape(value) for name, value in OG_RE.findall(body)}


def count(match: re.Match[str] | None) -> float | None:
    """Read '197K' or '1,234'. A malformed number reads as missing."""
    if match is None or ("," in match.group(1) and match.group(2)):
        return None
    try:
        return float(match.group(1).replace(",", "")) * SCALE[match.group(2).lower()]
    except ValueError:
        return None


class ThreadsTags(Source):
    """How many threads a tag has, and how many are recent. Growth between snapshots is the signal."""

    name, platform, host = "threads_tags", "threads", "www.threads.com"
    good_target, bad_target = "fitness", "zzqqnotatagzz91"
    required_metric = "recent_threads"

    def fetch(self, ctx: Context, target: str) -> list[Record]:
        if not TAG_RE.fullmatch(target):
            raise SourceError(State.EMPTY, f"not a tag: {target[:60]!r}")
        url = f"https://www.threads.com/tag/{quote(target)}"
        return self.parse(ctx, ctx.client.get(self.host, url).body, target, url)

    def parse(self, ctx: Context, body: str, tag: str, url: str) -> list[Record]:
        tags = og_tags(body)
        if not tags:
            raise SourceError(State.SHAPE_CHANGED, "page has no og tags")
        recent = count(RECENT_RE.search(tags.get("description", "")))
        if recent is None:
            raise SourceError(State.EMPTY, f"no thread count for tag {tag}")
        metrics = {"recent_threads": recent}
        total = count(TOTAL_RE.search(tags.get("title", "")))
        if total is not None:
            metrics["threads"] = total
        return [self.record(ctx, url=url, creator="", item_id=tag.lower(), kind="tag", text=tag, metrics=metrics)]


class ThreadsProfiles(Source):
    """Follower and thread counts of a public profile. An unknown handle redirects to login, which means missing."""

    name, platform, host = "threads_profiles", "threads", "www.threads.com"
    good_target, bad_target = "zuck", "this_user_not_real_zz91"
    required_metric = "followers"

    def fetch(self, ctx: Context, target: str) -> list[Record]:
        if not HANDLE_RE.fullmatch(target):
            raise SourceError(State.EMPTY, f"not a handle: {target[:60]!r}")
        url = f"https://www.threads.com/@{target}"
        return self.parse(ctx, ctx.client.get(self.host, url, login_is_missing=True).body, target, url)

    def parse(self, ctx: Context, body: str, handle: str, url: str) -> list[Record]:
        tags = og_tags(body)
        if not tags:
            raise SourceError(State.SHAPE_CHANGED, "page has no og tags")
        description = tags.get("description", "")
        followers = count(FOLLOWERS_RE.search(description))
        if followers is None:
            raise SourceError(State.EMPTY, f"no follower count for {handle}")
        metrics = {"followers": followers}
        threads = count(COUNT_RE.search(description))
        if threads is not None:
            metrics["threads"] = threads
        return [self.record(ctx, url=url, creator=handle, item_id=handle.lower(), kind="profile", text=description[:300], metrics=metrics)]
