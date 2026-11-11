"""OPTIONAL MANUAL TOOL. Not part of the daily run, the feed's coverage or the box install.

Reads watched Instagram profiles in a plain, logged-out browser, at most once a day. Instagram walls the box, so it only
works from a connection Instagram does not wall. The daily engine never depends on it: Instagram in the daily run comes
from Instagram's embed pages on the box (sources/instagram_embed.py). Records it writes land in data/browser_instagram and are scored
like any other, but its result is never counted as coverage.
"""
from __future__ import annotations

import datetime as dt
import json
import time
from dataclasses import asdict
from pathlib import Path

from . import engine, watchlist
from .client import Client
from .config import load
from .limiter import Limiter
from .sources.base import Context
from .sources.browser_pages import BrowserInstagram
from .sources.instagram_embed import BrowserInstagramProfile
from .store import Store
from .transport import CurlTransport, SubprocessRunner

WALL_CLOCK_S = 2700
PER_RUN = 3


def _already_ran(path: Path, day: str) -> bool:
    """A marker is written before the run starts, so a crash cannot allow a second run the same day."""
    try:
        return json.loads(path.read_text(encoding="utf-8")).get("day") == day
    except FileNotFoundError:
        return False
    except (ValueError, AttributeError):
        return True  # unreadable: fail closed


def run(root: Path, config_dir: Path) -> int:
    """Read up to PER_RUN watched profiles. Exit 0 only if the source was fully read."""
    cfg = load(config_dir)
    now = dt.datetime.now(dt.timezone.utc).replace(microsecond=0).isoformat()
    report_path = root / "state" / "browse_report.json"
    if _already_ran(report_path, now[:10]):
        print("refused: already browsed today")
        return 3
    report_path.parent.mkdir(parents=True, exist_ok=True)
    report_path.write_text(json.dumps({"day": now[:10], "observed_at": now, "sources": [{"name": BrowserInstagram.name, "state": "UNREACHABLE", "detail": "run did not finish"}]}), encoding="utf-8")
    targets = watchlist.effective_targets(cfg.targets, root).get(BrowserInstagramProfile.name, ())
    source = BrowserInstagram(engine.rotate(targets, now[:10], PER_RUN))
    limiter = Limiter(root / "state", cfg.rules, deadline=time.time() + WALL_CLOCK_S)
    ctx = Context(Client(CurlTransport(), limiter), SubprocessRunner(), now)
    try:
        with engine.run_lock(root):
            gathered = engine.gather(source, ctx)
            store = Store(root)
            written, _ = store.append(store.stamp_first_seen(gathered.records))
    except engine.RunRefused as exc:
        print(f"refused: {exc}")
        return 3
    report_path.write_text(json.dumps({"day": now[:10], "observed_at": now, "sources": [asdict(gathered.run)]}), encoding="utf-8")
    print(f"{gathered.run.name}: {gathered.run.state} {written} records - {gathered.run.detail}")
    return 0 if gathered.run.state == "OK" else 2
