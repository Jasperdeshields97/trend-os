"""Records, store, limiter, client verdicts, transport."""
import datetime as dt
import tempfile
import unittest
from pathlib import Path

from tests.helpers import FakeClock, FakeRunner, NOW, make_ctx, post
from trend_os.client import Client
from trend_os.limiter import HostRule, Limiter
from trend_os.records import InvalidRecord, Record, validate
from trend_os.states import SourceError, State
from trend_os.store import Store
from trend_os.transport import MARKER, Completed, CurlTransport, Response, parse_curl_output


class RecordTests(unittest.TestCase):
    def base(self, **over):
        fields = dict(observed_at=NOW, source="s", adapter_version="1", url="https://a.test/1", platform="p", creator="c",
                      item_id="1", kind="post", text="t")
        return Record(**{**fields, **over})

    def test_valid(self):
        self.assertEqual(validate(self.base()).item_id, "1")

    def test_refuses_no_link(self):
        with self.assertRaises(InvalidRecord):
            validate(self.base(url=""))

    def test_refuses_no_date(self):
        with self.assertRaises(InvalidRecord):
            validate(self.base(observed_at=""))

    def test_refuses_naive_date(self):
        with self.assertRaises(InvalidRecord):
            validate(self.base(observed_at="2026-11-10T12:00:00"))

    def test_refuses_bad_kind_and_metric(self):
        with self.assertRaises(InvalidRecord):
            validate(self.base(kind="nope"))
        with self.assertRaises(InvalidRecord):
            validate(self.base(metrics={"views": "12"}))


class StoreTests(unittest.TestCase):
    def setUp(self):
        self.store = Store(Path(tempfile.mkdtemp()))

    def test_append_and_read(self):
        written, refused = self.store.append([post("a", "c", 5)])
        self.assertEqual((written, refused), (1, 0))
        rows = list(self.store.read(dt.datetime.fromisoformat(NOW), 1))
        self.assertEqual(rows[0].item_id, "a")

    def test_refuses_invalid(self):
        bad = Record(NOW, "s", "1", "", "p", "c", "1", "post", "t")
        self.assertEqual(self.store.append([bad]), (0, 1))

    def test_first_seen_is_kept(self):
        first = self.store.stamp_first_seen([post("a", "c", 5, observed="2026-11-01T00:00:00+00:00", first="")])
        later = self.store.stamp_first_seen([post("a", "c", 9, observed="2026-11-05T00:00:00+00:00", first="")])
        self.assertEqual(first[0].first_seen, later[0].first_seen)

    def test_corrupt_line_is_skipped(self):
        self.store.append([post("a", "c", 5)])
        path = next((self.store.root / "data").glob("*/*.jsonl"))
        with open(path, "a", encoding="utf-8") as handle:
            handle.write("{not json\n")
        self.assertEqual(len(list(self.store.read(dt.datetime.fromisoformat(NOW), 1))), 1)


class LimiterTests(unittest.TestCase):
    def make(self, gap=10.0, cap=2, deadline=None):
        self.clock = FakeClock()
        self.dir = Path(tempfile.mkdtemp())
        return Limiter(self.dir, {"h": HostRule(gap, cap)}, clock=self.clock, sleep=self.clock.sleep, deadline=deadline)

    def test_unknown_host_fails_closed(self):
        with self.assertRaises(SourceError):
            self.make().acquire("other")

    def test_gap_is_kept(self):
        limiter = self.make()
        limiter.acquire("h")
        limiter.acquire("h")
        self.assertEqual(self.clock.slept, [10.0])

    def test_daily_cap(self):
        limiter = self.make()
        limiter.acquire("h")
        limiter.acquire("h")
        with self.assertRaises(SourceError) as ctx:
            limiter.acquire("h")
        self.assertIs(ctx.exception.state, State.RATE_LIMITED)

    def test_stop_lasts_the_day_and_survives_restart(self):
        limiter = self.make()
        limiter.stop("h", State.BLOCKED)
        again = Limiter(self.dir, {"h": HostRule(1, 9)}, clock=self.clock, sleep=self.clock.sleep)
        with self.assertRaises(SourceError) as ctx:
            again.acquire("h")
        self.assertIs(ctx.exception.state, State.BLOCKED)

    def test_two_blocked_days_park(self):
        limiter = self.make(cap=99)
        limiter.stop("h", State.BLOCKED)
        self.clock.t += 86400
        limiter.stop("h", State.BLOCKED)
        self.assertIn("h", limiter.parked())
        self.clock.t += 86400 * 3
        with self.assertRaises(SourceError):
            limiter.acquire("h")
        limiter.unpark("h")
        limiter.acquire("h")

    def test_deadline(self):
        limiter = self.make(deadline=0.0)
        with self.assertRaises(SourceError) as ctx:
            limiter.acquire("h")
        self.assertIn("deadline", ctx.exception.detail)


class ClientVerdictTests(unittest.TestCase):
    def verdict(self, response):
        ctx, _, limiter = make_ctx({"u": response})
        with self.assertRaises(SourceError) as caught:
            ctx.client.get("h", "https://u.test/x")
        return caught.exception.state, limiter

    def test_429_stops_host(self):
        state, limiter = self.verdict(Response(429, "", "https://u.test/x"))
        self.assertIs(state, State.RATE_LIMITED)
        with self.assertRaises(SourceError):
            limiter.acquire("h")

    def test_block_codes(self):
        for code in (401, 403, 999):
            self.assertIs(self.verdict(Response(code, "", "https://u.test/x"))[0], State.BLOCKED)

    def test_404_is_empty_and_does_not_stop_host(self):
        state, limiter = self.verdict(Response(404, "", "https://u.test/x"))
        self.assertIs(state, State.EMPTY)
        limiter.acquire("h")

    def test_200_login_redirect_is_blocked(self):
        self.assertIs(self.verdict(Response(200, "<html>", "https://i.test/accounts/login/?next=x"))[0], State.BLOCKED)

    def test_200_missing_page_is_empty(self):
        self.assertIs(self.verdict(Response(200, "<html>", "https://t.test/404?fromUrl=x"))[0], State.EMPTY)

    def test_5xx_is_unreachable(self):
        self.assertIs(self.verdict(Response(503, "", "https://u.test/x"))[0], State.UNREACHABLE)

    def test_network_failure_retries_once(self):
        class Flaky:
            calls = 0

            def get(self, url):
                Flaky.calls += 1
                if Flaky.calls == 1:
                    raise SourceError(State.UNREACHABLE, "timeout")
                return Response(200, "ok", "")

        _, _, limiter = make_ctx()
        self.assertEqual(Client(Flaky(), limiter).get("h", "https://u.test/x").body, "ok")
        self.assertEqual(Flaky.calls, 2)


class TransportTests(unittest.TestCase):
    def test_parse(self):
        response = parse_curl_output(f"body{MARKER}200 https://a.test/b")
        self.assertEqual((response.status, response.body, response.final_url), (200, "body", "https://a.test/b"))

    def test_no_marker(self):
        with self.assertRaises(SourceError):
            parse_curl_output("body")

    def test_refuses_http(self):
        with self.assertRaises(SourceError):
            CurlTransport(FakeRunner({})).get("http://a.test/")

    def test_curl_failure(self):
        with self.assertRaises(SourceError) as ctx:
            CurlTransport(FakeRunner({"https://a.test": Completed(28, "", "timeout")})).get("https://a.test/")
        self.assertIs(ctx.exception.state, State.UNREACHABLE)

    def test_honest_user_agent_and_ipv4(self):
        runner = FakeRunner({"https://a.test": Completed(0, f"x{MARKER}200 https://a.test/", "")})
        CurlTransport(runner).get("https://a.test/")
        args = runner.calls[0]
        self.assertIn("-4", args)
        self.assertIn("trend-os", args[args.index("-A") + 1])


if __name__ == "__main__":
    unittest.main()
