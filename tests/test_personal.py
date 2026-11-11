"""Outlier feed, watch list, boards, MCP server: normal use and known-broken cases."""
import dataclasses
import datetime as dt
import io
import json
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from tests.helpers import NOW, fixture, make_ctx, ok, post
from trend_os import boards, engine, feed, mcp_server, watchlist
from trend_os.baseline import Scored
from trend_os.records import Record
from trend_os.sources.video import TikTokCreators, parse_tiktok_followers
from trend_os.store import Store
from trend_os.transport import Completed
from tests.helpers import FakeRunner

NOW_TS = dt.datetime.fromisoformat(NOW).timestamp()
LATER = "2026-11-11T02:00:00+00:00"
DAY = 86400


def scored(item="1", creator="c", ratio=5.0, followers=None, posted=None, text="a hook line", platform="tiktok", mature=True):
    return Scored(platform, creator, item, f"https://a.test/{item}", text, "views", ratio * 10, 10, ratio, 12, mature, "", NOW, NOW, followers, posted)


def seeded(root: Path, states=("OK", "OK", "OK"), creator="c") -> None:
    """Thirteen scored posts on disk and a run report."""
    rows = [post(f"p{i}", creator, 100) for i in range(12)] + [post("big", creator, 1000, text="The big hook here")]
    Store(root).append(rows)
    names = ("tiktok_creators", "youtube_shorts", "x_syndication", "substack_archive", "linkedin_pages")
    report = {"observed_at": NOW, "sources": [{"name": n, "state": s} for n, s in zip(names, (*states, "OK", "OK"))]}
    (root / "runs").mkdir(parents=True)
    (root / "runs" / "2026-11-10.json").write_text(json.dumps(report))


class FilterTests(unittest.TestCase):
    def run_q(self, posts, **kw):
        return [p.item_id for p in feed.filter_posts(posts, feed.Query(**kw), NOW_TS)]

    def test_ranked_by_ratio(self):
        self.assertEqual(self.run_q([scored("a", ratio=3), scored("b", ratio=9)]), ["b", "a"])

    def test_floor(self):
        self.assertEqual(self.run_q([scored("a", ratio=3), scored("b", ratio=9)], min_ratio=5), ["b"])

    def test_tier_needs_known_audience(self):
        posts = [scored("a", followers=50_000), scored("b", followers=None), scored("c", followers=500_000)]
        self.assertEqual(self.run_q(posts, tier="20k-100k"), ["a"])

    def test_surge(self):
        self.assertEqual(self.run_q([scored("a", ratio=4.9), scored("b", ratio=5)], lens="surge"), ["b"])

    def test_underdog_refuses_unknown_audience(self):
        posts = [scored("a", ratio=4, followers=None), scored("b", ratio=4, followers=99_999), scored("c", ratio=4, followers=100_000)]
        self.assertEqual(self.run_q(posts, lens="underdog"), ["b"])

    def test_fast_start(self):
        posts = [scored("a", ratio=4, posted=NOW_TS - DAY), scored("b", ratio=4, posted=NOW_TS - 10 * DAY), scored("c", ratio=4)]
        self.assertEqual(self.run_q(posts, lens="fast_start"), ["a"])

    def test_long_runner(self):
        posts = [scored("a", ratio=6, posted=NOW_TS - 200 * DAY), scored("b", ratio=6, posted=NOW_TS - 20 * DAY)]
        self.assertEqual(self.run_q(posts, lens="long_runner"), ["a"])

    def test_text_words_and_quotes(self):
        self.assertTrue(feed.text_matches("deep work", "work that is deep"))
        self.assertFalse(feed.text_matches('"deep work"', "work that is deep"))
        self.assertTrue(feed.text_matches('"deep work"', "my deep work plan"))

    def test_quoted_regex_characters_are_literal(self):
        self.assertFalse(feed.text_matches('"a.c"', "abc"))

    def test_platform_creator_since(self):
        posts = [scored("a", platform="x", creator="Me", posted=NOW_TS - DAY), scored("b", platform="tiktok", posted=NOW_TS - 40 * DAY)]
        self.assertEqual(self.run_q(posts, platforms=("x",)), ["a"])
        self.assertEqual(self.run_q(posts, creator="@me"), ["a"])
        self.assertEqual(self.run_q(posts, since_days=7), ["a"])

    def test_sort_and_limit(self):
        posts = [scored("a", ratio=3, posted=NOW_TS), scored("b", ratio=9, posted=NOW_TS - DAY)]
        self.assertEqual(self.run_q(posts, sort="recent", limit=1), ["a"])

    def test_bad_filters_refused(self):
        for bad in (dict(tier="huge"), dict(lens="vibes"), dict(sort="x"), dict(platforms=("myspace",)), dict(limit=0), dict(limit=101), dict(min_ratio=-1)):
            with self.assertRaises(feed.QueryError, msg=bad):
                feed.filter_posts([], feed.Query(**bad), NOW_TS)


class CoverageTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(tempfile.mkdtemp())

    def test_match_when_all_read(self):
        seeded(self.root)
        result = feed.search(self.root, feed.Query(), NOW_TS)
        self.assertEqual(result["status"], "matches")
        self.assertEqual(result["posts"][0]["ratio"], 10.0)

    def test_no_match_only_when_all_read(self):
        seeded(self.root)
        self.assertEqual(feed.search(self.root, feed.Query(text="zzz"), NOW_TS)["status"], "no_match")

    def test_broken_source_reads_unknown(self):
        seeded(self.root, states=("BLOCKED", "OK", "OK"))
        result = feed.search(self.root, feed.Query(text="zzz"), NOW_TS)
        self.assertEqual(result["status"], "unknown")
        self.assertIn("tiktok (BLOCKED)", result["coverage"])

    def test_broken_other_platform_does_not_taint(self):
        seeded(self.root, states=("OK", "BLOCKED", "OK"))
        self.assertEqual(feed.search(self.root, feed.Query(text="zzz", platforms=("tiktok",)), NOW_TS)["status"], "no_match")

    def test_partial_when_results_but_source_broken(self):
        seeded(self.root, states=("OK", "RATE_LIMITED", "OK"))
        self.assertEqual(feed.search(self.root, feed.Query(), NOW_TS)["status"], "partial")

    def test_no_report_is_unknown(self):
        self.assertEqual(feed.search(self.root, feed.Query(), NOW_TS)["status"], "unknown")

    def test_stale_report_is_unknown(self):
        seeded(self.root)
        result = feed.search(self.root, feed.Query(text="zzz"), NOW_TS + 5 * DAY)
        self.assertEqual(result["status"], "unknown")
        self.assertIn("stale", result["coverage"])


class WatchTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(tempfile.mkdtemp())

    def test_add_dedupes_and_strips_at(self):
        watchlist.add(self.root, "gym", "tiktok", "@Sam")
        data = watchlist.add(self.root, "gym", "tiktok", "sam")
        self.assertEqual(data["gym"], [{"platform": "tiktok", "handle": "Sam"}])

    def test_bad_input_refused(self):
        for args in (("BAD NAME", "tiktok", "a"), ("gym", "orkut", "a"), ("gym", "tiktok", "../etc"), ("gym", "tiktok", "-x y")):
            with self.assertRaises(watchlist.WatchError, msg=args):
                watchlist.add(self.root, *args)

    def test_budget_is_enforced(self):
        with mock.patch.dict(watchlist.MAX_PER_PLATFORM, {"tiktok": 2}):
            watchlist.add(self.root, "a", "tiktok", "one")
            watchlist.add(self.root, "a", "tiktok", "two")
            with self.assertRaises(watchlist.WatchError):
                watchlist.add(self.root, "a", "tiktok", "three")
            watchlist.add(self.root, "b", "tiktok", "one")  # already watched: costs nothing

    def test_merges_into_targets(self):
        watchlist.add(self.root, "gym", "tiktok", "Sam")
        watchlist.add(self.root, "gym", "youtube", "base")
        merged = watchlist.effective_targets({"tiktok_creators": ("sam", "bo"), "youtube_shorts": ("base",)}, self.root)
        self.assertEqual(merged["tiktok_creators"], ("sam", "bo"))
        self.assertEqual(merged["youtube_shorts"], ("base",))
        self.assertEqual(watchlist.effective_targets({}, self.root)["tiktok_creators"], ("Sam",))

    def test_remove(self):
        watchlist.add(self.root, "gym", "tiktok", "a")
        self.assertEqual(watchlist.remove(self.root, "gym", "tiktok", "A")["gym"], [])
        with self.assertRaises(watchlist.WatchError):
            watchlist.remove(self.root, "gym", "tiktok", "a")

    def test_list_filters_feed(self):
        seeded(self.root)
        watchlist.add(self.root, "gym", "tiktok", "C")
        self.assertTrue(feed.search(self.root, feed.Query(list_name="gym"), NOW_TS)["posts"])
        watchlist.add(self.root, "other", "tiktok", "nobody")
        self.assertFalse(feed.search(self.root, feed.Query(list_name="other"), NOW_TS)["posts"])
        with self.assertRaises(watchlist.WatchError):
            feed.search(self.root, feed.Query(list_name="missing"), NOW_TS)


class BoardTests(unittest.TestCase):
    NOW_DT = dt.datetime.fromisoformat(NOW)

    def setUp(self):
        self.root = Path(tempfile.mkdtemp())
        boards.create(self.root, "swipe", "Swipe")

    def test_scored_post_keeps_stats(self):
        seeded(self.root)
        item = boards.save(self.root, "swipe", "https://t.test/big", "Hooks", now=self.NOW_DT)
        self.assertEqual((item["stats"]["ratio"], item["stats"]["creator"]), (10.0, "c"))

    def test_unknown_link_is_plain(self):
        self.assertIsNone(boards.save(self.root, "swipe", "https://a.test/unknown", now=self.NOW_DT)["stats"])

    def test_saving_twice_is_noop(self):
        first = boards.save(self.root, "swipe", "https://a.test/1", now=self.NOW_DT)
        second = boards.save(self.root, "swipe", "https://a.test/1/?utm=x", now=self.NOW_DT)
        self.assertEqual(first["id"], second["id"])
        self.assertEqual(len(boards.show(self.root, "swipe")["items"]), 1)

    def test_sections_filter(self):
        boards.save(self.root, "swipe", "https://a.test/1", "Hooks", now=self.NOW_DT)
        boards.save(self.root, "swipe", "https://a.test/2", "Drafts", now=self.NOW_DT)
        shown = boards.show(self.root, "swipe", "Hooks")
        self.assertEqual((len(shown["items"]), shown["sections"]), (1, ["Drafts", "Hooks"]))

    def test_bad_input_refused(self):
        for call in (lambda: boards.create(self.root, "../evil"), lambda: boards.create(self.root, "swipe"),
                     lambda: boards.save(self.root, "none", "https://a.test/1"), lambda: boards.save(self.root, "swipe", "javascript:alert(1)"),
                     lambda: boards.save(self.root, "swipe", "https://a.test/x y"), lambda: boards.save(self.root, "swipe", "https://a.test/1", note="x" * 1001),
                     lambda: boards.show(self.root, "../../etc/passwd"), lambda: boards.remove_item(self.root, "swipe", "nope")):
            with self.assertRaises(boards.BoardError):
                call()

    def test_remove_item(self):
        item = boards.save(self.root, "swipe", "https://a.test/1", now=self.NOW_DT)
        self.assertEqual(boards.remove_item(self.root, "swipe", item["id"])["items"], [])

    def test_hook_bank(self):
        seeded(self.root)
        boards.save(self.root, "swipe", "https://t.test/big", now=self.NOW_DT)
        boards.save(self.root, "swipe", "https://t.test/p0", now=self.NOW_DT)
        hooks = boards.hook_bank(self.root, "swipe")
        self.assertEqual(hooks[0]["scraped_hook"], "The big hook here")

    def test_list(self):
        self.assertEqual(boards.list_boards(self.root), [{"slug": "swipe", "title": "Swipe", "items": 0}])


class AudienceTests(unittest.TestCase):
    def test_parse(self):
        self.assertEqual(parse_tiktok_followers(fixture("tiktok_profile.html")), 96_700_000)

    def test_broken_page_gives_none(self):
        for body in ("<html>", '<script id="__UNIVERSAL_DATA_FOR_REHYDRATION__">{}</script>',
                     '<script id="__UNIVERSAL_DATA_FOR_REHYDRATION__">not json</script>'):
            self.assertIsNone(parse_tiktok_followers(body))

    def test_blocked_profile_keeps_posts_without_audience(self):
        from trend_os.transport import Response
        runner = FakeRunner({"tiktok": Completed(0, fixture("ytdlp_tiktok.json"), "")})
        ctx, _, _ = make_ctx({"@tiktok": Response(403, "", "")}, runner=runner)
        rows = TikTokCreators().fetch(ctx, "tiktok")
        self.assertTrue(rows)
        self.assertNotIn("followers", rows[0].metrics)

    def test_followers_attached(self):
        runner = FakeRunner({"tiktok": Completed(0, fixture("ytdlp_tiktok.json"), "")})
        ctx, _, _ = make_ctx({"@tiktok": ok(fixture("tiktok_profile.html"))}, runner=runner)
        self.assertEqual(TikTokCreators().fetch(ctx, "tiktok")[0].metrics["followers"], 96_700_000)


class McpTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(tempfile.mkdtemp())
        self.server = mcp_server.Server(self.root)

    def call(self, name, **args):
        return self.server.handle({"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": name, "arguments": args}})["result"]

    def test_handshake(self):
        reply = self.server.handle({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": "2025-06-18"}})
        self.assertEqual(reply["result"]["protocolVersion"], "2025-06-18")
        self.assertIn("tools", reply["result"]["capabilities"])

    def test_notification_gets_no_reply(self):
        self.assertIsNone(self.server.handle({"jsonrpc": "2.0", "method": "notifications/initialized"}))

    def test_list_tools_have_schemas(self):
        tools = self.server.handle({"jsonrpc": "2.0", "id": 1, "method": "tools/list"})["result"]["tools"]
        self.assertEqual(len(tools), len(mcp_server.TOOLS))
        self.assertTrue(all(t["inputSchema"]["type"] == "object" for t in tools))

    def test_no_tool_scrapes_posts_or_sends(self):
        for word in ("run", "post_to", "send", "publish", "scrape"):
            self.assertFalse([n for n in mcp_server.TOOLS if word in n], word)

    def test_board_flow(self):
        self.assertFalse(self.call("trend_board_create", board="swipe")["isError"])
        self.assertFalse(self.call("trend_board_save", board="swipe", url="https://a.test/1", section="Hooks")["isError"])
        self.assertIn("https://a.test/1", self.call("trend_board_show", board="swipe")["content"][0]["text"])

    def test_watch_flow(self):
        self.call("trend_watch_add", list_name="gym", platform="tiktok", handle="sam")
        self.assertIn("sam", self.call("trend_watch_list")["content"][0]["text"])

    def test_outliers_broken_source_says_unknown(self):
        seeded(self.root, states=("BLOCKED", "BLOCKED", "BLOCKED"))
        body = self.call("trend_outliers", text="zzz")["content"][0]["text"]
        self.assertIn('"status": "unknown"', body)

    def test_output_carries_data_note(self):
        self.assertIn(mcp_server.DATA_NOTE, self.call("trend_board_list")["content"][0]["text"])

    def test_user_error_is_tool_error(self):
        self.assertTrue(self.call("trend_board_show", board="missing")["isError"])

    def test_bad_arguments_refused(self):
        self.assertTrue(self.call("trend_board_create")["isError"])
        self.assertTrue(self.call("trend_board_create", board=5)["isError"])
        self.assertTrue(self.call("trend_board_create", board="a", extra=1)["isError"])
        self.assertTrue(self.call("trend_outliers", limit=True)["isError"])
        self.assertTrue(self.call("trend_outliers", platforms=[1])["isError"])

    def test_unknown_tool_and_method(self):
        reply = self.server.handle({"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": "nope"}})
        self.assertEqual(reply["error"]["code"], mcp_server.INVALID_PARAMS)
        self.assertEqual(self.server.handle({"jsonrpc": "2.0", "id": 2, "method": "nope"})["error"]["code"], mcp_server.METHOD_NOT_FOUND)

    def test_invalid_requests(self):
        for bad in ([], "x", {"id": 1}, {"jsonrpc": "1.0", "id": 1, "method": "ping"}):
            self.assertEqual(self.server.handle(bad)["error"]["code"], mcp_server.INVALID_REQUEST)
        self.assertEqual(self.server.handle({"jsonrpc": "2.0", "id": 1, "method": "ping", "params": 3})["error"]["code"], mcp_server.INVALID_PARAMS)

    def test_crash_does_not_end_server(self):
        self.server._handlers["trend_board_list"] = lambda a: 1 / 0
        with self.assertLogs("trend_os.mcp_server", "ERROR"):
            self.assertTrue(self.call("trend_board_list")["isError"])
        self.assertIn("result", self.server.handle({"jsonrpc": "2.0", "id": 9, "method": "ping"}))

    def test_stdio_survives_bad_json(self):
        stdin = io.StringIO('{bad\n\n{"jsonrpc":"2.0","id":7,"method":"ping"}\n')
        stdout = io.StringIO()
        mcp_server.serve(self.root, stdin, stdout)
        lines = [json.loads(x) for x in stdout.getvalue().splitlines()]
        self.assertEqual((lines[0]["error"]["code"], lines[1]["id"]), (mcp_server.PARSE_ERROR, 7))


class WiringTests(unittest.TestCase):
    def test_engine_scores_followers_through(self):
        row = dataclasses.replace(post("a", "c", 10), metrics={"views": 10, "followers": 5, "posted_ts": 1.0})
        rows = [row] + [post(f"p{i}", "c", 1) for i in range(12)]
        from trend_os.baseline import score_posts
        top = next(s for s in score_posts(rows) if s.item_id == "a")
        self.assertEqual((top.followers, top.posted_ts), (5, 1.0))

    def test_records_module_still_refuses(self):
        self.assertEqual(Store(Path(tempfile.mkdtemp())).append([Record(NOW, "s", "1", "", "p", "c", "1", "post", "t")]), (0, 1))
        self.assertTrue(engine.SOURCE_CLASSES)


if __name__ == "__main__":
    unittest.main()


class PersonalReviewRegressions(unittest.TestCase):
    """One test per defect found in review."""

    def setUp(self):
        self.root = Path(tempfile.mkdtemp())

    def _report_with_failure(self, target):
        report = {"observed_at": NOW, "sources": [{"name": "tiktok_creators", "state": "OK", "failed_targets": [target]},
                                                  {"name": "youtube_shorts", "state": "OK"}, {"name": "x_syndication", "state": "OK"},
                                                  {"name": "substack_archive", "state": "OK"}, {"name": "linkedin_pages", "state": "OK"}]}
        (self.root / "runs" / "2026-11-10.json").write_text(json.dumps(report))

    def test_failed_creator_is_not_no_match(self):
        seeded(self.root)
        self._report_with_failure("sam: EMPTY")
        result = feed.search(self.root, feed.Query(creator="sam"), NOW_TS)
        self.assertEqual(result["status"], "unknown")
        self.assertIn("sam", result["coverage"])

    def test_failed_creator_with_old_data_is_partial(self):
        seeded(self.root)
        self._report_with_failure("c: EMPTY")
        self.assertEqual(feed.search(self.root, feed.Query(creator="c"), NOW_TS)["status"], "partial")

    def test_watched_but_unread_creator_is_unknown(self):
        seeded(self.root)
        watchlist.add(self.root, "new", "tiktok", "justadded")
        result = feed.search(self.root, feed.Query(list_name="new"), NOW_TS)
        self.assertEqual(result["status"], "unknown")
        self.assertIn("justadded", result["coverage"])

    def test_missing_audience_is_not_no_underdogs(self):
        seeded(self.root)
        result = feed.search(self.root, feed.Query(lens="underdog"), NOW_TS)
        self.assertEqual(result["status"], "unknown")
        self.assertIn("no audience size", result["coverage"])

    def test_missing_date_is_not_nothing(self):
        seeded(self.root)
        self.assertEqual(feed.search(self.root, feed.Query(lens="fast_start"), NOW_TS)["status"], "unknown")

    def test_blocked_audience_does_not_stop_host(self):
        from trend_os.transport import Response
        runner = FakeRunner({"tiktok": Completed(0, fixture("ytdlp_tiktok.json"), "")})
        ctx, transport, limiter = make_ctx({"@tiktok": Response(403, "", "")}, runner=runner)
        source = TikTokCreators()
        source.fetch(ctx, "tiktok")
        source.fetch(ctx, "tiktok")
        limiter.acquire("www.tiktok.com")  # still open
        self.assertEqual(len(transport.calls), 1)  # one refusal ends the extra requests

    def test_x_cannot_be_watched(self):
        with self.assertRaises(watchlist.WatchError):
            watchlist.add(self.root, "a", "x", "someone")

    def test_handle_rules_are_per_platform(self):
        watchlist.add(self.root, "a", "youtube", "has-hyphen")
        with self.assertRaises(watchlist.WatchError):
            watchlist.add(self.root, "a", "tiktok", "has-hyphen")

    def test_nan_refused(self):
        for bad in (dict(min_ratio=float("nan")), dict(since_days=float("nan")), dict(min_ratio=float("inf"))):
            with self.assertRaises(feed.QueryError):
                feed.filter_posts([], feed.Query(**bad), NOW_TS)

    def test_word_boundaries(self):
        self.assertFalse(feed.text_matches("run", "brunch"))
        self.assertTrue(feed.text_matches("run", "running"))
        self.assertTrue(feed.text_matches('"#gym"', "love#gym"))

    def test_corrupt_watchlist_does_not_stop_run(self):
        (self.root / "state").mkdir()
        (self.root / "state" / "watchlist.json").write_text("{bad")
        self.assertEqual(watchlist.effective_targets({"a": ("b",)}, self.root), {"a": ("b",)})
        with self.assertRaises(watchlist.WatchError):
            watchlist.load(self.root)

    def test_hand_edited_watchlist_is_rechecked_and_capped(self):
        (self.root / "state").mkdir()
        rows = [{"platform": "tiktok", "handle": "a/../b"}, {"platform": "myspace", "handle": "x"}, "junk",
                *[{"platform": "tiktok", "handle": f"h{i}"} for i in range(40)]]
        (self.root / "state" / "watchlist.json").write_text(json.dumps({"l": rows}))
        merged = watchlist.effective_targets({}, self.root)["tiktok_creators"]
        self.assertEqual(len(merged), watchlist.MAX_PER_PLATFORM["tiktok"])
        self.assertNotIn("a/../b", merged)

    def test_corrupt_board_is_contained(self):
        boards.create(self.root, "good")
        (self.root / "boards" / "bad.json").write_text("{bad")
        rows = {r["slug"]: r for r in boards.list_boards(self.root)}
        self.assertTrue(rows["bad"]["corrupt"])
        self.assertEqual(rows["good"]["items"], 0)
        with self.assertRaises(boards.BoardError):
            boards.show(self.root, "bad")

    def test_resave_updates_section(self):
        now = dt.datetime.fromisoformat(NOW)
        boards.create(self.root, "b")
        boards.save(self.root, "b", "https://a.test/1", "Old", now=now)
        self.assertEqual(boards.save(self.root, "b", "https://a.test/1", "New", now=now)["section"], "New")
        self.assertEqual(len(boards.show(self.root, "b")["items"]), 1)

    def test_tracking_params_still_find_stats(self):
        seeded(self.root)
        now = dt.datetime.fromisoformat(NOW)
        boards.create(self.root, "b")
        self.assertIsNotNone(boards.save(self.root, "b", "https://t.test/big/?utm=1", now=now)["stats"])

    def _serve(self, text):
        out = io.StringIO()
        mcp_server.serve(self.root, io.StringIO(text), out)
        return [json.loads(x) for x in out.getvalue().splitlines()]

    def test_hostile_tool_name_does_not_crash(self):
        lines = self._serve('{"jsonrpc":"2.0","id":1,"method":"tools/call","params":{"name":[]}}\n{"jsonrpc":"2.0","id":2,"method":"ping"}\n')
        self.assertEqual((lines[0]["error"]["code"], lines[1]["id"]), (mcp_server.INVALID_PARAMS, 2))

    def test_lone_surrogate_does_not_crash(self):
        out = io.TextIOWrapper(io.BytesIO(), encoding="utf-8")
        mcp_server.serve(self.root, io.StringIO('{"jsonrpc":"2.0","id":1,"method":"\\ud800"}\n{"jsonrpc":"2.0","id":"\\ud800","method":"ping"}\n'), out)
        out.flush()
        self.assertEqual(len(out.buffer.getvalue().splitlines()), 2)

    def test_internal_failure_answers_with_id(self):
        server = mcp_server.Server(self.root)
        server.handle = mock.Mock(side_effect=RuntimeError("boom"))
        with self.assertLogs("trend_os.mcp_server", "ERROR"):
            reply = mcp_server._answer(server, '{"jsonrpc":"2.0","id":5,"method":"ping"}')
        self.assertEqual((reply["id"], reply["error"]["code"]), (5, mcp_server.INTERNAL))


class HandEditedFileRegressions(unittest.TestCase):
    """Found by the independent verifier."""

    def setUp(self):
        self.root = Path(tempfile.mkdtemp())

    def _watch(self, rows):
        (self.root / "state").mkdir(exist_ok=True)
        (self.root / "state" / "watchlist.json").write_text(json.dumps({"l": rows}))

    def test_unhashable_platform_does_not_crash_targets(self):
        self._watch([{"platform": ["x"], "handle": "y"}, {"platform": {"a": 1}, "handle": "y"}])
        self.assertEqual(watchlist.effective_targets({"a": ("b",)}, self.root), {"a": ("b",)})

    def test_members_drops_malformed_rows(self):
        self._watch([{"platform": ["x"], "handle": "y"}, "junk", {"platform": "tiktok", "handle": "a/b"}, {"platform": "tiktok", "handle": "good"}])
        self.assertEqual(watchlist.members(self.root, "l"), {("tiktok", "good")})

    def test_board_items_are_checked(self):
        (self.root / "boards").mkdir()
        for body in ('{"items":[1]}', '{"items":[{"url":5}]}', '{"items":[{"id":"a","url":"https://a.test","section":"","note":1,"saved_at":""}]}'):
            (self.root / "boards" / "bad.json").write_text(body)
            for call in (lambda: boards.show(self.root, "bad"), lambda: boards.hook_bank(self.root, "bad"),
                         lambda: boards.save(self.root, "bad", "https://a.test/1")):
                with self.assertRaises(boards.BoardError):
                    call()
            self.assertTrue(boards.list_boards(self.root)[0]["corrupt"])


class HandEditedStatsRegressions(unittest.TestCase):
    BASE = {"id": "a", "url": "https://x.test/a", "section": "", "note": "", "saved_at": "z"}

    def test_bad_stats_read_as_corrupt(self):
        root = Path(tempfile.mkdtemp())
        (root / "boards").mkdir()
        for stats in (5, {"scraped_text": 5, "ratio": 1, "creator": "c"}, {"scraped_text": "t", "ratio": None, "creator": "c"},
                      {"scraped_text": "t", "ratio": "9", "creator": "c"}, {"scraped_text": "t", "ratio": True, "creator": "c"},
                      {"scraped_text": "t", "ratio": 1, "creator": 2}, {}):
            (root / "boards" / "bad.json").write_text(json.dumps({"items": [{**self.BASE, "stats": stats}]}))
            with self.assertRaises(boards.BoardError, msg=stats):
                boards.hook_bank(root, "bad")

    def test_plain_link_has_no_hook(self):
        root = Path(tempfile.mkdtemp())
        (root / "boards").mkdir()
        (root / "boards" / "ok.json").write_text(json.dumps({"items": [{**self.BASE, "stats": None}]}))
        self.assertEqual(boards.hook_bank(root, "ok"), [])
