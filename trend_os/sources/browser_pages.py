"""Public pages read in a plain browser. No stealth, no spoofing, no proxy. A wall or challenge stops the source for the day."""
from __future__ import annotations

import json
import os
import re
import uuid
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

from ..records import Record
from ..states import PartialRead, SourceError, State
from ..transport import Completed
from .base import Context, Source
from .video import classify

SCRIPT = Path(__file__).resolve().parent.parent / "browser" / "read_page.mjs"
AGENT_EVAL = ('JSON.stringify({status:200,final_url:location.href,title:document.title,meta:Object.fromEntries([...document.querySelectorAll('
              '"meta[property^=\\"og:\\"]")].map(e=>[e.getAttribute("property"),e.content])),links:[...new Set([...document.querySelectorAll("a[href]")]'
              '.map(a=>a.href))].slice(0,200),text:(document.body.innerText||"").slice(0,12000)})')
RUN_TIMEOUT_S = 90
WALL_PATHS = ("/accounts/login", "/login", "/challenge", "/authwall", "/checkpoint")
CHALLENGE_TITLES = ("just a moment", "attention required", "security check")
HANDLE_RE = re.compile(r"[A-Za-z0-9_.]{1,40}")
NUMBER_RE = re.compile(r"(\d[\d.,]*)([KkMmBb]?)")
SCALE = {"": 1, "k": 1_000, "m": 1_000_000, "b": 1_000_000_000}
THREADS_POST_RE = re.compile(r"https://www\.threads\.(?:com|net)/@([\w.]+)/post/[\w-]+")
IG_POST_RE = re.compile(r"https://www\.instagram\.com/(?:([\w.]+)/)?(?:p|reel)/([\w-]+)/?")
TIME_LINE_RE = re.compile(r"\d+[smhdw]|\d{2}/\d{2}/\d{2}")
IG_COUNTS_RE = re.compile(r"([\d.,]+[KkMmBb]?) Followers, ([\d.,]+[KkMmBb]?) Following, ([\d.,]+[KkMmBb]?) Posts")
THREADS_FOLLOWERS_RE = re.compile(r"([\d.,]+[KkMmBb]?) followers")
MAX_POSTS = 12
COUNTS_PER_THREADS_POST = 4


def number(text: str) -> float | None:
    """Read '2.3K' or '1,234'. Anything else, including a decimal comma, is None."""
    match = NUMBER_RE.fullmatch(text.strip())
    if not match or ("," in match.group(1) and match.group(2)):
        return None
    try:
        return float(match.group(1).replace(",", "")) * SCALE[match.group(2).lower()]
    except ValueError:
        return None


def valid_handle(handle: str) -> bool:
    return HANDLE_RE.fullmatch(handle) is not None and set(handle) != {"."}


def _load(done: Completed) -> dict:
    if done.returncode != 0:
        raise SourceError(State.UNREACHABLE, f"browser exit {done.returncode}: {done.stderr.strip()[:120]}")
    try:
        data = json.loads(done.stdout)
        data = json.loads(data) if isinstance(data, str) else data
    except (ValueError, RecursionError) as exc:
        raise SourceError(State.SHAPE_CHANGED, "browser output was not JSON") from exc
    if not isinstance(data, dict):
        raise SourceError(State.SHAPE_CHANGED, "browser output had the wrong shape")
    return data


def read_browser(ctx: Context, url: str) -> dict:
    """Open one page. TREND_OS_BROWSER picks the engine; both are plain, logged-out browsers."""
    if os.environ.get("TREND_OS_BROWSER") == "agent-browser":
        base = ["agent-browser", "--session", f"trend-os-{uuid.uuid4().hex[:8]}"]  # a fresh session each page: nothing carries over
        try:
            opened = ctx.runner.run([*base, "open", url], RUN_TIMEOUT_S)
            if opened.returncode != 0:
                raise SourceError(State.UNREACHABLE, "the browser could not open the page")
            ctx.runner.run([*base, "wait", "5000"], 20)
            return _load(ctx.runner.run([*base, "eval", AGENT_EVAL], 30))
        finally:
            ctx.runner.run([*base, "close"], 20)
    return _load(ctx.runner.run(["node", str(SCRIPT), url], RUN_TIMEOUT_S))


class BrowserSource(Source):
    """Shared handling: a refusal, wall or challenge stops the host; a missing name is only missing."""

    def open_page(self, ctx: Context, url: str, target: str) -> dict:
        with ctx.client.limiter.slot(self.host):
            page = read_browser(ctx, url)
        self._judge(ctx, page, target)
        return page

    def _judge(self, ctx: Context, page: dict, target: str) -> None:
        status = page.get("status")
        title = str(page.get("title", "")).lower()
        final = str(page.get("final_url", ""))
        if status == 429:
            self._stop(ctx, State.RATE_LIMITED, "429")
        if status in (401, 403, 999) or any(t in title for t in CHALLENGE_TITLES):
            self._stop(ctx, State.BLOCKED, f"refused or challenged ({status})")
        if final.startswith("chrome-error://"):
            raise SourceError(State.UNREACHABLE, "the browser could not load the page")
        if urlparse(final).path.startswith(WALL_PATHS):
            if target == self.bad_target:
                raise SourceError(State.EMPTY, "the control redirected to login")
            self._stop(ctx, State.BLOCKED, "login wall")
        if status == 404:
            raise SourceError(State.EMPTY, "page not found")

    def _stop(self, ctx: Context, state: State, why: str) -> None:
        ctx.client.limiter.stop(self.host, state)
        raise SourceError(state, why)


def _post_text(body: list[str], handle: str) -> str:
    """The lines after the post's author line, without its time stamp. No author line means the page changed."""
    lowered = [line.lower() for line in body]
    if handle.lower() not in lowered:
        raise SourceError(State.SHAPE_CHANGED, "a post has no author line, so it cannot be paired safely")
    start = len(lowered) - 1 - lowered[::-1].index(handle.lower())
    return " ".join(line for line in body[start + 1:] if not TIME_LINE_RE.fullmatch(line))


def split_threads_posts(text: str, handle: str) -> list[tuple[str, list[float]]]:
    """Each post on a Threads profile ends in four count lines: likes, replies, reposts, shares."""
    lines = [line.strip() for line in text.split("\n")]
    posts: list[tuple[str, list[float]]] = []
    body: list[str] = []
    index = 0
    while index < len(lines):
        run = [number(line) for line in lines[index:index + COUNTS_PER_THREADS_POST]]
        if len(run) == COUNTS_PER_THREADS_POST and all(value is not None for value in run):
            posts.append((_post_text(body, handle), [v for v in run if v is not None]))
            body = []
            index += COUNTS_PER_THREADS_POST
            continue
        if lines[index]:
            body.append(lines[index])
        index += 1
    return posts


class BrowserThreads(BrowserSource):
    """About 5 recent posts per profile with like counts. Runs from the box."""

    name, platform, host = "browser_threads", "threads", "browser:threads"
    good_target, bad_target = "zuck", "this_user_not_real_zz91"
    required_metric = "likes"

    def fetch(self, ctx: Context, target: str) -> list[Record]:
        if not valid_handle(target):
            raise SourceError(State.EMPTY, f"not a handle: {target[:60]!r}")
        return self.parse(ctx, self.open_page(ctx, f"https://www.threads.com/@{target}", target), target)

    def parse(self, ctx: Context, page: dict, handle: str) -> list[Record]:
        try:
            matches = [THREADS_POST_RE.fullmatch(str(link)) for link in dict.fromkeys(page["links"])]
            links = [m.group(0) for m in matches if m and m.group(1).lower() == handle.lower()]
            posts = split_threads_posts(page["text"], handle)
        except (KeyError, TypeError, AttributeError) as exc:
            raise SourceError(State.SHAPE_CHANGED, f"page data changed: {exc!r}") from exc
        if len(posts) != len(links):
            raise SourceError(State.SHAPE_CHANGED, f"{len(posts)} posts but {len(links)} links: cannot pair them safely")
        match = THREADS_FOLLOWERS_RE.search(page["text"])
        followers = number(match.group(1)) if match else None
        audience = {"followers": followers} if followers is not None else {}
        return [self.record(ctx, url=link, creator=handle, item_id=link.rsplit("/", 1)[-1], kind="post", text=text,
                            metrics={"likes": counts[0], "comments": counts[1], "shares": counts[2], "position": i + 1, **audience})
                for i, (link, (text, counts)) in enumerate(zip(links, posts))]


class BrowserInstagram(BrowserSource):
    """Profile size and recent posts. Instagram walls the box, so this runs from a home connection with `browse`."""

    name, platform, host = "browser_instagram", "instagram", "browser:instagram"
    good_target, bad_target = "natgeo", "this_user_not_real_zz91"
    required_metric = "followers"

    def fetch(self, ctx: Context, target: str) -> list[Record]:
        if not valid_handle(target):
            raise SourceError(State.EMPTY, f"not a handle: {target[:60]!r}")
        url = f"https://www.instagram.com/{target}/"
        page = self.open_page(ctx, url, target)
        profile = self.parse_profile(ctx, page, target, url)
        if target in (self.good_target, self.bad_target):
            return [profile]  # the health check reads the profile only
        return [profile, *self._posts(ctx, page, target, profile)]

    def parse_profile(self, ctx: Context, page: dict, handle: str, url: str) -> Record:
        meta = page.get("meta")
        description = str(meta.get("og:description", "")) if isinstance(meta, dict) else ""
        match = IG_COUNTS_RE.search(description)
        counts = [number(group) for group in match.groups()] if match else []
        if not counts or any(value is None for value in counts):
            raise SourceError(State.EMPTY, f"no profile counts for {handle}")
        return self.record(ctx, url=url, creator=handle, item_id=handle.lower(), kind="profile", text=description[:300],
                           metrics={"followers": counts[0] or 0, "following": counts[1] or 0, "posts": counts[2] or 0})

    def _codes(self, page: dict, handle: str) -> list[str]:
        """Post codes on this profile. A link naming another account is a suggestion, not this creator's post."""
        links = page.get("links")
        matches = [IG_POST_RE.fullmatch(str(link)) for link in (links if isinstance(links, list) else [])]
        return list(dict.fromkeys(m.group(2) for m in matches if m and (m.group(1) is None or m.group(1).lower() == handle.lower())))

    def _posts(self, ctx: Context, page: dict, handle: str, profile: Record) -> list[Record]:
        """Read each post. The first block ends the read at once and keeps what was already read."""
        codes = self._codes(page, handle)[:MAX_POSTS]
        if not codes:
            raise PartialRead(State.EMPTY, f"profile read but no post links for {handle}", [profile])
        records: list[Record] = []
        for position, code in enumerate(codes, start=1):
            try:
                data = self._post_data(ctx, code)
            except SourceError as exc:
                raise PartialRead(exc.state, exc.detail, [profile, *records]) from exc
            if data is not None and isinstance(data.get("like_count"), int) and not isinstance(data.get("like_count"), bool):
                records.append(self._post(ctx, data, code, handle, profile.metrics["followers"], position))
        if len(records) * 2 < len(codes):
            raise PartialRead(State.EMPTY, f"read {len(records)} of {len(codes)} posts for {handle}", [profile, *records])
        return records

    def _post_data(self, ctx: Context, code: str) -> dict[str, Any] | None:
        """Likes are hidden on the logged-out post page, so yt-dlp reads them, with no retries. A block stops the source."""
        args = ["yt-dlp", "--ignore-config", "--no-cache-dir", "--no-warnings", "--skip-download", "--retries", "0", "--extractor-retries", "0",
                "-J", "--", f"https://www.instagram.com/p/{code}/"]
        with ctx.client.limiter.slot(self.host):
            done = ctx.runner.run(args, RUN_TIMEOUT_S)
        if done.returncode != 0:
            error = classify(done.stderr)
            if error.state in (State.BLOCKED, State.RATE_LIMITED):
                self._stop(ctx, error.state, "yt-dlp was refused")
            return None
        try:
            data = json.loads(done.stdout)
        except (ValueError, RecursionError):
            return None
        return data if isinstance(data, dict) else None

    def _post(self, ctx: Context, data: dict, code: str, handle: str, followers: float, position: int) -> Record:
        metrics: dict[str, float] = {"likes": data["like_count"], "followers": followers, "position": position}
        for field, name in (("comment_count", "comments"), ("view_count", "views"), ("timestamp", "posted_ts")):
            if isinstance(data.get(field), (int, float)) and not isinstance(data.get(field), bool):
                metrics[name] = data[field]
        return self.record(ctx, url=f"https://www.instagram.com/p/{code}/", creator=handle, item_id=code, kind="post",
                           text=str(data.get("description") or data.get("title") or "")[:2000], metrics=metrics)
