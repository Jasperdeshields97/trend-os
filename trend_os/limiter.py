"""Per-host pacing and daily budgets, kept on disk. A block stops the host for the day. Repeated blocks wait longer, then park it."""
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


BACKOFF_DAYS = (1, 2, 4, 7)  # days to wait after the 1st, 2nd, 3rd and 4th blocked try in a row; one more parks the host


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

    def backoff(self) -> dict:
        return self._read(self._dir / "backoff.json")

    def unpark(self, host: str) -> None:
        """Clear a park and any backoff, so the next run may try the host."""
        with self._file_lock:
            for name, current in (("parked.json", self.parked()), ("backoff.json", self.backoff())):
                self._write(self._dir / name, {k: v for k, v in current.items() if k != host})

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
            raise LimiterRefused(State.BLOCKED, f"{host} is parked after repeated blocks; a person runs unpark")
        entry = self._read(self._path(self._day())).get(host, {})
        if entry.get("stopped"):
            raise LimiterRefused(State(entry["stopped"]), f"{host} stopped for today")
        waiting = self.backoff().get(host)
        if waiting is not None:
            try:
                state, until, streak = State(waiting["state"]), str(waiting["until"]), int(waiting["streak"])
            except (KeyError, TypeError, ValueError) as exc:  # a damaged entry must refuse, never allow
                raise LimiterRefused(State.BLOCKED, f"{host} has a damaged backoff entry; check it, then run unpark") from exc
            if self._day() < until:
                raise LimiterRefused(state, f"{host} is backing off until {until} after {streak} blocked tries in a row")
        if entry.get("count", 0) >= rule.daily_cap:
            raise LimiterRefused(State.RATE_LIMITED, f"{host} reached its daily cap of {rule.daily_cap}")

    def _spend(self, host: str) -> None:
        with self._file_lock:
            path = self._path(self._day())
            data = self._read(path)
            entry = data.get(host, {})
            self._write(path, {**data, host: {**entry, "count": entry.get("count", 0) + 1}})

    def stop(self, host: str, state: State) -> None:
        """Stop the host for today. Each blocked try in a row waits longer; after the last wait, park it for a person."""
        with self._file_lock:
            today = self._day()
            path = self._path(today)
            data = self._read(path)
            if data.get(host, {}).get("stopped"):
                return  # already counted today: a second refusal in one day is the same blocked try
            self._write(path, {**data, host: {**data.get(host, {}), "stopped": state.value}})
            streak = self._blocked_before(host, today) + 1
            if streak > len(BACKOFF_DAYS):
                parked_path = self._dir / "parked.json"
                self._write(parked_path, {**self._read(parked_path), host: today})
                return
            until = (dt.date.fromisoformat(today) + dt.timedelta(days=BACKOFF_DAYS[streak - 1])).isoformat()
            entry = {"streak": streak, "until": until, "day": today, "state": state.value}
            self._write(self._dir / "backoff.json", {**self.backoff(), host: entry})

    def _blocked_before(self, host: str, today: str) -> int:
        """Blocked tries in a row before today. A day with a clean read since the last block starts the count again."""
        last = self.backoff().get(host)
        if last is None:  # day files written before backoff existed still count as one blocked try
            return 1 if self._read(self._path(self._day(-1))).get(host, {}).get("stopped") else 0
        try:
            day = dt.date.fromisoformat(last["day"]) + dt.timedelta(days=1)
            streak = int(last["streak"])
        except (KeyError, TypeError, ValueError):
            return len(BACKOFF_DAYS)  # a damaged entry counts as the worst case, so the next block parks the host
        while day.isoformat() < today:
            seen = self._read(self._path(day.isoformat())).get(host, {})
            if seen.get("count", 0) > 0 and not seen.get("stopped"):
                return 0
            day += dt.timedelta(days=1)
        return streak
