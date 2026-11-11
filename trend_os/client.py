"""Turns HTTP answers into verdicts. A 200 is not trusted: a login redirect or a 404 page is caught here."""
from __future__ import annotations

from urllib.parse import urlparse

from .limiter import Limiter
from .states import SourceError, State
from .transport import Response, Transport

BLOCK_CODES = frozenset({401, 403, 999})
MISSING_CODES = frozenset({400, 404, 410})
LOGIN_PATHS = ("/accounts/login", "/login", "/authwall", "/checkpoint")
MISSING_PATHS = ("/404",)
STOP_ALL = "all"  # any block stops the host for the day
STOP_RATE = "rate"  # only a rate limit does: one target's 403 says nothing about its neighbours
STOP_NONE = "none"  # optional reads never stop a host that required sources depend on


class Client:
    def __init__(self, transport: Transport, limiter: Limiter) -> None:
        self._transport = transport
        self.limiter = limiter

    def get(self, host: str, url: str, *, check_host: bool = True, login_is_missing: bool = False, stops: str = STOP_ALL) -> Response:
        """One paced GET with one retry on a network failure. Raises SourceError unless real content came back."""
        try:
            response = self._once(host, url)
        except SourceError as exc:
            if exc.state is not State.UNREACHABLE or "deadline" in exc.detail:
                raise
            response = self._once(host, url)
        return self._judge(host, url, response, check_host, login_is_missing, stops)

    def get_optional(self, host: str, url: str) -> Response | None:
        """A paced GET for optional data. A refusal returns None and never stops the host for its required sources."""
        response = self._once(host, url)
        path = urlparse(response.final_url).path
        if not 200 <= response.status < 300 or path.startswith(LOGIN_PATHS + MISSING_PATHS):
            return None
        return response

    def _once(self, host: str, url: str) -> Response:
        with self.limiter.slot(host):
            return self._transport.get(url)

    def _judge(self, host: str, url: str, response: Response, check_host: bool, login_is_missing: bool, stops: str) -> Response:
        code = response.status
        if code == 429:
            if stops != STOP_NONE:
                self.limiter.stop(host, State.RATE_LIMITED)
            raise SourceError(State.RATE_LIMITED, f"429 from {host}")
        if code in BLOCK_CODES:
            if stops == STOP_ALL:
                self.limiter.stop(host, State.BLOCKED)
            raise SourceError(State.BLOCKED, f"{code} from {host}")
        if code in MISSING_CODES:
            raise SourceError(State.EMPTY, f"{code} for {url[:80]}")
        if not 200 <= code < 300:
            raise SourceError(State.UNREACHABLE, f"{code} from {host}")
        path = urlparse(response.final_url).path
        if path.startswith(LOGIN_PATHS):
            if login_is_missing:  # some sites send an unknown name to login; that is a missing page, not a block
                raise SourceError(State.EMPTY, f"redirected to login for {url[:80]}")
            if stops == STOP_ALL:
                self.limiter.stop(host, State.BLOCKED)
            raise SourceError(State.BLOCKED, f"redirected to a login wall at {path}")
        if path.startswith(MISSING_PATHS):
            raise SourceError(State.EMPTY, f"redirected to a missing page for {url[:80]}")
        final_host = urlparse(response.final_url).hostname
        if check_host and final_host and final_host != host:
            raise SourceError(State.SHAPE_CHANGED, f"redirected off {host} to {final_host}")
        return response
