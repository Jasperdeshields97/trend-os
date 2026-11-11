"""Substack archives and LinkedIn public pages. Both publish these numbers to logged-out readers."""
from __future__ import annotations

import datetime as dt
import json
import re
from typing import Any
from urllib.parse import urlparse

from ..client import STOP_RATE
from ..records import Record
from ..states import SourceError, State
from .base import Context, Source

DOMAIN_RE = re.compile(r"[a-z0-9][a-z0-9.-]{0,80}\.[a-z]{2,}")
LINKEDIN_RE = re.compile(r"(company|in)/[A-Za-z0-9_%-]{1,100}")
LD_OPEN = '<script type="application/ld+json">'
LD_CLOSE = "</script>"
FOLLOWERS_RE = re.compile(r"(\d[\d,]*) followers")
PRIVATE_SUFFIXES = (".local", ".internal", ".lan", ".ts.net", ".nip.io", ".sslip.io", ".localhost", ".home.arpa")
NUMERIC_HOST_RE = re.compile(r"[\d.]+")
ARCHIVE_LIMIT = 25  # the archive answers 400 to 30, and to any offset


def _timestamp(value: Any) -> float | None:
    try:
        return dt.datetime.fromisoformat(str(value).replace("Z", "+00:00")).timestamp()
    except ValueError:
        return None


def is_public_domain(domain: str) -> bool:
    """A publication domain, and never a private or numeric name."""
    return bool(DOMAIN_RE.fullmatch(domain)) and not NUMERIC_HOST_RE.fullmatch(domain) and not domain.endswith(PRIVATE_SUFFIXES)


class SubstackArchive(Source):
    """Each publication's public archive. Likes are `reaction_count`. No subscriber count is public."""

    name, platform, host = "substack_archive", "substack", "substack"
    good_target, bad_target = "www.lennysnewsletter.com", "this-pub-not-real-zz91.substack.com"
    required_metric = "likes"

    def fetch(self, ctx: Context, target: str) -> list[Record]:
        if not is_public_domain(target):
            raise SourceError(State.EMPTY, f"not a publication domain: {target[:60]!r}")
        url = f"https://{target}/api/v1/archive?sort=new&limit={ARCHIVE_LIMIT}"
        response = ctx.client.get(self.host, url, check_host=False, stops=STOP_RATE)
        final_host = urlparse(response.final_url).hostname
        if final_host and not is_public_domain(final_host):
            raise SourceError(State.SHAPE_CHANGED, "the publication redirected to a private address")
        return self.parse(ctx, response.body, target)

    def parse(self, ctx: Context, body: str, domain: str) -> list[Record]:
        try:
            posts = json.loads(body)["posts"]
            return [self._post(ctx, p, domain, i + 1) for i, p in enumerate(posts)]
        except (ValueError, KeyError, TypeError, AttributeError) as exc:
            raise SourceError(State.SHAPE_CHANGED, f"archive changed: {exc!r}") from exc

    def _post(self, ctx: Context, post: dict, domain: str, position: int) -> Record:
        metrics: dict[str, float] = {"likes": post["reaction_count"], "position": position}
        if isinstance(post.get("comment_count"), int):
            metrics["comments"] = post["comment_count"]
        if isinstance(post.get("restacks"), int):
            metrics["shares"] = post["restacks"]
        posted = _timestamp(post.get("post_date"))
        if posted is not None:
            metrics["posted_ts"] = posted
        return self.record(ctx, url=post["canonical_url"], creator=domain, item_id=str(post["id"]), kind="post",
                           text=post.get("title") or "", metrics=metrics, attrs={"audience": str(post.get("audience", ""))})


def ld_blocks(body: str) -> list[dict]:
    """Every schema.org node on a page. A block that does not parse is skipped."""
    nodes: list[dict] = []
    start = body.find(LD_OPEN)
    while start != -1:
        end = body.find(LD_CLOSE, start)
        if end == -1:
            break
        nodes.extend(_nodes(body[start + len(LD_OPEN):end]))
        start = body.find(LD_OPEN, end)
    return nodes


def _nodes(raw: str) -> list[dict]:
    try:
        data = json.loads(raw)
    except (ValueError, RecursionError):
        return []
    found = data.get("@graph", [data]) if isinstance(data, dict) else data
    return [n for n in found if isinstance(n, dict)] if isinstance(found, list) else []


def interaction_counts(node: dict) -> dict[str, float]:
    """Read schema.org counters into likes and comments."""
    stats = node.get("interactionStatistic", [])
    counts: dict[str, float] = {}
    for stat in stats if isinstance(stats, list) else [stats]:
        if isinstance(stat, dict) and isinstance(stat.get("userInteractionCount"), int):
            kind = str(stat.get("interactionType", ""))
            name = "likes" if "LikeAction" in kind else "comments" if "CommentAction" in kind else ""
            if name:
                counts[name] = stat["userInteractionCount"]
    return counts


class LinkedInPages(Source):
    """A public page's last posts, from the schema.org data it publishes. About 10 posts a page."""

    name, platform, host = "linkedin_pages", "linkedin", "www.linkedin.com"
    good_target, bad_target = "company/anthropicresearch", "company/this-company-not-real-zz91"
    required_metric = "likes"

    def fetch(self, ctx: Context, target: str) -> list[Record]:
        if not LINKEDIN_RE.fullmatch(target):
            raise SourceError(State.EMPTY, f"not a LinkedIn page: {target[:60]!r}")
        return self.parse(ctx, ctx.client.get(self.host, f"https://www.linkedin.com/{target}").body, target)

    def parse(self, ctx: Context, body: str, target: str) -> list[Record]:
        nodes = ld_blocks(body)
        if not nodes:
            raise SourceError(State.SHAPE_CHANGED, "page has no schema.org data")
        match = FOLLOWERS_RE.search(body)
        followers = int(match.group(1).replace(",", "")) if match else None
        posts = [n for n in nodes if n.get("@type") == "SocialMediaPosting" and isinstance(n.get("url"), str)]
        return [self._post(ctx, n, target, i + 1, followers) for i, n in enumerate(posts)]

    def _post(self, ctx: Context, node: dict, target: str, position: int, followers: int | None) -> Record:
        metrics: dict[str, float] = {**interaction_counts(node), "position": position}
        posted = _timestamp(node.get("datePublished"))
        if posted is not None:
            metrics["posted_ts"] = posted
        if followers is not None:
            metrics["followers"] = followers
        url = node["url"].split("?", 1)[0]
        return self.record(ctx, url=url, creator=target, item_id=url.rsplit("/", 1)[-1], kind="post",
                           text=str(node.get("text") or node.get("headline") or ""), metrics=metrics)
