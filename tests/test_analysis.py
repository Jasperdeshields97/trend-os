"""Health self-test, brakes, baseline, funnel, templates, why, digest."""
import json
import tempfile
import unittest
from pathlib import Path

from tests.helpers import FakeRunner, NOW, make_ctx, post
from trend_os import engine, funnel, templates, why
from trend_os.baseline import Scored, score_posts
from trend_os.cli import _BrokenSource, _DeadSource, _FailingSource, selftest
from trend_os.digest import coverage_line, render, safe, stage_status, vault_template, vault_trend
from trend_os.health import probe
from trend_os.records import Record
from trend_os.sources.base import Source
from trend_os.states import SourceError, State
from trend_os.transport import Completed

LATER = "2026-11-11T02:00:00+00:00"


class HealthSelfTest(unittest.TestCase):
    def test_broken_adapters_are_red(self):
        ctx, _, _ = make_ctx()
        for cls in (_BrokenSource, _DeadSource, _FailingSource):
            self.assertIsNot(probe(cls(), ctx).state, State.OK, cls.__name__)

    def test_selftest_passes(self):
        ctx, _, _ = make_ctx()
        self.assertEqual(selftest(ctx), 0)


class Good(Source):
    name, platform, host = "good", "p", "h"
    good_target, bad_target = "g", "b"

    def __init__(self, targets=("t",), rows=1, fail_target=None):
        super().__init__(targets)
        self.rows, self.fail_target = rows, fail_target

    def fetch(self, ctx, target):
        if target == "b":
            raise SourceError(State.EMPTY, "control")
        if target == self.fail_target:
            raise SourceError(State.BLOCKED, "blocked")
        n = 1 if target == "g" else self.rows
        return [self.record(ctx, url=f"https://a.test/{target}{i}", creator="c", item_id=f"{target}{i}", kind="post", text="x")
                for i in range(n)]


class EngineTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(tempfile.mkdtemp())
        self.ctx, _, _ = make_ctx()

    def test_run_writes_report_and_state(self):
        report = engine.run_once(self.root, [Good()], self.ctx)
        self.assertEqual(report["written"], 1)
        self.assertTrue((self.root / "runs" / "2026-11-10.json").exists())
        self.assertIn("DONE: good", (self.root / "STATE.md").read_text())

    def test_one_run_a_day(self):
        engine.run_once(self.root, [Good()], self.ctx)
        with self.assertRaises(engine.RunRefused):
            engine.run_once(self.root, [Good()], self.ctx)

    def test_no_progress_brake(self):
        engine.run_once(self.root, [Good(rows=0)], self.ctx, force=True)
        report = engine.run_once(self.root, [Good(rows=0)], self.ctx, force=True)
        self.assertTrue(report["progress"]["halted"])
        with self.assertRaises(engine.RunRefused):
            engine.run_once(self.root, [Good()], self.ctx, force=True)

    def test_progress_resets(self):
        engine.run_once(self.root, [Good(rows=0)], self.ctx, force=True)
        report = engine.run_once(self.root, [Good()], self.ctx, force=True)
        self.assertEqual(report["progress"]["empty_runs"], 0)

    def test_empty_is_not_ok(self):
        report = engine.run_once(self.root, [Good(rows=0)], self.ctx)
        self.assertEqual(report["sources"][0]["state"], "EMPTY")

    def test_block_mid_run_keeps_partial_and_goes_red(self):
        report = engine.run_once(self.root, [Good(targets=("t", "x", "u"), fail_target="x")], self.ctx)
        run = report["sources"][0]
        self.assertEqual((run["state"], run["records"]), ("BLOCKED", 1))

    def test_stale(self):
        runs = [engine.SourceRun("a", "BLOCKED", 0, "d")]
        self.assertEqual(engine.apply_stale(runs, {"a": "2026-11-01"}, "2026-11-10")[0].state, "STALE")
        self.assertEqual(engine.apply_stale(runs, {"a": "2026-11-09"}, "2026-11-10")[0].state, "BLOCKED")


class BaselineTests(unittest.TestCase):
    def rows(self, views):
        out = []
        for i, v in enumerate(views):
            out += [post(f"p{i}", "c", v * 0.5, observed=NOW), post(f"p{i}", "c", v, observed=LATER)]
        return out

    def test_hand_calculation(self):
        views = [100] * 12 + [1000]
        top = score_posts(self.rows(views))[0]
        self.assertEqual((top.item_id, top.median, top.baseline_n), ("p12", 100, 12))
        self.assertAlmostEqual(top.ratio, 10.0)
        self.assertTrue(top.mature)

    def test_post_is_excluded_from_its_own_baseline(self):
        scored = {s.item_id: s for s in score_posts(self.rows([10] * 12 + [10_000]))}
        self.assertEqual(scored["p12"].median, 10)

    def test_too_few_posts(self):
        self.assertEqual(score_posts(self.rows([100] * 12)), [])

    def test_small_creator_beats_big_one(self):
        small = [post(f"s{i}", "small", 1000) for i in range(12)] + [post("s", "small", 20_000)]
        big = [post(f"b{i}", "big", 1_000_000) for i in range(12)] + [post("b", "big", 1_500_000)]
        self.assertEqual(score_posts(small + big)[0].item_id, "s")

    def test_single_snapshot_is_not_mature(self):
        rows = [post(f"p{i}", "c", 10) for i in range(13)]
        self.assertFalse(score_posts(rows)[0].mature)


def trend_record(source, text, url="https://a.test/1", kind="post"):
    return Record(NOW, source, "1", url, "p", "c", "1", kind, text)


class FunnelTests(unittest.TestCase):
    def test_stages(self):
        self.assertEqual(funnel.stage_for(trend_record("google_trends", "x"))[0], funnel.TOP)
        self.assertEqual(funnel.stage_for(trend_record("reddit_rss", "Best creatine brand?"))[0], funnel.BOTTOM)
        self.assertEqual(funnel.stage_for(trend_record("reddit_rss", "How do I squat deeper"))[0], funnel.MIDDLE)
        self.assertIsNone(funnel.stage_for(trend_record("reddit_rss", "Gym Story Saturday")))

    def test_niche(self):
        rows = funnel.tag_records([trend_record("google_trends", "measles"),
                                   trend_record("google_trends", "gym bag", "https://a.test/2")], ["gym"])
        self.assertEqual({r.text: r.niche for r in rows}, {"measles": False, "gym bag": True})


def scored(creator, ratio, text="three word hook here", sound="", mature=True):
    return Scored("tiktok", creator, creator + text, f"https://a.test/{creator}", text, "views", ratio * 10, 10, ratio, 12, mature, sound, NOW)


class TemplateTests(unittest.TestCase):
    def test_needs_two_creators(self):
        self.assertEqual(templates.candidates([scored("a", 5)]), [])
        self.assertEqual(len(templates.candidates([scored("a", 5), scored("b", 4)])), 1)

    def test_ratio_gate(self):
        self.assertEqual(templates.candidates([scored("a", 2.9), scored("b", 2.9)]), [])

    def test_maturity_gate(self):
        self.assertEqual(templates.candidates([scored("a", 5, mature=False), scored("b", 5, mature=False)]), [])

    def test_shape(self):
        self.assertEqual(templates.hook_shape("I tried 30 DAYS of cold plunges! #gym"), "i tried # days of")

    def test_generic_sound_ignored(self):
        rows = [scored("a", 5, text="aa", sound="original sound"), scored("b", 5, text="bb", sound="original sound")]
        self.assertEqual(templates.candidates(rows), [])

    def test_sound_growth_needs_span(self):
        one = Record(NOW, "instagram_audio", "1", "https://a.test/s", "instagram", "", "s", "sound", "S", {"uses": 100})
        self.assertEqual(templates.sound_growth([one]), [])
        two = Record(LATER, "instagram_audio", "1", "https://a.test/s", "instagram", "", "s", "sound", "S", {"uses": 200})
        growth = templates.sound_growth([one, two])
        self.assertAlmostEqual(growth[0].per_day, 100 / (14 / 24))

    def test_rising_excludes_flat(self):
        flat = templates.SoundGrowth("a", "A", "https://a.test", 5, 0)
        self.assertEqual(templates.rising([flat]), [])


class WhyTests(unittest.TestCase):
    cand = templates.Candidate("hook", "i tried", ("a", "b"), 5.0, ("https://a.test",), ("I tried cold plunges for a month",), NOW)
    good = {"layer": "individual", "concept": "surprise", "cites": "cold plunges", "because": "x", "hypothesis": True}

    def test_good_reason(self):
        self.assertEqual(why.validate_reasons([self.good], self.cand), [])

    def test_planted_bad_reasons(self):
        for bad in ({**self.good, "cites": "not in the post"}, {**self.good, "concept": "status"},
                    {**self.good, "layer": "vibes"}, {**self.good, "hypothesis": False}):
            self.assertTrue(why.validate_reasons([bad], self.cand), bad)

    def test_no_model_says_so(self):
        record = why.explain([self.cand], {}, FakeRunner({}))[0]
        self.assertEqual((record.status, record.claim, record.reasons), ("needs_model", "reach", ()))

    def test_taste_needs_90_days(self):
        self.assertEqual(why.explain([self.cand], {"hook:i tried": 89}, FakeRunner({}))[0].claim, "reach")
        self.assertEqual(why.explain([self.cand], {"hook:i tried": 90}, FakeRunner({}))[0].claim, "taste")

    def _env(self):
        import os
        from unittest import mock
        return mock.patch.dict(os.environ, {"TREND_OS_WHY_CMD": "maker", "TREND_OS_CHECK_CMD": "checker"})

    def test_checker_can_reject(self):
        class R:
            def run(self, args, timeout):
                return Completed(0, json.dumps([WhyTests.good]) if args[0] == "maker" else "FAIL", "")
        with self._env():
            self.assertEqual(why.explain([self.cand], {}, R())[0].status, "rejected_by_checker")

    def test_checker_passes(self):
        class R:
            def run(self, args, timeout):
                return Completed(0, json.dumps([WhyTests.good]) if args[0] == "maker" else "PASS", "")
        with self._env():
            self.assertEqual(why.explain([self.cand], {}, R())[0].status, "checked")


class DigestTests(unittest.TestCase):
    def report(self, state="OK"):
        names = {n for f in funnel.FEEDERS.values() for n in f}
        return {"day": "2026-11-10", "sources": [{"name": n, "state": state} for n in sorted(names)]}

    def test_coverage(self):
        self.assertEqual(coverage_line([{"name": "a", "state": "OK"}, {"name": "b", "state": "BLOCKED"}]),
                         "1 of 2 sources read. Not read: b BLOCKED.")

    def test_broken_never_reads_no_trend(self):
        status = stage_status(funnel.BOTTOM, {"reddit_rss": "BLOCKED", "youtube_search": "OK"}, 0)
        self.assertIn("Unknown", status)
        self.assertNotIn("No trend", status)

    def test_no_trend_only_when_all_ok(self):
        self.assertIn("No trend", stage_status(funnel.BOTTOM, {"reddit_rss": "OK", "youtube_search": "OK"}, 0))

    def test_render_opens_with_coverage(self):
        text = render(self.report("BLOCKED"), [], [], [])
        self.assertIn("**Coverage: 0 of", text.split("\n")[2])
        self.assertNotIn("No trend found", text)

    def test_safe_neutralises_markdown(self):
        self.assertEqual(safe("[x](y) `z`\nnew"), r"\[x\](y) \`z\` new")

    def test_vault_shapes(self):
        trend = funnel.Trend(funnel.TOP, "a  b", "https://a.test", "2026-11-10", "s", "r", True)
        self.assertEqual(vault_trend(trend), {"note": "[Get found] Scraped title: a b (r)", "source_url": "https://a.test", "seen_on": "2026-11-10"})
        cand = templates.Candidate("hook", "x" * 100, ("a",), 5.0, ("https://a.test",), ("e",), NOW)
        row = vault_template(cand)
        self.assertLessEqual(len(row["name"]), 80)
        self.assertEqual(row["beats"][0]["name"], "Hook")


if __name__ == "__main__":
    unittest.main()


class ReviewRegressionTests(unittest.TestCase):
    """One test per defect found in review. Each failed before its fix."""

    def setUp(self):
        self.ctx, _, _ = make_ctx()

    def test_mostly_dead_targets_is_not_ok(self):
        class Dead(Good):
            def fetch(self, ctx, target):
                if target in ("x", "y"):
                    raise SourceError(State.EMPTY, "gone")
                return super().fetch(ctx, target)
        run = engine.gather(Dead(targets=("t", "x", "y")), self.ctx).run
        self.assertEqual(run.state, "PARTIAL")

    def test_one_dead_target_in_many_stays_ok_and_is_shown(self):
        class OneDead(Good):
            def fetch(self, ctx, target):
                if target == "x":
                    raise SourceError(State.EMPTY, "gone")
                return super().fetch(ctx, target)
        run = engine.gather(OneDead(targets=("t1", "t2", "t3", "t4", "x")), self.ctx).run
        self.assertEqual(run.state, "OK")
        line = coverage_line([{"name": "s", "state": "OK", "failed_targets": list(run.failed_targets)}])
        self.assertIn("s missed 1", line)

    def test_refused_records_turn_source_red(self):
        class Bad(Good):
            def fetch(self, ctx, target):
                if target in ("g", "b"):
                    return super().fetch(ctx, target)
                return [self.record(ctx, url="/relative", creator="c", item_id="1", kind="post", text="x")]
        run = engine.gather(Bad(), self.ctx).run
        self.assertEqual((run.state, run.refused), ("SHAPE_CHANGED", 1))

    def test_adapter_crash_does_not_end_the_run(self):
        class Crash(Good):
            def fetch(self, ctx, target):
                if target == "t":
                    raise AttributeError("boom")
                return super().fetch(ctx, target)
        root = Path(tempfile.mkdtemp())
        report = engine.run_once(root, [Crash(), Good()], self.ctx)
        self.assertEqual([s["state"] for s in report["sources"]], ["SHAPE_CHANGED", "OK"])
        self.assertEqual(report["written"], 1)

    def test_missing_metric_is_red(self):
        class NoMetric(Good):
            required_metric = "views"
        self.assertIs(probe(NoMetric(), self.ctx).state, State.SHAPE_CHANGED)

    def test_zero_targets_is_not_ok(self):
        self.assertEqual(engine.gather(Good(targets=()), self.ctx).run.state, "EMPTY")

    def test_same_person_is_one_creator(self):
        self.assertEqual(templates.candidates([scored("nickbare", 5), scored("NickBare", 5)]), [])

    def test_old_outlier_not_reported_today(self):
        old = Scored("tiktok", "c", "1", "https://a.test", "t", "views", 50, 10, 5.0, 12, True, "", NOW, "2026-11-01T00:00:00+00:00")
        new = Scored("tiktok", "c", "2", "https://a.test/2", "t", "views", 50, 10, 5.0, 12, True, "", NOW, "2026-11-10T00:00:00+00:00")
        self.assertEqual([t.url for t in funnel.outlier_trends([old, new], "2026-11-10")], ["https://a.test/2"])

    def test_young_posts_leave_the_baseline(self):
        rows = [post(f"p{i}", "c", 100) for i in range(12)]
        young = [Record(NOW, "tiktok_creators", "1", f"https://t.test/y{i}", "tiktok", "c", f"y{i}", "post", "t",
                        {"views": 1, "posted_ts": 1_793_000_000 + 10**7}, {}, NOW) for i in range(30)]
        top = next(s for s in score_posts(rows + young + [post("big", "c", 1000)]) if s.item_id == "big")
        self.assertEqual(top.median, 100)

    def test_rounding_is_not_growth(self):
        def rec(t, u):
            return Record(t, "instagram_audio", "1", "https://a.test/s", "instagram", "", "s", "sound", "S", {"uses": u})
        self.assertEqual(templates.sound_growth([rec(NOW, 1_200_000), rec(LATER, 1_300_000)]), [])
        self.assertEqual(len(templates.sound_growth([rec(NOW, 1_200_000), rec(LATER, 1_500_000)])), 1)

    def test_model_timeout_does_not_crash(self):
        class Timeout:
            def run(self, args, timeout):
                raise SourceError(State.UNREACHABLE, "timed out")
        import os
        from unittest import mock
        with mock.patch.dict(os.environ, {"TREND_OS_WHY_CMD": "m", "TREND_OS_CHECK_CMD": "c"}):
            self.assertEqual(why.explain([WhyTests.cand], {}, Timeout())[0].status, "maker_failed")

    def test_second_process_is_refused(self):
        root = Path(tempfile.mkdtemp())
        with engine.run_lock(root):
            with self.assertRaises(engine.RunRefused):
                with engine.run_lock(root):
                    pass
