"""Command line: run, health, selftest, digest, sounds, refs, resume, unpark."""
from __future__ import annotations

import argparse
import datetime as dt
import json
import logging
import sys
import time
from pathlib import Path

from . import engine, enrich, funnel, health, personal, refs, sounds, templates, why, watchlist
from .baseline import score_posts
from .client import Client
from .config import Config, ConfigError, load
from .digest import render, write_outputs
from .limiter import Limiter
from .records import Record, parse_time
from .sources.instagram_embed import InstagramEmbed, known_codes
from .sources.base import Context, Source
from .states import SourceError, State
from .store import Store
from .transport import CurlTransport, SubprocessRunner

ANALYSIS_DAYS = 40
ENRICH_SECONDS = 300
SOUND_SECONDS = 240
SOUNDS_MEASURED_PER_RUN = 10
SOUNDS_TOP, SOUNDS_MAX_TOP, SOUNDS_MAX_MEASURE = 20, 100, 20
REPO_CONFIG = Path(__file__).resolve().parent.parent / "config"


def now_iso() -> str:
    return dt.datetime.now(dt.timezone.utc).replace(microsecond=0).isoformat()


def make_context(root: Path, cfg: Config, deadline: float | None) -> Context:
    limiter = Limiter(root / "state", cfg.rules, deadline=deadline)
    return Context(Client(CurlTransport(), limiter), SubprocessRunner(), now_iso())


class _BrokenSource(Source):
    """A deliberately broken adapter. The health check must report it red."""

    name, platform, host = "selftest_broken", "none", "none"
    good_target, bad_target = "good", "bad"

    def fetch(self, ctx: Context, target: str) -> list[Record]:
        return [self.record(ctx, url="https://example.com/x", creator="", item_id=target, kind="tag", text="garbage")]


class _DeadSource(_BrokenSource):
    def fetch(self, ctx: Context, target: str) -> list[Record]:
        return []


class _FailingSource(_BrokenSource):
    def fetch(self, ctx: Context, target: str) -> list[Record]:
        raise SourceError(State.BLOCKED, "simulated block")


def selftest(ctx: Context) -> int:
    """Prove the checks can say red. Exit 0 only if every broken adapter, planted chart page and planted clip is caught."""
    failures = 0
    for cls in (_BrokenSource, _DeadSource, _FailingSource):
        verdict = health.probe(cls(), ctx)
        caught = verdict.state is not State.OK
        failures += not caught
        print(f"{cls.__name__}: {verdict.state.value} ({'caught' if caught else 'MISSED'})")
    for name, happened, caught in sounds.selftest(ctx):
        failures += not caught
        print(f"{name}: {happened} ({'caught' if caught else 'MISSED'})")
    return 1 if failures else 0


def cmd_health(root: Path, cfg: Config) -> int:
    ctx = make_context(root, cfg, time.time() + cfg.wall_clock_s)
    worst = 0
    try:
        with engine.run_lock(root):
            for source in engine.build_sources(cfg.targets):
                verdict = health.probe(source, ctx)
                worst = worst or int(verdict.state is not State.OK)
                print(f"{source.name}: {verdict.state.value} - {verdict.detail}")
    except engine.RunRefused as exc:
        print(f"refused: {exc}", file=sys.stderr)
        return 3
    return worst


def build_digest(root: Path, cfg: Config, day: str | None) -> Path:
    """Analyse stored records and write the outputs for a day that has a run report."""
    day = day or dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%d")
    report_path = root / "runs" / f"{day}.json"
    if not report_path.exists():
        raise FileNotFoundError(f"no run report for {day}: refusing to write a digest with unknown coverage")
    report = json.loads(report_path.read_text(encoding="utf-8"))
    now = parse_time(report["observed_at"])
    records = list(Store(root).read(now, ANALYSIS_DAYS))
    scored = score_posts(records)
    today = [r for r in records if r.observed_at[:10] == day]
    trends = funnel.tag_records(today, cfg.niche_terms) + funnel.outlier_trends(scored, day) + funnel.rising_tags(records, day)
    cands = templates.candidates(scored)
    growth = templates.sound_growth(records)
    ages = {f"{c.kind}:{c.shape}": (now - parse_time(c.first_seen)).total_seconds() / 86400 for c in cands}
    reasons = why.explain(cands, ages, SubprocessRunner())
    text = render(report, trends, cands, templates.rising(growth))
    return write_outputs(root, day, text, trends, cands, [why.to_json(w) for w in reasons])


def _enrich(root: Path, cfg: Config) -> dict[str, int] | str:
    """Saved links are optional work with their own time limit. Failure here cannot cost the day's digest."""
    try:
        return enrich.enrich_boards(root, make_context(root, cfg, time.time() + ENRICH_SECONDS))
    except Exception:  # noqa: BLE001 - the digest must still be written
        logging.getLogger(__name__).exception("filling saved links failed")
        return "failed; see the log"


def _sounds(root: Path, cfg: Config, now: str) -> Path | str:
    """The sound list is optional work with its own time limit. Failure here cannot cost the day's digest."""
    try:
        return sounds.write(root, cfg.niches, now, make_context(root, cfg, time.time() + SOUND_SECONDS), SOUNDS_MEASURED_PER_RUN)
    except Exception:  # noqa: BLE001 - the digest must still be written
        logging.getLogger(__name__).exception("writing the sound list failed")
        return "failed; see the log"


def cmd_sounds(root: Path, cfg: Config, args: argparse.Namespace) -> int:
    """Print the ranked sound list from stored data. --measure N also measures up to N listed sounds that have no numbers."""
    if not 1 <= args.top <= SOUNDS_MAX_TOP or not 0 <= args.measure <= SOUNDS_MAX_MEASURE:
        raise ValueError(f"--top is 1 to {SOUNDS_MAX_TOP} and --measure is 0 to {SOUNDS_MAX_MEASURE}")
    now = dt.datetime.now(dt.timezone.utc)
    listing = sounds.listing_for(root, cfg.niches, args.niche, now)
    if args.measure:
        try:
            with engine.run_lock(root):
                ctx = make_context(root, cfg, time.time() + SOUND_SECONDS)
                sounds.sound_measure.fill(root, ctx, listing["sounds"][:args.top], args.measure, now.strftime("%Y-%m-%d"))
        except engine.RunRefused as exc:
            print(f"refused: {exc}", file=sys.stderr)
            return 3
    print(sounds.render(listing, sounds.sound_measure.load(root), args.top))
    return 0


def cmd_run(root: Path, cfg: Config, force: bool) -> int:
    ctx = make_context(root, cfg, time.time() + cfg.wall_clock_s)
    try:
        with engine.run_lock(root):
            targets = watchlist.effective_targets(cfg.targets, root)
            # Instagram posts can only be read when their link is known, so the run re-reads every known post.
            codes = known_codes(root, parse_time(ctx.now), cfg.targets.get(InstagramEmbed.name, ()))
            targets = {**targets, InstagramEmbed.name: codes}
            report = engine.run_once(root, engine.build_sources(targets, ctx.now[:10]), ctx, force=force)
            saved = _enrich(root, cfg)
            sound_list = _sounds(root, cfg, ctx.now)
    except engine.RunRefused as exc:
        print(f"refused: {exc}", file=sys.stderr)
        return 3
    for source in report["sources"]:
        print(f"{source['name']}: {source['state']} {source['records']} records - {source['detail']}")
    print(f"written {report['written']}, refused {report['refused']}, {report['seconds']} s")
    print(f"saved links: {saved}")
    print(f"sounds: {sound_list}")
    print(build_digest(root, cfg, report["day"]))
    return 0 if all(s["state"] == "OK" for s in report["sources"]) else 2


def cmd_refs(root: Path, cfg: Config, args: argparse.Namespace) -> int:
    """Manual only. Saves measurement copies of the top outlier videos; one yt-dlp call per post, through the limiter."""
    request = refs.Request(limit=args.limit, platform=args.platform, lens=args.lens, list_name=args.list_name, since_days=args.since_days,
                           min_ratio=args.min_ratio, max_seconds=args.max_seconds, max_mb=args.max_mb, height=args.height)
    limiter = Limiter(root / "state", cfg.rules)
    print(json.dumps(refs.run(root, limiter, SubprocessRunner(), request, dt.datetime.now(dt.timezone.utc)), indent=1))
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="trend-os", description=__doc__)
    parser.add_argument("--root", type=Path, default=Path("/mnt/data/trend-os/var"))
    parser.add_argument("--config", type=Path, default=REPO_CONFIG)
    sub = parser.add_subparsers(dest="cmd", required=True)
    run = sub.add_parser("run")
    run.add_argument("--force", action="store_true", help="ignore the one-run-a-day brake")
    sub.add_parser("health")
    sub.add_parser("selftest")
    digest = sub.add_parser("digest")
    digest.add_argument("--day")
    sub.add_parser("resume")
    unpark = sub.add_parser("unpark")
    unpark.add_argument("host")
    r = sub.add_parser("refs", help="MANUAL: save small measurement copies of the top outlier videos. Not part of the daily run")
    r.add_argument("--limit", type=int, default=refs.DEFAULT_LIMIT, help=f"posts to try, 1 to {refs.MAX_LIMIT}")
    r.add_argument("--platform", default="", help="tiktok, youtube or instagram")
    r.add_argument("--lens", default="")
    r.add_argument("--list", dest="list_name", default="")
    r.add_argument("--since-days", type=float, default=refs.DEFAULT_SINCE_DAYS)
    r.add_argument("--min-ratio", type=float, default=refs.DEFAULT_MIN_RATIO)
    r.add_argument("--max-seconds", type=int, default=refs.DEFAULT_MAX_SECONDS)
    r.add_argument("--max-mb", type=int, default=refs.DEFAULT_MAX_MB)
    r.add_argument("--height", type=int, default=refs.DEFAULT_HEIGHT)
    snd = sub.add_parser("sounds", help="print the ranked sound list with its measurements")
    snd.add_argument("--top", type=int, default=SOUNDS_TOP)
    snd.add_argument("--niche", default="", help="a niche named in config/sources.toml, for example gym")
    snd.add_argument("--measure", type=int, default=0, help="also measure up to N listed sounds that have no numbers yet")
    personal.register(sub)
    args = parser.parse_args(argv)
    logging.basicConfig(level=logging.WARNING, format="%(levelname)s %(message)s")
    try:
        cfg = load(args.config)
        return _dispatch(args, cfg)
    except (ConfigError, SourceError, OSError, ValueError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1


def _dispatch(args: argparse.Namespace, cfg: Config) -> int:
    root: Path = args.root
    if args.cmd in personal.COMMANDS:
        return personal.dispatch(args)
    if args.cmd == "run":
        return cmd_run(root, cfg, args.force)
    if args.cmd == "health":
        return cmd_health(root, cfg)
    if args.cmd == "selftest":
        return selftest(make_context(root, cfg, None))
    if args.cmd == "digest":
        print(build_digest(root, cfg, args.day))
        return 0
    if args.cmd == "refs":
        return cmd_refs(root, cfg, args)
    if args.cmd == "sounds":
        return cmd_sounds(root, cfg, args)
    if args.cmd == "unpark":
        Limiter(root / "state", cfg.rules).unpark(args.host)
        return 0
    (root / "state" / "progress.json").unlink(missing_ok=True)
    print("no-progress brake cleared")
    return 0
