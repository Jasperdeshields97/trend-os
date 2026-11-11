"""Network and subprocess access. curl -4 because Python's IPv6-first connect timed out on Apple's feed from the box."""
from __future__ import annotations

import subprocess
from dataclasses import dataclass
from typing import Protocol, Sequence

from .states import SourceError, State

USER_AGENT = "trend-os/0.1 (read-only personal research)"
MARKER = "\n@@TREND_OS@@"
MAX_BYTES = 4_000_000
TIMEOUT_S = 30


@dataclass(frozen=True)
class Response:
    status: int
    body: str
    final_url: str


@dataclass(frozen=True)
class Completed:
    returncode: int
    stdout: str
    stderr: str


class Transport(Protocol):
    def get(self, url: str) -> Response: ...


class Runner(Protocol):
    def run(self, args: Sequence[str], timeout: float) -> Completed: ...


class SubprocessRunner:
    """Runs a fixed argument list. Never a shell."""

    def run(self, args: Sequence[str], timeout: float) -> Completed:
        try:
            done = subprocess.run(list(args), capture_output=True, timeout=timeout, check=False)
        except subprocess.TimeoutExpired as exc:
            raise SourceError(State.UNREACHABLE, f"{args[0]} timed out after {timeout:.0f} s") from exc
        except OSError as exc:
            raise SourceError(State.UNREACHABLE, f"{args[0]} could not start: {exc}") from exc
        return Completed(done.returncode, done.stdout.decode("utf-8", "replace"), done.stderr.decode("utf-8", "replace"))


def parse_curl_output(stdout: str) -> Response:
    """Split curl's body from the status line that -w appended."""
    body, found, tail = stdout.rpartition(MARKER)
    if not found:
        raise SourceError(State.UNREACHABLE, "curl gave no status line")
    status, _, final_url = tail.strip().partition(" ")
    if not status.isdigit():
        raise SourceError(State.UNREACHABLE, f"curl gave a bad status: {status[:20]!r}")
    return Response(int(status), body, final_url)


class CurlTransport:
    """HTTPS GET through curl with an honest user agent. No impersonation, no proxy, no cookies."""

    def __init__(self, runner: Runner | None = None, timeout: int = TIMEOUT_S) -> None:
        self._runner = runner or SubprocessRunner()
        self._timeout = timeout

    def get(self, url: str) -> Response:
        if not url.startswith("https://"):
            raise SourceError(State.UNREACHABLE, f"refused non-https url: {url[:60]}")
        args = ["curl", "-4", "-sS", "-L", "--max-redirs", "5", "--proto", "=https", "--proto-redir", "=https",
                "--max-time", str(self._timeout), "--max-filesize", str(MAX_BYTES), "-A", USER_AGENT,
                "-w", MARKER + "%{http_code} %{url_effective}", url]
        done = self._runner.run(args, self._timeout + 10)
        if done.returncode != 0:
            raise SourceError(State.UNREACHABLE, f"curl exit {done.returncode}: {done.stderr.strip()[:120]}")
        return parse_curl_output(done.stdout)
