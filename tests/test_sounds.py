"""Sounds: chart sources, the ranked list, the niche count and the preview measurement. No network, no ffmpeg.

The chart fixtures are what the box read on 2026-11-12, trimmed.
"""
from __future__ import annotations

import array
import json
import math
import tempfile
import unittest
from pathlib import Path

from tests.helpers import NOW, fixture, make_ctx, ok
from trend_os import sound_measure, sounds
from trend_os.health import probe
from trend_os.records import Record, validate
from trend_os.sources.charts import ShazamCharts, SpotifyDaily, norm, sound_key
from trend_os.states import SourceError, State
from trend_os.transport import Completed, Response

FRESH = "2026-11-12T05:00:00+00:00"
KWORB = "https://kworb.net/spotify/country/"
SHAZAM = "https://www.shazam.com/services/charts/csv/"


def ctx_at(now: str, routes=None, runner=None):
    ctx, transport, limiter = make_ctx(routes, runner)
    return type(ctx)(ctx.client, ctx.runner, now), transport, limiter


class KeyTests(unittest.TestCase):
    def test_same_song_named_two_ways_has_one_key(self):
        self.assertEqual(sound_key("KAROL G, Judeline & rusowsky", "BbY WOW"), sound_key("KAROL G", "BbY WOW (w/ Judeline, rusowsky)"))
        self.assertEqual(sound_key("Zach Bryan & Lana Del Rey", "Lies (feat. Lana Del Rey)"), sound_key("Zach Bryan", "Lies"))
        self.assertNotEqual(sound_key("A", "Home"), sound_key("B", "Home"))

    def test_non_latin_names_do_not_collapse_to_one_key(self):
        self.assertNotEqual(norm("夜に駆ける"), norm("アイドル"))


class SpotifyTests(unittest.TestCase):
    def assert_state(self, state, fn, *args):
        with self.assertRaises(SourceError) as caught:
            fn(*args)
        self.assertIs(caught.exception.state, state)

    def test_parse_reads_streams_and_movement(self):
        ctx, _, _ = ctx_at(FRESH)
        rows = SpotifyDaily().parse(ctx, fixture("sounds_kworb.html"), "us_daily")
        first = rows[0]
        self.assertEqual((first.text, first.item_id), ("Housewife - Tate McRae", "spotify:2sFepQNyl1WjpROruP8bJ0"))
        self.assertEqual(first.metrics, {"position": 1, "streams": 1062368, "position_change": 0, "streams_change": 12189,
                                         "week_streams": 7671031, "week_change": -104176})
        self.assertEqual(first.attrs["chart_date"], "2026-11-10")
        new = next(r for r in rows if r.attrs.get("entry") == "new")
        self.assertNotIn("streams_change", new.metrics)
        both = next(r for r in rows if "BbY WOW" in r.text)
        self.assertEqual(both.attrs["artist"], "KAROL G, Judeline, rusowsky")
        for row in rows:
            validate(row)

    def test_stale_page_is_stale(self):
        ctx, _, _ = ctx_at("2026-11-20T05:00:00+00:00")
        self.assert_state(State.STALE, SpotifyDaily().parse, ctx, fixture("sounds_kworb.html"), "us_daily")

    def test_bad_pages_are_shape_changed(self):
        ctx, _, _ = ctx_at(FRESH)
        page = fixture("sounds_kworb.html")
        for body in ("<html>Access denied</html>", page.replace("2026/11/10", "2026/13/45"),
                     page.replace("1,062,368", "lots"), page.replace("track/2sFepQNyl1WjpROruP8bJ0.html", "track/x.html")):
            with self.subTest(body[:30]):
                self.assert_state(State.SHAPE_CHANGED, SpotifyDaily().parse, ctx, body, "us_daily")

    def test_a_footer_row_is_skipped_but_a_table_with_no_chart_rows_is_shape_changed(self):
        ctx, _, _ = ctx_at(FRESH)
        page = fixture("sounds_kworb.html")
        with_footer = page.replace("</tbody>", "<tr><td>Total</td><td>9</td></tr></tbody>")
        self.assertEqual(len(SpotifyDaily().parse(ctx, with_footer, "us_daily")), len(SpotifyDaily().parse(ctx, page, "us_daily")))
        head = page.split("<tbody>")[0]
        self.assert_state(State.SHAPE_CHANGED, SpotifyDaily().parse, ctx, head + "<tbody><tr><td>1</td><td>x</td></tr></tbody>", "us_daily")

    def test_bad_chart_name_never_reaches_network(self):
        ctx, transport, _ = ctx_at(FRESH)
        self.assert_state(State.EMPTY, SpotifyDaily().fetch, ctx, "../../etc")
        self.assertEqual(transport.calls, [])

    def test_probe_ok_and_red(self):
        missing = Response(404, "<html>not found</html>", KWORB + "zz_daily.html")
        good = ok(fixture("sounds_kworb.html"), KWORB + "us_daily.html")
        ctx, _, _ = ctx_at(FRESH, {"us_daily": good, "zz_daily": missing})
        self.assertIs(probe(SpotifyDaily(), ctx).state, State.OK)
        ctx, _, _ = ctx_at(FRESH, {"us_daily": good, "zz_daily": good})
        self.assertIs(probe(SpotifyDaily(), ctx).state, State.SHAPE_CHANGED)
        ctx, _, _ = ctx_at(FRESH, {"us_daily": ok("<html>Access denied</html>", KWORB + "us_daily.html"), "zz_daily": missing})
        self.assertIs(probe(SpotifyDaily(), ctx).state, State.SHAPE_CHANGED)


class ShazamTests(unittest.TestCase):
    def test_parse_reads_rank_artist_title(self):
        ctx, _, _ = ctx_at(FRESH)
        rows = ShazamCharts().parse(ctx, fixture("sounds_shazam_top.csv"), "top-200/united-states")
        self.assertEqual((rows[0].text, rows[0].metrics), ("BbY WOW - KAROL G, Judeline & rusowsky", {"position": 1}))
        self.assertEqual(rows[0].item_id, "shazam:top-200:bby wow|karol g")
        self.assertEqual([r.metrics["position"] for r in rows], list(range(1, len(rows) + 1)))
        for row in rows:
            validate(row)

    def test_the_two_charts_keep_separate_items(self):
        ctx, _, _ = ctx_at(FRESH)
        top = ShazamCharts().parse(ctx, fixture("sounds_shazam_top.csv"), "top-200/united-states")
        disc = ShazamCharts().parse(ctx, fixture("sounds_shazam_disc.csv"), "discovery/united-states")
        self.assertFalse({r.item_id for r in top} & {r.item_id for r in disc})

    def test_bad_files(self):
        ctx, _, _ = ctx_at(FRESH)
        self.assertEqual(ShazamCharts().parse(ctx, "﻿\n", "top-200/united-states"), [])
        for body in ("<html>blocked</html>", "Rank,Artist,Title\nx,A,B\n", "Rank,Artist,Title\n1,A\n", 'Rank,Artist,Title\n1,"","T"\n'):
            with self.subTest(body), self.assertRaises(SourceError) as caught:
                ShazamCharts().parse(ctx, body, "top-200/united-states")
            self.assertIs(caught.exception.state, State.SHAPE_CHANGED)

    def test_probe_ok_and_red(self):
        good = ok(fixture("sounds_shazam_top.csv"), SHAZAM + "top-200/united-states")
        ctx, _, _ = ctx_at(FRESH, {"zz91": Response(404, "", SHAZAM + "x"), "united-states": good})
        self.assertIs(probe(ShazamCharts(), ctx).state, State.OK)
        ctx, _, _ = ctx_at(FRESH, {"zz91": good, "united-states": good})
        self.assertIs(probe(ShazamCharts(), ctx).state, State.SHAPE_CHANGED)
        ctx, _, _ = ctx_at(FRESH, {"zz91": Response(404, "", SHAZAM + "x"), "united-states": ok("﻿\n", SHAZAM + "y")})
        self.assertIs(probe(ShazamCharts(), ctx).state, State.EMPTY)

    def test_bad_chart_name_never_reaches_network(self):
        ctx, transport, _ = ctx_at(FRESH)
        with self.assertRaises(SourceError):
            ShazamCharts().fetch(ctx, "top-200/../../x")
        self.assertEqual(transport.calls, [])


def chart(source: str, platform: str, position: int, artist: str, title: str, *, day: str = "2026-11-12", chart_name: str = "",
          metrics: dict | None = None, attrs: dict | None = None) -> Record:
    return Record(observed_at=f"{day}T04:10:00+00:00", source=source, adapter_version="1", url="https://example.test/s", platform=platform,
                  creator=artist, item_id=f"{source}:{chart_name}:{sound_key(artist, title)}", kind="sound", text=f"{title} - {artist}",
                  metrics={"position": position, **(metrics or {})}, attrs={"artist": artist, "title": title, "chart": chart_name, **(attrs or {})})


def reel(item: str, text: str, sound: str, *, artist: str = "", original: bool = False, platform: str = "instagram",
         creator: str = "lifter", day: str = "2026-11-12") -> Record:
    attrs = {"sound": sound, **({"sound_artist": artist} if artist else {}), **({"sound_original": "1"} if original else {})}
    return Record(observed_at=f"{day}T04:10:00+00:00", source="instagram_embed", adapter_version="1", url=f"https://example.test/{item}",
                  platform=platform, creator=creator, item_id=item, kind="post", text=text, metrics={"likes": 10}, attrs=attrs)


GYM = ("gym", "workout", "lifting")


class RankingTests(unittest.TestCase):
    def test_a_song_on_more_charts_ranks_higher_and_keeps_every_position(self):
        records = [chart("sounds_spotify", "spotify", 1, "Tate McRae", "Housewife", metrics={"streams": 1_000_000}),
                   chart("sounds_spotify", "spotify", 5, "Someone", "Filler", metrics={"streams": 10}),
                   chart("sounds_shazam", "shazam", 2, "Tate McRae", "Housewife", chart_name="top-200/united-states"),
                   chart("sounds_shazam", "shazam", 1, "Additup", "Gangster Bxtch", chart_name="top-200/united-states")]
        listing = sounds.build(records, niche=None)
        self.assertEqual([s["title"] for s in listing["sounds"]], ["Housewife", "Gangster Bxtch", "Filler"])
        top = listing["sounds"][0]
        self.assertEqual(top["positions"], {"spotify": 1, "shazam top-200": 2})
        self.assertEqual((top["popularity"], top["popularity_unit"]), (1_000_000, "Spotify US streams a day"))
        self.assertEqual(listing["day"], "2026-11-12")

    def test_direction_from_spotify_week_change(self):
        def one(change: int) -> str:
            row = chart("sounds_spotify", "spotify", 1, "A", "T", metrics={"streams": 100, "week_streams": 1000 + change, "week_change": change})
            return sounds.build([row], niche=None)["sounds"][0]["direction"]
        self.assertEqual([one(200), one(-200), one(10)], ["rising", "falling", "steady"])

    def test_direction_from_rank_history_and_unknown_without_history(self):
        today = chart("sounds_shazam", "shazam", 4, "A", "T", chart_name="top-200/united-states")
        self.assertEqual(sounds.build([today], niche=None)["sounds"][0]["direction"], "unknown")
        for before, want in ((20, "rising"), (1, "falling"), (5, "steady")):
            old = chart("sounds_shazam", "shazam", before, "A", "T", chart_name="top-200/united-states", day="2026-11-11")
            self.assertEqual(sounds.build([old, today], niche=None)["sounds"][0]["direction"], want)
        other = chart("sounds_shazam", "shazam", 1, "B", "Other", chart_name="top-200/united-states", day="2026-11-11")
        self.assertEqual(sounds.build([other, today], niche=None)["sounds"][0]["direction"], "rising")  # new to the chart

    def test_only_the_latest_day_of_each_chart_is_listed(self):
        old = chart("sounds_shazam", "shazam", 1, "Gone", "Old Song", chart_name="top-200/united-states", day="2026-11-10")
        new = chart("sounds_shazam", "shazam", 1, "A", "T", chart_name="top-200/united-states")
        self.assertEqual([s["title"] for s in sounds.build([old, new], niche=None)["sounds"]], ["T"])

    def test_niche_counts_the_sounds_collected_reels_use(self):
        records = [chart("sounds_shazam", "shazam", 1, "Additup", "Gangster Bxtch", chart_name="top-200/united-states"),
                   chart("sounds_shazam", "shazam", 2, "Tate McRae", "Housewife", chart_name="top-200/united-states"),
                   reel("a", "leg day at the gym", "Housewife", artist="Tate McRae"),
                   reel("b", "Morning workout", "Housewife", platform="tiktok"),
                   reel("c", "gym motivation", "Bliss", artist="Some Producer"),
                   reel("d", "gym vlog", "Original audio", artist="lifter", original=True),
                   reel("e", "gym talk", "original sound - lifter", platform="tiktok"),
                   reel("f", "a recipe for pasta", "Gangster Bxtch", artist="Additup")]
        listing = sounds.build(records, niche=GYM)
        self.assertEqual(listing["niche_posts"], 5)
        self.assertEqual([(s["title"], s["niche_used"]) for s in listing["sounds"]], [("Housewife", 2), ("Bliss", 1), ("Gangster Bxtch", 0)])
        self.assertEqual(listing["sounds"][1]["positions"], {})
        everything = sounds.build(records, niche=None)
        self.assertEqual(everything["niche_posts"], 6)
        self.assertEqual(everything["sounds"][0]["title"], "Gangster Bxtch")

    def test_niche_ranks_by_how_far_the_posts_using_a_sound_beat_their_creator(self):
        """One outlier using a sound outranks two ordinary posts using another. That is the sound to take."""
        def tt(item: str, views: int, sound: str) -> Record:
            return Record(observed_at="2026-11-12T04:10:00+00:00", source="tiktok_creators", adapter_version="1", url=f"https://example.test/{item}",
                          platform="tiktok", creator="lifter", item_id=item, kind="post", text="gym day", metrics={"views": views, "posted_ts": 1_790_000_000},
                          attrs={"sound": sound}, first_seen="2026-11-01T00:00:00+00:00")
        posts = [tt(f"plain{i}", 1000, "original sound - lifter") for i in range(14)]
        posts += [tt("hit", 20_000, "Big Song"), tt("ok1", 1000, "Common Song"), tt("ok2", 1100, "Common Song")]
        listing = sounds.build(posts, niche=GYM)
        first, second = listing["sounds"][0], listing["sounds"][1]
        self.assertEqual((first["title"], first["niche_used"]), ("Big Song", 1))
        self.assertEqual((second["title"], second["niche_used"]), ("Common Song", 2))
        self.assertAlmostEqual(first["best_ratio"], 20.0, delta=0.5)
        self.assertEqual((first["best_views"], first["best_url"]), (20_000, "https://example.test/hit"))
        self.assertGreater(first["niche_heat"], second["niche_heat"])
        text = sounds.render(listing, {}, 5)
        self.assertIn("best use 20.0x its creator's usual, 20,000 views", text)

    def test_a_post_with_no_baseline_still_counts_once(self):
        listing = sounds.build([reel("a", "gym", "Bliss")], niche=GYM)
        only = listing["sounds"][0]
        self.assertEqual((only["niche_used"], only["niche_heat"], only["best_ratio"]), (1, 1.0, None))
        self.assertIn("used by 1 of 1", sounds.render(listing, {}, 5))
        self.assertNotIn("best use", sounds.render(listing, {}, 5))

    def test_a_reel_counts_once_however_often_it_was_read(self):
        records = [reel("a", "gym", "Bliss", day="2026-11-11"), reel("a", "gym", "Bliss", day="2026-11-12")]
        listing = sounds.build(records, niche=GYM)
        self.assertEqual((listing["niche_posts"], listing["sounds"][0]["niche_used"]), (1, 1))

    def test_niche_word_must_be_a_whole_word(self):
        self.assertEqual(sounds.build([reel("a", "gymnastics final", "Bliss")], niche=GYM)["niche_posts"], 0)

    def test_niche_matches_a_hashtag_word_and_a_creator_handle(self):
        self.assertEqual(sounds.build([reel("a", "day 3 #gym", "Bliss")], niche=("#gym",))["niche_posts"], 1)
        self.assertEqual(sounds.build([reel("a", "day 3", "Bliss", creator="sam_sulek")], niche=("sam_sulek",))["niche_posts"], 1)
        self.assertEqual(sounds.build([reel("a", "day 3", "Bliss", creator="not_sam_sulek")], niche=("sam_sulek",))["niche_posts"], 0)

    def test_render_prints_rank_direction_niche_and_measurement(self):
        records = [chart("sounds_spotify", "spotify", 5, "Tate McRae", "Housewife", metrics={"streams": 1_000_000}),
                   reel("a", "gym", "Housewife", artist="Tate McRae")]
        listing = sounds.build(records, niche=GYM)
        key = listing["sounds"][0]["key"]
        text = sounds.render(listing, {key: {"range_db": 4.2, "mean_level_db": -12.0, "tempo_bpm": 120.0, "centroid_hz": 1800.0,
                                            "low_share": 0.2, "onsets_per_s": 3.1, "step_up": False, "step_db": 1.0, "step_time_s": None,
                                            "preview_of": "Housewife - Tate McRae", "matched_on": "artist and title"}}, 5)
        self.assertNotIn("TITLE-ONLY", text)
        for part in ("measured: Housewife - Tate McRae; ", "Housewife", "Tate McRae", "spotify 5", "1,000,000", "used by 1 of 1", "range 4.2 dB", "UNDER 6 dB", "120 BPM"):
            self.assertIn(part, text)
        self.assertIn("not measured", sounds.render(listing, {}, 5))


def tone(seconds: float, hz: float, amp: float, rate: int = sound_measure.RATE) -> list[int]:
    return [int(32767 * amp * math.sin(2 * math.pi * hz * i / rate)) for i in range(int(seconds * rate))]


def clicks(seconds: float, bpm: float, rate: int = sound_measure.RATE) -> list[int]:
    period, burst = int(rate * 60 / bpm), int(rate * 0.03)
    return [int(20000 * math.sin(2 * math.pi * 1500 * i / rate)) if i % period < burst else 0 for i in range(int(seconds * rate))]


class MeasureTests(unittest.TestCase):
    def test_flat_tone_has_no_range_and_no_step(self):
        m = sound_measure.measure(tone(8, 1000, 0.5))
        self.assertLess(m["range_db"], 1.0)
        self.assertFalse(m["step_up"])
        self.assertAlmostEqual(m["centroid_hz"], 1000, delta=40)
        self.assertAlmostEqual(m["mean_level_db"], -9.0, delta=0.5)  # a sine at half scale
        self.assertLess(m["low_share"], 0.01)

    def test_bass_tone_is_mostly_under_150_hz(self):
        self.assertGreater(sound_measure.measure(tone(6, 60, 0.5))["low_share"], 0.95)

    def test_quiet_then_loud_is_a_step_with_its_time(self):
        m = sound_measure.measure(tone(6, 440, 0.03) + tone(6, 440, 0.6))
        self.assertTrue(m["step_up"])
        self.assertAlmostEqual(m["step_db"], 26.0, delta=1.5)
        self.assertAlmostEqual(m["step_time_s"], 6.0, delta=0.4)
        self.assertGreater(m["range_db"], 6.0)

    def test_a_five_db_rise_is_not_a_step(self):
        self.assertFalse(sound_measure.measure(tone(6, 440, 0.2) + tone(6, 440, 0.2 * 10 ** (5 / 20)))["step_up"])

    def test_click_track_gives_onsets_and_tempo(self):
        m = sound_measure.measure(clicks(12, 120))
        self.assertAlmostEqual(m["onsets_per_s"], 2.0, delta=0.3)
        self.assertAlmostEqual(m["tempo_bpm"], 120, delta=4)

    def test_silence_and_short_clips_are_refused(self):
        for samples in ([0] * sound_measure.RATE * 6, tone(1, 440, 0.5)):
            with self.assertRaises(SourceError):
                sound_measure.measure(samples)


class PcmRunner:
    """Stands in for ffmpeg: writes planted samples to the output path it is given."""

    def __init__(self, samples: list[int], returncode: int = 0) -> None:
        self.samples, self.returncode, self.calls = samples, returncode, []

    def run(self, args, timeout) -> Completed:
        self.calls.append(list(args))
        if self.returncode == 0:
            Path(args[-1]).write_bytes(array.array("h", self.samples).tobytes())
        return Completed(self.returncode, "", "boom" if self.returncode else "")


class PreviewTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(tempfile.mkdtemp())
        self.sound = {"key": sound_key("Tate McRae", "Housewife"), "artist": "Tate McRae", "title": "Housewife"}

    def fill(self, runner, routes=None, sounds_list=None, limit=5, day="2026-11-12"):
        ctx, transport, limiter = make_ctx(routes if routes is not None else {"itunes.apple.com/search": ok(fixture("sounds_itunes.json"))}, runner)
        result = sound_measure.fill(self.root, ctx, sounds_list or [self.sound], limit, day)
        return result, transport, runner

    def test_measures_a_matching_preview_and_keeps_no_audio(self):
        result, transport, runner = self.fill(PcmRunner(tone(6, 440, 0.03) + tone(6, 440, 0.6)))
        entry = result[self.sound["key"]]
        self.assertTrue(entry["step_up"])
        self.assertEqual(entry["measured_on"], "2026-11-12")
        self.assertEqual(list((self.root / "tmp").glob("*")), [])
        self.assertIn("term=Tate+McRae+Housewife", transport.calls[0])
        url = runner.calls[0][runner.calls[0].index("-i") + 1]
        self.assertTrue(url.startswith("https://audio-ssl.itunes.apple.com/"))
        self.assertEqual(json.loads((self.root / "state" / "sound_measures.json").read_text())[self.sound["key"]]["measured_on"], "2026-11-12")

    def test_a_measured_sound_is_not_fetched_again(self):
        self.fill(PcmRunner(tone(8, 1000, 0.5)))
        _, transport, runner = self.fill(PcmRunner(tone(8, 1000, 0.5)))
        self.assertEqual((transport.calls, runner.calls), ([], []))

    def test_no_matching_song_is_recorded_and_retried_only_after_the_wait(self):
        other = {"key": sound_key("Nobody", "Nothing"), "artist": "Nobody", "title": "Nothing"}
        result, _, runner = self.fill(PcmRunner([]), sounds_list=[other])
        self.assertEqual(result[other["key"]]["none"], "no matching preview")
        self.assertEqual(runner.calls, [])
        _, transport, _ = self.fill(PcmRunner([]), sounds_list=[other], day="2026-11-15")
        self.assertEqual(transport.calls, [])
        _, transport, _ = self.fill(PcmRunner([]), sounds_list=[other], day="2026-12-15")
        self.assertEqual(len(transport.calls), 1)

    def test_a_preview_link_off_apples_host_is_never_opened(self):
        body = fixture("sounds_itunes.json").replace("https://audio-ssl.itunes.apple.com/", "https://evil.test/")
        result, _, runner = self.fill(PcmRunner([]), routes={"itunes.apple.com/search": ok(body)})
        self.assertEqual(runner.calls, [])
        self.assertIn("none", result[self.sound["key"]])

    def test_ffmpeg_failure_leaves_no_file_and_no_measurement(self):
        result, _, _ = self.fill(PcmRunner([], returncode=1))
        self.assertIn("none", result[self.sound["key"]])
        self.assertEqual(list((self.root / "tmp").glob("*")), [])

    def test_a_clip_that_cannot_be_measured_does_not_cost_the_others(self):
        class OddThenGood(PcmRunner):
            def run(self, args, timeout) -> Completed:
                done = super().run(args, timeout)
                if len(self.calls) == 1:
                    Path(args[-1]).write_bytes(b"\x01")  # a truncated file: one byte is not a sample
                return done
        many = [{"key": f"k{i}", "artist": "Tate McRae", "title": "Housewife"} for i in range(2)]
        result, _, _ = self.fill(OddThenGood(tone(8, 1000, 0.5)), sounds_list=many)
        self.assertIn("none", result["k0"])
        self.assertIn("range_db", result["k1"])
        self.assertEqual(set(json.loads((self.root / "state" / "sound_measures.json").read_text())), {"k0", "k1"})

    def test_a_song_named_without_an_artist_matches_on_its_title(self):
        only_title = {"key": sound_key("", "Housewife"), "artist": "", "title": "Housewife"}
        result, _, _ = self.fill(PcmRunner(tone(8, 1000, 0.5)), sounds_list=[only_title])
        entry = result[only_title["key"]]
        self.assertIn("range_db", entry)
        self.assertEqual((entry["preview_of"], entry["matched_on"], entry["same_title"]), ("Housewife - Tate McRae", "title", 1))

    def test_a_measurement_names_apples_own_track(self):
        result, _, _ = self.fill(PcmRunner(tone(8, 1000, 0.5)))
        entry = result[self.sound["key"]]
        self.assertEqual((entry["preview_of"], entry["matched_on"]), ("Housewife - Tate McRae", "artist and title"))
        self.assertNotIn("link", entry)

    def test_a_title_shared_by_other_songs_is_counted(self):
        data = json.loads(fixture("sounds_itunes.json"))
        data["results"][1].update(artistName="Someone Else", trackName="Housewife")
        only_title = {"key": sound_key("", "Housewife"), "artist": "", "title": "Housewife"}
        result, _, _ = self.fill(PcmRunner(tone(8, 1000, 0.5)), routes={"itunes.apple.com/search": ok(json.dumps(data))}, sounds_list=[only_title])
        entry = result[only_title["key"]]
        self.assertEqual((entry["preview_of"], entry["same_title"]), ("Housewife - Tate McRae", 2))
        text = sounds._measure_text(entry)
        self.assertIn("measured: Housewife - Tate McRae (TITLE-ONLY MATCH", text)
        self.assertIn("1 other song with this title", text)

    def test_a_measurement_from_before_the_name_was_stored_is_taken_again(self):
        (self.root / "state").mkdir(parents=True)
        old = {self.sound["key"]: {"measured_on": "2026-11-12", "preview_of": "Housewife - ", "range_db": 1.0}}
        (self.root / "state" / "sound_measures.json").write_text(json.dumps(old))
        result, transport, _ = self.fill(PcmRunner(tone(8, 1000, 0.5)))
        self.assertEqual(len(transport.calls), 1)
        self.assertEqual(result[self.sound["key"]]["preview_of"], "Housewife - Tate McRae")

    def test_apples_name_cannot_add_a_line_to_the_list(self):
        data = json.loads(fixture("sounds_itunes.json"))
        data["results"][0]["artistName"] = "Tate McRae"
        data["results"][0]["trackName"] = "Housewife\n\n9. Forged\x1b[2J row"
        data["results"][0]["artistName"] = "Tate\nMcRae"
        found = sound_measure.preview_url(make_ctx({"itunes.apple.com/search": ok(json.dumps(data))}, PcmRunner([]))[0], "", "Housewife 9 Forged 2J row")
        self.assertEqual(found["preview_of"], "Housewife 9. Forged [2J row - Tate McRae")
        text = sounds._measure_text({"range_db": 7.0, "mean_level_db": -9.0, "centroid_hz": 1.0, "low_share": 0.1, "onsets_per_s": 1.0,
                                     "preview_of": "A\nB", "matched_on": "title", "same_title": "many"})
        self.assertNotIn("\n", text)
        self.assertIn("measured: A B (TITLE-ONLY MATCH, may be a different song)", text)

    def test_one_odd_search_row_does_not_cost_the_match(self):
        data = json.loads(fixture("sounds_itunes.json"))
        data["results"].insert(0, {"wrapperType": "track"})
        data["results"].insert(0, "x")
        result, _, _ = self.fill(PcmRunner(tone(8, 1000, 0.5)), routes={"itunes.apple.com/search": ok(json.dumps(data))})
        self.assertEqual(result[self.sound["key"]]["preview_of"], "Housewife - Tate McRae")

    def test_apples_name_is_stored_not_the_name_asked_for(self):
        asked = {"key": "k", "artist": "TATE MCRAE", "title": "housewife (feat. Nobody)"}
        result, _, _ = self.fill(PcmRunner(tone(8, 1000, 0.5)), sounds_list=[asked])
        self.assertEqual(result["k"]["preview_of"], "Housewife - Tate McRae")

    def test_a_search_result_that_is_not_a_record_is_shape_changed(self):
        result, _, runner = self.fill(PcmRunner([]), routes={"itunes.apple.com/search": ok('{"results": ["x"]}')})
        self.assertIn("SHAPE_CHANGED", result[self.sound["key"]]["none"].upper().replace(" ", "_"))
        self.assertEqual(runner.calls, [])

    def test_a_damaged_measure_file_is_ignored(self):
        (self.root / "state").mkdir(parents=True)
        (self.root / "state" / "sound_measures.json").write_text('{"a": 5, "b": {"range_db": 1.0}}')
        self.assertEqual(sound_measure.load(self.root), {"b": {"range_db": 1.0}})

    def test_limit_caps_new_previews_per_call(self):
        many = [{"key": f"k{i}", "artist": "Tate McRae", "title": "Housewife"} for i in range(4)]
        _, _, runner = self.fill(PcmRunner(tone(8, 1000, 0.5)), sounds_list=many, limit=2)
        self.assertEqual(len(runner.calls), 2)

    def test_a_block_stops_the_pass_and_keeps_what_was_measured(self):
        blocked = {"itunes.apple.com/search": Response(403, "", "https://itunes.apple.com/search")}
        result, _, runner = self.fill(PcmRunner([]), routes=blocked, sounds_list=[self.sound, {"key": "k2", "artist": "A", "title": "B"}])
        self.assertEqual((result, runner.calls), ({}, []))


class SelftestTests(unittest.TestCase):
    def test_every_planted_failure_is_caught(self):
        results = sounds.selftest()
        self.assertGreaterEqual(len(results), 4)
        self.assertTrue(all(caught for _, _, caught in results), results)


class WriteTests(unittest.TestCase):
    def test_write_saves_the_overall_list_and_each_niche(self):
        from trend_os.store import Store
        root = Path(tempfile.mkdtemp())
        Store(root).append([chart("sounds_shazam", "shazam", 1, "A", "T", chart_name="top-200/united-states"), reel("a", "gym", "T", artist="A")])
        path = sounds.write(root, {"gym": GYM}, FRESH)
        saved = json.loads(path.read_text())
        self.assertEqual(saved["all"]["sounds"][0]["title"], "T")
        self.assertEqual(saved["niches"]["gym"]["sounds"][0]["niche_used"], 1)
        self.assertEqual(path, root / "out" / "2026-11-12" / "sounds.json")


class CommandTests(unittest.TestCase):
    def run_cli(self, *args: str) -> tuple[int, str]:
        import contextlib
        import io
        from trend_os import cli
        out = io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(out):
            code = cli.main(["--root", str(self.root), *args])
        return code, out.getvalue()

    def setUp(self):
        from trend_os.store import Store
        self.root = Path(tempfile.mkdtemp())
        today = __import__("datetime").datetime.now(__import__("datetime").timezone.utc).strftime("%Y-%m-%d")
        Store(self.root).append([chart("sounds_shazam", "shazam", 1, "Additup", "Gangster Bxtch", chart_name="top-200/united-states", day=today),
                                 chart("sounds_shazam", "shazam", 2, "Tate McRae", "Housewife", chart_name="top-200/united-states", day=today),
                                 reel("a", "gym day", "Housewife", artist="Tate McRae", day=today)])

    def test_sounds_prints_the_ranked_list(self):
        code, text = self.run_cli("sounds", "--top", "1")
        self.assertEqual(code, 0)
        self.assertIn("1. Gangster Bxtch - Additup", text)
        self.assertNotIn("Housewife", text)

    def test_niche_puts_the_used_sound_first(self):
        code, text = self.run_cli("sounds", "--niche", "gym")
        self.assertEqual(code, 0)
        self.assertIn("1. Housewife - Tate McRae", text)
        self.assertIn("used by 1 of 1", text)

    def test_creators_on_a_watch_list_named_like_the_niche_are_in_the_niche(self):
        from trend_os.store import Store
        today = __import__("datetime").datetime.now(__import__("datetime").timezone.utc).strftime("%Y-%m-%d")
        Store(self.root).append([reel("w", "no niche word here", "Bliss", creator="quiet_creator", platform="tiktok", day=today)])
        self.assertIn("used by 1 of 1", self.run_cli("sounds", "--niche", "gym")[1])
        self.assertEqual(self.run_cli("watch", "add", "gym", "tiktok", "quiet_creator")[0], 0)
        text = self.run_cli("sounds", "--niche", "gym")[1]
        self.assertIn("Bliss", text)
        self.assertIn("of 2", text)

    def test_unknown_niche_and_bad_numbers_are_errors(self):
        for args in (("sounds", "--niche", "nope"), ("sounds", "--top", "0"), ("sounds", "--measure", "999")):
            with self.subTest(args):
                self.assertEqual(self.run_cli(*args)[0], 1)

    def test_selftest_fails_when_a_planted_sound_check_is_missed(self):
        from unittest import mock
        with mock.patch.object(sounds, "selftest", return_value=[("planted flat tone", "range 9 dB", False)]):
            code, text = self.run_cli("selftest")
        self.assertEqual(code, 1)
        self.assertIn("MISSED", text)


if __name__ == "__main__":
    unittest.main()
