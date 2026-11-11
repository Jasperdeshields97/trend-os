"""One daily run: probe, gather, store, report. Holds the loop's hard brakes."""
from __future__ import annotations

import datetime as dt
import fcntl
import json
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Iterator, Sequence

from .health import probe, safe_fetch
from .meta_auth import MetaCredentials, Off
from .records import InvalidRecord, Record, validate
from .sources.base import Context, Source
from .sources.browser_pages import BrowserThreads
from .sources.feeds import AppleCharts, GoogleTrends, RedditRss
from .sources.instagram_graph import InstagramGraph
from .sources.pages import InstagramAudio, TikTokDiscoverUS, XSyndication
from .sources.publishing import LinkedInPages, SubstackArchive
from .sources.threads import ThreadsProfiles, ThreadsTags
from .sources.video import TikTokCreators, YouTubeSearch, YouTubeShorts
from .states import SourceError, State
from .store import Store

SOURCE_CLASSES = (GoogleTrends, AppleCharts, RedditRss, TikTokDiscoverUS, XSyndication, InstagramAudio, TikTokCreators,
                  YouTubeShorts, YouTubeSearch, SubstackArchive, LinkedInPages, ThreadsTags, ThreadsProfiles, BrowserThreads)
STOP_STATES = (State.BLOCKED, State.RATE_LIMITED, State.UNREACHABLE)
PARTIAL_SHARE = 0.25
ROTATE_PER_RUN = {"instagram_audio": 35}
NO_PROGRESS_LIMIT = 2
STALE_DAYS = 2


class RunRefused(RuntimeError):
    """A brake stopped the run before it began."""


@dataclass(frozen=True)
class SourceRun:
    name: str
    state: str
    records: int
    detail: str
    failed_targets: tuple[str, ...] = ()
    refused: int = 0


@dataclass
class Gathered:
    run: SourceRun
    records: list[Record] = field(default_factory=list)


def build_sources(targets: dict[str, tuple[str, ...]], day: str = "", meta: MetaCredentials | Off | None = None) -> list[Source]:
    """Sources with too many targets for one day read a rotating slice, so each is still measured every few days.
    Instagram Graph joins only when Jasper has connected a Meta token."""
    sources: list[Source] = [cls(rotate(targets.get(cls.name, ()), day, ROTATE_PER_RUN.get(cls.name))) for cls in SOURCE_CLASSES]
    if isinstance(meta, MetaCredentials):
        sources.append(InstagramGraph(targets.get(InstagramGraph.name, ()), meta))
    return sources


def off_runs(meta: MetaCredentials | Off | None) -> list[SourceRun]:
    """A source that is switched off still appears in the report, so its absence is never read as "no trend"."""
    return [SourceRun(InstagramGraph.name, "OFF", 0, meta.reason)] if isinstance(meta, Off) else []


def rotate(targets: tuple[str, ...], day: str, size: int | None) -> tuple[str, ...]:
    if size is None or len(targets) <= size or not day:
        return targets
    start = (dt.date.fromisoformat(day).toordinal() * size) % len(targets)
    return tuple(targets[(start + i) % len(targets)] for i in range(size))


def gather(source: Source, ctx: Context) -> Gathered:
    """Probe, then collect. A failed probe collects nothing, and its state is the source's verdict."""
    health = probe(source, ctx)
    if health.state is not State.OK:
        return Gathered(SourceRun(source.name, health.state.value, 0, health.detail))
    records: list[Record] = []
    failed: list[tuple[str, State]] = []
    stopped: SourceError | None = None
    for target in source.targets:
        try:
            rows = safe_fetch(source, ctx, target)
            records.extend(rows)
            if not rows:
                failed.append((target, State.EMPTY))
        except SourceError as exc:
            records.extend(getattr(exc, "records", []))
            failed.append((target, exc.state))
            if exc.state in STOP_STATES:
                stopped = exc
                break
    valid, refused = split_valid(records)
    state, detail = verdict(source, valid, refused, failed, stopped, health.detail)
    names = tuple(f"{target}: {s.value}" for target, s in failed)
    return Gathered(SourceRun(source.name, state.value, len(valid), detail, names, refused), valid)


def split_valid(records: Sequence[Record]) -> tuple[list[Record], int]:
    """Keep the valid records and count the rest, so refused data counts against the source."""
    valid = []
    for record in records:
        try:
            valid.append(validate(record))
        except InvalidRecord:
            continue
    return valid, len(records) - len(valid)


def verdict(source: Source, valid: Sequence[Record], refused: int, failed: Sequence[tuple[str, State]],
            stopped: SourceError | None, detail: str) -> tuple[State, str]:
    """Only a source that read almost all its targets and kept almost all its records is OK."""
    if stopped is not None:
        return stopped.state, f"stopped mid-run: {stopped.detail}"
    if not source.targets:
        return State.EMPTY, "no targets configured"
    if refused and refused >= len(valid):
        return State.SHAPE_CHANGED, f"{refused} records refused, {len(valid)} valid"
    if not valid:
        shape = any(s is State.SHAPE_CHANGED for _, s in failed)
        return (State.SHAPE_CHANGED if shape else State.EMPTY), "every target returned nothing"
    if len(failed) / len(source.targets) > PARTIAL_SHARE:
        return State.PARTIAL, f"{len(failed)} of {len(source.targets)} targets failed"
    return State.OK, detail


@contextmanager
def run_lock(root: Path) -> Iterator[None]:
    """Only one process at a time may spend a host's budget."""
    root.mkdir(parents=True, exist_ok=True)
    with open(root / "run.lock", "w", encoding="utf-8") as handle:
        try:
            fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            raise RunRefused("another trend-os process is running") from exc
        yield


def _read_json(path: Path, default: dict) -> dict:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return default


def _write_json(path: Path, data: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(data, indent=1, ensure_ascii=False), encoding="utf-8")
    tmp.replace(path)


def check_brakes(root: Path, day: str, force: bool) -> None:
    """Raises RunRefused if today already ran or the no-progress brake is set."""
    if _read_json(root / "state" / "progress.json", {}).get("halted"):
        raise RunRefused("no-progress brake is set; run `resume` after checking why")
    if not force and (root / "runs" / f"{day}.json").exists():
        raise RunRefused(f"already ran on {day}: the limit is one run a day")


def _update_progress(root: Path, written: int) -> dict:
    path = root / "state" / "progress.json"
    empty_runs = 0 if written else _read_json(path, {}).get("empty_runs", 0) + 1
    progress = {"empty_runs": empty_runs, "halted": empty_runs >= NO_PROGRESS_LIMIT}
    _write_json(path, progress)
    return progress


def _last_ok(root: Path) -> dict[str, str]:
    return _read_json(root / "state" / "last_ok.json", {})


def apply_stale(runs: Sequence[SourceRun], last_ok: dict[str, str], day: str) -> list[SourceRun]:
    """A source failing for more than STALE_DAYS since its last good run reads as STALE."""
    out = []
    today = dt.date.fromisoformat(day)
    for run in runs:
        seen = last_ok.get(run.name)
        if run.state != State.OK.value and seen and (today - dt.date.fromisoformat(seen)).days > STALE_DAYS:
            out.append(SourceRun(run.name, State.STALE.value, run.records, f"last good {seen}; now {run.state}: {run.detail}", run.failed_targets))
        else:
            out.append(run)
    return out


def run_once(root: Path, sources: Sequence[Source], ctx: Context, *, force: bool = False, off: Sequence[SourceRun] = ()) -> dict:
    """One full run. Raises RunRefused when a brake applies. Returns the run report."""
    day = ctx.now[:10]
    check_brakes(root, day, force)
    started = time.monotonic()
    with ThreadPoolExecutor(max_workers=max(1, len(sources))) as pool:
        results = list(pool.map(lambda s: gather(s, ctx), sources))
    store = Store(root)
    written, refused = store.append(store.stamp_first_seen([r for g in results for r in g.records]))
    last_ok = _last_ok(root)
    runs = [*apply_stale([g.run for g in results], last_ok, day), *off]
    new_ok = {**last_ok, **{r.name: day for r in runs if r.state == State.OK.value}}
    _write_json(root / "state" / "last_ok.json", new_ok)
    report = {"day": day, "observed_at": ctx.now, "seconds": round(time.monotonic() - started, 1), "written": written,
              "refused": refused, "sources": [asdict(r) for r in runs], "progress": _update_progress(root, written)}
    _write_json(root / "runs" / f"{day}.json", report)
    write_state(root, report)
    return report


def write_state(root: Path, report: dict) -> None:
    """Rewrite STATE.md so the next run knows where this one stopped."""
    good = [s["name"] for s in report["sources"] if s["state"] == "OK"]
    bad = [f"{s['name']} ({s['state']}): {' '.join(s['detail'].split())}" for s in report["sources"] if s["state"] != "OK"]
    lines = [f"# Trend OS state, {report['day']}", "", f"DONE: {', '.join(good) or 'none'}", "", "FAILED-PARKED:",
             *[f"- {b}" for b in bad], "", f"NEXT: next timed run. Halted: {report['progress']['halted']}", ""]
    (root / "STATE.md").write_text("\n".join(lines), encoding="utf-8")
