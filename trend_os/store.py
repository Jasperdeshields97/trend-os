"""Append-only dated JSONL. Lines are never edited. Metadata only, no media."""
from __future__ import annotations

import dataclasses
import datetime as dt
import json
import logging
from pathlib import Path
from typing import Iterable, Iterator

from .records import InvalidRecord, Record, from_dict, to_dict, validate

log = logging.getLogger(__name__)


class Store:
    def __init__(self, root: Path) -> None:
        self.root = root
        self._index_path = root / "state" / "first_seen.json"

    def _load_index(self) -> dict[str, str]:
        try:
            return json.loads(self._index_path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            return {}

    def stamp_first_seen(self, records: Iterable[Record]) -> list[Record]:
        """Return copies carrying the first date each item was seen, and save any new dates."""
        index = self._load_index()
        stamped = []
        for record in records:
            first = index.setdefault(record.key, record.observed_at)
            stamped.append(dataclasses.replace(record, first_seen=first))
        self._index_path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self._index_path.with_suffix(".tmp")
        tmp.write_text(json.dumps(index), encoding="utf-8")
        tmp.replace(self._index_path)
        return stamped

    def append(self, records: Iterable[Record]) -> tuple[int, int]:
        """Write valid records to data/<source>/<day>.jsonl. Returns (written, refused)."""
        written = refused = 0
        for record in records:
            try:
                validate(record)
            except InvalidRecord as exc:
                refused += 1
                log.warning("refused record from %s: %s", record.source, exc)
                continue
            path = self.root / "data" / record.source / f"{record.observed_at[:10]}.jsonl"
            path.parent.mkdir(parents=True, exist_ok=True)
            with open(path, "a", encoding="utf-8") as handle:
                handle.write(json.dumps(to_dict(record), ensure_ascii=False) + "\n")
            written += 1
        return written, refused

    def read(self, now: dt.datetime, days: int) -> Iterator[Record]:
        """Yield records from the last `days` days. A corrupt line is logged and skipped."""
        cutoff = (now - dt.timedelta(days=days)).strftime("%Y-%m-%d")
        for path in sorted((self.root / "data").glob("*/*.jsonl")):
            if path.stem < cutoff:
                continue
            with open(path, encoding="utf-8") as handle:
                for number, line in enumerate(handle, start=1):
                    try:
                        yield from_dict(json.loads(line))
                    except (ValueError, InvalidRecord) as exc:
                        log.warning("skipped %s line %d: %s", path, number, exc)
