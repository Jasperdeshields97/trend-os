"""Instagram through Meta's official Graph API: Business Discovery.

It reads public Business and Creator accounts only: profile size, and recent posts with likes, comments and views.
It needs a token Jasper connects himself (see the README). With no token the source is off. The token never goes into
a command line, a log line or a record: curl reads it from a private config file that is deleted after each call.
"""
from __future__ import annotations

import datetime as dt
import json
import os
import re
import tempfile
from typing import Any, Sequence
from urllib.parse import quote

from ..meta_auth import MetaCredentials
from ..records import Record
from ..states import PartialRead, SourceError, State
from ..transport import MARKER, MAX_BYTES, TIMEOUT_S, USER_AGENT, parse_curl_output
from .base import Context, Source
from .threads import HANDLE_RE

GRAPH_VERSION = "v27.0"
GRAPH_HOST = "graph.facebook.com"
MEDIA_PER_CREATOR = 25
MEDIA_FIELDS = "id,caption,like_count,comments_count,view_count,timestamp,permalink,media_product_type"
PROFILE_FIELDS = "username,followers_count,media_count"
# Meta's throttle codes: 4 app, 17 user, 32 Pages, 341 and 368 temporary blocks, 613 custom, 80000-80014 business use case.
RATE_CODES = frozenset({4, 17, 32, 341, 368, 613, *range(80000, 80015)})
# 190 bad or expired token, 102 session, 10 and 200-299 permission. The token is at fault, not the target.
TOKEN_CODES = frozenset({102, 190, 10})
# Only 110 WITH subcode 2207013 is "cannot find user". Code 110 alone also means our own ig_user_id is wrong.
MISSING_CODE, MISSING_SUBCODE = 110, 2207013
SERVER_CODES = frozenset({1, 2})
IG_HOSTS = ("https://www.instagram.com/",)
MAX_COUNT = 10**12
DETAIL_MAX = 160
TOKEN_IN_TEXT_RE = re.compile(r"access_token=[^&\s\"']*")


def fields_for(username: str) -> str:
    media = f"media.limit({MEDIA_PER_CREATOR}){{{MEDIA_FIELDS}}}"
    return f"business_discovery.username({username}){{{PROFILE_FIELDS},{media}}}"


def classify_error(error: dict[str, Any]) -> tuple[State, str]:
    """Turn a Graph API error object into a verdict. An unknown code is a changed shape, never an empty result."""
    code, subcode = _int(error.get("code")), _int(error.get("error_subcode"))
    message = str(error.get("message", ""))
    if code in RATE_CODES:
        return State.RATE_LIMITED, f"Meta throttled the call (code {code})"
    if code in TOKEN_CODES or (isinstance(code, int) and 200 <= code <= 299):
        return State.BLOCKED, f"Meta refused the token (code {code}): {message}"
    if code == MISSING_CODE and subcode == MISSING_SUBCODE:
        return State.EMPTY, "no such Business or Creator account"
    if code in SERVER_CODES:
        return State.UNREACHABLE, f"Meta server error (code {code})"
    return State.SHAPE_CHANGED, f"unexpected Graph error (code {code}, subcode {subcode}): {message}"


def _int(value: object) -> int | None:
    """Only a real int is a code. A list, a dict or a bool from a hostile answer reads as no code."""
    return value if type(value) is int else None


def posted_ts(value: object) -> float | None:
    """Graph times look like 2026-11-01T12:00:00+0000."""
    if not isinstance(value, str):
        return None
    try:
        return dt.datetime.strptime(value, "%Y-%m-%dT%H:%M:%S%z").timestamp()
    except ValueError:
        return None


def _count(value: object) -> float | None:
    return float(value) if type(value) is int and 0 <= value <= MAX_COUNT else None


class InstagramGraph(Source):
    """Public Business and Creator accounts, read through Business Discovery. Personal accounts cannot be read."""

    name, platform, host = "instagram_graph", "instagram", GRAPH_HOST
    good_target, bad_target = "bluebottle", "this_user_not_real_zz91"  # bluebottle is Meta's own documented example
    required_metric = "likes"

    def __init__(self, targets: Sequence[str] = (), credentials: MetaCredentials | None = None) -> None:
        super().__init__(targets)
        self._credentials = credentials

    def fetch(self, ctx: Context, target: str) -> list[Record]:
        if self._credentials is None:
            raise SourceError(State.BLOCKED, "no Meta token connected")
        if not HANDLE_RE.fullmatch(target) or len(target) > 30:
            raise SourceError(State.EMPTY, f"not a handle: {target[:60]!r}")
        status, body = self._call(ctx, target)
        return self.parse(ctx, status, body, target)

    def _call(self, ctx: Context, username: str) -> tuple[int, str]:
        creds = self._credentials
        if creds is None:
            raise SourceError(State.BLOCKED, "no Meta token connected")
        url = (f"https://{GRAPH_HOST}/{GRAPH_VERSION}/{creds.ig_user_id}?fields={quote(fields_for(username), safe='')}"
               f"&access_token={creds.access_token}")
        with ctx.client.limiter.slot(self.host):
            # The token is on disk only while the call runs. -q first, so no .curlrc can add verbose output or a proxy.
            fd, path = tempfile.mkstemp(prefix="trend-os-graph-", suffix=".conf")
            try:
                with os.fdopen(fd, "w", encoding="utf-8") as handle:
                    handle.write(f'url = "{url}"\n')
                args = ["curl", "-q", "-4", "-sS", "--proto", "=https", "--max-time", str(TIMEOUT_S), "--max-filesize", str(MAX_BYTES),
                        "-A", USER_AGENT, "-w", MARKER + "%{http_code}", "-K", path]
                done = ctx.runner.run(args, TIMEOUT_S + 10)
            finally:
                try:
                    os.unlink(path)
                except FileNotFoundError:
                    pass
        if done.returncode != 0:
            raise SourceError(State.UNREACHABLE, self._redact(f"curl exit {done.returncode}: {done.stderr.strip()}"))
        response = parse_curl_output(done.stdout)
        return response.status, response.body

    def _redact(self, text: str) -> str:
        """Redact first, then cut, so a token split at the cut cannot survive."""
        token = self._credentials.access_token if self._credentials else ""
        clean = TOKEN_IN_TEXT_RE.sub("access_token=[token]", text)
        return (clean.replace(token, "[token]") if token else clean)[:DETAIL_MAX]

    def parse(self, ctx: Context, status: int, body: str, username: str) -> list[Record]:
        if status == 429:
            ctx.client.limiter.stop(self.host, State.RATE_LIMITED)
            raise SourceError(State.RATE_LIMITED, f"429 from {GRAPH_HOST}")
        try:
            data = json.loads(body)
        except (ValueError, RecursionError) as exc:
            if status in (401, 403):
                ctx.client.limiter.stop(self.host, State.BLOCKED)
                raise SourceError(State.BLOCKED, f"{status} from {GRAPH_HOST}") from exc
            state = State.UNREACHABLE if status >= 500 else State.SHAPE_CHANGED
            raise SourceError(state, f"{status} with a body that is not JSON") from exc
        if not isinstance(data, dict):
            raise SourceError(State.SHAPE_CHANGED, "Graph answer is not an object")
        if "error" in data:
            self._raise_error(ctx, data["error"])
        if status in (401, 403):
            ctx.client.limiter.stop(self.host, State.BLOCKED)
            raise SourceError(State.BLOCKED, f"{status} from {GRAPH_HOST} with no error object")
        if status != 200:
            raise SourceError(State.UNREACHABLE, f"{status} from {GRAPH_HOST} with no error object")
        found = data.get("business_discovery")
        if not isinstance(found, dict):
            raise SourceError(State.SHAPE_CHANGED, "no business_discovery object in the answer")
        return self._records(ctx, found, username)

    def _raise_error(self, ctx: Context, error: object) -> None:
        if not isinstance(error, dict):
            raise SourceError(State.SHAPE_CHANGED, "Graph error is not an object")
        state, detail = classify_error(error)
        if state in (State.RATE_LIMITED, State.BLOCKED):
            ctx.client.limiter.stop(self.host, state)  # a throttle or a dead token stops the source for the day
        raise SourceError(state, self._redact(detail))

    def _records(self, ctx: Context, found: dict[str, Any], username: str) -> list[Record]:
        followers = _count(found.get("followers_count"))
        if followers is None:
            raise SourceError(State.SHAPE_CHANGED, f"no followers_count for {username}")
        handle = found["username"] if isinstance(found.get("username"), str) and HANDLE_RE.fullmatch(found["username"]) else username
        url = f"https://www.instagram.com/{handle}/"
        profile_metrics = {"followers": followers}
        media_count = _count(found.get("media_count"))
        if media_count is not None:
            profile_metrics["posts"] = media_count
        profile = self.record(ctx, url=url, creator=handle, item_id=handle.lower(), kind="profile", text=handle, metrics=profile_metrics)
        media = found.get("media")
        items = media.get("data") if isinstance(media, dict) else None
        if not isinstance(items, list):
            raise PartialRead(State.EMPTY, f"profile read but no media list for {handle}", [profile])
        items = items[:MEDIA_PER_CREATOR]
        posts = [post for i, item in enumerate(items, start=1) if (post := self._post(ctx, item, handle, followers, i)) is not None]
        if items and not posts:
            raise PartialRead(State.EMPTY, f"{len(items)} posts for {handle}, none with likes or views", [profile])
        return [profile, *posts]

    def _post(self, ctx: Context, item: object, handle: str, followers: float, position: int) -> Record | None:
        """One post. Hidden like counts leave a post with no score, so it is skipped rather than read as zero."""
        if not isinstance(item, dict) or not isinstance(item.get("id"), str) or not (item["id"].isascii() and item["id"].isdigit()):
            return None
        metrics: dict[str, float] = {"followers": followers, "position": position}
        for field, name in (("like_count", "likes"), ("comments_count", "comments"), ("view_count", "views")):
            value = _count(item.get(field))
            if value is not None:
                metrics[name] = value
        if "likes" not in metrics and "views" not in metrics:
            return None
        when = posted_ts(item.get("timestamp"))
        if when is not None:
            metrics["posted_ts"] = when
        link = item.get("permalink")
        url = link if isinstance(link, str) and link.startswith(IG_HOSTS) else f"https://www.instagram.com/{handle}/"
        kind = str(item.get("media_product_type") or "")[:20]
        return self.record(ctx, url=url, creator=handle, item_id=item["id"], kind="post", text=str(item.get("caption") or "")[:2000],
                           metrics=metrics, attrs={"media_product_type": kind} if kind else {})
