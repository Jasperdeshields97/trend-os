"""Swipe-file boards. A saved post keeps its creator, numbers and how far it beat that creator's norm."""
from __future__ import annotations

import datetime as dt
import fcntl
import json
import re
import uuid
from contextlib import contextmanager
from pathlib import Path
from typing import Iterator

from .baseline import score_posts
from .feed import ANALYSIS_DAYS, as_row
from .records import SAFE_URL_RE
from .store import Store

SLUG_RE = re.compile(r"[a-z0-9][a-z0-9-]{0,40}")
SECTION_RE = re.compile(r"[\w][\w -]{0,30}")
NOTE_MAX = 1000
URL_MAX = 2000
MAX_ITEMS = 2000
HOOK_CHARS = 140


class BoardError(ValueError):
    """The request cannot be applied. The message says why."""


def _dir(root: Path) -> Path:
    return root / "boards"


def _path(root: Path, slug: str) -> Path:
    if not SLUG_RE.fullmatch(slug):
        raise BoardError("a board name is lowercase letters, numbers and hyphens")
    return _dir(root) / f"{slug}.json"


@contextmanager
def _locked(root: Path) -> Iterator[None]:
    _dir(root).mkdir(parents=True, exist_ok=True)
    with open(_dir(root) / ".lock", "w", encoding="utf-8") as handle:
        fcntl.flock(handle, fcntl.LOCK_EX)
        yield


def _write(path: Path, board: dict) -> None:
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(board, indent=1, ensure_ascii=False), encoding="utf-8")
    tmp.replace(path)


def _read(path: Path, slug: str) -> dict:
    try:
        board = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError as exc:
        raise BoardError(f"no board named {slug}") from exc
    except ValueError as exc:
        raise BoardError(f"board {slug} is corrupt") from exc
    if not isinstance(board, dict) or not isinstance(board.get("items"), list) or not all(map(_item_ok, board["items"])):
        raise BoardError(f"board {slug} is corrupt")
    return board


def _item_ok(item: object) -> bool:
    """Files can be edited by hand, so every item is checked before it is used."""
    if not isinstance(item, dict) or not all(isinstance(item.get(key), str) for key in ("id", "url", "section", "note", "saved_at")):
        return False
    stats = item.get("stats")
    return stats is None or _stats_ok(stats)


def _stats_ok(stats: object) -> bool:
    if not isinstance(stats, dict):
        return False
    ratio = stats.get("ratio")
    return (isinstance(ratio, (int, float)) and not isinstance(ratio, bool)
            and isinstance(stats.get("scraped_text"), str) and isinstance(stats.get("creator"), str))


def create(root: Path, slug: str, title: str = "") -> dict:
    path = _path(root, slug)
    with _locked(root):
        if path.exists():
            raise BoardError(f"board {slug} already exists")
        board = {"slug": slug, "title": " ".join(title.split())[:80] or slug, "items": []}
        _write(path, board)
        return board


def list_boards(root: Path) -> list[dict]:
    out = []
    for path in sorted(_dir(root).glob("*.json")):
        try:
            board = _read(path, path.stem)
            out.append({"slug": path.stem, "title": board.get("title", path.stem), "items": len(board["items"])})
        except BoardError:
            out.append({"slug": path.stem, "corrupt": True})
    return out


def find_context(root: Path, url: str, now: dt.datetime) -> dict | None:
    """The scored row for a link already gathered, or None when the engine has not seen it."""
    wanted = canonical(url)
    return next((as_row(p) for p in score_posts(Store(root).read(now, ANALYSIS_DAYS)) if canonical(p.url) == wanted), None)


def canonical(url: str) -> str:
    """Compare links without tracking parameters or a trailing slash."""
    return url.split("#", 1)[0].split("?", 1)[0].rstrip("/")


def save(root: Path, slug: str, url: str, section: str = "", note: str = "", now: dt.datetime | None = None) -> dict:
    """Save a link. A link the engine has scored keeps its stats; any other is kept as a plain link. Saving again updates its section and note."""
    path = _path(root, slug)
    if len(url) > URL_MAX or not SAFE_URL_RE.fullmatch(url):
        raise BoardError("a saved link must be a plain https link")
    if section and not SECTION_RE.fullmatch(section):
        raise BoardError("a section is a short plain name")
    if len(note) > NOTE_MAX:
        raise BoardError(f"a note is at most {NOTE_MAX} characters")
    when = now or dt.datetime.now(dt.timezone.utc)
    context = find_context(root, url, when)
    with _locked(root):
        board = _read(path, slug)
        existing = next((i for i in board["items"] if canonical(i["url"]) == canonical(url)), None)
        if existing:
            updated = {**existing, "section": section or existing["section"], "note": " ".join(note.split()) or existing["note"]}
            _write(path, {**board, "items": [updated if i is existing else i for i in board["items"]]})
            return updated
        if len(board["items"]) >= MAX_ITEMS:
            raise BoardError(f"board {slug} is full at {MAX_ITEMS} items")
        item = {"id": uuid.uuid4().hex[:10], "url": url, "section": section, "note": " ".join(note.split()),
                "saved_at": when.replace(microsecond=0).isoformat(), "stats": context}
        _write(path, {**board, "items": [*board["items"], item]})
        return item


def show(root: Path, slug: str, section: str = "") -> dict:
    board = _read(_path(root, slug), slug)
    items = [i for i in board["items"] if not section or i["section"] == section]
    return {**board, "items": items, "sections": sorted({i["section"] for i in board["items"] if i["section"]})}


def remove_item(root: Path, slug: str, item_id: str) -> dict:
    path = _path(root, slug)
    with _locked(root):
        board = _read(path, slug)
        kept = [i for i in board["items"] if i["id"] != item_id]
        if len(kept) == len(board["items"]):
            raise BoardError(f"no such item on {slug}")
        updated = {**board, "items": kept}
        _write(path, updated)
        return updated


def hook_bank(root: Path, slug: str, section: str = "") -> list[dict]:
    """The opening line of each saved post that has one, strongest breakout first."""
    items = [i for i in show(root, slug, section)["items"]
             if i.get("stats") and i["stats"]["scraped_text"]]
    ranked = sorted(items, key=lambda i: i["stats"]["ratio"], reverse=True)
    return [{"scraped_hook": re.split(r"(?<=[.!?\n])\s", i["stats"]["scraped_text"], maxsplit=1)[0][:HOOK_CHARS],
             "ratio": i["stats"]["ratio"], "creator": i["stats"]["creator"], "url": i["url"]} for i in ranked]
