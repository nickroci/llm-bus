"""Shared hook wire input, wake coverage assertions and a fake Antigravity server."""

from __future__ import annotations

import io
import json
import threading
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import TYPE_CHECKING, NamedTuple, cast

if TYPE_CHECKING:
    from collections.abc import Generator

    from llm_bus.mailbox.store import Store


class AgyRequest(NamedTuple):
    path: str
    token: str | None
    body: object


class FakeAgyServer(NamedTuple):
    address: str
    requests: list[AgyRequest]


@contextmanager
def fake_agy_server(status: int = 200, location: str | None = None) -> Generator[FakeAgyServer]:
    """A loopback stand-in for Antigravity's language server that records each request."""
    requests: list[AgyRequest] = []

    class Handler(BaseHTTPRequestHandler):
        # pylint: disable=invalid-name,redefined-builtin
        def do_POST(self) -> None:
            length = int(self.headers.get("Content-Length", "0"))
            body = cast("object", json.loads(self.rfile.read(length))) if length else None
            requests.append(AgyRequest(self.path, self.headers.get("x-codeium-csrf-token"), body))
            payload = b"{}"
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            if location is not None:
                self.send_header("Location", location)
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)

        def do_GET(self) -> None:
            # A redirected POST arrives as a GET; record it so a test can see the token leak.
            self.do_POST()

        def log_message(self, format: str, *args: object) -> None:  # noqa: A002
            del format, args

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield FakeAgyServer(f"127.0.0.1:{server.server_address[1]}", requests)
    finally:
        server.shutdown()
        server.server_close()
        thread.join()


def hook_input(payload: object) -> io.StringIO:
    return io.StringIO(json.dumps(payload))


def assert_wake_coverage(store: Store) -> None:
    with store.transaction() as db:
        assert db.execute(
            "SELECT requested_generation,dispatched_generation,token FROM wake_dispatch"
        ).fetchone() == (2, 2, None)
        assert db.execute("SELECT COUNT(*) FROM wake_coverage").fetchone() == (2,)


def prompt_input(session_id: str, cwd: str) -> io.StringIO:
    return hook_input(
        {
            "session_id": session_id,
            "hook_event_name": "UserPromptSubmit",
            "cwd": cwd,
            "prompt": "Continue work",
        }
    )
