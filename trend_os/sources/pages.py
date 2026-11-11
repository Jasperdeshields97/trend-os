"""Public pages and endpoints: TikTok discover, X embed timelines, Instagram audio use counts."""
from __future__ import annotations

import datetime as dt
import json
import re

from ..records import Record
from ..states import SourceError, State
from .base import Context, Source

NEXT_DATA_RE = re.compile(r"__NEXT_DATA__[^>]*>(.*?)</script>", re.S)
USES_RE = re.compile(r'og:description" content="([\d.,]+)\s*([KkMm]?)\s+reels')
TITLE_RE = re.compile(r'using ([^"]{1,120})"')
AUDIO_ID_RE = re.compile(r"[0-9]{1,25}")
HANDLE_RE = re.compile(r"[A-Za-z0-9_]{1,30}")
PLAIN_NUMBER_RE = re.compile(r"\d{1,3}(,\d{3})*(\.\d+)?|\d+(\.\d+)?")
SCALE = {"": 1, "k": 1_000, "m": 1_000_000}


class TikTokDiscover(Source):
    """Trending tags and sounds. The list follows the caller's region, so the box sees Germany's list."""

    name, platform, host = "tiktok_discover", "tiktok", "www.tiktok.com"
    good_target, bad_target = "list", "nosuchpath"

    def fetch(self, ctx: Context, target: str) -> list[Record]:
        path = "discover/list" if target == "list" else target
        return self.parse(ctx, ctx.client.get(self.host, f"https://www.tiktok.com/node/share/{path}").body)

    def parse(self, ctx: Context, body: str) -> list[Record]:
        try:
            data = json.loads(body)
        except ValueError as exc:
            raise SourceError(State.SHAPE_CHANGED, "discover did not return JSON") from exc
        status = data.get("statusCode") if isinstance(data, dict) else None
        if status != 0:
            ctx.client.limiter.stop(self.host, State.BLOCKED)
            raise SourceError(State.BLOCKED, f"discover answered statusCode {status!r}")
        return self._rows(ctx, data)

    def _rows(self, ctx: Context, data: dict) -> list[Record]:
        try:
            rows = data["body"]["discoverList"]
            return [self.record(ctx, url=r["link"], creator="", item_id=r["link"].rsplit("/", 1)[-1],
                                kind="sound" if "/music/" in r["link"] else "tag", text=r["title"],
                                metrics={"position": i + 1}) for i, r in enumerate(rows)]
        except (KeyError, TypeError, AttributeError) as exc:
            raise SourceError(State.SHAPE_CHANGED, f"discover changed: {exc!r}") from exc


class TikTokDiscoverUS(TikTokDiscover):
    """TikTok's list follows the caller's region and ignores region settings, so the box sees Germany's.

    A public repo, antiops/tiktok-trending-data, saves the US list from GitHub's US runners. It has no license,
    so this reads it for personal research and it must not be resold. Its last commit proves the feed is alive.
    """

    name, platform, host = "tiktok_discover_us", "tiktok", "raw.githubusercontent.com"
    good_target, bad_target = "discover-list-us.json", "no-such-file-zz91.json"
    repo = "antiops/tiktok-trending-data"
    max_age_days = 7  # the file only changes when the list does

    def fetch(self, ctx: Context, target: str) -> list[Record]:
        if not re.fullmatch(r"[A-Za-z0-9._-]+\.json", target):
            raise SourceError(State.EMPTY, f"not a file name: {target[:60]!r}")
        if target == self.good_target:
            self._check_fresh(ctx, target)
        url = f"https://raw.githubusercontent.com/{self.repo}/master/{target}"
        return self.parse(ctx, ctx.client.get(self.host, url).body)

    def _check_fresh(self, ctx: Context, target: str) -> None:
        body = ctx.client.get("api.github.com", f"https://api.github.com/repos/{self.repo}/commits?per_page=1&path={target}").body
        try:
            committed = dt.datetime.fromisoformat(json.loads(body)[0]["commit"]["committer"]["date"].replace("Z", "+00:00"))
        except (ValueError, KeyError, TypeError, IndexError) as exc:
            raise SourceError(State.SHAPE_CHANGED, f"commit data changed: {exc!r}") from exc
        age = (dt.datetime.fromisoformat(ctx.now) - committed).days
        if age > self.max_age_days:
            raise SourceError(State.STALE, f"the US list was last updated {age} days ago")

    def parse(self, ctx: Context, body: str) -> list[Record]:
        try:
            data = json.loads(body)
        except ValueError as exc:
            raise SourceError(State.SHAPE_CHANGED, "the US list is not JSON") from exc
        if not isinstance(data, dict) or data.get("statusCode") != 0:
            raise SourceError(State.STALE, "the US list holds a blocked response")
        return self._rows(ctx, data)


class XSyndication(Source):
    """Named accounts through the public embed timeline. No search, no login."""

    name, platform, host = "x_syndication", "x", "syndication.twitter.com"
    good_target, bad_target = "nasa", "this_user_not_real_zz91"
    required_metric = "likes"

    def fetch(self, ctx: Context, target: str) -> list[Record]:
        if not HANDLE_RE.fullmatch(target):
            raise SourceError(State.EMPTY, f"not an X handle: {target!r}")
        url = f"https://syndication.twitter.com/srv/timeline-profile/screen-name/{target}"
        return self.parse(ctx, ctx.client.get(self.host, url).body, target)

    def parse(self, ctx: Context, body: str, handle: str) -> list[Record]:
        match = NEXT_DATA_RE.search(body)
        if not match:
            raise SourceError(State.SHAPE_CHANGED, "embed page has no data block")
        try:
            entries = json.loads(match.group(1))["props"]["pageProps"]["timeline"]["entries"]
            return [self._tweet(ctx, e["content"]["tweet"], handle, i + 1)
                    for i, e in enumerate(entries) if e.get("type") == "tweet"]
        except (ValueError, KeyError, TypeError, AttributeError) as exc:
            raise SourceError(State.SHAPE_CHANGED, f"embed data changed: {exc!r}") from exc

    def _tweet(self, ctx: Context, tweet: dict, handle: str, position: int) -> Record:
        metrics = {"likes": tweet["favorite_count"], "position": position}
        user = tweet.get("user")
        if isinstance(user, dict) and isinstance(user.get("followers_count"), int):
            metrics["followers"] = user["followers_count"]
        for field, name in (("reply_count", "comments"), ("retweet_count", "shares"), ("quote_count", "quotes")):
            if isinstance(tweet.get(field), int):
                metrics[name] = tweet[field]
        return self.record(ctx, url=f"https://x.com{tweet['permalink']}", creator=handle, item_id=tweet["id_str"],
                           kind="post", text=tweet.get("full_text") or tweet.get("text") or "", metrics=metrics,
                           attrs={"created_at": tweet.get("created_at", "")})


def parse_uses(number: str, unit: str) -> int:
    """'17' 'K' -> 17000; '1,234' '' -> 1234; '1.2' 'M' -> 1200000. A decimal comma or odd number is refused."""
    if not PLAIN_NUMBER_RE.fullmatch(number) or (unit and "," in number):
        raise SourceError(State.SHAPE_CHANGED, f"cannot read the count {number!r}{unit}")
    return int(round(float(number.replace(",", "")) * SCALE[unit.lower()]))


class InstagramAudio(Source):
    """Public use count of a library song. Logged out, original audio shows no count."""

    name, platform, host = "instagram_audio", "instagram", "www.instagram.com"
    good_target, bad_target = "383951752211751", "1"
    required_metric = "uses"

    def fetch(self, ctx: Context, target: str) -> list[Record]:
        if not AUDIO_ID_RE.fullmatch(target):
            raise SourceError(State.EMPTY, f"not an audio id: {target!r}")
        url = f"https://www.instagram.com/reels/audio/{target}/"
        return self.parse(ctx, ctx.client.get(self.host, url).body, target, url)

    def parse(self, ctx: Context, body: str, audio_id: str, url: str) -> list[Record]:
        match = USES_RE.search(body)
        if not match:
            raise SourceError(State.EMPTY, f"no use count on the page for {audio_id}")
        title = TITLE_RE.search(body)
        return [self.record(ctx, url=url, creator="", item_id=audio_id, kind="sound",
                            text=title.group(1) if title else "", metrics={"uses": parse_uses(*match.groups())})]
