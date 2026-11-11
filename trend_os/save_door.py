"""The save door: a token-protected HTTP endpoint that adds a link to a board. It stores links and never fetches them."""
from __future__ import annotations

import hmac
import html
import ipaddress
import json
import logging
import os
import re
import secrets
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, quote, urlparse

from . import boards

log = logging.getLogger(__name__)
TAILNET = ipaddress.ip_network("100.64.0.0/10")
MAX_BODY = 65_536
INBOX = "inbox"
LINK_RE = re.compile(r'https://[^\s<>"`]+')
REQUEST_TIMEOUT_S = 15
MIN_TOKEN = 32
MAX_THREADS = 8


class DoorError(ValueError):
    """The save door cannot start. The message says why."""


def check_host(host: str) -> None:
    """Only loopback or the private tailnet. This door must never face the public internet."""
    try:
        address = ipaddress.ip_address(host)
    except ValueError as exc:
        raise DoorError(f"not an IP address: {host[:50]}") from exc
    if not address.is_loopback and address not in TAILNET:
        raise DoorError("the save door binds only to loopback or a tailnet address")


def token_path(root: Path) -> Path:
    return root / "state" / "save_token"


def load_token(root: Path) -> str:
    """Read the token, creating it readable by the owner only."""
    path = token_path(root)
    path.parent.mkdir(parents=True, exist_ok=True)
    if not path.exists():
        _create_token(path)
    if path.stat().st_mode & 0o077:
        raise DoorError("the token file is readable by others: refusing to use it")
    token = path.read_text(encoding="utf-8").strip()
    if len(token) < MIN_TOKEN:
        raise DoorError("the token file is empty or too short: delete it and start again")
    return token


def _create_token(path: Path) -> None:
    """Write a whole token to a private temp file, then link it in, so no reader ever sees a partial file."""
    tmp = path.with_name(f"{path.name}.{secrets.token_hex(4)}")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as handle:
        handle.write(secrets.token_urlsafe(32))
    try:
        os.link(tmp, path)
    except FileExistsError:
        pass  # another process won; its token stands
    finally:
        tmp.unlink()


def bookmarklet(base: str, token: str, board: str = INBOX) -> str:
    return (f"javascript:window.open('{base}/save?token={quote(token)}&board={quote(board)}&url='"
            "+encodeURIComponent(location.href),'_blank','width=380,height=200');void 0")


def first_link(*values: str) -> str:
    """Phones often share a link inside text. Take the first https link from the given fields."""
    for value in values:
        match = LINK_RE.search(value)
        if match:
            return match.group(0)
    return ""


def ensure_board(root: Path, slug: str) -> None:
    try:
        boards.create(root, slug)
    except boards.BoardError as exc:
        if "already exists" not in str(exc):
            raise


def save_from(root: Path, token: str, fields: dict[str, str]) -> tuple[int, str]:
    """Check the token and save. Returns (HTTP status, plain message). Never echoes the token."""
    if len(token) < MIN_TOKEN or not hmac.compare_digest(fields.get("token", "").encode(), token.encode()):
        return 401, "Wrong or missing token."
    url = first_link(fields.get("url", ""), fields.get("text", ""), fields.get("title", ""))
    if not url:
        return 400, "No https link found."
    board = fields.get("board") or INBOX
    try:
        if board == INBOX:
            ensure_board(root, INBOX)
        boards.save(root, board, url, fields.get("section", ""), fields.get("note", ""))
    except boards.BoardError as exc:
        return 400, str(exc)
    return 200, f"Saved to {board}."


def manifest(token: str) -> dict:
    return {"name": "Save to Trend OS", "short_name": "Save", "start_url": f"/?token={quote(token)}", "display": "standalone",
            "share_target": {"action": f"/save?token={quote(token)}", "method": "GET", "params": {"title": "title", "text": "text", "url": "url"}}}


def _page(message: str) -> bytes:
    return (f"<!doctype html><meta charset=utf-8><meta name=viewport content='width=device-width'><title>Save</title>"
            f"<p>{html.escape(message)}</p>").encode()


def _form(token: str) -> bytes:
    safe = html.escape(token, quote=True)
    return (f"<!doctype html><meta charset=utf-8><meta name=viewport content='width=device-width'><title>Save</title>"
            f"<link rel=manifest href='/manifest.webmanifest?token={safe}'>"
            f"<form action=/save><input type=hidden name=token value='{safe}'><input name=url placeholder='Paste a link' autofocus>"
            f"<input name=section placeholder='Section'><button>Save</button></form>").encode()


def make_handler(root: Path, token: str) -> type[BaseHTTPRequestHandler]:
    class Handler(BaseHTTPRequestHandler):
        timeout = REQUEST_TIMEOUT_S

        def log_message(self, format: str, *args: object) -> None:  # noqa: A002 - the URL holds the token, so it is not logged
            log.debug("request answered")

        def _send(self, status: int, body: bytes, kind: str = "text/html; charset=utf-8") -> None:
            self.send_response(status)
            self.send_header("Content-Type", kind)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("Referrer-Policy", "no-referrer")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.end_headers()
            self.wfile.write(body)

        def do_GET(self) -> None:  # noqa: N802 - name set by http.server
            parsed = urlparse(self.path)
            fields = {k: v[0] for k, v in parse_qs(parsed.query).items()}
            if parsed.path == "/save":
                status, message = save_from(root, token, fields)
                self._send(status, _page(message))
            elif parsed.path == "/" and hmac.compare_digest(fields.get("token", "").encode(), token.encode()):
                self._send(200, _form(token))
            elif parsed.path == "/manifest.webmanifest" and hmac.compare_digest(fields.get("token", "").encode(), token.encode()):
                self._send(200, json.dumps(manifest(token)).encode(), "application/manifest+json")
            else:
                self._send(404, _page("Not found."))

        def do_POST(self) -> None:  # noqa: N802 - name set by http.server
            if urlparse(self.path).path != "/save":
                self._send(404, _page("Not found."))
                return
            try:
                length = int(self.headers.get("Content-Length", ""))
            except ValueError:
                self._send(411, _page("Length required."))
                return
            if not 0 < length <= MAX_BODY:
                self._send(413, _page("Too large."))
                return
            try:
                data = json.loads(self.rfile.read(length))
            except (ValueError, RecursionError):
                self._send(400, _page("Send JSON."))
                return
            if not isinstance(data, dict):
                self._send(400, _page("Send a JSON object."))
                return
            fields = {k: v for k, v in data.items() if isinstance(v, str)}
            status, message = save_from(root, token, fields)
            self._send(status, json.dumps({"message": message}).encode(), "application/json")

    return Handler


class BoundedServer(ThreadingHTTPServer):
    """Refuses new connections past a fixed thread count, so slow clients cannot exhaust the box."""

    daemon_threads = True
    _slots = threading.BoundedSemaphore(MAX_THREADS)

    def process_request(self, request, client_address) -> None:  # type: ignore[no-untyped-def]
        if not self._slots.acquire(blocking=False):
            self.shutdown_request(request)
            return
        super().process_request(request, client_address)

    def process_request_thread(self, request, client_address) -> None:  # type: ignore[no-untyped-def]
        try:
            super().process_request_thread(request, client_address)
        finally:
            self._slots.release()


def serve(root: Path, host: str, port: int) -> int:
    """Run the door until stopped. Refuses any address that is not private."""
    check_host(host)
    server = BoundedServer((host, port), make_handler(root, load_token(root)))
    try:
        server.serve_forever()
    finally:
        server.server_close()
    return 0
