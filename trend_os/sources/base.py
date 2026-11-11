"""What every source shares. Each source names a known-good and a known-broken target for its health check."""
from __future__ import annotations

import xml.etree.ElementTree as ET
from abc import ABC, abstractmethod
from dataclasses import dataclass
from typing import Sequence

from ..client import Client
from ..records import Record
from ..states import SourceError, State
from ..transport import Runner


@dataclass(frozen=True)
class Context:
    client: Client
    runner: Runner
    now: str


class Source(ABC):
    name: str
    platform: str
    host: str
    version: str = "1"
    good_target: str
    bad_target: str
    required_metric: str | None = None

    def __init__(self, targets: Sequence[str] = ()) -> None:
        self.targets = tuple(targets)

    @abstractmethod
    def fetch(self, ctx: Context, target: str) -> list[Record]:
        """Return records for one target. Raises SourceError when the data cannot be trusted."""

    def record(self, ctx: Context, *, url: str, creator: str, item_id: str, kind: str, text: str,
               metrics: dict[str, float] | None = None, attrs: dict[str, str] | None = None) -> Record:
        return Record(observed_at=ctx.now, source=self.name, adapter_version=self.version, url=url,
                      platform=self.platform, creator=creator, item_id=item_id, kind=kind, text=text[:2000],
                      metrics=metrics or {}, attrs=attrs or {})


def parse_xml(body: str) -> ET.Element:
    """Parse untrusted XML. Entity declarations are refused, a truncated body raises SHAPE_CHANGED."""
    if "<!DOCTYPE" in body or "<!ENTITY" in body:
        raise SourceError(State.SHAPE_CHANGED, "XML declares a DTD or entity")
    try:
        return ET.fromstring(body)
    except ET.ParseError as exc:
        raise SourceError(State.SHAPE_CHANGED, f"XML did not parse: {exc}") from exc
