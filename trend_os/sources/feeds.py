"""Public feeds: Google Trends RSS, Apple Music charts, Reddit RSS."""
from __future__ import annotations

import json
from urllib.parse import quote_plus

from ..records import Record
from ..states import SourceError, State
from .base import Context, Source, parse_xml

HT = "{https://trends.google.com/trending/rss}"
ATOM = "{http://www.w3.org/2005/Atom}"


class GoogleTrends(Source):
    name, platform, host = "google_trends", "google", "trends.google.com"
    good_target, bad_target = "US", "ZZZZ"

    def fetch(self, ctx: Context, target: str) -> list[Record]:
        response = ctx.client.get(self.host, f"https://trends.google.com/trending/rss?geo={target}")
        return self.parse(ctx, response.body, target)

    def parse(self, ctx: Context, body: str, geo: str) -> list[Record]:
        channel = parse_xml(body).find("channel")
        if channel is None:
            raise SourceError(State.SHAPE_CHANGED, "RSS has no channel")
        out = []
        for item in channel.findall("item"):
            title = (item.findtext("title") or "").strip()
            if not title:
                raise SourceError(State.SHAPE_CHANGED, "trend item has no title")
            traffic = (item.findtext(f"{HT}approx_traffic") or "").strip()
            url = f"https://trends.google.com/trends/explore?geo={geo}&q={quote_plus(title)}"
            out.append(self.record(ctx, url=url, creator="", item_id=f"{geo}:{title.lower()}", kind="query",
                                   text=title, attrs={"traffic": traffic, "geo": geo}))
        return out


class AppleCharts(Source):
    name, platform, host = "apple_charts", "apple_music", "rss.marketingtools.apple.com"
    good_target, bad_target = "us", "us/music/most-played/5/nosuchkind"

    def fetch(self, ctx: Context, target: str) -> list[Record]:
        path = f"{target}.json" if "/" in target else f"{target}/music/most-played/50/songs.json"
        url = f"https://rss.marketingtools.apple.com/api/v2/{path}"
        return self.parse(ctx, ctx.client.get(self.host, url).body, target)

    def parse(self, ctx: Context, body: str, storefront: str) -> list[Record]:
        try:
            results = json.loads(body)["feed"]["results"]
            return [self.record(ctx, url=r["url"], creator=r["artistName"], item_id=f"{storefront}:{r['id']}",
                                kind="sound", text=f"{r['name']} - {r['artistName']}", metrics={"position": i + 1},
                                attrs={"storefront": storefront}) for i, r in enumerate(results)]
        except (ValueError, KeyError, TypeError) as exc:
            raise SourceError(State.SHAPE_CHANGED, f"chart feed changed: {exc!r}") from exc


class RedditRss(Source):
    name, platform, host = "reddit_rss", "reddit", "www.reddit.com"
    good_target, bad_target = "Fitness", "this_sub_should_not_exist_zz"

    def fetch(self, ctx: Context, target: str) -> list[Record]:
        url = f"https://www.reddit.com/r/{target}/top.rss?t=week&limit=25"
        return self.parse(ctx, ctx.client.get(self.host, url).body, target)

    def parse(self, ctx: Context, body: str, sub: str) -> list[Record]:
        root = parse_xml(body)
        if root.tag != f"{ATOM}feed":
            raise SourceError(State.SHAPE_CHANGED, f"not an Atom feed: {root.tag}")
        out = []
        for position, entry in enumerate(root.findall(f"{ATOM}entry"), start=1):
            link = entry.find(f"{ATOM}link")
            item_id = entry.findtext(f"{ATOM}id") or ""
            title = entry.findtext(f"{ATOM}title") or ""
            if link is None or not item_id or not title:
                raise SourceError(State.SHAPE_CHANGED, "Reddit entry is missing a link, id or title")
            out.append(self.record(ctx, url=link.get("href", ""), creator=f"r/{sub}", item_id=item_id, kind="post",
                                   text=title, metrics={"position": position},
                                   attrs={"published": entry.findtext(f"{ATOM}published") or ""}))
        return out
