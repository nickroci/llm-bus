"""Best-effort host wake requests after durable bus delivery."""

from __future__ import annotations

import http.client
import json
import os
import re
import shutil
import socket
import stat
import subprocess
from pathlib import Path
from typing import NamedTuple, NotRequired, TypedDict

from llm_bus.hosts.sessions import is_subagent

WAKE_TIMEOUT_SECONDS = 10
SQLITE_MAX_MESSAGE_ID = 2**63 - 1
WAKE_FAILED = "failed"
CLAUDE_WAKE_REASON = (
    "Claude native inbox is unavailable; pending messages are reported by the next turn hook"
)
CLAUDE_WAKE_VIA = "Claude inbox socket"
CLAUDE_SOCKET_FAILURE_REASON = "Claude inbox socket could not be reached; message remains pending"
HOOK_WAKE_REASON = "Pending messages are reported by the next turn hook"
AGY_WAKE_VIA = "Antigravity language server"
AGY_ENDPOINT_REMEDY = (
    "; to enable wakes, have that session run any llm-bus command, such as `llm-bus inbox`, "
    "from its own shell tool"
)
AGY_WAKE_REASON = (
    "Antigravity session has no usable language server on record; pending messages are "
    "reported by the next turn hook" + AGY_ENDPOINT_REMEDY
)
AGY_UNREACHABLE_REASON = (
    "Antigravity language server could not be reached; message remains pending"
    + AGY_ENDPOINT_REMEDY
)
AGY_REJECTED_REASON = (
    "Antigravity language server rejected the wake; message remains pending" + AGY_ENDPOINT_REMEDY
)
AGY_LOOPBACK_HOSTS = frozenset({"localhost", "127.0.0.1", "[::1]"})
AGY_SEND_PATH = "/exa.language_server_pb.LanguageServerService/SendUserCascadeMessage"
AGY_CSRF_HEADER = "x-codeium-csrf-token"
AGY_DELIVERY = "MESSAGE_DELIVERY_STRATEGY_WHEN_IDLE"
AGY_METHOD = "POST"
MAX_PORT = 65535
HTTP_SUCCESS = range(200, 300)
WAKE_NOTICE = re.compile(
    r"llm-bus message #([1-9][0-9]{0,18}) from (\S+)\. "
    r"Read and handle it with `llm-bus inbox`\."
)


def parse_wake_notice(prompt: object) -> tuple[int, str] | None:
    """Recognize only a complete bus wake, never a prompt quoting or extending one."""
    if not isinstance(prompt, str):
        return None
    match = WAKE_NOTICE.fullmatch(prompt)
    if match is None:
        return None
    message_id = int(match[1])
    if message_id > SQLITE_MAX_MESSAGE_ID:
        return None
    return message_id, match[2]


def contains_wake_notice(prompt: object) -> bool:
    """A complete bus wake anywhere in the prompt, such as inside a host wrapper.

    Use only to mark a turn as not owner-started: a false match can refuse an
    answer, never permit an action.
    """
    return isinstance(prompt, str) and any(
        int(match[1]) <= SQLITE_MAX_MESSAGE_ID for match in WAKE_NOTICE.finditer(prompt)
    )


class AgyEndpoint(NamedTuple):
    """An Antigravity session's own language server, reported from its own shell tool.

    The CSRF token lets its holder start turns in that session: it stays in the private bus
    database and is never printed.
    """

    address: str
    token: str

    def __repr__(self) -> str:
        # Tracebacks, logs and debuggers show the address only.
        return f"AgyEndpoint(address={self.address!r}, token=<redacted>)"


def agy_loopback(address: str) -> bool:
    """Accept only `host:port` on this machine, so the token never leaves it."""
    host, separator, port = address.rpartition(":")
    return (
        bool(separator)
        and host in AGY_LOOPBACK_HOSTS
        and port.isascii()
        and port.isdigit()
        and 0 < int(port) <= MAX_PORT
    )


def _header_safe(token: str) -> bool:
    """A non-empty token of visible ASCII, so it cannot split or end the header."""
    return bool(token) and token.isascii() and token.isprintable() and " " not in token


class WakeResult(TypedDict):
    status: str
    via: str
    reason: NotRequired[str]


def _run(command: list[str]) -> subprocess.CompletedProcess[str]:
    return subprocess.run(  # noqa: S603 - argv only, no shell
        command, capture_output=True, text=True, timeout=WAKE_TIMEOUT_SECONDS, check=False
    )


def _failure(result: subprocess.CompletedProcess[str], via: str) -> WakeResult:
    detail = result.stderr.strip().splitlines()
    reason = detail[-1] if detail else f"{via} exited with status {result.returncode}"
    return {"status": WAKE_FAILED, "via": via, "reason": reason}


def _wake_codex(session_id: str, notice: str) -> WakeResult:
    binary = shutil.which("codex")
    if binary is None:
        return {"status": WAKE_FAILED, "via": "codex queue", "reason": "codex is not on PATH"}
    command = [
        binary,
        "queue",
        "--resume",
        "--thread",
        session_id,
        "--message",
        notice,
    ]
    try:
        result = _run(command)
        if result.returncode != 0 and "unexpected argument '--resume' found" in result.stderr:
            # Older Codex rejects the flag before queueing; retrying cannot duplicate a notice.
            command.remove("--resume")
            result = _run(command)
    except subprocess.TimeoutExpired:
        return {"status": "unknown", "via": "codex queue", "reason": "wake request timed out"}
    except OSError as exc:
        return {"status": WAKE_FAILED, "via": "codex queue", "reason": str(exc)}
    if result.returncode != 0 and (
        "direct app-server input is not allowed for multi-agent v2 sub-agents" in result.stderr
        or "direct app-server input is not allowed for unloaded spawned sub-agents" in result.stderr
    ):
        return {
            "status": "unsupported",
            "via": "codex queue",
            "reason": "Codex sub-agent wakes are unsupported; address its parent coordinator",
        }
    return (
        {"status": "requested", "via": "codex queue"}
        if result.returncode == 0
        else _failure(result, "codex queue")
    )


def _wake_claude(session_id: str, notice: str, socket_path: str | None) -> WakeResult:
    if not socket_path or os.name == "nt":
        return {"status": "unsupported", "via": "none", "reason": CLAUDE_WAKE_REASON}
    failure_status = WAKE_FAILED
    try:
        endpoint = Path(socket_path)
        metadata = endpoint.lstat()
        if (
            not endpoint.is_absolute()
            or not stat.S_ISSOCK(metadata.st_mode)
            or metadata.st_uid != os.getuid()
            or metadata.st_mode & (stat.S_IWGRP | stat.S_IWOTH)
        ):
            return {
                "status": WAKE_FAILED,
                "via": CLAUDE_WAKE_VIA,
                "reason": (
                    "Claude inbox must be a local socket owned by this user with private writes"
                ),
            }
        frame = {
            "type": "user",
            "session_id": session_id,
            "message": {
                "role": "user",
                "content": notice,
            },
            "priority": "next",
        }
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as connection:
            connection.settimeout(WAKE_TIMEOUT_SECONDS)
            connection.connect(socket_path)
            failure_status = "unknown"
            connection.sendall((json.dumps(frame) + "\n").encode("utf-8"))
    except TimeoutError:
        return {"status": "unknown", "via": CLAUDE_WAKE_VIA, "reason": "wake request timed out"}
    except OSError:
        return {
            "status": failure_status,
            "via": CLAUDE_WAKE_VIA,
            "reason": CLAUDE_SOCKET_FAILURE_REASON,
        }
    return {"status": "requested", "via": CLAUDE_WAKE_VIA}


def _wake_agy(session_id: str, notice: str, endpoint: AgyEndpoint | None) -> WakeResult:
    """Queue the notice as a user message that Antigravity runs once the session is idle."""
    if endpoint is None:
        return {"status": "unsupported", "via": "none", "reason": AGY_WAKE_REASON}
    token = endpoint.token
    if not agy_loopback(endpoint.address) or not _header_safe(token):
        return {
            "status": WAKE_FAILED,
            "via": AGY_WAKE_VIA,
            "reason": "Antigravity language server must be a loopback host:port with a token",
        }
    body = {
        "cascadeId": session_id,
        "items": [{"text": notice}],
        "deliveryStrategy": AGY_DELIVERY,
    }
    return _post_agy(endpoint, json.dumps(body).encode("utf-8"))


def _post_agy(endpoint: AgyEndpoint, body: bytes) -> WakeResult:
    """POST straight to the loopback server: no proxy or redirect ever receives the token."""
    host, _, port = endpoint.address.rpartition(":")
    connection = http.client.HTTPConnection(
        host.removeprefix("[").removesuffix("]"), int(port), timeout=WAKE_TIMEOUT_SECONDS
    )
    try:
        try:
            connection.connect()
        except TimeoutError:
            return {"status": "unknown", "via": AGY_WAKE_VIA, "reason": "wake request timed out"}
        except OSError:
            return {"status": WAKE_FAILED, "via": AGY_WAKE_VIA, "reason": AGY_UNREACHABLE_REASON}
        try:
            connection.request(
                AGY_METHOD,
                AGY_SEND_PATH,
                body=body,
                headers={"Content-Type": "application/json", AGY_CSRF_HEADER: endpoint.token},
            )
            response = connection.getresponse()
            _ = response.read()
        except TimeoutError:
            return {"status": "unknown", "via": AGY_WAKE_VIA, "reason": "wake request timed out"}
        except (OSError, http.client.HTTPException):
            return {"status": "unknown", "via": AGY_WAKE_VIA, "reason": AGY_UNREACHABLE_REASON}
    finally:
        connection.close()
    if response.status not in HTTP_SUCCESS:
        return {"status": WAKE_FAILED, "via": AGY_WAKE_VIA, "reason": AGY_REJECTED_REASON}
    return {"status": "requested", "via": AGY_WAKE_VIA}


def wake(
    recipient: str,
    message_id: int,
    sender: str,
    *,
    claude_socket: str | None = None,
    agy_endpoint: AgyEndpoint | None = None,
) -> WakeResult:
    """Request a host turn without risking the already-committed bus message."""
    if is_subagent(recipient):
        return {"status": "unsupported", "via": "none", "reason": "Address the parent main agent"}
    notice = (
        f"llm-bus message #{message_id} from {sender}. Read and handle it with `llm-bus inbox`."
    )
    kind, separator, session_id = recipient.partition(":")
    if not separator or not session_id:
        return {"status": "unsupported", "via": "none", "reason": "Invalid recipient address"}
    if kind == "codex":
        return _wake_codex(session_id, notice)
    if kind == "claude":
        return _wake_claude(session_id, notice, claude_socket)
    if kind == "agy":
        return _wake_agy(session_id, notice, agy_endpoint)
    reason = HOOK_WAKE_REASON if kind == "gemini" else "Unknown recipient kind"
    return {"status": "unsupported", "via": "none", "reason": reason}
