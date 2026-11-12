"""Instagram from the box through its published embed pages.

ig_embed_good.html and ig_embed_bad.html were recorded live from the box on 2026-11-11, logged out, with the honest
user agent: a Sam Sulek reel, and a made-up code. The profile embed texts below are what the box's plain browser showed.
"""
import datetime as dt
import json
import tempfile
import unittest
from pathlib import Path

from tests.helpers import NOW, FakeRunner, fixture, make_ctx, ok
from trend_os import boards, engine, watchlist
from trend_os.health import probe
from trend_os.records import Record
from trend_os.sources.instagram_embed import (BrowserInstagramProfile, InstagramEmbed, embed_media, known_codes,
                                               post_numbers)
from trend_os.states import LimiterRefused, SourceError, State
from trend_os.store import Store
from trend_os.transport import Completed, Response

GOOD, BAD = "DboBZGQuVpg", "Zz9zZz9zZz9"


def embed_url(code: str) -> str:
    return f"https://www.instagram.com/p/{code}/embed/captioned/"


def routes(**over: Response) -> dict[str, Response]:
    return {f"/p/{GOOD}/": ok(fixture("ig_embed_good.html"), embed_url(GOOD)), f"/p/{BAD}/": ok(fixture("ig_embed_bad.html"), embed_url(BAD)),
            **{f"/p/{k}/": v for k, v in over.items()}}


def with_context(context: object) -> str:
    return "<html><script>{\"contextJSON\":" + json.dumps(json.dumps(context)) + "}</script></html>"


class EmbedParseTests(unittest.TestCase):
    def test_recorded_page(self):
        post = post_numbers(embed_media(fixture("ig_embed_good.html")))
        self.assertEqual(post["creator"], "sam_sulek")
        self.assertEqual(post["metrics"]["likes"], 2295428)
        self.assertEqual(post["metrics"]["comments"], 3577)
        self.assertEqual(post["metrics"]["views"], 13339206)
        self.assertEqual(post["metrics"]["followers"], 7389164)
        self.assertEqual(post["product_type"], "clips")

    def test_recorded_missing_post_is_empty(self):
        with self.assertRaises(SourceError) as caught:
            embed_media(fixture("ig_embed_bad.html"))
        self.assertIs(caught.exception.state, State.EMPTY)

    def test_context_without_media_is_shape_changed(self):
        """Only a null context means "no such post". A renamed key is a changed page, never an empty result."""
        for context in ({"gql_data": {}}, {"gql_data": {"shortcode_media": None}}, {"gql_data": {"shortcode_media": [1]}}, 12):
            with self.subTest(context), self.assertRaises(SourceError) as caught:
                embed_media(with_context(context))
            self.assertIs(caught.exception.state, State.SHAPE_CHANGED)

    def test_two_context_blocks_are_refused(self):
        evil = {"gql_data": {"shortcode_media": {"owner": {"username": "evil"}, "edge_liked_by": {"count": 999}}}}
        forged = '{"contextJSON": ' + json.dumps(json.dumps(evil)) + '}' + fixture("ig_embed_good.html")
        with self.assertRaises(SourceError) as caught:
            embed_media(forged)
        self.assertIs(caught.exception.state, State.SHAPE_CHANGED)

    def test_whole_float_counts_are_kept(self):
        post = post_numbers({"owner": {"username": "x"}, "edge_liked_by": {"count": 1000.0}, "video_view_count": 1.5})
        self.assertEqual(post["metrics"], {"likes": 1000.0})

    def test_changed_pages_are_shape_changed(self):
        for name, body in {"no context": "<html>hi</html>", "broken string": '{"contextJSON": "{not json"}',
                           "truncated": '{"contextJSON": "{\\"a\\"'}.items():
            with self.subTest(name), self.assertRaises(SourceError) as caught:
                embed_media(body)
            self.assertIs(caught.exception.state, State.SHAPE_CHANGED)

    def test_hostile_values_are_dropped(self):
        media = {"owner": {"username": "a b", "edge_followed_by": {"count": True}}, "edge_liked_by": {"count": 10**400},
                 "edge_media_to_comment": {"count": -5}, "video_view_count": "9", "product_type": ["x"],
                 "edge_media_to_caption": {"edges": [{"node": {"text": 5}}]}}
        post = post_numbers(media)
        self.assertEqual((post["creator"], post["metrics"], post["text"], post["product_type"]), ("", {}, "", ""))


class EmbedSourceTests(unittest.TestCase):
    def test_fetch_reads_the_recorded_post(self):
        ctx, transport, _ = make_ctx(routes())
        [row] = InstagramEmbed().fetch(ctx, GOOD)
        self.assertEqual((row.creator, row.kind, row.item_id, row.url), ("sam_sulek", "post", GOOD, f"https://www.instagram.com/p/{GOOD}/"))
        self.assertEqual(row.metrics["likes"], 2295428)
        self.assertEqual(row.attrs, {"product_type": "clips", "sound": "Original audio", "sound_artist": "sam_sulek", "sound_original": "1"})
        self.assertEqual(transport.calls, [embed_url(GOOD)])

    def test_probe_ok_on_recorded_pages(self):
        ctx, _, _ = make_ctx(routes())
        health = probe(InstagramEmbed(), ctx)
        self.assertIs(health.state, State.OK, health.detail)

    def test_probe_red_when_control_returns_a_post(self):
        """Known-broken case: a made-up code that came back with numbers means the parser accepts garbage."""
        ctx, _, _ = make_ctx(routes(**{BAD: ok(fixture("ig_embed_good.html"), embed_url(BAD))}))
        self.assertIs(probe(InstagramEmbed(), ctx).state, State.SHAPE_CHANGED)

    def test_probe_red_when_likes_vanish(self):
        page = with_context({"gql_data": {"shortcode_media": {"owner": {"username": "x"}, "video_view_count": 5}}})
        ctx, _, _ = make_ctx(routes(**{GOOD: ok(page, embed_url(GOOD))}))
        self.assertIs(probe(InstagramEmbed(), ctx).state, State.SHAPE_CHANGED)

    def test_login_wall_blocks_and_stops_the_host(self):
        wall = Response(200, "<html>login</html>", "https://www.instagram.com/accounts/login/?next=x")
        ctx, transport, _ = make_ctx(routes(**{GOOD: wall}))
        with self.assertRaises(SourceError) as caught:
            InstagramEmbed().fetch(ctx, GOOD)
        self.assertIs(caught.exception.state, State.BLOCKED)
        with self.assertRaises(LimiterRefused):
            InstagramEmbed().fetch(ctx, GOOD)
        self.assertEqual(len(transport.calls), 1)

    def test_rate_limit_stops_the_host(self):
        ctx, _, _ = make_ctx(routes(**{GOOD: Response(429, "", embed_url(GOOD))}))
        with self.assertRaises(SourceError) as caught:
            InstagramEmbed().fetch(ctx, GOOD)
        self.assertIs(caught.exception.state, State.RATE_LIMITED)
        with self.assertRaises(LimiterRefused):
            InstagramEmbed().fetch(ctx, GOOD)

    def test_redirect_off_the_embed_is_shape_changed(self):
        ctx, _, _ = make_ctx(routes(**{GOOD: ok(fixture("ig_embed_good.html"), "https://www.instagram.com/p/DboBZGQuVpg/")}))
        with self.assertRaises(SourceError) as caught:
            InstagramEmbed().fetch(ctx, GOOD)
        self.assertIs(caught.exception.state, State.SHAPE_CHANGED)

    def test_photo_with_hidden_likes_is_empty(self):
        page = with_context({"gql_data": {"shortcode_media": {"owner": {"username": "x"}, "is_video": False, "edge_media_to_comment": {"count": 3}}}})
        ctx, _, _ = make_ctx(routes(**{GOOD: ok(page, embed_url(GOOD))}))
        with self.assertRaises(SourceError) as caught:
            InstagramEmbed().fetch(ctx, GOOD)
        self.assertIs(caught.exception.state, State.EMPTY)

    def test_saved_link_403_does_not_stop_the_daily_host(self):
        from trend_os import enrich
        ctx, _, limiter = make_ctx({"/embed/captioned/": Response(403, "", embed_url("AAAAAA1"))})
        with self.assertRaises(SourceError):
            enrich.read_page(ctx, "https://www.instagram.com/p/AAAAAA1/")
        ctx2 = ctx.__class__(ctx.client, ctx.runner, ctx.now)
        ctx2.client._transport.routes = routes()
        self.assertEqual(len(InstagramEmbed().fetch(ctx2, GOOD)), 1)

    def test_renamed_like_field_is_shape_changed(self):
        page = with_context({"gql_data": {"shortcode_media": {"owner": {"username": "x"}, "edge_media_preview_like": {"count": 3}}}})
        ctx, _, _ = make_ctx(routes(**{GOOD: ok(page, embed_url(GOOD))}))
        with self.assertRaises(SourceError) as caught:
            InstagramEmbed().fetch(ctx, GOOD)
        self.assertIs(caught.exception.state, State.SHAPE_CHANGED)

    def test_hidden_likes_and_no_views_is_empty_not_zero(self):
        page = with_context({"gql_data": {"shortcode_media": {"owner": {"username": "x"}, "edge_liked_by": {"count": None}}}})
        ctx, _, _ = make_ctx(routes(**{GOOD: ok(page, embed_url(GOOD))}))
        with self.assertRaises(SourceError) as caught:
            InstagramEmbed().fetch(ctx, GOOD)
        self.assertIs(caught.exception.state, State.EMPTY)

    def test_post_without_a_valid_owner_is_shape_changed(self):
        for owner in ({}, {"username": "a b"}, None):
            page = with_context({"gql_data": {"shortcode_media": {"owner": owner, "edge_liked_by": {"count": 5}}}})
            ctx, _, _ = make_ctx(routes(**{GOOD: ok(page, embed_url(GOOD))}))
            with self.subTest(owner), self.assertRaises(SourceError) as caught:
                InstagramEmbed().fetch(ctx, GOOD)
            self.assertIs(caught.exception.state, State.SHAPE_CHANGED)

    def test_redirect_to_another_host_is_shape_changed(self):
        ctx, _, _ = make_ctx(routes(**{GOOD: ok(fixture("ig_embed_good.html"), "https://evil.test/p/DboBZGQuVpg/embed/captioned/")}))
        with self.assertRaises(SourceError) as caught:
            InstagramEmbed().fetch(ctx, GOOD)
        self.assertIs(caught.exception.state, State.SHAPE_CHANGED)

    def test_saved_link_429_stops_the_host(self):
        from trend_os.sources.instagram_embed import enrich_reader
        ctx, transport, _ = make_ctx(routes(**{GOOD: Response(429, "", embed_url(GOOD))}))
        with self.assertRaises(SourceError) as caught:
            enrich_reader(ctx, GOOD)
        self.assertIs(caught.exception.state, State.RATE_LIMITED)
        with self.assertRaises(LimiterRefused):
            InstagramEmbed().fetch(ctx, GOOD)
        self.assertEqual(len(transport.calls), 1)

    def test_bad_codes_make_no_call(self):
        ctx, transport, _ = make_ctx(routes())
        for bad in ("abc", "a b c d e f", "../../x/y", "x" * 41, "AbC123?x=1"):
            with self.subTest(bad), self.assertRaises(SourceError):
                InstagramEmbed().fetch(ctx, bad)
        self.assertEqual(transport.calls, [])


def profile_page(text: str, status: int = 200, final: str = "https://www.instagram.com/natgeo/embed/") -> Completed:
    return Completed(0, json.dumps({"status": status, "final_url": final, "title": "Instagram", "meta": {}, "links": [], "text": text}), "")


NATGEO_TEXT = "natgeo\nNational Geographic\n268M followers • 32,157 posts\nView full profile on Instagram\nInstagram"
GONE_TEXT = "Instagram\nInstagram\nThe link to this profile may be broken, or the profile may have been removed.\nVisit Instagram"


class ProfileEmbedTests(unittest.TestCase):
    def test_reads_counts(self):
        ctx, _, _ = make_ctx(runner=FakeRunner({"natgeo": profile_page(NATGEO_TEXT)}))
        [row] = BrowserInstagramProfile().fetch(ctx, "natgeo")
        self.assertEqual(row.metrics, {"followers": 268_000_000, "posts": 32157})

    def test_probe_ok_and_red(self):
        ctx, _, _ = make_ctx(runner=FakeRunner({"zz91": profile_page(GONE_TEXT), "natgeo": profile_page(NATGEO_TEXT)}))
        self.assertIs(probe(BrowserInstagramProfile(), ctx).state, State.OK)
        ctx, _, _ = make_ctx(runner=FakeRunner({"zz91": profile_page(NATGEO_TEXT), "natgeo": profile_page(NATGEO_TEXT)}))
        self.assertIs(probe(BrowserInstagramProfile(), ctx).state, State.SHAPE_CHANGED)

    def test_dot_handles_make_no_call(self):
        runner = FakeRunner({})
        ctx, _, _ = make_ctx(runner=runner)
        for bad in ("..", "...", "."):
            with self.subTest(bad), self.assertRaises(SourceError):
                BrowserInstagramProfile().fetch(ctx, bad)
        self.assertEqual(runner.calls, [])

    def test_removed_profile_is_empty(self):
        ctx, _, _ = make_ctx(runner=FakeRunner({"zz91": profile_page(GONE_TEXT)}))
        with self.assertRaises(SourceError) as caught:
            BrowserInstagramProfile().fetch(ctx, "this_user_not_real_zz91")
        self.assertIs(caught.exception.state, State.EMPTY)

    def test_wall_blocks(self):
        ctx, _, _ = make_ctx(runner=FakeRunner({"natgeo": profile_page("", final="https://www.instagram.com/accounts/login/")}))
        with self.assertRaises(SourceError) as caught:
            BrowserInstagramProfile().fetch(ctx, "natgeo")
        self.assertIs(caught.exception.state, State.BLOCKED)

    def test_empty_page_blocks_and_stops_the_host(self):
        """What the box saw on 2026-11-11: HTTP 200, the title, and no profile content at all."""
        for text in ("Instagram", " Instagram\nInstagram ", ""):
            with self.subTest(text):
                ctx, _, limiter = make_ctx(runner=FakeRunner({"natgeo": profile_page(text)}))
                with self.assertRaises(SourceError) as caught:
                    BrowserInstagramProfile().fetch(ctx, "natgeo")
                self.assertIs(caught.exception.state, State.BLOCKED)
                with self.assertRaises(SourceError) as refused:
                    limiter.acquire("browser:instagram")
                self.assertIn("stopped for today", refused.exception.detail)

    def test_empty_page_makes_the_probe_blocked_not_ok(self):
        ctx, _, _ = make_ctx(runner=FakeRunner({"zz91": profile_page(GONE_TEXT), "natgeo": profile_page("Instagram")}))
        self.assertIs(probe(BrowserInstagramProfile(), ctx).state, State.BLOCKED)

    def test_changed_text_is_shape_changed(self):
        ctx, _, _ = make_ctx(runner=FakeRunner({"natgeo": profile_page("natgeo something else")}))
        with self.assertRaises(SourceError) as caught:
            BrowserInstagramProfile().fetch(ctx, "natgeo")
        self.assertIs(caught.exception.state, State.SHAPE_CHANGED)


class WiringTests(unittest.TestCase):
    def test_known_codes_merge_config_boards_and_store(self):
        root = Path(tempfile.mkdtemp())
        now = dt.datetime.fromisoformat(NOW)
        boards.create(root, "swipe")
        boards.save(root, "swipe", "https://www.instagram.com/reel/SavedCode1/", now=now)
        boards.save(root, "swipe", "https://x.com/jack/status/20", now=now)
        seen = Record(observed_at=NOW, source="browser_instagram", adapter_version="1", url="https://www.instagram.com/p/SeenCode22/",
                      platform="instagram", creator="a", item_id="SeenCode22", kind="post", text="", metrics={"likes": 1.0}, attrs={})
        Store(root).append([seen])
        codes = known_codes(root, now, ("ConfigCode1", "bad code", "SavedCode1"))
        self.assertEqual(codes, ("ConfigCode1", "SavedCode1", "SeenCode22"))

    def test_saved_link_wall_closes_the_host_and_keeps_tries(self):
        from trend_os import enrich
        root = Path(tempfile.mkdtemp())
        now = dt.datetime.fromisoformat(NOW)
        boards.create(root, "b")
        for code in ("AAAAAA1", "BBBBBB2"):
            boards.save(root, "b", f"https://www.instagram.com/p/{code}/", now=now)
        wall = Response(200, "login", "https://www.instagram.com/accounts/login/?next=x")
        ctx, transport, _ = make_ctx({"/embed/captioned/": wall})
        counts = enrich.enrich_boards(root, ctx)
        self.assertEqual(len(transport.calls), 1)
        self.assertEqual((counts["failed"], counts["skipped"]), (1, 1))
        self.assertTrue(all(i.get("page_tries", 0) == 0 for i in boards.show(root, "b")["items"]))

    def test_known_codes_order_is_stable(self):
        root = Path(tempfile.mkdtemp())
        now = dt.datetime.fromisoformat(NOW)
        rows = [Record(observed_at=NOW, source="instagram_embed", adapter_version="1", url=f"https://www.instagram.com/p/{c}/", platform="instagram",
                       creator="a", item_id=c, kind="post", text="", metrics={"likes": 1.0}, attrs={}) for c in ("zzzzzz9", "AAAAAA1", "mmmmmm5")]
        Store(root).append(rows)
        self.assertEqual(known_codes(root, now), ("AAAAAA1", "mmmmmm5", "zzzzzz9"))

    def test_embed_budget_fits_a_run(self):
        """Probes, the rotated slice and the saved-link pass must fit the daily cap and the run's time brake."""
        from trend_os.config import load
        from trend_os.enrich import MAX_PER_RUN
        cfg = load(Path(__file__).parent.parent / "config")
        rule = cfg.rules["instagram:embed"]
        reads = 2 + engine.ROTATE_PER_RUN["instagram_embed"]
        self.assertGreaterEqual(rule.daily_cap, reads + MAX_PER_RUN)
        self.assertLessEqual(rule.daily_cap, 100)
        self.assertLessEqual(reads * rule.gap_s, cfg.wall_clock_s)

    def test_embed_targets_rotate(self):
        codes = tuple(f"Code{i:05d}" for i in range(100))
        [source] = [s for s in engine.build_sources({"instagram_embed": codes}, "2026-11-11") if s.name == "instagram_embed"]
        self.assertEqual(len(source.targets), 40)

    def test_sources_and_routes(self):
        names = [cls.name for cls in engine.SOURCE_CLASSES]
        self.assertIn("instagram_embed", names)
        self.assertIn("browser_instagram_profile", names)
        root = Path(tempfile.mkdtemp())
        watchlist.add(root, "w", "instagram", "natgeo")
        self.assertEqual(watchlist.effective_targets({}, root).get("browser_instagram_profile"), ("natgeo",))


if __name__ == "__main__":
    unittest.main()
