"""Instagram from the box, logged out, through the embed pages Instagram publishes for other sites.

Tested from the box on 2026-11-11: the post embed page gave likes, comments, views and the owner's followers for 10 of
10 posts, with no login wall. The profile page itself is behind a login wall. The profile embed gives follower and post
counts in a plain browser, but no post list. So posts are read only when their link is known: saved, imported, listed
in config, or seen before. A creator's list of recent posts cannot be read logged out.
"""
from __future__ import annotations

import datetime as dt
import json
import re
from pathlib import Path
from typing import Any, Iterable
from urllib.parse import urlparse

from .. import boards
from ..client import STOP_ALL, STOP_RATE
from ..records import Record
from ..states import SourceError, State
from ..store import Store
from .base import Context, Source
from .browser_pages import HANDLE_RE, BrowserSource, number, valid_handle

EMBED_HOST = "instagram:embed"  # its own budget, apart from the audio pages on www.instagram.com
CODE_RE = re.compile(r"[A-Za-z0-9_-]{6,40}")
POST_URL_RE = re.compile(r"https://www\.instagram\.com/(?:[A-Za-z0-9_.]{1,40}/)?(?:p|reels?|tv)/([A-Za-z0-9_-]{6,40})(?:[/?#].*)?")
CONTEXT_RE = re.compile(r'"contextJSON"\s*:\s*')
PROFILE_RE = re.compile(r"([\d.,]+[KkMmBb]?) followers\s*•\s*([\d.,]+[KkMmBb]?) posts")
PROFILE_GONE = "profile may have been removed"
SITE_NAME = "Instagram"
MAX_COUNT = 10**12
KNOWN_DAYS = 40
MAX_KNOWN = 400


def _int(value: object) -> float | None:
    """A count is a whole number. A bool, a fraction, a string or an absurd size is not."""
    if type(value) is float and value.is_integer():
        value = int(value)
    return float(value) if type(value) is int and 0 <= value <= MAX_COUNT else None


def _path(data: Any, *keys: str) -> Any:
    for key in keys:
        data = data.get(key) if isinstance(data, dict) else None
    return data


def embed_media(body: str) -> dict[str, Any]:
    """The post data inside an embed page. Only a null context means no such public post; any other gap is a change."""
    matches = list(CONTEXT_RE.finditer(body))
    if len(matches) != 1:
        raise SourceError(State.SHAPE_CHANGED, f"embed page has {len(matches)} contextJSON blocks, expected 1")
    match = matches[0]
    try:
        raw, _ = json.JSONDecoder().raw_decode(body, match.end())
        if raw is None:
            raise SourceError(State.EMPTY, "no such public post")
        context = json.loads(raw) if isinstance(raw, str) else raw
    except (ValueError, RecursionError) as exc:
        raise SourceError(State.SHAPE_CHANGED, "contextJSON did not parse") from exc
    media = _path(context, "gql_data", "shortcode_media")
    if not isinstance(media, dict):
        raise SourceError(State.SHAPE_CHANGED, "contextJSON has no shortcode_media")
    return media


def post_numbers(media: dict[str, Any]) -> dict[str, Any]:
    """Creator, caption and counts. A hidden like count is left out, never read as zero."""
    raw_owner = media.get("owner")
    owner: dict[str, Any] = raw_owner if isinstance(raw_owner, dict) else {}
    name = owner.get("username")
    handle = name if isinstance(name, str) and HANDLE_RE.fullmatch(name) else ""
    edges = _path(media, "edge_media_to_caption", "edges")
    caption = _path(edges[0], "node", "text") if isinstance(edges, list) and edges else ""
    metrics = {name: value for name, value in (
        ("likes", _int(_path(media, "edge_liked_by", "count"))), ("comments", _int(_path(media, "edge_media_to_comment", "count"))),
        ("views", _int(media.get("video_view_count"))), ("followers", _int(_path(owner, "edge_followed_by", "count"))),
        ("posted_ts", _int(media.get("taken_at_timestamp")))) if value is not None}
    product = media.get("product_type")
    kind = product[:20] if isinstance(product, str) else ""
    # A page with none of the known fields has changed shape. With some present, missing counts are hidden, not zero.
    known_fields = any(key in media for key in ("edge_liked_by", "video_view_count", "edge_media_to_comment", "is_video"))
    return {"creator": handle, "text": caption if isinstance(caption, str) else "", "metrics": metrics, "product_type": kind,
            "known_fields": known_fields, "sound": sound_attrs(media.get("clips_music_attribution_info"))}


def sound_attrs(info: object) -> dict[str, str]:
    """The reel's sound as the embed names it. Original audio is marked, so it is never counted as a song."""
    if not isinstance(info, dict) or not isinstance(info.get("song_name"), str) or not info["song_name"].strip():
        return {}
    attrs = {"sound": info["song_name"].strip()[:200]}
    if isinstance(info.get("artist_name"), str) and info["artist_name"].strip():
        attrs["sound_artist"] = info["artist_name"].strip()[:200]
    if info.get("uses_original_audio") is True:
        attrs["sound_original"] = "1"
    return attrs


def fetch_embed(ctx: Context, code: str, stops: str = STOP_ALL) -> dict[str, Any]:
    """Read one post embed. A login redirect stops the host (unless stops says not to); a missing post is EMPTY."""
    if not CODE_RE.fullmatch(code):
        raise SourceError(State.EMPTY, f"not a post code: {code[:60]!r}")
    url = f"https://www.instagram.com/p/{code}/embed/captioned/"
    response = ctx.client.get(EMBED_HOST, url, check_host=False, stops=stops)
    final = urlparse(response.final_url)
    if final.hostname != "www.instagram.com" or "/embed" not in final.path:
        raise SourceError(State.SHAPE_CHANGED, f"embed redirected to {final.hostname}{final.path[:40]}")
    return post_numbers(embed_media(response.body))


class InstagramEmbed(Source):
    """Likes, comments, views and followers for known posts. Re-read daily, so growth shows between snapshots."""

    name, platform, host = "instagram_embed", "instagram", EMBED_HOST
    good_target, bad_target = "DboBZGQuVpg", "Zz9zZz9zZz9"  # a Sam Sulek reel; a made-up code
    required_metric = "likes"

    def fetch(self, ctx: Context, target: str) -> list[Record]:
        post = fetch_embed(ctx, target)
        if not post["creator"]:
            raise SourceError(State.SHAPE_CHANGED, f"post {target} has no owner")
        if "likes" not in post["metrics"] and "views" not in post["metrics"]:
            state = State.EMPTY if post["known_fields"] else State.SHAPE_CHANGED
            raise SourceError(state, f"post {target} shows no likes or views")
        return [self.record(ctx, url=f"https://www.instagram.com/p/{target}/", creator=post["creator"], item_id=target, kind="post",
                            text=post["text"], metrics=post["metrics"],
                            attrs={**({"product_type": post["product_type"]} if post["product_type"] else {}), **post["sound"]})]


class BrowserInstagramProfile(BrowserSource):
    """Follower and post counts from the profile embed, in a plain browser on the box. It shows no post list."""

    name, platform, host = "browser_instagram_profile", "instagram", "browser:instagram"
    good_target, bad_target = "natgeo", "this_user_not_real_zz91"
    required_metric = "followers"

    def fetch(self, ctx: Context, target: str) -> list[Record]:
        if not valid_handle(target) or len(target) > 30:
            raise SourceError(State.EMPTY, f"not a handle: {target[:60]!r}")
        url = f"https://www.instagram.com/{target}/embed/"
        page = self.open_page(ctx, url, target)
        text = re.sub(r"\s+", " ", str(page.get("text", "")))
        if PROFILE_GONE in text:
            raise SourceError(State.EMPTY, f"no such public profile: {target}")
        if not text.replace(SITE_NAME, "").strip():
            # HTTP 200 with only the site name: Instagram withheld the profile. Seen from the box on 2026-11-11.
            self._stop(ctx, State.BLOCKED, f"profile embed for {target} came back empty")
        match = PROFILE_RE.search(text)
        counts = [number(group) for group in match.groups()] if match else []
        if not counts or any(value is None for value in counts):
            raise SourceError(State.SHAPE_CHANGED, f"profile embed for {target} has no counts")
        return [self.record(ctx, url=f"https://www.instagram.com/{target}/", creator=target, item_id=target.lower(), kind="profile",
                            text=text[:300], metrics={"followers": counts[0] or 0.0, "posts": counts[1] or 0.0})]


def code_of(url: str) -> str | None:
    match = POST_URL_RE.fullmatch(url)
    return match.group(1) if match else None


def known_codes(root: Path, now: dt.datetime, configured: Iterable[str] = ()) -> tuple[str, ...]:
    """Post codes to re-read: configured ones, saved links on boards, and posts seen in the last KNOWN_DAYS days."""
    codes: dict[str, None] = dict.fromkeys(c for c in configured if CODE_RE.fullmatch(c))
    for row in boards.list_boards(root):
        if not row.get("corrupt"):
            for item in boards.show(root, row["slug"])["items"]:
                code = code_of(str(item.get("url", "")))
                if code:
                    codes[code] = None
    seen = {code_of(r.url) or (r.item_id if CODE_RE.fullmatch(r.item_id) else "")
            for r in Store(root).read(now, KNOWN_DAYS) if r.platform == "instagram" and r.kind == "post"}
    for code in sorted(seen - {""}):  # a stable order, so the daily rotation walks every post in turn
        codes[code] = None
    return tuple(codes)[:MAX_KNOWN]


def enrich_reader(ctx: Context, code: str) -> dict[str, Any]:
    """For saved links: the same numbers. Only a 429 stops the host: one private saved post must not park it.
    A block still closes the host for the rest of this pass (enrich._read_one)."""
    post = fetch_embed(ctx, code, stops=STOP_RATE)
    return {"scraped_text": post["text"], "creator": post["creator"], **post["metrics"]}
