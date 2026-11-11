"""Reads files Jasper exports himself: X archive likes and bookmarks, Instagram saved posts. No account is touched."""
from __future__ import annotations

import json
import re
import zipfile
import zlib
from pathlib import Path
from typing import Any, Iterator

from . import boards

MAX_BYTES = 50_000_000
MAX_TOTAL_BYTES = 200_000_000
MAX_MEMBERS = 30
ZIP_ERRORS = (zipfile.BadZipFile, RuntimeError, NotImplementedError, EOFError, zlib.error, OSError)
MEMBER_RE = re.compile(r"(bookmark|like|saved)[^/]*\.(js|json)$", re.I)
INSTAGRAM_RE = re.compile(r"https://(?:www\.)?instagram\.com/(?:[A-Za-z0-9_.]+/)?(?:p|reel|reels|tv)/[A-Za-z0-9_-]+/?")
X_URL_RE = re.compile(r"https://(?:www\.)?(?:x|twitter)\.com/\w+/status/\d+")
TWEET_ID_RE = re.compile(r"\d{1,25}")


class ImportFailed(ValueError):
    """The file could not be read, or held no post links. The message says which."""


def parse_text(text: str) -> Any:
    """Parse JSON, or an X archive file, which is JSON after `window.YTD.name.part0 = `."""
    body = text.strip()
    if body.startswith("window."):
        _, found, body = body.partition("=")
        if not found:
            raise ImportFailed("the archive file has no data")
    try:
        return json.loads(body)
    except (ValueError, RecursionError) as exc:
        raise ImportFailed("the file is not valid JSON") from exc


def _walk(node: Any) -> Iterator[tuple[str, Any]]:
    stack: list[Any] = [("", node)]
    while stack:
        key, value = stack.pop()
        if isinstance(value, dict):
            stack.extend(value.items())
        elif isinstance(value, list):
            stack.extend(("", v) for v in value)
        else:
            yield key, value


def links_in(data: Any) -> list[str]:
    """Every post link in the data, in a stable order and without duplicates."""
    found: set[str] = set()
    for key, value in _walk(data):
        if key == "tweetId" and isinstance(value, str) and TWEET_ID_RE.fullmatch(value):
            found.add(f"https://x.com/i/status/{value}")
        elif isinstance(value, str):
            for pattern in (INSTAGRAM_RE, X_URL_RE):
                match = pattern.fullmatch(value)
                if match:
                    found.add(value)
    return sorted(found)


def _read(path: Path) -> list[str]:
    if path.stat().st_size > MAX_BYTES:
        raise ImportFailed(f"the file is over {MAX_BYTES // 1_000_000} MB")
    if path.suffix.lower() != ".zip":
        return [path.read_text(encoding="utf-8", errors="replace")]
    try:
        with zipfile.ZipFile(path) as archive:
            members = [m for m in archive.infolist() if MEMBER_RE.search(m.filename)]
            if len(members) > MAX_MEMBERS or sum(m.file_size for m in members) > MAX_TOTAL_BYTES or any(m.file_size > MAX_BYTES for m in members):
                raise ImportFailed("the zip holds too much data: export a smaller part, or unzip and import one file")
            return [_read_member(archive, m) for m in members]
    except ZIP_ERRORS as exc:
        raise ImportFailed("the zip file is damaged") from exc


def _read_member(archive: zipfile.ZipFile, member: zipfile.ZipInfo) -> str:
    """Read at most the size cap, because a zip's own size header can lie."""
    with archive.open(member) as handle:
        data = handle.read(MAX_BYTES + 1)
    if len(data) > MAX_BYTES:
        raise ImportFailed("the zip holds too much data: export a smaller part, or unzip and import one file")
    return data.decode("utf-8", "replace")


def import_file(root: Path, path: Path, board: str, section: str = "Imported") -> dict[str, int]:
    """Add every post link in an export to a board. Finding none is an error, never a quiet success."""
    links: set[str] = set()
    parsed = 0
    failures = 0
    for text in _read(path):
        try:
            links.update(links_in(parse_text(text)))
            parsed += 1
        except ImportFailed:
            failures += 1
    if not links:
        detail = f"{parsed} files read, {failures} unreadable"
        raise ImportFailed(f"found no post links ({detail}): the export format may have changed, or this is the wrong file")
    return {**boards.save_many(root, board, sorted(links), section), "unreadable_files": failures}
