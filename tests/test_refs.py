"""trend-os refs: measurement copies of outlier videos. No network: a fake runner stands in for yt-dlp."""
import datetime as dt
import io
import json
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from tests.helpers import NOW, FakeRunner, make_ctx, post
from trend_os import cli, mcp_server, refs
from trend_os.states import State
from trend_os.store import Store
from trend_os.transport import Completed

WHEN = dt.datetime.fromisoformat(NOW)
DAY = "2026-11-10"
BOT = Completed(1, "", "ERROR: Sign in to confirm you're not a bot")
ODD = Completed(1, "", "ERROR: something new nobody has seen")
FILTERED = Completed(0, "video does not pass filter (duration<=90), skipping", "")


class WritingRunner(FakeRunner):
    """Stands in for yt-dlp: writes the file the -o template asks for."""

    def __init__(self, failure: Completed | None = None, size: int = 1234, ext: str = "mp4", **kw) -> None:
        super().__init__({}, **kw)
        self.failure, self.size, self.ext = failure, size, ext

    def run(self, args, timeout):
        self.calls.append(list(args))
        if "--version" in args:
            return Completed(0, self.version + "\n", "")
        if self.failure is not None:
            return self.failure
        out = Path(args[args.index("-o") + 1].replace("%(ext)s", self.ext))
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_bytes(b"x" * self.size)
        return Completed(0, "", "")

    def downloads(self):
        return [c for c in self.calls if "--version" not in c]


def seed(root: Path, *creators: tuple[str, str], report: bool = True) -> None:
    """Each creator gets 12 plain posts and one big one, on the given platform."""
    rows = []
    for name, platform in creators:
        rows += [post(f"{name}{i}", name, 100, platform=platform) for i in range(12)]
        rows.append(post(f"{name}big", name, 1000, platform=platform, text="hook"))
    Store(root).append(rows)
    if report:
        (root / "runs").mkdir(parents=True, exist_ok=True)
        (root / "runs" / f"{DAY}.json").write_text(json.dumps({"observed_at": NOW, "sources": [{"name": "tiktok_creators", "state": "OK"}]}))


def go(root, runner, limiter=None, **kw):
    limiter = limiter or make_ctx()[2]
    return refs.run(root, limiter, runner, refs.Request(**kw), WHEN, free_bytes=lambda _p: 50 * 10**9)


def manifest(root: Path) -> list[dict]:
    path = root / "refs" / DAY / "manifest.jsonl"
    return [json.loads(line) for line in path.read_text().splitlines()]


class RefsTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(tempfile.mkdtemp())

    def test_saves_a_file_and_writes_a_row(self):
        seed(self.root, ("ann", "tiktok"))
        runner = WritingRunner()
        summary = go(self.root, runner)
        row = manifest(self.root)[0]
        self.assertEqual((row["state"], row["platform"], row["bytes"], row["file"]), ("OK", "tiktok", 1234, "tiktok_annbig.mp4"))
        self.assertEqual((row["url"], row["ratio"], row["views"], row["creator"]), ("https://t.test/annbig", 10.0, 1000, "ann"))
        self.assertTrue((self.root / "refs" / DAY / "tiktok_annbig.mp4").exists())
        self.assertEqual((summary["picked"], summary["ok"], summary["blocked"], summary["bytes"]), (1, 1, 0, 1234))
        self.assertEqual(summary["manifest"], str(self.root / "refs" / DAY / "manifest.jsonl"))

    def test_argv_is_plain_and_has_no_retries(self):
        seed(self.root, ("ann", "tiktok"))
        runner = WritingRunner()
        go(self.root, runner, max_seconds=60, max_mb=10, height=360)
        argv = runner.downloads()[0]
        for flag in ("--ignore-config", "--no-cache-dir", "--no-warnings", "--no-playlist"):
            self.assertIn(flag, argv)
        self.assertEqual(argv[argv.index("--retries") + 1], "0")
        self.assertEqual(argv[argv.index("--extractor-retries") + 1], "0")
        self.assertEqual(argv[argv.index("--max-filesize") + 1], "10M")
        self.assertEqual(argv[argv.index("--match-filter") + 1], "duration<=60")
        self.assertEqual(argv[argv.index("-f") + 1], "best[height<=360]/worst")
        self.assertEqual(argv[-2:], ["--", "https://t.test/annbig"])
        for banned in ("cookie", "proxy", "header", "username", "password", "token"):
            self.assertFalse([a for a in argv if banned in a.lower()], banned)

    def test_block_stops_the_platform_and_feeds_backoff(self):
        seed(self.root, ("ann", "tiktok"), ("bob", "tiktok"))
        runner, limiter = WritingRunner(failure=BOT), make_ctx()[2]
        summary = go(self.root, runner, limiter)
        states = [r["state"] for r in manifest(self.root)]
        self.assertEqual(states, ["BLOCKED", "SKIPPED"])
        self.assertEqual(len(runner.downloads()), 1)
        self.assertIn("www.tiktok.com", limiter.backoff())
        self.assertEqual((summary["blocked"], summary["ok"]), (1, 0))

    def test_block_on_one_platform_leaves_the_other_running(self):
        seed(self.root, ("ann", "tiktok"), ("bob", "youtube"))
        runner = WritingRunner()
        limiter = make_ctx()[2]
        limiter.stop("www.tiktok.com", State.BLOCKED)
        go(self.root, runner, limiter)
        states = {r["platform"]: r["state"] for r in manifest(self.root)}
        self.assertEqual(states, {"tiktok": "BLOCKED", "youtube": "OK"})
        self.assertEqual(len(runner.downloads()), 1)

    def test_unrecognised_failure_is_shape_changed(self):
        seed(self.root, ("ann", "tiktok"))
        go(self.root, WritingRunner(failure=ODD))
        self.assertEqual(manifest(self.root)[0]["state"], "SHAPE_CHANGED")

    def test_filtered_video_is_skipped_with_a_reason(self):
        seed(self.root, ("ann", "tiktok"))
        go(self.root, WritingRunner(failure=FILTERED))
        row = manifest(self.root)[0]
        self.assertEqual(row["state"], "SKIPPED")
        self.assertIn("filter", row["reason"])

    def test_exit_zero_with_no_file_and_no_reason_is_shape_changed(self):
        seed(self.root, ("ann", "tiktok"))
        go(self.root, WritingRunner(failure=Completed(0, "", "")))
        self.assertEqual(manifest(self.root)[0]["state"], "SHAPE_CHANGED")

    def test_unsafe_ids_are_skipped_and_write_no_file(self):
        for bad in ("../x", "a/b"):
            with self.subTest(item=bad):
                root = Path(tempfile.mkdtemp())
                Store(root).append([post(f"p{i}", "ann", 100) for i in range(12)] + [post(bad, "ann", 1000)])
                (root / "runs").mkdir()
                (root / "runs" / f"{DAY}.json").write_text(json.dumps({"observed_at": NOW, "sources": []}))
                runner = WritingRunner()
                go(root, runner)
                self.assertEqual([r["state"] for r in manifest(root)], ["SKIPPED"])
                self.assertEqual(runner.downloads(), [])
                self.assertEqual([p.name for p in (root / "refs" / DAY).iterdir()], ["manifest.jsonl"])

    def test_leftover_part_files_are_never_the_video(self):
        for ext in ("mp4.part", "mp4.ytdl"):
            with self.subTest(ext=ext):
                root = Path(tempfile.mkdtemp())
                seed(root, ("ann", "tiktok"))
                go(root, WritingRunner(ext=ext))
                row = manifest(root)[0]
                self.assertEqual((row["state"], row["file"], row["bytes"]), ("SHAPE_CHANGED", "", 0))

    def test_limit_above_ten_is_refused(self):
        seed(self.root, ("ann", "tiktok"))
        runner = WritingRunner()
        with self.assertRaises(refs.RefsError):
            go(self.root, runner, limit=11)
        self.assertEqual(runner.calls, [])

    def test_limit_below_one_is_refused(self):
        with self.assertRaises(refs.RefsError):
            go(self.root, WritingRunner(), limit=0)

    def test_no_run_report_is_refused(self):
        seed(self.root, ("ann", "tiktok"), report=False)
        with self.assertRaisesRegex(refs.RefsError, "run report"):
            go(self.root, WritingRunner())

    def test_zero_posts_is_refused_not_success(self):
        seed(self.root, ("ann", "tiktok"))
        with self.assertRaisesRegex(refs.RefsError, "no posts"):
            go(self.root, WritingRunner(), min_ratio=50)

    def test_posts_on_other_platforms_are_not_picked(self):
        seed(self.root, ("ann", "x"))
        with self.assertRaisesRegex(refs.RefsError, "no posts"):
            go(self.root, WritingRunner())

    def test_unknown_platform_is_refused(self):
        seed(self.root, ("ann", "tiktok"))
        with self.assertRaises(refs.RefsError):
            go(self.root, WritingRunner(), platform="x")

    def test_over_cap_folder_refuses_and_deletes_nothing(self):
        seed(self.root, ("ann", "tiktok"))
        old = self.root / "refs" / "2026-11-01" / "big.mp4"
        old.parent.mkdir(parents=True)
        old.write_bytes(b"x")
        with mock.patch.object(refs, "MAX_FOLDER_BYTES", 0):
            with self.assertRaisesRegex(refs.RefsError, "refs folder"):
                go(self.root, WritingRunner())
        self.assertTrue(old.exists())

    def test_low_disk_refuses(self):
        seed(self.root, ("ann", "tiktok"))
        with self.assertRaisesRegex(refs.RefsError, "free"):
            refs.run(self.root, make_ctx()[2], WritingRunner(), refs.Request(), WHEN, free_bytes=lambda _p: 1)

    def test_already_ok_post_is_skipped(self):
        seed(self.root, ("ann", "tiktok"))
        go(self.root, WritingRunner())
        runner = WritingRunner()
        summary = go(self.root, runner)
        self.assertEqual(runner.downloads(), [])
        self.assertEqual((summary["picked"], summary["skipped"]), (0, 1))
        self.assertEqual(len(manifest(self.root)), 1)

    def test_blocked_post_is_tried_again_on_a_later_run(self):
        seed(self.root, ("ann", "tiktok"))
        go(self.root, WritingRunner(failure=BOT))
        self.assertEqual(manifest(self.root)[0]["state"], "BLOCKED")
        limiter = make_ctx()[2]  # a fresh budget, as on a later day
        go(self.root, WritingRunner(), limiter)
        self.assertEqual([r["state"] for r in manifest(self.root)], ["BLOCKED", "OK"])

    def test_limit_counts_picks_after_skipping_done_ones(self):
        seed(self.root, ("ann", "tiktok"), ("bob", "tiktok"))
        go(self.root, WritingRunner(), limit=1)
        runner = WritingRunner()
        go(self.root, runner, limit=1)
        self.assertEqual(len(runner.downloads()), 1)
        self.assertEqual(len({r["url"] for r in manifest(self.root)}), 2)

    def test_wrong_ytdlp_version_downloads_nothing(self):
        seed(self.root, ("ann", "tiktok"))
        runner = WritingRunner(version="2026.01.01")
        with self.assertRaisesRegex(refs.RefsError, "pinned"):
            go(self.root, runner)
        self.assertEqual(runner.downloads(), [])

    def test_refs_list_tool_reads_a_day(self):
        seed(self.root, ("ann", "tiktok"))
        go(self.root, WritingRunner())
        server = mcp_server.Server(self.root)
        call = lambda args: server.handle({"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": "refs_list", "arguments": args}})["result"]
        rows = json.loads(call({"day": DAY})["content"][0]["text"].split("\n", 1)[1])
        self.assertEqual([r["state"] for r in rows["rows"]], ["OK"])
        self.assertTrue(call({"day": "../etc"})["isError"])


class RefsCommandTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(tempfile.mkdtemp())

    def run_cli(self, *args):
        err = io.StringIO()
        with mock.patch("sys.stderr", err), mock.patch("sys.stdout", io.StringIO()):
            code = cli.main(["--root", str(self.root), "refs", *args])
        return code, err.getvalue()

    def test_limit_eleven_exits_non_zero(self):
        code, err = self.run_cli("--limit", "11")
        self.assertEqual(code, 1)
        self.assertIn("limit", err)

    def test_empty_feed_exits_non_zero_with_a_plain_message(self):
        code, err = self.run_cli()
        self.assertEqual(code, 1)
        self.assertIn("run report", err)


if __name__ == "__main__":
    unittest.main()
