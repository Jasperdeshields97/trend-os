"""The browser reader: real-shaped pages and known-broken cases."""
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from tests.helpers import FakeRunner, make_ctx
from trend_os import browse, feed
from trend_os.health import probe
from trend_os.sources.browser_pages import BrowserInstagram, BrowserThreads, number, split_threads_posts
from trend_os.states import SourceError, State
from trend_os.transport import Completed

THREADS_TEXT = "zuck\nMark\n5.7M followers\nFollow\nzuck\nBaking\n1d\nPavlova with Muse!\n1K\n122\n38\n26\nzuck\n4d\nSmoker tool.\n2.3K\n519\n133\n119\nLog in to see more."
LINKS = ["https://www.threads.com/@zuck", "https://www.threads.com/@zuck/post/AAA111", "https://www.threads.com/@zuck/post/BBB222"]


def page(**over):
    return Completed(0, json.dumps({"status": 200, "final_url": "https://www.threads.com/@zuck", "title": "Mark", "meta": {}, "links": LINKS, "text": THREADS_TEXT, **over}), "")


def ig_page(**over):
    meta = {"og:description": "268M Followers, 196 Following, 32K Posts - See photos"}
    return Completed(0, json.dumps({"status": 200, "final_url": "https://www.instagram.com/x/", "title": "X", "meta": meta,
                                    "links": ["https://www.instagram.com/someone/reel/AbC123/", "https://www.instagram.com/someone/p/DeF456/", "https://www.instagram.com/about/"], "text": "", **over}), "")


class Base(unittest.TestCase):
    def assert_state(self, state, func, *args):
        with self.assertRaises(SourceError) as caught:
            func(*args)
        self.assertIs(caught.exception.state, state)


class NumberTests(unittest.TestCase):
    def test_values(self):
        self.assertEqual((number("2.3K"), number("1,234"), number("784")), (2300, 1234, 784))
        for bad in ("1d", "11/01/26", "1,2K", "", "AI"):
            self.assertIsNone(number(bad), bad)


class ThreadsReader(Base):
    def test_split(self):
        posts = split_threads_posts(THREADS_TEXT, "zuck")
        self.assertEqual([p[1][0] for p in posts], [1000, 2300])
        self.assertIn("Pavlova", posts[0][0])
        self.assertNotIn("1d", posts[0][0])

    def test_parse(self):
        ctx, _, _ = make_ctx()
        rows = BrowserThreads().parse(ctx, json.loads(page().stdout), "zuck")
        self.assertEqual((rows[0].url, rows[0].metrics["likes"], rows[1].metrics["shares"]), (LINKS[1], 1000, 133))

    def test_mismatch_refused(self):
        ctx, _, _ = make_ctx()
        self.assert_state(State.SHAPE_CHANGED, BrowserThreads().parse, ctx, json.loads(page(links=LINKS[:2]).stdout), "zuck")

    def test_health(self):
        login = page(final_url="https://www.threads.com/login/?next=x", links=[], text="Log in")
        ctx, _, _ = make_ctx(runner=FakeRunner({"zz91": login, "zuck": page()}))
        self.assertIs(probe(BrowserThreads(), ctx).state, State.OK)

    def test_wall_on_known_good_blocks_and_stops(self):
        login = page(final_url="https://www.threads.com/login/?next=x", links=[], text="Log in")
        ctx, _, limiter = make_ctx(runner=FakeRunner({"zuck": login}))
        self.assertIs(probe(BrowserThreads(), ctx).state, State.BLOCKED)
        self.assert_state(State.BLOCKED, limiter.acquire, "browser:threads")

    def test_429_stops(self):
        ctx, _, limiter = make_ctx(runner=FakeRunner({"zuck": page(status=429)}))
        self.assertIs(probe(BrowserThreads(), ctx).state, State.RATE_LIMITED)
        self.assert_state(State.RATE_LIMITED, limiter.acquire, "browser:threads")

    def test_challenge_page_blocks(self):
        ctx, _, limiter = make_ctx(runner=FakeRunner({"zuck": page(title="Just a moment...")}))
        self.assertIs(probe(BrowserThreads(), ctx).state, State.BLOCKED)
        self.assert_state(State.BLOCKED, limiter.acquire, "browser:threads")

    def test_no_posts_is_not_ok(self):
        ctx, _, _ = make_ctx(runner=FakeRunner({"zuck": page(links=[], text="nothing")}))
        self.assertIs(probe(BrowserThreads(), ctx).state, State.EMPTY)

    def test_browser_crash(self):
        ctx, _, _ = make_ctx(runner=FakeRunner({"zuck": Completed(1, "", "no chrome")}))
        self.assertIs(probe(BrowserThreads(), ctx).state, State.UNREACHABLE)

    def test_garbage_output(self):
        ctx, _, _ = make_ctx(runner=FakeRunner({"zuck": Completed(0, "not json", "")}))
        self.assertIs(probe(BrowserThreads(), ctx).state, State.SHAPE_CHANGED)

    def test_bad_handle_never_opens(self):
        runner = FakeRunner({})
        ctx, _, _ = make_ctx(runner=runner)
        self.assert_state(State.EMPTY, BrowserThreads().fetch, ctx, "a/b")
        self.assertEqual(runner.calls, [])

    def test_plain_browser_only(self):
        source = (Path(__file__).parent.parent / "trend_os/browser/read_page.mjs").read_text()
        code = "\n".join(line for line in source.splitlines() if not line.strip().startswith("//"))
        for word in ("stealth", "userAgent", "proxy", "--disable-blink", "webdriver", "storageState", "cookies"):
            self.assertNotIn(word, code)


class InstagramReader(Base):
    def post(self, likes=50):
        return Completed(0, json.dumps({"like_count": likes, "comment_count": 3, "timestamp": 1_790_000_000, "description": "caption"}), "")

    def test_profile_and_posts(self):
        runner = FakeRunner({"instagram.com/p/": self.post(), "instagram.com/someone": ig_page()})
        ctx, _, _ = make_ctx(runner=runner)
        rows = BrowserInstagram().fetch(ctx, "someone")
        self.assertEqual([r.kind for r in rows], ["profile", "post", "post"])
        self.assertEqual((rows[0].metrics["followers"], rows[1].metrics["likes"], rows[1].metrics["followers"]), (268_000_000, 50, 268_000_000))

    def test_health_reads_profile_only(self):
        missing = ig_page(meta={}, title="Page isn't available", links=[])
        runner = FakeRunner({"zz91": missing, "natgeo": ig_page()})
        ctx, _, _ = make_ctx(runner=runner)
        self.assertIs(probe(BrowserInstagram(), ctx).state, State.OK)
        self.assertFalse([c for c in runner.calls if c and c[0] == "yt-dlp" and "--version" not in c])

    def test_box_login_wall_blocks_and_stops(self):
        wall = ig_page(final_url="https://www.instagram.com/accounts/login/?next=x", meta={}, links=[])
        ctx, _, limiter = make_ctx(runner=FakeRunner({"natgeo": wall}))
        self.assertIs(probe(BrowserInstagram(), ctx).state, State.BLOCKED)
        self.assert_state(State.BLOCKED, limiter.acquire, "browser:instagram")

    def test_failed_post_is_skipped(self):
        runner = FakeRunner({"p/AbC123": Completed(1, "", "some other failure"), "instagram.com/p/": self.post(), "instagram.com/someone": ig_page()})
        ctx, _, _ = make_ctx(runner=runner)
        self.assertEqual([r.kind for r in BrowserInstagram().fetch(ctx, "someone")], ["profile", "post"])

    def test_decimal_comma_counts_refused(self):
        ctx, _, _ = make_ctx()
        bad = json.loads(ig_page(meta={"og:description": "1,2M Followers, 1 Following, 2 Posts"}).stdout)
        self.assert_state(State.EMPTY, BrowserInstagram().parse_profile, ctx, bad, "x", "https://a.test/")

    def test_post_budget(self):
        links = [f"https://www.instagram.com/p/Code{i:03d}/" for i in range(30)]
        runner = FakeRunner({"instagram.com/p/": self.post(), "instagram.com/someone": ig_page(links=links)})
        ctx, _, _ = make_ctx(runner=runner)
        self.assertEqual(len(BrowserInstagram().fetch(ctx, "someone")), 13)

    def test_agent_browser_engine(self):
        runner = FakeRunner({"open": Completed(0, "", ""), "wait": Completed(0, "", ""), "eval": Completed(0, json.dumps(page().stdout), ""), "close": Completed(0, "", "")})
        ctx, _, _ = make_ctx(runner=runner)
        with mock.patch.dict(os.environ, {"TREND_OS_BROWSER": "agent-browser"}):
            self.assertEqual(len(BrowserThreads().fetch(ctx, "zuck")), 2)


class ReaderReviewRegressions(Base):
    """One test per defect found in review."""

    def post(self):
        return Completed(0, json.dumps({"like_count": 5}), "")

    def test_block_on_a_post_stops_at_once_and_keeps_what_was_read(self):
        from trend_os.engine import gather
        links = [f"https://www.instagram.com/p/Code{i:03d}/" for i in range(3)]

        class Runner(FakeRunner):
            def run(self, args, timeout):
                self.calls.append(list(args))
                if args[0] == "node":
                    return ig_page(links=links) if "someone" in args[-1] else (ig_page(meta={}, links=[]) if "zz91" in args[-1] else ig_page())
                if "Code000" in args[-1]:
                    return Completed(0, json.dumps({"like_count": 5}), "")
                return Completed(1, "", "ERROR: rate-limit reached or login required")
        runner = Runner({})
        ctx, _, limiter = make_ctx(runner=runner)
        run = gather(BrowserInstagram(("someone",)), ctx)
        self.assertEqual((run.run.state, run.run.records), ("BLOCKED", 2))
        self.assertEqual(len([c for c in runner.calls if c[0] == "yt-dlp"]), 2)
        self.assert_state(State.BLOCKED, limiter.acquire, "browser:instagram")

    def test_ytdlp_has_no_retries(self):
        runner = FakeRunner({"instagram.com/p/": self.post(), "instagram.com/someone": ig_page()})
        ctx, _, _ = make_ctx(runner=runner)
        BrowserInstagram().fetch(ctx, "someone")
        call = [c for c in runner.calls if c[0] == "yt-dlp"][0]
        self.assertEqual(call[call.index("--retries") + 1], "0")
        self.assertEqual(call[call.index("--extractor-retries") + 1], "0")

    def test_profile_with_no_posts_is_not_ok(self):
        from trend_os.engine import gather

        class Runner(FakeRunner):
            def run(self, args, timeout):
                return ig_page(meta={}, links=[]) if "zz91" in args[-1] else ig_page(links=[])
        ctx, _, _ = make_ctx(runner=Runner({}))
        self.assertEqual(gather(BrowserInstagram(("someone",)), ctx).run.state, "PARTIAL")

    def test_most_posts_failing_is_not_ok(self):
        runner = FakeRunner({"instagram.com/p/": Completed(1, "", "some other failure"), "instagram.com/someone": ig_page()})
        ctx, _, _ = make_ctx(runner=runner)
        self.assert_state(State.EMPTY, BrowserInstagram().fetch, ctx, "someone")

    def test_suggested_posts_are_not_the_creators(self):
        src = BrowserInstagram()
        links = ["https://www.instagram.com/someone/reel/Own111/", "https://www.instagram.com/other/reel/Not222/", "https://www.instagram.com/p/Bare333/"]
        self.assertEqual(src._codes({"links": links}, "someone"), ["Own111", "Bare333"])

    def test_threads_reposts_excluded_and_author_required(self):
        ctx, _, _ = make_ctx()
        other = [*LINKS, "https://www.threads.com/@other/post/ZZZ999"]
        self.assertEqual(len(BrowserThreads().parse(ctx, json.loads(page(links=other).stdout), "zuck")), 2)
        self.assert_state(State.SHAPE_CHANGED, split_threads_posts, "no author\n1\n2\n3\n4", "zuck")

    def test_handle_with_wall_word_is_not_a_wall(self):
        ctx, _, limiter = make_ctx()
        BrowserThreads()._judge(ctx, {"status": 200, "final_url": "https://www.threads.com/@login_help", "title": "x"}, "login_help")
        limiter.acquire("browser:threads")

    def test_dots_are_not_a_handle(self):
        ctx, _, _ = make_ctx()
        for bad in ("..", "."):
            self.assert_state(State.EMPTY, BrowserInstagram().fetch, ctx, bad)

    def test_agent_browser_open_failure_and_close(self):
        runner = FakeRunner({"open": Completed(1, "", "x"), "close": Completed(0, "", "")})
        ctx, _, _ = make_ctx(runner=runner)
        with mock.patch.dict(os.environ, {"TREND_OS_BROWSER": "agent-browser"}):
            self.assert_state(State.UNREACHABLE, BrowserThreads().fetch, ctx, "zuck")
        self.assertIn("close", runner.calls[-1])

    def test_agent_browser_sessions_are_fresh(self):
        runner = FakeRunner({"open": Completed(0, "", ""), "wait": Completed(0, "", ""), "eval": Completed(0, json.dumps(page().stdout), ""), "close": Completed(0, "", "")})
        ctx, _, _ = make_ctx(runner=runner)
        with mock.patch.dict(os.environ, {"TREND_OS_BROWSER": "agent-browser"}):
            BrowserThreads().fetch(ctx, "zuck")
            BrowserThreads().fetch(ctx, "zuck")
        sessions = {c[2] for c in runner.calls if c[0] == "agent-browser"}
        self.assertEqual(len(sessions), 2)


class BrowseRunTests(unittest.TestCase):
    def _root(self, browse_report=None):
        root = Path(tempfile.mkdtemp())
        (root / "runs").mkdir()
        (root / "state").mkdir()
        (root / "runs" / "2026-11-10.json").write_text(json.dumps({"observed_at": "2026-11-10T12:00:00+00:00", "sources": []}))
        if browse_report is not None:
            (root / "state" / "browse_report.json").write_text(browse_report)
        return root

    def test_old_browse_reads_stale(self):
        root = self._root(json.dumps({"observed_at": "2026-11-01T12:00:00+00:00", "sources": [{"name": "browser_instagram", "state": "OK"}]}))
        self.assertEqual(feed.latest_report(root)["sources"][0]["state"], "STALE")

    def test_watched_but_never_browsed_is_listed(self):
        from trend_os import watchlist
        root = self._root()
        watchlist.add(root, "w", "instagram", "someone")
        self.assertEqual(feed.latest_report(root)["sources"][0], {"name": "browser_instagram", "state": "NOT RUN"})

    def test_corrupt_marker_fails_closed(self):
        root = self._root("{bad")
        self.assertEqual(browse.run(root, Path(__file__).parent.parent / "config"), 3)

    def test_second_run_refused(self):
        root = Path(tempfile.mkdtemp())
        (root / "state").mkdir()
        import datetime as dt
        today = dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%d")
        (root / "state" / "browse_report.json").write_text(json.dumps({"day": today, "sources": []}))
        self.assertEqual(browse.run(root, Path(__file__).parent.parent / "config"), 3)

    def test_failed_browse_shows_in_coverage(self):
        root = Path(tempfile.mkdtemp())
        (root / "runs").mkdir()
        (root / "state").mkdir()
        (root / "runs" / "2026-11-10.json").write_text(json.dumps({"observed_at": "2026-11-10T12:00:00+00:00", "sources": []}))
        (root / "state" / "browse_report.json").write_text(json.dumps({"sources": [{"name": "browser_instagram", "state": "BLOCKED"}]}))
        import datetime as dt
        result = feed.search(root, feed.Query(platforms=("instagram",)), dt.datetime.fromisoformat("2026-11-10T12:00:00+00:00").timestamp())
        self.assertEqual(result["status"], "unknown")
        self.assertIn("instagram (BLOCKED)", result["coverage"])

    def test_never_browsed_is_not_no_match(self):
        root = Path(tempfile.mkdtemp())
        (root / "runs").mkdir()
        (root / "runs" / "2026-11-10.json").write_text(json.dumps({"observed_at": "2026-11-10T12:00:00+00:00", "sources": []}))
        import datetime as dt
        result = feed.search(root, feed.Query(platforms=("instagram",)), dt.datetime.fromisoformat("2026-11-10T12:00:00+00:00").timestamp())
        self.assertEqual(result["status"], "unknown")
