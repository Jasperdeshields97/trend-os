"""Per-host pacing and daily budgets, kept on disk. A block stops the host for the day; two days in a row parks it."""
from __future__ import annotations

import datetime as dt
import json
import threading
import time
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Iterator

from .states import LimiterRefused, SourceError, State


@dataclass(frozen=True)
class HostRule:
    gap_s: float
    daily_cap: int


class Limiter:
    """Fails closed: a host with no rule cannot be called."""

    def __init__(self, state_dir: Path, rules: dict[str, HostRule], clock: Callable[[], float] = time.time,
                 sleep: Callable[[float], None] = time.sleep, deadline: float | None = None) -> None:
        self._dir = state_dir
        self._dir.mkdir(parents=True, exist_ok=True)
        self._rules = rules
        self._clock = clock
        self._sleep = sleep
        self._deadline = deadline
        self._last: dict[str, float] = {}
        self._file_lock = threading.Lock()
        self._host_locks = {host: threading.Lock() for host in rules}

    def _day(self, offset: int = 0) -> str:
        now = dt.datetime.fromtimestamp(self._clock(), dt.timezone.utc) + dt.timedelta(days=offset)
        return now.strftime("%Y-%m-%d")

    def _path(self, day: str) -> Path:
        return self._dir / f"limiter-{day}.json"

    @staticmethod
    def _read(path: Path) -> dict:
        try:
            return json.loads(path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            return {}

    def _write(self, path: Path, data: dict) -> None:
        tmp = path.with_suffix(".tmp")
        tmp.write_text(json.dumps(data, sort_keys=True), encoding="utf-8")
        tmp.replace(path)

    def parked(self) -> dict:
        return self._read(self._dir / "parked.json")

    def unpark(self, host: str) -> None:
        with self._file_lock:
            current = self.parked()
            self._write(self._dir / "parked.json", {k: v for k, v in current.items() if k != host})

    def acquire(self, host: str) -> None:
        """Wait for the host's gap and spend one request, with nothing held afterwards."""
        with self.slot(host):
            pass

    @contextmanager
    def slot(self, host: str) -> Iterator[None]:
        """Hold the host for one request. The gap runs from the end of the request, and a block during the wait is honoured."""
        rule = self._rules.get(host)
        if rule is None:
            raise SourceError(State.BLOCKED, f"no rate rule for host {host}")
        with self._host_locks[host]:
            self._check_allowed(host, rule)
            wait = self._last.get(host, float("-inf")) + rule.gap_s - self._clock()
            if wait > 0:
                if self._deadline is not None and self._clock() + wait > self._deadline:
                    raise LimiterRefused(State.UNREACHABLE, "run deadline reached")
                self._sleep(wait)
                self._check_allowed(host, rule)
            self._spend(host)
            try:
                yield
            finally:
                self._last[host] = self._clock()

    def _check_allowed(self, host: str, rule: HostRule) -> None:
        if self._deadline is not None and self._clock() >= self._deadline:
            raise LimiterRefused(State.UNREACHABLE, "run deadline reached")
        if host in self.parked():
            raise LimiterRefused(State.BLOCKED, f"{host} is parked after two blocked days")
        entry = self._read(self._path(self._day())).get(host, {})
        if entry.get("stopped"):
            raise LimiterRefused(State(entry["stopped"]), f"{host} stopped for today")
        if entry.get("count", 0) >= rule.daily_cap:
            raise LimiterRefused(State.RATE_LIMITED, f"{host} reached its daily cap of {rule.daily_cap}")

    def _spend(self, host: str) -> None:
        with self._file_lock:
            path = self._path(self._day())
            data = self._read(path)
            entry = data.get(host, {})
            self._write(path, {**data, host: {**entry, "count": entry.get("count", 0) + 1}})

    def stop(self, host: str, state: State) -> None:
        """Stop the host for today. If it was also stopped yesterday, park it until a person clears it."""
        with self._file_lock:
            path = self._path(self._day())
            data = self._read(path)
            self._write(path, {**data, host: {**data.get(host, {}), "stopped": state.value}})
            if self._read(self._path(self._day(-1))).get(host, {}).get("stopped"):
                parked_path = self._dir / "parked.json"
                self._write(parked_path, {**self._read(parked_path), host: self._day()})
