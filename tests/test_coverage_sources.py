"""New sources, saved-link reading, importers and the save door: normal use and known-broken cases."""
import datetime as dt
import json
import os
import stat
import tempfile
import threading
import unittest
import urllib.error
import urllib.parse
import urllib.request
import zipfile
from http.server import ThreadingHTTPServer
from pathlib import Path
from unittest import mock

from tests.helpers import NOW, fixture, make_ctx, ok, post
from trend_os import boards, enrich, funnel, importers, save_door, watchlist
from trend_os.baseline import score_posts
from trend_os.digest import KNOWN_LIMITS, render
from trend_os.health import probe
from trend_os.records import Record, validate
from trend_os.sources.pages import TikTokDiscoverUS
from trend_os.sources.publishing import LinkedInPages, SubstackArchive, ld_blocks
from trend_os.sources.threads import ThreadsProfiles, ThreadsTags
from trend_os.states import SourceError, State
from trend_os.transport import Response

MISSING = Response(404, "", "")
LOGIN = Response(200, "<html>", "https://www.threads.com/login/?next=x")
FRESH = json.dumps([{"commit": {"committer": {"date": "2026-11-10T01:54:43Z"}}}])
OLD = json.dumps([{"commit": {"committer": {"date": "2026-10-01T00:00:00Z"}}}])


class Base(unittest.TestCase):
    def assert_state(self, state, func, *args):
        with self.assertRaises(SourceError) as caught:
            func(*args)
        self.assertIs(caught.exception.state, state)


class SubstackTests(Base):
    def test_parse(self):
        ctx, _, _ = make_ctx()
        row = SubstackArchive().parse(ctx, fixture("substack.json"), "www.a.com")[0]
        self.assertEqual((row.metrics["likes"], row.metrics["comments"], row.metrics["shares"], row.creator), (208, 16, 19, "www.a.com"))
        self.assertIn("posted_ts", row.metrics)
        validate(row)

    def test_bad_shape(self):
        ctx, _, _ = make_ctx()
        self.assert_state(State.SHAPE_CHANGED, SubstackArchive().parse, ctx, '{"nope":1}', "a.com")
        self.assert_state(State.SHAPE_CHANGED, SubstackArchive().parse, ctx, '{"posts":[{"id":1}]}', "a.com")

    def test_health(self):
        ctx, _, _ = make_ctx({"lennys": ok(fixture("substack.json")), "zz91": MISSING})
        self.assertIs(probe(SubstackArchive(), ctx).state, State.OK)

    def test_custom_domain_redirect_allowed(self):
        ctx, _, _ = make_ctx({"a.substack.com": ok(fixture("substack.json"), "https://www.custom.com/api/v1/archive")})
        self.assertTrue(SubstackArchive().fetch(ctx, "a.substack.com"))

    def test_bad_domain_never_fetched(self):
        ctx, transport, _ = make_ctx()
        for bad in ("a.com/../x", "-x.com", "localhost", "a b.com", "@evil.com"):
            self.assert_state(State.EMPTY, SubstackArchive().fetch, ctx, bad)
        self.assertEqual(transport.calls, [])

    def test_scored_on_likes(self):
        rows = [Record(NOW, "substack_archive", "1", f"https://a.test/{i}", "substack", "a.com", str(i), "post", "t", {"likes": 10}, {}, NOW) for i in range(12)]
        rows.append(Record(NOW, "substack_archive", "1", "https://a.test/big", "substack", "a.com", "big", "post", "t", {"likes": 100}, {}, NOW))
        top = score_posts(rows)[0]
        self.assertEqual((top.item_id, top.metric, top.ratio), ("big", "likes", 10.0))


class LinkedInTests(Base):
    def test_parse(self):
        ctx, _, _ = make_ctx()
        row = LinkedInPages().parse(ctx, fixture("linkedin.html"), "company/acme")[0]
        self.assertEqual((row.metrics["likes"], row.metrics["followers"]), (4831, 5505137))
        self.assertNotIn("?", row.url)
        validate(row)

    def test_no_data_is_shape_changed(self):
        ctx, _, _ = make_ctx()
        self.assert_state(State.SHAPE_CHANGED, LinkedInPages().parse, ctx, "<html>", "company/a")

    def test_health(self):
        ctx, _, _ = make_ctx({"anthropicresearch": ok(fixture("linkedin.html")), "zz91": MISSING})
        self.assertIs(probe(LinkedInPages(), ctx).state, State.OK)

    def test_999_blocks_and_stops(self):
        ctx, _, limiter = make_ctx({"linkedin": Response(999, "", "")})
        self.assertIs(probe(LinkedInPages(), ctx).state, State.BLOCKED)
        self.assert_state(State.BLOCKED, limiter.acquire, "www.linkedin.com")

    def test_authwall_is_blocked(self):
        ctx, _, _ = make_ctx({"linkedin": Response(200, "<html>", "https://www.linkedin.com/authwall?x=1")})
        self.assertIs(probe(LinkedInPages(), ctx).state, State.BLOCKED)

    def test_ten_posts_can_score(self):
        rows = [Record(NOW, "linkedin_pages", "1", f"https://a.test/{i}", "linkedin", "c", str(i), "post", "t", {"likes": 10}, {}, NOW) for i in range(9)]
        self.assertTrue(score_posts(rows))

    def test_malformed_ld_skipped(self):
        self.assertEqual(ld_blocks('<script type="application/ld+json">{bad</script>'), [])

    def test_bad_page_never_fetched(self):
        ctx, transport, _ = make_ctx()
        self.assert_state(State.EMPTY, LinkedInPages().fetch, ctx, "../jobs")
        self.assertEqual(transport.calls, [])


class ThreadsTests(Base):
    def test_tag(self):
        ctx, _, _ = make_ctx()
        row = ThreadsTags().parse(ctx, fixture("threads_tag.html"), "fitness", "https://www.threads.com/tag/fitness")[0]
        self.assertEqual((row.metrics["threads"], row.metrics["recent_threads"]), (44_000_000, 197_000))

    def test_profile(self):
        ctx, _, _ = make_ctx()
        row = ThreadsProfiles().parse(ctx, fixture("threads_profile.html"), "zuck", "https://www.threads.com/@zuck")[0]
        self.assertEqual((row.metrics["followers"], row.metrics["threads"], row.kind), (5_800_000, 175, "profile"))
        validate(row)

    def test_tag_health(self):
        ctx, _, _ = make_ctx({"tag/fitness": ok(fixture("threads_tag.html")), "zzqq": ok("<html>empty</html>")})
        self.assertIs(probe(ThreadsTags(), ctx).state, State.OK)

    def test_profile_health_login_is_missing_and_host_stays_open(self):
        ctx, _, limiter = make_ctx({"@zuck": ok(fixture("threads_profile.html")), "zz91": LOGIN})
        self.assertIs(probe(ThreadsProfiles(), ctx).state, State.OK)
        limiter.acquire("www.threads.com")

    def test_real_block_still_stops(self):
        ctx, _, limiter = make_ctx({"threads": Response(429, "", "")})
        self.assertIs(probe(ThreadsTags(), ctx).state, State.RATE_LIMITED)
        self.assert_state(State.RATE_LIMITED, limiter.acquire, "www.threads.com")

    def test_page_change_is_red(self):
        ctx, _, _ = make_ctx({"threads": ok("<html>new layout</html>")})
        self.assertIs(probe(ThreadsTags(), ctx).state, State.SHAPE_CHANGED)

    def test_rising_tags(self):
        def rec(when, n):
            return Record(when, "threads_tags", "1", "https://www.threads.com/tag/a", "threads", "", "a", "tag", "a", {"recent_threads": n})
        later = "2026-11-11T12:00:00+00:00"
        self.assertEqual(len(funnel.rising_tags([rec(NOW, 100), rec(later, 120)], "2026-11-11")), 1)
        self.assertEqual(funnel.rising_tags([rec(NOW, 100), rec(later, 105)], "2026-11-11"), [])
        self.assertEqual(funnel.rising_tags([rec(NOW, 100)], "2026-11-10"), [])


class TikTokUsTests(Base):
    def routes(self, commits=FRESH, body=None):
        return {"api.github.com": ok(commits), "discover-list-us": ok(body or fixture("tiktok_list.json")), "no-such-file": MISSING}

    def test_health(self):
        ctx, _, _ = make_ctx(self.routes())
        self.assertIs(probe(TikTokDiscoverUS(), ctx).state, State.OK)

    def test_old_feed_is_stale(self):
        ctx, _, _ = make_ctx(self.routes(commits=OLD))
        self.assertIs(probe(TikTokDiscoverUS(), ctx).state, State.STALE)

    def test_blocked_upstream_is_stale(self):
        ctx, _, _ = make_ctx(self.routes(body=fixture("tiktok_captcha.json")))
        self.assertIs(probe(TikTokDiscoverUS(), ctx).state, State.STALE)

    def test_bad_commit_data(self):
        ctx, _, _ = make_ctx(self.routes(commits="{}"))
        self.assertIs(probe(TikTokDiscoverUS(), ctx).state, State.SHAPE_CHANGED)


class EnrichTests(Base):
    def setUp(self):
        self.root = Path(tempfile.mkdtemp())
        boards.create(self.root, "b")
        self.now = dt.datetime.fromisoformat(NOW)

    def test_x(self):
        ctx, transport, _ = make_ctx({"api.fxtwitter.com": ok(fixture("fx.json"))})
        page = enrich.read_page(ctx, "https://x.com/jack/status/20?s=20")
        self.assertEqual((page["likes"], page["creator"], page["followers"]), (200000, "jack", 12479246))
        self.assertNotIn("views", page)
        self.assertEqual(transport.calls, ["https://api.fxtwitter.com/jack/status/20"])

    def test_threads(self):
        ctx, _, _ = make_ctx({"threads": ok(fixture("threads_post.html"))})
        self.assertEqual(enrich.read_page(ctx, "https://www.threads.net/@a/post/AbC_d-1")["scraped_text"], "A saved post body.")

    def test_linkedin(self):
        ctx, _, _ = make_ctx({"linkedin": ok(fixture("linkedin_post.html"))})
        page = enrich.read_page(ctx, "https://www.linkedin.com/posts/acme_x-activity-1-aB")
        self.assertEqual((page["likes"], page["comments"], page["creator"]), (4831, 267, "Acme"))

    def test_instagram(self):
        """Saved Instagram links are read through the embed page, rebuilt from the code alone."""
        ctx, transport, _ = make_ctx({"/p/DboBZGQuVpg/embed/captioned/": ok(fixture("ig_embed_good.html"), "https://www.instagram.com/p/DboBZGQuVpg/embed/captioned/")})
        page = enrich.read_page(ctx, "https://www.instagram.com/reel/DboBZGQuVpg/?igsh=x")
        self.assertEqual((page["likes"], page["creator"], page["views"]), (2295428, "sam_sulek", 13339206))
        self.assertEqual(transport.calls, ["https://www.instagram.com/p/DboBZGQuVpg/embed/captioned/"])

    def test_unknown_or_hostile_urls_are_never_fetched(self):
        ctx, transport, _ = make_ctx()
        for url in ("https://example.com/x", "https://169.254.169.254/latest", "https://x.com.evil.test/a/status/1", "https://evil.test/https://x.com/a/status/1",
                    "https://www.linkedin.com/jobs/1", "https://www.instagram.com/accounts/login/"):
            self.assertIsNone(enrich.read_page(ctx, url), url)
        self.assertEqual(transport.calls, [])

    def test_fills_saved_link(self):
        boards.save(self.root, "b", "https://x.com/jack/status/20", now=self.now)
        ctx, _, _ = make_ctx({"api.fxtwitter.com": ok(fixture("fx.json"))})
        self.assertEqual(enrich.enrich_boards(self.root, ctx)["filled"], 1)
        item = boards.show(self.root, "b")["items"][0]
        self.assertEqual(item["page"]["creator"], "jack")
        self.assertEqual(boards.hook_bank(self.root, "b")[0]["scraped_hook"], "just setting up my twttr")

    def test_filled_link_is_not_read_again(self):
        boards.save(self.root, "b", "https://x.com/jack/status/20", now=self.now)
        ctx, transport, _ = make_ctx({"api.fxtwitter.com": ok(fixture("fx.json"))})
        enrich.enrich_boards(self.root, ctx)
        enrich.enrich_boards(self.root, ctx)
        self.assertEqual(len(transport.calls), 1)

    def test_failure_gives_up_after_three_tries(self):
        boards.save(self.root, "b", "https://x.com/jack/status/20", now=self.now)
        ctx, transport, _ = make_ctx({"api.fxtwitter.com": MISSING})
        for _ in range(5):
            enrich.enrich_boards(self.root, ctx)
        self.assertEqual(len(transport.calls), enrich.MAX_TRIES)

    def test_block_ends_the_batch(self):
        boards.save(self.root, "b", "https://x.com/a/status/1", now=self.now)
        boards.save(self.root, "b", "https://x.com/a/status/2", now=self.now)
        ctx, transport, limiter = make_ctx({"api.fxtwitter.com": Response(429, "", "")})
        counts = enrich.enrich_boards(self.root, ctx)
        self.assertEqual((counts["failed"], counts["skipped"], len(transport.calls)), (1, 1, 1))
        limiter.acquire("api.fxtwitter.com")  # optional reads never stop a host

    def test_limit(self):
        for i in range(3):
            boards.save(self.root, "b", f"https://x.com/a/status/{i}", now=self.now)
        ctx, transport, _ = make_ctx({"api.fxtwitter.com": ok(fixture("fx.json"))})
        enrich.enrich_boards(self.root, ctx, limit=2)
        self.assertEqual(len(transport.calls), 2)


class ImporterTests(Base):
    def setUp(self):
        self.root = Path(tempfile.mkdtemp())
        self.dir = Path(tempfile.mkdtemp())

    def write(self, name, text):
        path = self.dir / name
        path.write_text(text, encoding="utf-8")
        return path

    def test_x_archive(self):
        result = importers.import_file(self.root, self.write("like.js", fixture("x_like.js")), "b")
        self.assertEqual(result["added"], 2)
        urls = {i["url"] for i in boards.show(self.root, "b")["items"]}
        self.assertEqual(urls, {"https://x.com/i/status/20", "https://x.com/i/status/21"})

    def test_instagram_saved(self):
        self.assertEqual(importers.import_file(self.root, self.write("saved_posts.json", fixture("ig_saved.json")), "b")["added"], 2)

    def test_zip(self):
        path = self.dir / "export.zip"
        with zipfile.ZipFile(path, "w") as archive:
            archive.writestr("data/like.js", fixture("x_like.js"))
            archive.writestr("data/other.js", "window.YTD.x = [1]")
        self.assertEqual(importers.import_file(self.root, path, "b")["added"], 2)

    def test_reimport_adds_nothing(self):
        path = self.write("like.js", fixture("x_like.js"))
        importers.import_file(self.root, path, "b")
        self.assertEqual(importers.import_file(self.root, path, "b")["added"], 0)

    def test_no_links_is_an_error_not_zero(self):
        for text in ("{}", "[]", '{"a":"b"}', "window.YTD.like.part0 = []"):
            with self.assertRaises(importers.ImportFailed, msg=text):
                importers.import_file(self.root, self.write("a.json", text), "b")

    def test_garbage_is_an_error(self):
        with self.assertRaises(importers.ImportFailed):
            importers.import_file(self.root, self.write("a.json", "not json"), "b")

    def test_bad_zip(self):
        with self.assertRaises(importers.ImportFailed):
            importers.import_file(self.root, self.write("a.zip", "not a zip"), "b")

    def test_hostile_values_are_not_links(self):
        data = {"tweetId": "1; rm", "href": "https://www.instagram.com/reel/a/<script>", "x": "javascript:alert(1)"}
        self.assertEqual(importers.links_in(data), [])

    def test_deep_nesting_does_not_crash(self):
        deep = "[" * 200000 + "]" * 200000
        with self.assertRaises(importers.ImportFailed):
            importers.parse_text(deep)


class SaveDoorUnitTests(Base):
    def setUp(self):
        self.root = Path(tempfile.mkdtemp())
        self.token = save_door.load_token(self.root)

    def test_host_rules(self):
        save_door.check_host("127.0.0.1")
        save_door.check_host("100.94.214.125")
        for bad in ("0.0.0.0", "178.104.246.183", "8.8.8.8", "localhost", "::"):
            with self.assertRaises(save_door.DoorError, msg=bad):
                save_door.check_host(bad)

    def test_token_is_private_and_stable(self):
        path = save_door.token_path(self.root)
        self.assertEqual(stat.S_IMODE(os.stat(path).st_mode), 0o600)
        self.assertEqual(save_door.load_token(self.root), self.token)
        self.assertGreater(len(self.token), 30)

    def test_wrong_token(self):
        for bad in ({}, {"token": ""}, {"token": "x"}, {"token": self.token[:-1]}):
            self.assertEqual(save_door.save_from(self.root, self.token, {**bad, "url": "https://a.test/1"})[0], 401)

    def test_save(self):
        status, _ = save_door.save_from(self.root, self.token, {"token": self.token, "url": "https://a.test/1"})
        self.assertEqual(status, 200)
        self.assertEqual(len(boards.show(self.root, "inbox")["items"]), 1)

    def test_link_inside_shared_text(self):
        save_door.save_from(self.root, self.token, {"token": self.token, "text": "look at https://a.test/2 wow"})
        self.assertEqual(boards.show(self.root, "inbox")["items"][0]["url"], "https://a.test/2")

    def test_bad_input(self):
        for fields in ({"url": "javascript:alert(1)"}, {"url": ""}, {"url": "http://a.test/"}):
            self.assertEqual(save_door.save_from(self.root, self.token, {"token": self.token, **fields})[0], 400)
        self.assertEqual(save_door.save_from(self.root, self.token, {"token": self.token, "url": "https://a.test", "board": "../x"})[0], 400)
        self.assertEqual(save_door.save_from(self.root, self.token, {"token": self.token, "url": "https://a.test", "board": "missing"})[0], 400)

    def test_message_never_contains_token(self):
        for fields in ({"token": self.token, "url": "https://a.test/1"}, {"token": "bad"}):
            self.assertNotIn(self.token, save_door.save_from(self.root, self.token, fields)[1])

    def test_bookmarklet(self):
        text = save_door.bookmarklet("http://100.94.214.125:8787", self.token)
        self.assertTrue(text.startswith("javascript:"))
        self.assertIn("encodeURIComponent(location.href)", text)


class SaveDoorHttpTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(tempfile.mkdtemp())
        self.token = save_door.load_token(self.root)
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), save_door.make_handler(self.root, self.token))
        self.base = f"http://127.0.0.1:{self.server.server_address[1]}"
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.addCleanup(self.server.server_close)
        self.addCleanup(self.server.shutdown)

    def request(self, path, data=None):
        req = urllib.request.Request(self.base + path, data=data, headers={"Content-Type": "application/json"} if data is not None else {})
        try:
            with urllib.request.urlopen(req, timeout=5) as resp:
                return resp.status, resp.read().decode()
        except urllib.error.HTTPError as exc:
            with exc:
                return exc.code, exc.read().decode()

    def test_get_save(self):
        q = urllib.parse.urlencode({"token": self.token, "url": "https://a.test/1"})
        self.assertEqual(self.request(f"/save?{q}")[0], 200)

    def test_post_save(self):
        status, body = self.request("/save", json.dumps({"token": self.token, "url": "https://a.test/2"}).encode())
        self.assertEqual((status, json.loads(body)["message"]), (200, "Saved to inbox."))

    def test_no_token(self):
        self.assertEqual(self.request("/save?url=https://a.test/1")[0], 401)

    def test_html_is_escaped(self):
        q = urllib.parse.urlencode({"token": self.token, "url": "https://a.test/1", "board": "<script>"})
        self.assertNotIn("<script>", self.request(f"/save?{q}")[1])

    def test_bad_post_bodies(self):
        self.assertEqual(self.request("/save", b"not json")[0], 400)
        self.assertEqual(self.request("/save", b"[1]")[0], 400)
        self.assertEqual(self.request("/save", b"x" * (save_door.MAX_BODY + 1))[0], 413)

    def test_home_needs_token(self):
        self.assertEqual(self.request("/")[0], 404)
        status, body = self.request(f"/?token={self.token}")
        self.assertEqual(status, 200)
        self.assertIn("<form", body)

    def test_unknown_path_and_manifest_gate(self):
        self.assertEqual(self.request("/etc/passwd")[0], 404)
        self.assertEqual(self.request("/manifest.webmanifest")[0], 404)
        self.assertEqual(self.request(f"/manifest.webmanifest?token={self.token}")[0], 200)


class DigestLimitTests(unittest.TestCase):
    def test_known_limits_are_stated(self):
        self.assertIn(KNOWN_LIMITS, render({"day": "2026-11-10", "sources": []}, [], [], []))


class WatchNewPlatforms(unittest.TestCase):
    def setUp(self):
        self.root = Path(tempfile.mkdtemp())

    def test_substack_linkedin_threads(self):
        watchlist.add(self.root, "w", "substack", "www.a.com")
        watchlist.add(self.root, "w", "linkedin", "company/acme")
        watchlist.add(self.root, "w", "threads", "someone")
        merged = watchlist.effective_targets({}, self.root)
        self.assertEqual((merged["substack_archive"], merged["linkedin_pages"], merged["browser_threads"]), (("www.a.com",), ("company/acme",), ("someone",)))

    def test_bad_handles(self):
        for platform, handle in (("substack", "a.com/x"), ("linkedin", "jobs/1"), ("threads", "a/b")):
            with self.assertRaises(watchlist.WatchError):
                watchlist.add(self.root, "w", platform, handle)

    def test_post_helper_still_works(self):
        self.assertEqual(post("a", "c", 1).kind, "post")


if __name__ == "__main__":
    unittest.main()


class SourceReviewRegressions(Base):
    """One test per defect found in review."""

    def setUp(self):
        self.root = Path(tempfile.mkdtemp())
        self.now = dt.datetime.fromisoformat(NOW)

    def test_empty_token_file_is_refused(self):
        path = save_door.token_path(self.root)
        path.parent.mkdir(parents=True)
        path.touch(mode=0o600)
        with self.assertRaises(save_door.DoorError):
            save_door.load_token(self.root)

    def test_empty_token_never_authenticates(self):
        self.assertEqual(save_door.save_from(self.root, "", {"url": "https://a.test/1"})[0], 401)
        self.assertEqual(save_door.save_from(self.root, "", {"token": "", "url": "https://a.test/1"})[0], 401)

    def test_world_readable_token_is_refused(self):
        save_door.load_token(self.root)
        os.chmod(save_door.token_path(self.root), 0o644)
        with self.assertRaises(save_door.DoorError):
            save_door.load_token(self.root)

    def test_saved_link_cannot_park_a_host(self):
        boards.create(self.root, "b")
        boards.save(self.root, "b", "https://www.linkedin.com/posts/a_b-activity-1-x", now=self.now)
        ctx, _, limiter = make_ctx({"linkedin": Response(999, "", "")})
        enrich.enrich_boards(self.root, ctx)
        limiter.acquire("www.linkedin.com")
        self.assertEqual(limiter.parked(), {})

    def test_crash_in_reader_is_counted(self):
        boards.create(self.root, "b")
        boards.save(self.root, "b", "https://www.linkedin.com/posts/a_b-activity-1-x", now=self.now)
        ctx, _, _ = make_ctx({"linkedin": ok('<script type="application/ld+json">{"@graph":5}</script>')})
        self.assertEqual(enrich.enrich_boards(self.root, ctx)["failed"], 1)

    def test_graph_of_wrong_type(self):
        self.assertEqual(ld_blocks('<script type="application/ld+json">{"@graph":5}</script>'), [])

    def test_ld_scan_is_linear(self):
        import time
        started = time.monotonic()
        ld_blocks('<script type="application/ld+json">' * 50_000)
        self.assertLess(time.monotonic() - started, 2)

    def test_target_returning_nothing_counts_as_failed(self):
        from tests.test_analysis import Good
        from trend_os import engine

        class Silent(Good):
            def fetch(self, ctx, target):
                return [] if target in ("x", "y") else super().fetch(ctx, target)
        ctx, _, _ = make_ctx()
        self.assertEqual(engine.gather(Silent(targets=("t", "x", "y")), ctx).run.state, "PARTIAL")

    def test_limiter_refusal_costs_no_try(self):
        boards.create(self.root, "b")
        boards.save(self.root, "b", "https://x.com/a/status/1", now=self.now)
        ctx, transport, limiter = make_ctx({"api.fxtwitter.com": ok(fixture("fx.json"))})
        limiter.stop("api.fxtwitter.com", State.RATE_LIMITED)
        enrich.enrich_boards(self.root, ctx)
        self.assertNotIn("page_tries", boards.show(self.root, "b")["items"][0])
        self.assertEqual(transport.calls, [])

    def test_one_closed_host_does_not_block_others(self):
        boards.create(self.root, "b")
        boards.save(self.root, "b", "https://x.com/a/status/1", now=self.now)
        boards.save(self.root, "b", "https://www.threads.com/@a/post/AbCdE", now=self.now)
        ctx, _, limiter = make_ctx({"threads": ok(fixture("threads_post.html"))})
        limiter.stop("api.fxtwitter.com", State.BLOCKED)
        self.assertEqual(enrich.enrich_boards(self.root, ctx)["filled"], 1)

    def test_unrouted_links_do_not_use_the_budget(self):
        boards.create(self.root, "b")
        for i in range(3):
            boards.save(self.root, "b", f"https://www.youtube.com/watch?v={i}", now=self.now)
        boards.save(self.root, "b", "https://x.com/a/status/1", now=self.now)
        ctx, _, _ = make_ctx({"api.fxtwitter.com": ok(fixture("fx.json"))})
        self.assertEqual(enrich.enrich_boards(self.root, ctx, limit=1)["filled"], 1)

    def test_page_data_is_cleaned(self):
        self.assertEqual(enrich._clean({"scraped_text": "x" * 5000, "likes": "many", "views": True, "comments": 3, "other": 1}),
                         {"scraped_text": "x" * enrich.TEXT_MAX, "comments": 3})

    def test_private_domains_refused(self):
        ctx, transport, _ = make_ctx()
        for bad in ("169.254.169.254", "box.ts.net", "a.internal", "127.0.0.1.nip.io", "a.local"):
            self.assert_state(State.EMPTY, SubstackArchive().fetch, ctx, bad)
        self.assertEqual(transport.calls, [])

    def test_one_substack_403_leaves_the_rest_open(self):
        ctx, _, limiter = make_ctx({"a.substack.com": Response(403, "", "")})
        self.assert_state(State.BLOCKED, SubstackArchive().fetch, ctx, "a.substack.com")
        limiter.acquire("substack")

    def test_substack_429_stops(self):
        ctx, _, limiter = make_ctx({"a.substack.com": Response(429, "", "")})
        self.assert_state(State.RATE_LIMITED, SubstackArchive().fetch, ctx, "a.substack.com")
        self.assert_state(State.RATE_LIMITED, limiter.acquire, "substack")

    def test_tag_login_wall_is_a_block(self):
        ctx, _, _ = make_ctx({"tag/fitness": LOGIN})
        self.assertIs(probe(ThreadsTags(), ctx).state, State.BLOCKED)

    def test_decimal_comma_reads_as_missing(self):
        from trend_os.sources.threads import FOLLOWERS_RE, count
        self.assertIsNone(count(FOLLOWERS_RE.search("1,2K Followers")))

    def test_us_file_name_checked(self):
        ctx, transport, _ = make_ctx()
        self.assert_state(State.EMPTY, TikTokDiscoverUS().fetch, ctx, "../secrets")
        self.assertEqual(transport.calls, [])

    def _zip_with_links(self, count, payload=None):
        path = Path(tempfile.mkdtemp()) / "a.zip"
        with zipfile.ZipFile(path, "w", zipfile.ZIP_DEFLATED) as archive:
            for i in range(count):
                archive.writestr(f"like{i}.js", payload or fixture("x_like.js"))
        return path

    def assert_too_much(self, path):
        with self.assertRaises(importers.ImportFailed) as caught:
            importers.import_file(self.root, path, "b")
        self.assertIn("too much data", str(caught.exception))

    def test_too_many_zip_members_refused(self):
        self.assert_too_much(self._zip_with_links(importers.MAX_MEMBERS + 1))

    def test_oversized_zip_member_refused(self):
        with mock.patch.object(importers, "MAX_BYTES", 1000):
            self.assert_too_much(self._zip_with_links(1, fixture("x_like.js") + " " * 5000))

    def test_oversized_zip_total_refused(self):
        with mock.patch.object(importers, "MAX_TOTAL_BYTES", 300):
            self.assert_too_much(self._zip_with_links(3))

    def test_lying_zip_header_is_capped(self):
        archive = mock.Mock()
        handle = mock.MagicMock()
        handle.__enter__.return_value.read.return_value = b"x" * 2000
        archive.open.return_value = handle
        with mock.patch.object(importers, "MAX_BYTES", 1000), self.assertRaises(importers.ImportFailed):
            importers._read_member(archive, mock.Mock())
        handle.__enter__.return_value.read.assert_called_once_with(1001)

    def test_oversized_file_refused(self):
        path = Path(tempfile.mkdtemp()) / "like.js"
        path.write_text(fixture("x_like.js") + " " * 5000)
        with mock.patch.object(importers, "MAX_BYTES", 1000), self.assertRaises(importers.ImportFailed) as caught:
            importers.import_file(self.root, path, "b")
        self.assertIn("MB", str(caught.exception))

    def test_substack_redirect_to_private_refused(self):
        ctx, _, _ = make_ctx({"a.substack.com": ok(fixture("substack.json"), "https://box.ts.net/x")})
        self.assert_state(State.SHAPE_CHANGED, SubstackArchive().fetch, ctx, "a.substack.com")

    def test_bad_section_on_import(self):
        with self.assertRaises(boards.BoardError):
            boards.save_many(self.root, "b", ["https://a.test/1"], "<bad>")

    def test_door_refuses_past_thread_cap(self):
        self.assertEqual(save_door.BoundedServer._slots._initial_value, save_door.MAX_THREADS)


class PacingRegressions(unittest.TestCase):
    def test_rotation_covers_everything(self):
        from trend_os.engine import rotate
        targets = tuple(str(i) for i in range(92))
        seen = set()
        day = dt.date(2026, 11, 1)
        for i in range(6):
            part = rotate(targets, (day + dt.timedelta(days=i)).isoformat(), 35)
            self.assertEqual(len(part), 35)
            seen.update(part)
        self.assertEqual(seen, set(targets))

    def test_rotation_leaves_small_lists(self):
        from trend_os.engine import rotate
        self.assertEqual(rotate(("a", "b"), "2026-11-01", 35), ("a", "b"))
        self.assertEqual(rotate(("a", "b", "c"), "", 1), ("a", "b", "c"))

    def test_substack_asks_for_one_allowed_page(self):
        ctx, transport, _ = make_ctx({"a.com": ok(fixture("substack.json"))})
        SubstackArchive().fetch(ctx, "a.com")
        self.assertEqual(len(transport.calls), 1)
        self.assertIn("limit=25", transport.calls[0])
        self.assertNotIn("offset", transport.calls[0])
