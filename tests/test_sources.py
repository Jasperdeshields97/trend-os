"""Every adapter against a real-shaped good sample and a known-broken case."""
import json
import unittest

from tests.helpers import FakeRunner, fixture, make_ctx, ok
from trend_os.health import probe
from trend_os.sources.feeds import AppleCharts, GoogleTrends, RedditRss
from trend_os.sources.pages import InstagramAudio, TikTokDiscover, XSyndication, XTimeline, parse_uses
from trend_os.sources.video import TikTokCreators, YouTubeSearch, YouTubeShorts, classify
from trend_os.records import validate
from trend_os.states import SourceError, State
from trend_os.transport import Completed, Response

MISSING_404 = Response(404, "", "https://x.test/")


class Base(unittest.TestCase):
    def assert_state(self, state, func, *args):
        with self.assertRaises(SourceError) as caught:
            func(*args)
        self.assertIs(caught.exception.state, state)


class GoogleTrendsTests(Base):
    def test_parse(self):
        ctx, _, _ = make_ctx()
        rows = GoogleTrends().parse(ctx, fixture("gtrends.xml"), "US")
        self.assertEqual((rows[0].text, rows[0].attrs["traffic"]), ("measles", "1000+"))
        validate(rows[0])

    def test_truncated_refused(self):
        ctx, _, _ = make_ctx()
        self.assert_state(State.SHAPE_CHANGED, GoogleTrends().parse, ctx, fixture("gtrends.xml")[:200], "US")

    def test_entity_refused(self):
        ctx, _, _ = make_ctx()
        self.assert_state(State.SHAPE_CHANGED, GoogleTrends().parse, ctx, '<!DOCTYPE x [<!ENTITY a "b">]><rss/>', "US")

    def test_health(self):
        ctx, _, _ = make_ctx({"geo=US": ok(fixture("gtrends.xml")), "geo=ZZZZ": Response(400, "", "https://x.test/")})
        self.assertIs(probe(GoogleTrends(), ctx).state, State.OK)


class AppleTests(Base):
    def test_parse(self):
        ctx, _, _ = make_ctx()
        rows = AppleCharts().parse(ctx, fixture("apple.json"), "us")
        self.assertEqual(rows[0].kind, "sound")
        validate(rows[0])

    def test_bad_shape(self):
        ctx, _, _ = make_ctx()
        self.assert_state(State.SHAPE_CHANGED, AppleCharts().parse, ctx, '{"status":404}', "us")

    def test_health(self):
        ctx, _, _ = make_ctx({"us/music/most-played/50": ok(fixture("apple.json")), "nosuchkind": MISSING_404})
        self.assertIs(probe(AppleCharts(), ctx).state, State.OK)


class RedditTests(Base):
    def test_parse(self):
        ctx, _, _ = make_ctx()
        rows = RedditRss().parse(ctx, fixture("reddit.xml"), "Fitness")
        self.assertEqual(rows[0].creator, "r/Fitness")
        self.assertTrue(rows[0].url.startswith("https://www.reddit.com/"))
        validate(rows[0])

    def test_html_refused(self):
        ctx, _, _ = make_ctx()
        self.assert_state(State.SHAPE_CHANGED, RedditRss().parse, ctx, "<html><body>blocked", "Fitness")

    def test_health(self):
        ctx, _, _ = make_ctx({"r/Fitness": ok(fixture("reddit.xml")), "zz": MISSING_404})
        self.assertIs(probe(RedditRss(), ctx).state, State.OK)

    def test_rate_limit_is_not_no_trend(self):
        ctx, _, _ = make_ctx({"r/Fitness": Response(429, "", "https://x.test/")})
        self.assertIs(probe(RedditRss(), ctx).state, State.RATE_LIMITED)


class TikTokDiscoverTests(Base):
    def test_parse(self):
        ctx, _, _ = make_ctx()
        rows = TikTokDiscover().parse(ctx, fixture("tiktok_list.json"))
        self.assertEqual({r.kind for r in rows}, {"tag", "sound"})

    def test_captcha_inside_200_is_blocked(self):
        ctx, _, _ = make_ctx()
        self.assert_state(State.BLOCKED, TikTokDiscover().parse, ctx, fixture("tiktok_captcha.json"))

    def test_html_refused(self):
        ctx, _, _ = make_ctx()
        self.assert_state(State.SHAPE_CHANGED, TikTokDiscover().parse, ctx, "<html>")

    def test_health(self):
        ctx, _, _ = make_ctx({"discover/list": ok(fixture("tiktok_list.json")),
                              "nosuchpath": Response(200, "<html>", "https://www.tiktok.com/404?fromUrl=x")})
        self.assertIs(probe(TikTokDiscover(), ctx).state, State.OK)


class XTests(Base):
    def test_parse(self):
        ctx, _, _ = make_ctx()
        rows = XSyndication().parse(ctx, fixture("x.html"), "nasa")
        self.assertEqual(rows[0].metrics["likes"], 926)
        self.assertTrue(rows[0].url.startswith("https://x.com/"))
        validate(rows[0])

    def test_no_data_block(self):
        ctx, _, _ = make_ctx()
        self.assert_state(State.SHAPE_CHANGED, XSyndication().parse, ctx, "<html></html>", "nasa")

    def test_bad_handle_never_reaches_network(self):
        ctx, transport, _ = make_ctx()
        self.assert_state(State.EMPTY, XSyndication().fetch, ctx, "bad/../handle")
        self.assertEqual(transport.calls, [])

    def test_health_control_empty(self):
        ctx, _, _ = make_ctx({"nasa": ok(fixture("x.html")), "zz91": ok("")})
        self.assertIs(probe(XSyndication(), ctx).state, State.OK)


FX = "https://api.fxtwitter.com/2/profile/"
FX_MISSING = Response(404, '{"code":404,"results":[],"cursor":{"top":null,"bottom":null}}', FX + "x/statuses")


class XTimelineTests(Base):
    """FxTwitter's public timeline. The fixture is what the box read for hubermanlab on 2026-11-11, trimmed."""

    def test_parse_keeps_own_posts_and_drops_reposts(self):
        ctx, _, _ = make_ctx()
        rows = XTimeline().parse(ctx, fixture("x_timeline.json"), "HubermanLab")
        self.assertEqual([r.creator for r in rows], ["HubermanLab"] * 3)
        self.assertEqual(rows[0].metrics, {"likes": 67, "position": 1, "followers": 1905648, "comments": 16, "shares": 1,
                                           "quotes": 0, "views": 18037, "bookmarks": 8})
        self.assertEqual(rows[0].url, "https://x.com/hubermanlab/status/2120590681278488910")
        for row in rows:
            validate(row)

    def test_fetch_reads_the_timeline_url_on_its_own_budget(self):
        ctx, transport, _ = make_ctx({"hubermanlab/statuses": ok(fixture("x_timeline.json"), FX + "hubermanlab/statuses")})
        self.assertEqual(len(XTimeline().fetch(ctx, "hubermanlab")), 3)
        self.assertEqual(transport.calls, [FX + "hubermanlab/statuses"])
        self.assertEqual(XTimeline.host, "fxtwitter:timeline")

    def test_bad_handle_never_reaches_network(self):
        ctx, transport, _ = make_ctx()
        self.assert_state(State.EMPTY, XTimeline().fetch, ctx, "bad/../handle")
        self.assertEqual(transport.calls, [])

    def test_unknown_account_is_empty_and_does_not_stop_the_host(self):
        ctx, _, limiter = make_ctx({"zz91": FX_MISSING})
        self.assert_state(State.EMPTY, XTimeline().fetch, ctx, "this_user_not_real_zz91")
        limiter.acquire("fxtwitter:timeline")

    def test_probe_ok_needs_data_and_a_failing_control(self):
        good = ok(fixture("x_timeline.json").replace("hubermanlab", "nasa"), FX + "nasa/statuses")
        ctx, _, _ = make_ctx({"nasa": good, "zz91": FX_MISSING})
        self.assertIs(probe(XTimeline(), ctx).state, State.OK)

    def test_probe_is_not_ok_when_the_service_answers_missing_for_a_real_account(self):
        """Seen from the box: calls 10 s apart got 404 with no results, the same answer as an unknown account."""
        ctx, _, _ = make_ctx({"nasa": FX_MISSING, "zz91": FX_MISSING})
        self.assertIs(probe(XTimeline(), ctx).state, State.EMPTY)

    def test_probe_is_red_when_the_control_returns_posts(self):
        body = fixture("x_timeline.json")
        ctx, _, _ = make_ctx({"nasa": ok(body.replace("hubermanlab", "nasa"), FX + "nasa/statuses"),
                              "zz91": ok(body.replace("hubermanlab", "this_user_not_real_zz91"), FX + "zz91/statuses")})
        self.assertIs(probe(XTimeline(), ctx).state, State.SHAPE_CHANGED)

    def test_rate_limit_stops_the_host(self):
        ctx, _, limiter = make_ctx({"nasa": Response(429, "", FX + "nasa/statuses")})
        self.assert_state(State.RATE_LIMITED, XTimeline().fetch, ctx, "nasa")
        self.assert_state(State.RATE_LIMITED, limiter.acquire, "fxtwitter:timeline")

    def test_bad_shapes_are_shape_changed(self):
        ctx, _, _ = make_ctx()
        for body in ("<html>", "[]", '{"code":200}', '{"code":200,"results":["x"]}', '{"code":200,"results":[{"author":{"screen_name":"nasa"}}]}',
                     '{"code":200,"results":[{"type":"status","id":"1","url":"https://evil.test/x","likes":1,"author":{"screen_name":"nasa"}}]}'):
            with self.subTest(body):
                self.assert_state(State.SHAPE_CHANGED, XTimeline().parse, ctx, body, "nasa")

    def test_redirect_off_the_service_is_shape_changed(self):
        ctx, _, _ = make_ctx({"nasa": ok(fixture("x_timeline.json"), "https://elsewhere.test/nasa")})
        self.assert_state(State.SHAPE_CHANGED, XTimeline().fetch, ctx, "nasa")

    def test_only_reposts_reads_as_nothing(self):
        ctx, _, _ = make_ctx()
        self.assertEqual(XTimeline().parse(ctx, fixture("x_timeline.json"), "someone_else"), [])


class InstagramAudioTests(Base):
    def test_parse(self):
        ctx, _, _ = make_ctx()
        rows = InstagramAudio().parse(ctx, fixture("ig_audio.html"), "383951752211751", "https://www.instagram.com/reels/audio/1/")
        self.assertEqual(rows[0].metrics["uses"], 152000)
        self.assertEqual(rows[0].text, "Dhaaka")

    def test_units(self):
        self.assertEqual(parse_uses("1.2", "M"), 1_200_000)
        self.assertEqual(parse_uses("1,234", ""), 1234)

    def test_page_with_no_count(self):
        ctx, _, _ = make_ctx()
        self.assert_state(State.EMPTY, InstagramAudio().parse, ctx, "<html>", "1", "https://x.test/")

    def test_health_red_when_good_loses_count(self):
        ctx, _, _ = make_ctx({"/audio/": ok("<html>changed</html>")})
        self.assertIs(probe(InstagramAudio(), ctx).state, State.EMPTY)

    def test_login_wall_is_blocked(self):
        ctx, _, _ = make_ctx({"/audio/": Response(200, "<html>", "https://www.instagram.com/accounts/login/")})
        self.assertIs(probe(InstagramAudio(), ctx).state, State.BLOCKED)


class VideoTests(Base):
    def good_runner(self, name, bad_part, bad_err):
        return FakeRunner({bad_part: Completed(1, "null", bad_err), "yt": Completed(0, fixture(name), ""),
                           "tiktok": Completed(0, fixture(name), "")})

    def test_tiktok_fields(self):
        ctx, _, _ = make_ctx()
        rows = TikTokCreators().parse(ctx, fixture("ytdlp_tiktok.json"), "tiktok")
        self.assertEqual(rows[0].metrics["views"], 592900)
        self.assertEqual(rows[0].metrics["saves"], 1037)
        self.assertEqual(rows[0].attrs["sound"], "original sound")
        validate(rows[0])

    def test_youtube_followers(self):
        ctx, _, _ = make_ctx()
        rows = YouTubeShorts().parse(ctx, fixture("ytdlp_youtube.json"), "GregDoucette")
        self.assertEqual(rows[0].metrics["followers"], 2440000)

    def test_null_output_refused(self):
        ctx, _, _ = make_ctx()
        self.assert_state(State.SHAPE_CHANGED, TikTokCreators().parse, ctx, "null", "x")

    def test_classify(self):
        self.assertIs(classify("ERROR: Sign in to confirm you're not a bot").state, State.BLOCKED)
        self.assertIs(classify("HTTP Error 429: Too Many Requests").state, State.RATE_LIMITED)
        self.assertIs(classify("HTTP Error 404: Not Found").state, State.EMPTY)
        self.assertIs(classify("some new failure").state, State.SHAPE_CHANGED)

    def test_health_tiktok(self):
        runner = self.good_runner("ytdlp_tiktok.json", "zz91", "ERROR: Unable to extract secondary user ID")
        ctx, _, _ = make_ctx({"@tiktok": ok(fixture("tiktok_profile.html"))}, runner=runner)
        self.assertIs(probe(TikTokCreators(), ctx).state, State.OK)

    def test_health_youtube(self):
        runner = self.good_runner("ytdlp_youtube.json", "zz91", "ERROR: HTTP Error 404: Not Found")
        ctx, _, _ = make_ctx(runner=runner)
        self.assertIs(probe(YouTubeShorts(), ctx).state, State.OK)

    def test_bot_check_is_blocked_not_empty(self):
        ctx, _, _ = make_ctx(runner=FakeRunner({"Greg": Completed(1, "", "ERROR: Sign in to confirm you're not a bot")}))
        self.assertIs(probe(YouTubeShorts(), ctx).state, State.BLOCKED)

    def test_search_empty_query_refused(self):
        ctx, _, _ = make_ctx()
        self.assert_state(State.EMPTY, YouTubeSearch().fetch, ctx, "")

    def test_pin_mismatch_refused(self):
        ctx, _, _ = make_ctx(runner=FakeRunner({}, version="2099.01.01"))
        self.assert_state(State.SHAPE_CHANGED, TikTokCreators().fetch, ctx, "tiktok")

    def test_no_impersonation_flags(self):
        runner = FakeRunner({"tiktok": Completed(0, fixture("ytdlp_tiktok.json"), "")})
        ctx, _, _ = make_ctx({"@tiktok": ok(fixture("tiktok_profile.html"))}, runner=runner)
        TikTokCreators().fetch(ctx, "tiktok")
        flat = " ".join(runner.calls[-1])
        for word in ("--impersonate", "--cookies", "--proxy", "--username"):
            self.assertNotIn(word, flat)


class FixtureSanity(unittest.TestCase):
    def test_json_fixtures_parse(self):
        for name in ("apple.json", "tiktok_list.json", "tiktok_captcha.json", "ytdlp_tiktok.json", "ytdlp_youtube.json"):
            json.loads(fixture(name))


if __name__ == "__main__":
    unittest.main()


class ReviewRegressionSources(Base):
    def test_handle_with_digits_is_not_a_block(self):
        self.assertIs(classify("ERROR: [youtube:tab] @creator403x: HTTP Error 404: Not Found").state, State.EMPTY)
        self.assertIs(classify("ERROR: @a429b: This channel does not have a shorts tab").state, State.EMPTY)

    def test_no_videos_is_empty(self):
        self.assertIs(classify("ERROR: [tiktok:user] x: This account does not have any videos posted").state, State.EMPTY)

    def test_decimal_comma_refused(self):
        self.assert_state(State.SHAPE_CHANGED, parse_uses, "1,2", "M")
        self.assert_state(State.SHAPE_CHANGED, parse_uses, "1.2.3", "K")

    def test_tiktok_captcha_stops_host(self):
        ctx, _, limiter = make_ctx()
        self.assert_state(State.BLOCKED, TikTokDiscover().parse, ctx, fixture("tiktok_captcha.json"))
        self.assert_state(State.BLOCKED, limiter.acquire, "www.tiktok.com")

    def test_x_non_dict_entry(self):
        ctx, _, _ = make_ctx()
        body = '<script id="__NEXT_DATA__">{"props":{"pageProps":{"timeline":{"entries":["x"]}}}}</script>'
        self.assert_state(State.SHAPE_CHANGED, XSyndication().parse, ctx, body, "nasa")

    def test_redirect_off_host(self):
        ctx, _, _ = make_ctx({"/audio/": Response(200, "<html>", "https://consent.other.test/x")})
        self.assertIs(probe(InstagramAudio(), ctx).state, State.SHAPE_CHANGED)

    def test_url_with_markup_refused(self):
        from trend_os.records import InvalidRecord, Record
        with self.assertRaises(InvalidRecord):
            validate(Record("2026-11-10T00:00:00+00:00", "s", "1", "https://a.test/>\nInjected", "p", "c", "1", "post", "t"))


class SearchProbeTests(Base):
    def test_health_search(self):
        runner = FakeRunner({"ytsearch": Completed(0, fixture("ytdlp_youtube.json"), "")})
        ctx, _, _ = make_ctx(runner=runner)
        self.assertIs(probe(YouTubeSearch(), ctx).state, State.OK)
