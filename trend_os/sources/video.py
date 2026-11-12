"""Video platforms through yt-dlp at a pinned version. Flat listings only: single-video reads are bot-checked on the box."""
from __future__ import annotations

import dataclasses
import json
import re
from typing import Sequence

from ..records import Record
from ..states import SourceError, State
from ..transport import Runner
from .base import Context, Source

# Matched as whole phrases: yt-dlp's stderr contains the handle, and a handle may contain digits like 403.
MISSING_RE = re.compile(r"http error 404|does not exist|unavailable|unable to extract secondary user id|not found|does not have (any videos|a \w+ tab)")
BLOCK_RE = re.compile(r"sign in to confirm|not a bot|login required|http error 403")
RATE_RE = re.compile(r"http error 429|too many requests")
METRIC_FIELDS = {"view_count": "views", "like_count": "likes", "comment_count": "comments",
                 "repost_count": "shares", "save_count": "saves", "duration": "duration", "timestamp": "posted_ts"}
PLAYLIST_END = 30
TIKTOK_DATA_RE = re.compile(r"__UNIVERSAL_DATA_FOR_REHYDRATION__[^>]*>(.*?)</script>", re.S)
RUN_TIMEOUT_S = 150


def classify(stderr: str) -> SourceError:
    """Turn a yt-dlp failure into a verdict. An unrecognised failure is SHAPE_CHANGED, never empty."""
    text = stderr.lower()
    if RATE_RE.search(text):
        return SourceError(State.RATE_LIMITED, stderr.strip()[:160])
    if BLOCK_RE.search(text):
        return SourceError(State.BLOCKED, stderr.strip()[:160])
    if MISSING_RE.search(text):
        return SourceError(State.EMPTY, stderr.strip()[:160])
    return SourceError(State.SHAPE_CHANGED, stderr.strip()[:160])


def check_pin(runner: Runner, pinned: str) -> None:
    """Refuse to run yt-dlp at any version but the pinned one."""
    done = runner.run(["yt-dlp", "--version"], 20)
    if done.stdout.strip() != pinned:
        raise SourceError(State.SHAPE_CHANGED, f"yt-dlp is {done.stdout.strip()!r}, pinned {pinned}")


class YtDlpSource(Source):
    kind = "post"
    pinned = "2026.08.19"
    required_metric = "views"

    def url_for(self, target: str) -> str:
        raise NotImplementedError

    def fetch(self, ctx: Context, target: str) -> list[Record]:
        self._check_pin(ctx)
        args = ["yt-dlp", "--ignore-config", "--no-cache-dir", "--no-warnings", "-J", "--flat-playlist",
                "--playlist-end", str(PLAYLIST_END), "--socket-timeout", "30", "--sleep-requests", "2",
                "--", self.url_for(target)]
        with ctx.client.limiter.slot(self.host):
            done = ctx.runner.run(args, RUN_TIMEOUT_S)
        if done.returncode != 0:
            error = classify(done.stderr)
            if error.state in (State.BLOCKED, State.RATE_LIMITED):
                ctx.client.limiter.stop(self.host, error.state)
            raise error
        return self.parse(ctx, done.stdout, target)

    def _check_pin(self, ctx: Context) -> None:
        check_pin(ctx.runner, self.pinned)

    def parse(self, ctx: Context, stdout: str, target: str) -> list[Record]:
        try:
            data = json.loads(stdout)
            entries = data["entries"]
        except (ValueError, KeyError, TypeError) as exc:
            raise SourceError(State.SHAPE_CHANGED, f"yt-dlp output changed: {exc!r}") from exc
        followers = data.get("channel_follower_count")
        try:
            return [self._entry(ctx, e, target, i + 1, followers) for i, e in enumerate(entries or []) if e]
        except AttributeError as exc:
            raise SourceError(State.SHAPE_CHANGED, f"yt-dlp entry changed: {exc!r}") from exc

    def _entry(self, ctx: Context, entry: dict, target: str, position: int, followers: object) -> Record:
        if not entry.get("id") or not entry.get("url"):
            raise SourceError(State.SHAPE_CHANGED, "yt-dlp entry has no id or url")
        metrics = {name: entry[field] for field, name in METRIC_FIELDS.items()
                   if isinstance(entry.get(field), (int, float)) and not isinstance(entry.get(field), bool)}
        metrics["position"] = position
        if isinstance(followers, int):
            metrics["followers"] = followers
        attrs = {"sound": entry["track"]} if isinstance(entry.get("track"), str) else {}
        if attrs and isinstance(entry.get("artist"), str) and entry["artist"].strip():
            attrs["sound_artist"] = entry["artist"].strip()[:200]
        creator = target if self.kind == "post" else str(entry.get("uploader_id") or entry.get("channel") or "")
        return self.record(ctx, url=entry["url"], creator=creator, item_id=str(entry["id"]), kind=self.kind,
                           text=str(entry.get("title") or ""), metrics=metrics, attrs=attrs)


def parse_tiktok_followers(body: str) -> int | None:
    """Follower count from a public profile page, or None when the page does not carry it."""
    match = TIKTOK_DATA_RE.search(body)
    if not match:
        return None
    try:
        count = json.loads(match.group(1))["__DEFAULT_SCOPE__"]["webapp.user-detail"]["userInfo"]["stats"]["followerCount"]
    except (ValueError, KeyError, TypeError):
        return None
    return count if isinstance(count, int) and not isinstance(count, bool) else None


class TikTokCreators(YtDlpSource):
    name, platform, host = "tiktok_creators", "tiktok", "www.tiktok.com"
    good_target, bad_target = "tiktok", "this_user_not_real_zz91"

    def url_for(self, target: str) -> str:
        return f"https://www.tiktok.com/@{target}"

    def __init__(self, targets: Sequence[str] = ()) -> None:
        super().__init__(targets)
        self._audience_refused = False

    def fetch(self, ctx: Context, target: str) -> list[Record]:
        records = super().fetch(ctx, target)
        followers = self._followers(ctx, target) if records and not self._audience_refused else None
        if followers is None:
            return records
        return [dataclasses.replace(r, metrics={**r.metrics, "followers": followers}) for r in records]

    def _followers(self, ctx: Context, target: str) -> int | None:
        """Audience size is optional. One refusal ends these extra requests for the run, and the host stays open."""
        try:
            response = ctx.client.get_optional(self.host, self.url_for(target))
        except SourceError:
            response = None
        if response is None:
            self._audience_refused = True
            return None
        return parse_tiktok_followers(response.body)


class YouTubeShorts(YtDlpSource):
    name, platform, host = "youtube_shorts", "youtube", "www.youtube.com"
    good_target, bad_target = "GregDoucette", "this_channel_not_real_zz91"

    def url_for(self, target: str) -> str:
        return f"https://www.youtube.com/@{target}/shorts"


class YouTubeSearch(YtDlpSource):
    name, platform, host = "youtube_search", "youtube", "www.youtube.com"
    good_target, bad_target = "gym motivation", ""
    kind = "query"

    def url_for(self, target: str) -> str:
        return f"ytsearch{PLAYLIST_END}:{target}"

    def fetch(self, ctx: Context, target: str) -> list[Record]:
        if not target:  # the known-broken case: an empty query must be refused, not read as no results
            raise SourceError(State.EMPTY, "empty search query")
        return super().fetch(ctx, target)
