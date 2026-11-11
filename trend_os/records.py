"""One observation of one thing at one time. A record with no link or no date is refused."""
from __future__ import annotations

import datetime as dt
import re
from dataclasses import asdict, dataclass, field
from typing import Any

KINDS = frozenset({"post", "sound", "tag", "query", "profile"})
TEXT_MAX = 2000
SAFE_URL_RE = re.compile(r'https://[^\s<>"`]+')


class InvalidRecord(ValueError):
    """The record breaks the schema and must not be stored."""


@dataclass(frozen=True)
class Record:
    observed_at: str
    source: str
    adapter_version: str
    url: str
    platform: str
    creator: str
    item_id: str
    kind: str
    text: str
    metrics: dict[str, float] = field(default_factory=dict)
    attrs: dict[str, str] = field(default_factory=dict)
    first_seen: str = ""

    @property
    def key(self) -> str:
        return f"{self.platform}|{self.kind}|{self.item_id}"


def parse_time(value: str) -> dt.datetime:
    """Read an ISO time. Raises InvalidRecord when it is not one or has no timezone."""
    try:
        parsed = dt.datetime.fromisoformat(value)
    except (TypeError, ValueError) as exc:
        raise InvalidRecord(f"not an ISO time: {value!r}") from exc
    if parsed.tzinfo is None:
        raise InvalidRecord(f"time has no timezone: {value!r}")
    return parsed


def validate(record: Record) -> Record:
    """Return the record if it is valid. Raises InvalidRecord otherwise."""
    if not SAFE_URL_RE.fullmatch(record.url):
        raise InvalidRecord(f"no https link: {record.url!r}")
    parse_time(record.observed_at)
    if record.first_seen:
        parse_time(record.first_seen)
    if record.kind not in KINDS:
        raise InvalidRecord(f"unknown kind: {record.kind!r}")
    if not record.item_id or not record.source or not record.platform:
        raise InvalidRecord("item_id, source and platform are required")
    if len(record.text) > TEXT_MAX:
        raise InvalidRecord("text is too long")
    for name, value in record.metrics.items():
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            raise InvalidRecord(f"metric {name} is not a number")
    return record


def to_dict(record: Record) -> dict[str, Any]:
    return asdict(record)


def from_dict(data: dict[str, Any]) -> Record:
    """Build a record from stored JSON. Raises InvalidRecord on a bad shape."""
    try:
        return validate(Record(**data))
    except TypeError as exc:
        raise InvalidRecord(str(exc)) from exc
