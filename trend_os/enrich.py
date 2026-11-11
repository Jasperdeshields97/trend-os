"""Fills in saved links with what their public pages show. It only fetches URLs it rebuilds from strict patterns."""
from __future__ import annotations

import json
import logging
import re
from pathlib import Path
from typing import Callable

from . import boards
from .client import STOP_NONE
from .sources.base import Context
from .sources.publishing import interaction_counts, ld_blocks
from .sources.threads import og_tags
from .states import LimiterRefused, SourceError, State

log = logging.getLogger(__name__)
X_RE = re.compile(r"https://(?:www\.)?(?:x|twitter)\.com/([A-Za-z0-9_]{1,30})/status/(\d{1,25})(?:[/?#].*)?")
THREADS_RE = re.compile(r"https://www\.threads\.(?:com|net)/@([A-Za-z0-9_.]{1,40})/post/([A-Za-z0-9_-]{1,40})(?:[/?#].*)?")
LINKEDIN_RE = re.compile(r"https://www\.linkedin\.com/posts/([A-Za-z0-9_%-]{1,300})(?:[/?#].*)?")
INSTAGRAM_RE = re.compile(r"https://www\.instagram\.com/(?:[A-Za-z0-9_.]{1,40}/)?(reels?|p|tv)/([A-Za-z0-9_-]{5,40})(?:[/?#].*)?")
MAX_PER_RUN = 20
MAX_TRIES = 3
YTDLP_TIMEOUT_S = 90
TEXT_MAX = 2000
KEEP_TEXT = ("scraped_text", "creator")
KEEP_NUMBERS = ("followers", "likes", "comments", "shares", "views")


def _x(ctx: Context, match: re.Match[str]) -> dict:
    url = f"https://api.fxtwitter.com/{match.group(1)}/status/{match.group(2)}"
    try:
        tweet = json.loads(ctx.client.get("api.fxtwitter.com", url, stops=STOP_NONE).body)["tweet"]
        author = tweet.get("author") or {}
        return {"scraped_text": str(tweet.get("text") or ""), "creator": str(author.get("screen_name") or ""), "followers": author.get("followers"),
                "likes": tweet.get("likes"), "comments": tweet.get("replies"), "shares": tweet.get("retweets"), "views": tweet.get("views")}
    except (ValueError, KeyError, TypeError, AttributeError) as exc:
        raise SourceError(State.SHAPE_CHANGED, f"post data changed: {exc!r}") from exc


def _threads(ctx: Context, match: re.Match[str]) -> dict:
    url = f"https://www.threads.com/@{match.group(1)}/post/{match.group(2)}"
    text = og_tags(ctx.client.get("www.threads.com", url, login_is_missing=True, stops=STOP_NONE).body).get("description")
    if not text:
        raise SourceError(State.EMPTY, "no text on the post page")
    return {"scraped_text": text, "creator": match.group(1)}


def _linkedin(ctx: Context, match: re.Match[str]) -> dict:
    body = ctx.client.get("www.linkedin.com", f"https://www.linkedin.com/posts/{match.group(1)}", stops=STOP_NONE).body
    node = next((n for n in ld_blocks(body) if n.get("@type") == "SocialMediaPosting"), None)
    if node is None:
        raise SourceError(State.SHAPE_CHANGED, "post page has no schema.org data")
    author = node.get("author")
    name = author.get("name") if isinstance(author, dict) else ""
    return {"scraped_text": str(node.get("headline") or node.get("text") or ""), "creator": str(name or ""), **interaction_counts(node)}


def _instagram(ctx: Context, match: re.Match[str]) -> dict:
    url = f"https://www.instagram.com/{match.group(1)}/{match.group(2)}/"
    args = ["yt-dlp", "--ignore-config", "--no-cache-dir", "--no-warnings", "--skip-download", "-J", "--", url]
    with ctx.client.limiter.slot("www.instagram.com"):
        done = ctx.runner.run(args, YTDLP_TIMEOUT_S)
    if done.returncode != 0:
        raise SourceError(State.EMPTY, "the post could not be read logged out")
    try:
        data = json.loads(done.stdout)
        return {"scraped_text": str(data.get("description") or data.get("title") or ""), "creator": str(data.get("channel") or data.get("uploader") or ""),
                "likes": data.get("like_count"), "comments": data.get("comment_count"), "views": data.get("view_count")}
    except (ValueError, AttributeError) as exc:
        raise SourceError(State.SHAPE_CHANGED, "post data changed") from exc


ROUTES: tuple[tuple[re.Pattern[str], str, Callable[[Context, re.Match[str]], dict]], ...] = (
    (X_RE, "api.fxtwitter.com", _x), (THREADS_RE, "www.threads.com", _threads), (LINKEDIN_RE, "www.linkedin.com", _linkedin),
    (INSTAGRAM_RE, "www.instagram.com", _instagram))


def host_for(url: str) -> str | None:
    return next((host for pattern, host, _ in ROUTES if pattern.fullmatch(url)), None)


def _clean(page: dict) -> dict:
    """Keep only short text and plain numbers from what a page returned."""
    text = {k: page[k][:TEXT_MAX] for k in KEEP_TEXT if isinstance(page.get(k), str) and page[k]}
    numbers = {k: page[k] for k in KEEP_NUMBERS if isinstance(page.get(k), (int, float)) and not isinstance(page.get(k), bool)}
    return {**text, **numbers}


def read_page(ctx: Context, url: str) -> dict | None:
    """Public details for a saved link, or None when its site has no route. Raises SourceError on failure."""
    for pattern, _, reader in ROUTES:
        match = pattern.fullmatch(url)
        if match:
            return _clean(reader(ctx, match))
    return None


def _tries(item: dict) -> int:
    tries = item.get("page_tries", 0)
    return tries if isinstance(tries, int) else MAX_TRIES


def _pending(root: Path) -> list[tuple[str, dict]]:
    out = []
    for row in boards.list_boards(root):
        if not row.get("corrupt"):
            out += [(row["slug"], i) for i in boards.show(root, row["slug"])["items"]
                    if not i.get("stats") and not i.get("page") and _tries(i) < MAX_TRIES and host_for(i["url"])]
    return out


def enrich_boards(root: Path, ctx: Context, limit: int = MAX_PER_RUN) -> dict[str, int]:
    """Fill in up to `limit` saved links. A failure is counted and retried on a later run, up to MAX_TRIES."""
    counts = {"filled": 0, "failed": 0, "skipped": 0}
    closed: set[str] = set()
    for slug, item in _pending(root):
        host = host_for(item["url"]) or ""
        if host in closed or counts["filled"] + counts["failed"] >= limit:
            counts["skipped"] += 1
            continue
        _read_one(root, ctx, slug, item, host, closed, counts)
    return counts


def _read_one(root: Path, ctx: Context, slug: str, item: dict, host: str, closed: set[str], counts: dict[str, int]) -> None:
    """Read one link. A limit or budget closes that host for this run and costs the link nothing."""
    try:
        page = read_page(ctx, item["url"])
    except LimiterRefused:
        closed.add(host)
        counts["skipped"] += 1
        return
    except SourceError as exc:
        log.warning("could not read a saved link: %s", exc.state.value)
        counts["failed"] += 1
        if exc.state is State.RATE_LIMITED:
            closed.add(host)
        else:
            boards.set_page(root, slug, item["id"], None)
        return
    except Exception:  # noqa: BLE001 - a changed page must not stop the digest
        log.exception("reading a saved link failed")
        counts["failed"] += 1
        boards.set_page(root, slug, item["id"], None)
        return
    counts["filled" if page else "failed"] += 1
    boards.set_page(root, slug, item["id"], page)
