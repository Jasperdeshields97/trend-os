"""Loads the Meta token Jasper connects himself. With no valid token file, Instagram Graph stays off."""
from __future__ import annotations

import json
import os
import re
import stat
from dataclasses import dataclass, field
from pathlib import Path

DEFAULT_PATH = Path("/etc/trend-os/meta.json")
PATH_ENV = "TREND_OS_META_FILE"
IG_USER_ID_RE = re.compile(r"[0-9]{5,30}")
# Meta tokens are letters and digits. Anything else is refused, so the token cannot break the curl config line.
TOKEN_RE = re.compile(r"[A-Za-z0-9]{20,2000}")
MAX_FILE_BYTES = 8192


@dataclass(frozen=True)
class MetaCredentials:
    ig_user_id: str
    access_token: str = field(repr=False)


@dataclass(frozen=True)
class Off:
    """Why the source is off. Never contains the token."""

    reason: str


def token_path() -> Path:
    return Path(os.environ.get(PATH_ENV) or DEFAULT_PATH)


def load(path: Path | None = None) -> MetaCredentials | Off:
    """Return the credentials, or Off with the reason. A file others can read is refused."""
    path = path or token_path()
    try:
        info = path.lstat()
    except FileNotFoundError:
        return Off(f"no token file at {path}; see the README, section Instagram")
    except OSError as exc:
        return Off(f"token file at {path} cannot be read: {exc.strerror}")
    problem = _file_problem(info)
    if problem:
        return Off(f"token file at {path} refused: {problem}")
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return Off(f"token file at {path} is not valid JSON")
    return _parse(data, path)


def _file_problem(info: os.stat_result) -> str:
    if not stat.S_ISREG(info.st_mode):
        return "not a regular file"
    if info.st_mode & 0o077:
        return "group or others can read it; run chmod 600"
    if info.st_uid != os.geteuid():
        return "owned by another user"
    if info.st_size > MAX_FILE_BYTES:
        return "too large"
    return ""


def _parse(data: object, path: Path) -> MetaCredentials | Off:
    if not isinstance(data, dict):
        return Off(f"token file at {path} must hold a JSON object")
    user_id, token = data.get("ig_user_id"), data.get("access_token")
    if not isinstance(user_id, str) or not IG_USER_ID_RE.fullmatch(user_id):
        return Off(f"token file at {path} has no valid ig_user_id (digits only)")
    if not isinstance(token, str) or not TOKEN_RE.fullmatch(token):
        return Off(f"token file at {path} has no valid access_token")
    return MetaCredentials(user_id, token)
