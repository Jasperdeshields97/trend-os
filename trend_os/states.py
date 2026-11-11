"""The verdicts a source can give. "No trend" may only be said for a source that is OK."""
from __future__ import annotations

from enum import Enum


class State(str, Enum):
    OK = "OK"
    EMPTY = "EMPTY"
    PARTIAL = "PARTIAL"
    BLOCKED = "BLOCKED"
    RATE_LIMITED = "RATE_LIMITED"
    SHAPE_CHANGED = "SHAPE_CHANGED"
    STALE = "STALE"
    UNREACHABLE = "UNREACHABLE"


class SourceError(Exception):
    """A source could not give data. The state says why, so a failure never reads as an empty result."""

    def __init__(self, state: State, detail: str) -> None:
        super().__init__(f"{state.value}: {detail}")
        self.state = state
        self.detail = detail
