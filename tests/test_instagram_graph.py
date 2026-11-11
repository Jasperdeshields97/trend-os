"""Instagram through Meta's Graph API (Business Discovery), and the token file that switches it on.

The fixtures follow the request and response shapes in Meta's Business Discovery docs (the bluebottle example), plus
Graph API error objects. They are not recorded from a live call: no token exists yet. Replace them with recorded answers
once Jasper connects one.
"""
import json
import os
import tempfile
import unittest
from pathlib import Path

from tests.helpers import fixture, make_ctx
from trend_os import digest, engine, meta_auth, watchlist
from trend_os.health import probe
from trend_os.meta_auth import MetaCredentials, Off
from trend_os.sources.instagram_graph import InstagramGraph, classify_error, posted_ts
from trend_os.states import LimiterRefused, SourceError, State
from trend_os.transport import MARKER, Completed

TOKEN = "EAAtesttoken1234567890abcdefXYZ"
CREDS = MetaCredentials("17841405309211844", TOKEN)


class GraphRunner:
    """Answers curl by the username inside the -K config file. Records what curl was given, and what the file held."""

    def __init__(self, answers: dict[str, tuple[int, str]], returncode: int = 0, stderr: str = "") -> None:
        self.answers = answers
        self.returncode = returncode
        self.stderr = stderr
        self.args: list[list[str]] = []
        self.configs: list[str] = []
        self.config_paths: list[str] = []

    def run(self, args, timeout) -> Completed:
        self.args.append(list(args))
        path = args[args.index("-K") + 1]
        self.config_paths.append(path)
        config = Path(path).read_text(encoding="utf-8")
        self.configs.append(config)
        self.mode = os.stat(path).st_mode & 0o777
        if self.returncode:
            return Completed(self.returncode, "", self.stderr)
        for username, (status, body) in self.answers.items():
            if f"username%28{username}%29" in config:
                return Completed(0, body + MARKER + str(status), "")
        raise AssertionError("unexpected username in config")


def answers(**over: tuple[int, str]) -> dict[str, tuple[int, str]]:
    return {"bluebottle": (200, fixture("graph_bd.json")), "this_user_not_real_zz91": (400, fixture("graph_missing.json")), **over}


class GraphSourceTests(unittest.TestCase):
    def fetch(self, runner: GraphRunner, target: str = "bluebottle"):
        ctx, _, limiter = make_ctx(runner=runner)
        return InstagramGraph((), CREDS).fetch(ctx, target), ctx, limiter

    def test_reads_profile_and_posts(self):
        rows, _, _ = self.fetch(GraphRunner(answers()))
        profile, first, second = rows
        self.assertEqual((profile.kind, profile.creator, profile.metrics), ("profile", "bluebottle", {"followers": 267788.0, "posts": 1205.0}))
        self.assertEqual(first.metrics["likes"], 5837)
        self.assertEqual(first.metrics["views"], 7757)
        self.assertEqual(first.metrics["comments"], 50)
        self.assertEqual(first.metrics["followers"], 267788)
        self.assertEqual(first.metrics["posted_ts"], posted_ts("2026-11-01T15:00:00+0000"))
        self.assertEqual(first.url, "https://www.instagram.com/p/AbC123xyz/")
        self.assertEqual(first.attrs, {"media_product_type": "REELS"})
        self.assertEqual(second.item_id, "17894036119131554")
        self.assertNotIn("views", second.metrics)

    def test_hidden_likes_are_skipped_not_zero(self):
        rows, _, _ = self.fetch(GraphRunner(answers()))
        self.assertNotIn("17899305451014820", [r.item_id for r in rows])

    def test_token_never_on_the_command_line_and_file_is_private_and_deleted(self):
        runner = GraphRunner(answers())
        rows, _, _ = self.fetch(runner)
        self.assertFalse(any(TOKEN in arg for arg in runner.args[0]))
        self.assertIn(f"access_token={TOKEN}", runner.configs[0])
        self.assertEqual(runner.mode, 0o600)
        self.assertFalse(Path(runner.config_paths[0]).exists())
        self.assertNotIn(TOKEN, json.dumps([r.__dict__ for r in rows], default=str))
        self.assertNotIn("-L", runner.args[0])
        self.assertNotIn("url_effective", " ".join(runner.args[0]))

    def test_request_asks_for_business_discovery_on_the_pinned_version(self):
        runner = GraphRunner(answers())
        self.fetch(runner)
        self.assertIn('url = "https://graph.facebook.com/v27.0/17841405309211844?fields=business_discovery.username%28bluebottle%29', runner.configs[0])

    def test_missing_account_is_empty(self):
        with self.assertRaises(SourceError) as caught:
            self.fetch(GraphRunner(answers()), "this_user_not_real_zz91")
        self.assertIs(caught.exception.state, State.EMPTY)

    def test_expired_token_blocks_and_stops_the_host(self):
        runner = GraphRunner(answers(bluebottle=(400, fixture("graph_token.json"))))
        ctx, _, limiter = make_ctx(runner=runner)
        source = InstagramGraph((), CREDS)
        with self.assertRaises(SourceError) as caught:
            source.fetch(ctx, "bluebottle")
        self.assertIs(caught.exception.state, State.BLOCKED)
        self.assertNotIn(TOKEN, caught.exception.detail)
        with self.assertRaises(LimiterRefused):
            source.fetch(ctx, "bluebottle")
        self.assertEqual(len(runner.args), 1)

    def test_throttle_is_rate_limited_and_stops(self):
        runner = GraphRunner(answers(bluebottle=(403, fixture("graph_rate.json"))))
        ctx, _, _ = make_ctx(runner=runner)
        with self.assertRaises(SourceError) as caught:
            InstagramGraph((), CREDS).fetch(ctx, "bluebottle")
        self.assertIs(caught.exception.state, State.RATE_LIMITED)
        with self.assertRaises(LimiterRefused):
            InstagramGraph((), CREDS).fetch(ctx, "bluebottle")

    def test_shape_failures_never_read_as_empty(self):
        cases = {
            "unknown error code": (400, json.dumps({"error": {"code": 100, "message": "Tried accessing nonexisting field"}}), State.SHAPE_CHANGED),
            "no business_discovery": (200, json.dumps({"id": "1"}), State.SHAPE_CHANGED),
            "no followers": (200, json.dumps({"business_discovery": {"media": {"data": []}}}), State.SHAPE_CHANGED),
            "html at 502": (502, "<html>bad gateway</html>", State.UNREACHABLE),
            "html at 200": (200, "<html>login</html>", State.SHAPE_CHANGED),
            "error not an object": (400, json.dumps({"error": "nope"}), State.SHAPE_CHANGED),
            "500 without error": (500, json.dumps({"x": 1}), State.UNREACHABLE),
        }
        for name, (status, body, state) in cases.items():
            with self.subTest(name):
                with self.assertRaises(SourceError) as caught:
                    self.fetch(GraphRunner(answers(bluebottle=(status, body))))
                self.assertIs(caught.exception.state, state)

    def test_posts_without_any_score_are_a_partial_read(self):
        body = json.dumps({"business_discovery": {"followers_count": 10, "media": {"data": [{"id": "123", "comments_count": 1}]}}})
        with self.assertRaises(SourceError) as caught:
            self.fetch(GraphRunner(answers(bluebottle=(200, body))))
        self.assertIs(caught.exception.state, State.EMPTY)
        self.assertEqual([r.kind for r in caught.exception.records], ["profile"])

    def test_bad_values_are_dropped(self):
        body = json.dumps({"business_discovery": {"followers_count": 10, "username": "x y", "media": {"data": [
            {"id": "123", "like_count": True}, {"id": "abc", "like_count": 5}, {"id": "456", "like_count": -1},
            {"id": "789", "like_count": 7, "permalink": "https://evil.test/p/1", "timestamp": "yesterday"}]}}})
        rows, _, _ = self.fetch(GraphRunner(answers(bluebottle=(200, body))))
        self.assertEqual([r.item_id for r in rows], ["bluebottle", "789"])
        self.assertEqual(rows[1].url, "https://www.instagram.com/bluebottle/")
        self.assertNotIn("posted_ts", rows[1].metrics)

    def test_bad_handle_makes_no_call(self):
        runner = GraphRunner(answers())
        ctx, _, _ = make_ctx(runner=runner)
        for bad in ("a b", "x)}{y", "", "a" * 31, "evil&access_token=x"):
            with self.subTest(bad), self.assertRaises(SourceError):
                InstagramGraph((), CREDS).fetch(ctx, bad)
        self.assertEqual(runner.args, [])

    def test_curl_failure_redacts_the_token(self):
        runner = GraphRunner({}, returncode=7, stderr=f"failed to connect access_token={TOKEN}")
        with self.assertRaises(SourceError) as caught:
            self.fetch(runner)
        self.assertIs(caught.exception.state, State.UNREACHABLE)
        self.assertNotIn(TOKEN, caught.exception.detail)
        self.assertFalse(Path(runner.config_paths[0]).exists())

    def test_no_credentials_never_calls(self):
        runner = GraphRunner(answers())
        ctx, _, _ = make_ctx(runner=runner)
        with self.assertRaises(SourceError):
            InstagramGraph(()).fetch(ctx, "bluebottle")
        self.assertEqual(runner.args, [])

    def test_classify_permission_codes(self):
        self.assertIs(classify_error({"code": 200})[0], State.BLOCKED)
        self.assertIs(classify_error({"code": 10})[0], State.BLOCKED)
        self.assertIs(classify_error({"code": 80002})[0], State.RATE_LIMITED)
        self.assertIs(classify_error({"code": 2})[0], State.UNREACHABLE)
        self.assertIs(classify_error({"code": 110, "error_subcode": 2207013})[0], State.EMPTY)

    def test_missing_needs_both_code_and_subcode(self):
        """Code 110 alone also means our own ig_user_id is wrong. That must never read as "no such account"."""
        self.assertIs(classify_error({"code": 110, "message": "Invalid user id"})[0], State.SHAPE_CHANGED)
        self.assertIs(classify_error({"code": 100, "error_subcode": 2207013})[0], State.SHAPE_CHANGED)

    def test_more_throttle_codes(self):
        for code in (341, 368, 80001, 80014):
            with self.subTest(code):
                self.assertIs(classify_error({"code": code})[0], State.RATE_LIMITED)

    def test_hostile_codes_do_not_crash(self):
        for error in ({"code": [1]}, {"code": None, "error_subcode": {}}, {"code": True}, {"code": "4"}):
            with self.subTest(error):
                self.assertIs(classify_error(error)[0], State.SHAPE_CHANGED)
        self.assertIs(classify_error({"code": 1, "error_subcode": {}})[0], State.UNREACHABLE)

    def test_http_throttle_and_refusal_stop_the_host(self):
        cases = {"429 empty": (429, "{}", State.RATE_LIMITED), "429 text": (429, "Too Many Requests", State.RATE_LIMITED),
                 "403 text": (403, "Forbidden", State.BLOCKED), "401 json": (401, "{}", State.BLOCKED)}
        for name, (status, body, state) in cases.items():
            with self.subTest(name):
                runner = GraphRunner(answers(bluebottle=(status, body)))
                ctx, _, _ = make_ctx(runner=runner)
                with self.assertRaises(SourceError) as caught:
                    InstagramGraph((), CREDS).fetch(ctx, "bluebottle")
                self.assertIs(caught.exception.state, state)
                with self.assertRaises(LimiterRefused):
                    InstagramGraph((), CREDS).fetch(ctx, "bluebottle")
                self.assertEqual(len(runner.args), 1)

    def test_split_token_is_still_redacted(self):
        stderr = "x" * 100 + f" access_token={TOKEN}&fields=y"
        runner = GraphRunner({}, returncode=7, stderr=stderr)
        with self.assertRaises(SourceError) as caught:
            self.fetch(runner)
        self.assertNotIn(TOKEN[:8], caught.exception.detail)
        body = json.dumps({"error": {"code": 999, "message": "y" * 150 + f" token {TOKEN}"}})
        with self.assertRaises(SourceError) as caught:
            self.fetch(GraphRunner(answers(bluebottle=(400, body))))
        self.assertNotIn(TOKEN[:8], caught.exception.detail)

    def test_huge_and_odd_values(self):
        body = json.dumps({"business_discovery": {"followers_count": 10, "media": {"data": [
            {"id": "1", "like_count": 10**400}, {"id": "\u00b2", "like_count": 5}, {"id": "2", "like_count": 3}]}}})
        rows, _, _ = self.fetch(GraphRunner(answers(bluebottle=(200, body))))
        self.assertEqual([r.item_id for r in rows], ["bluebottle", "2"])

    def test_curl_ignores_curlrc(self):
        runner = GraphRunner(answers())
        self.fetch(runner)
        self.assertEqual(runner.args[0][:2], ["curl", "-q"])


class GraphHealthTests(unittest.TestCase):
    def test_probe_ok(self):
        ctx, _, _ = make_ctx(runner=GraphRunner(answers()))
        health = probe(InstagramGraph((), CREDS), ctx)
        self.assertIs(health.state, State.OK, health.detail)

    def test_probe_red_when_control_returns_data(self):
        """Known-broken case: if a made-up account came back with posts, the parser is accepting garbage."""
        ctx, _, _ = make_ctx(runner=GraphRunner(answers(this_user_not_real_zz91=(200, fixture("graph_bd.json")))))
        self.assertIs(probe(InstagramGraph((), CREDS), ctx).state, State.SHAPE_CHANGED)

    def test_probe_red_when_likes_disappear(self):
        body = json.dumps({"business_discovery": {"followers_count": 10, "media": {"data": [{"id": "1", "view_count": 5}]}}})
        ctx, _, _ = make_ctx(runner=GraphRunner(answers(bluebottle=(200, body))))
        self.assertIs(probe(InstagramGraph((), CREDS), ctx).state, State.SHAPE_CHANGED)

    def test_probe_red_on_dead_token(self):
        ctx, _, _ = make_ctx(runner=GraphRunner(answers(bluebottle=(400, fixture("graph_token.json")))))
        self.assertIs(probe(InstagramGraph((), CREDS), ctx).state, State.BLOCKED)


class TokenFileTests(unittest.TestCase):
    def write(self, data, mode=0o600) -> Path:
        path = Path(tempfile.mkdtemp()) / "meta.json"
        path.write_text(data if isinstance(data, str) else json.dumps(data))
        path.chmod(mode)
        return path

    def test_missing_file_is_off(self):
        result = meta_auth.load(Path(tempfile.mkdtemp()) / "none.json")
        self.assertIsInstance(result, Off)
        self.assertIn("README", result.reason)

    def test_valid_file_loads_and_repr_hides_token(self):
        result = meta_auth.load(self.write({"ig_user_id": "17841405309211844", "access_token": TOKEN}))
        self.assertEqual(result, CREDS)
        self.assertNotIn(TOKEN, repr(result))

    def test_refusals(self):
        cases = {
            "readable by others": ({"ig_user_id": "123456", "access_token": TOKEN}, 0o644),
            "not json": ("{bad", 0o600),
            "not an object": ([1], 0o600),
            "id not digits": ({"ig_user_id": "12ab56", "access_token": TOKEN}, 0o600),
            "token with a quote": ({"ig_user_id": "123456", "access_token": TOKEN + '"\nurl = "x'}, 0o600),
            "token too short": ({"ig_user_id": "123456", "access_token": "abc"}, 0o600),
        }
        for name, (data, mode) in cases.items():
            with self.subTest(name):
                result = meta_auth.load(self.write(data, mode))
                self.assertIsInstance(result, Off)
                self.assertNotIn(TOKEN, result.reason)

    def test_symlink_refused(self):
        real = self.write({"ig_user_id": "123456", "access_token": TOKEN})
        link = real.with_name("link.json")
        link.symlink_to(real)
        self.assertIsInstance(meta_auth.load(link), Off)

    def test_non_regular_files_refused(self):
        folder = Path(tempfile.mkdtemp()) / "meta.json"
        folder.mkdir(mode=0o700)
        fifo = folder.parent / "fifo.json"
        os.mkfifo(fifo, 0o600)
        for path in (folder, fifo):
            with self.subTest(path.name):
                result = meta_auth.load(path)
                self.assertIsInstance(result, Off)
                self.assertIn("not a regular file", result.reason)

    def test_env_overrides_path(self):
        path = self.write({"ig_user_id": "123456", "access_token": TOKEN})
        old = os.environ.get(meta_auth.PATH_ENV)
        os.environ[meta_auth.PATH_ENV] = str(path)
        try:
            self.assertIsInstance(meta_auth.load(), MetaCredentials)
        finally:
            if old is None:
                del os.environ[meta_auth.PATH_ENV]
            else:
                os.environ[meta_auth.PATH_ENV] = old


class GraphWiringTests(unittest.TestCase):
    def test_off_means_not_built_and_reported_off(self):
        off = Off("no token file")
        names = [s.name for s in engine.build_sources({}, "2026-11-10", off)]
        self.assertNotIn("instagram_graph", names)
        self.assertEqual([(r.name, r.state) for r in engine.off_runs(off)], [("instagram_graph", "OFF")])

    def test_credentials_build_the_source_with_targets(self):
        sources = engine.build_sources({"instagram_graph": ("bluebottle",)}, "2026-11-10", CREDS)
        graph = [s for s in sources if s.name == "instagram_graph"]
        self.assertEqual(len(graph), 1)
        self.assertEqual(graph[0].targets, ("bluebottle",))
        self.assertEqual(engine.off_runs(CREDS), [])

    def test_off_row_reaches_report_and_digest_coverage(self):
        root = Path(tempfile.mkdtemp())
        ctx, _, _ = make_ctx(runner=GraphRunner(answers()))
        report = engine.run_once(root, [InstagramGraph(("bluebottle",), CREDS)], ctx, off=engine.off_runs(CREDS))
        states = {s["name"]: s["state"] for s in report["sources"]}
        self.assertEqual(states, {"instagram_graph": "OK"})
        report = engine.run_once(root, [], ctx, force=True, off=engine.off_runs(Off("no token file")))
        self.assertEqual(report["sources"][-1]["state"], "OFF")
        self.assertIn("instagram_graph OFF", digest.coverage_line(report["sources"]))

    def test_watched_instagram_goes_to_the_graph_source(self):
        root = Path(tempfile.mkdtemp())
        watchlist.add(root, "w", "instagram", "bluebottle")
        self.assertEqual(watchlist.effective_targets({}, root).get("instagram_graph"), ("bluebottle",))


if __name__ == "__main__":
    unittest.main()
