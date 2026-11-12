"""Test doubles: no network, no clock, no subprocess."""
from __future__ import annotations

import tempfile
from pathlib import Path

from trend_os.client import Client
from trend_os.limiter import HostRule, Limiter
from trend_os.records import Record
from trend_os.sources.base import Context
from trend_os.transport import Completed, Response

NOW = "2026-11-10T12:00:00+00:00"
FIXTURES = Path(__file__).parent / "fixtures"
HOSTS = ("www.reddit.com", "www.instagram.com", "www.tiktok.com", "www.youtube.com", "syndication.twitter.com",
         "trends.google.com", "rss.marketingtools.apple.com", "h", "substack", "www.linkedin.com", "www.threads.com",
         "raw.githubusercontent.com", "api.github.com", "api.fxtwitter.com", "browser:threads", "browser:instagram", "instagram:embed", "fxtwitter:timeline", "kworb.net", "www.shazam.com",
         "itunes.apple.com", "itunes:preview")


class FakeClock:
    def __init__(self, start: float = 1_793_000_000.0) -> None:
        self.t = start
        self.slept: list[float] = []

    def __call__(self) -> float:
        return self.t

    def sleep(self, seconds: float) -> None:
        self.slept.append(seconds)
        self.t += seconds


class FakeTransport:
    """Maps a URL substring to a Response. An unmapped URL raises, so a test cannot reach the network."""

    def __init__(self, routes: dict[str, Response]) -> None:
        self.routes = routes
        self.calls: list[str] = []

    def get(self, url: str) -> Response:
        self.calls.append(url)
        for part, response in self.routes.items():
            if part in url:
                return response
        raise AssertionError(f"unexpected url {url}")


class FakeRunner:
    def __init__(self, by_arg: dict[str, Completed], version: str = "2026.08.19") -> None:
        self.by_arg = by_arg
        self.version = version
        self.calls: list[list[str]] = []

    def run(self, args, timeout) -> Completed:
        self.calls.append(list(args))
        if "--version" in args:
            return Completed(0, self.version + "\n", "")
        for part, done in self.by_arg.items():
            if any(part in a for a in args):
                return done
        raise AssertionError(f"unexpected command {args}")


def fixture(name: str) -> str:
    return (FIXTURES / name).read_text(encoding="utf-8")


def ok(body: str, url: str = "") -> Response:
    return Response(200, body, url)


def make_ctx(routes=None, runner=None, gap: float = 0.0, cap: int = 1000) -> tuple[Context, FakeTransport, Limiter]:
    state = Path(tempfile.mkdtemp())
    clock = FakeClock()
    limiter = Limiter(state, {h: HostRule(gap, cap) for h in HOSTS}, clock=clock, sleep=clock.sleep)
    transport = FakeTransport(routes or {})
    return Context(Client(transport, limiter), runner or FakeRunner({}), NOW), transport, limiter


def post(item: str, creator: str, views: float, *, observed: str = NOW, first: str = NOW, text: str = "a title here now",
         sound: str = "", platform: str = "tiktok") -> Record:
    return Record(observed_at=observed, source="tiktok_creators", adapter_version="1", url=f"https://t.test/{item}",
                  platform=platform, creator=creator, item_id=item, kind="post", text=text, metrics={"views": views},
                  attrs={"sound": sound} if sound else {}, first_seen=first)
