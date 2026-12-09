"""adapters."""

import http.client
import json
import os
import shutil
import socket
import subprocess
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import cast

import pytest

import llm_bus.wake.adapters
from llm_bus.wake.adapters import AgyEndpoint
from tests.support import fake_agy_server

AGY_NOTICE = "llm-bus message #7 from codex:source. Read and handle it with `llm-bus inbox`."


@pytest.mark.parametrize("recipient", ["claude:target", "gemini:target", "agy:target"])
def test_wake_never_falls_back_to_terminal_input(
    monkeypatch: pytest.MonkeyPatch, recipient: str
) -> None:
    def herdr_path(_name: str) -> str:
        return "/bin/herdr"

    def forbid_terminal(_command: list[str]) -> subprocess.CompletedProcess[str]:
        pytest.fail("Wake must never write terminal input")

    monkeypatch.setattr(shutil, "which", herdr_path)
    monkeypatch.setattr(llm_bus.wake.adapters, "_run", forbid_terminal)
    result = llm_bus.wake.adapters.wake(recipient, 7, "codex:source")
    assert result["status"] == "unsupported"
    assert result["via"] == "none"
    assert "next turn hook" in result.get("reason", "")


@pytest.mark.skipif(
    os.name == "nt" or not hasattr(socket, "AF_UNIX"), reason="Unix sockets required"
)
def test_claude_native_wake_uses_socket_and_targets_exact_session(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def forbid_terminal(_command: list[str]) -> subprocess.CompletedProcess[str]:
        pytest.fail("Claude wake must never write terminal input")

    monkeypatch.setattr(llm_bus.wake.adapters, "_run", forbid_terminal)
    with (
        TemporaryDirectory(prefix="bus-", dir="/tmp") as folder,
        socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as server,
    ):
        endpoint = Path(folder) / "inbox.sock"
        server.bind(str(endpoint))
        endpoint.chmod(0o600)
        server.listen(1)
        server.settimeout(2)
        assert llm_bus.wake.adapters.wake(
            "claude:target", 7, "codex:source", claude_socket=str(endpoint)
        ) == {
            "status": "requested",
            "via": "Claude inbox socket",
        }
        connection = server.accept()[0]
        with connection:
            connection.settimeout(2)
            with connection.makefile("rb") as reader:
                frame = cast("object", json.loads(reader.readline()))
        assert frame == {
            "type": "user",
            "session_id": "target",
            "message": {
                "role": "user",
                "content": "llm-bus message #7 from codex:source. Read and handle it with `llm-bus inbox`.",
            },
            "priority": "next",
        }
    assert (
        llm_bus.wake.adapters.wake("claude:target", 8, "codex:source", claude_socket=str(endpoint))[
            "status"
        ]
        == "failed"
    )


@pytest.mark.skipif(os.name == "nt", reason="Unix sockets required")
def test_claude_wake_refuses_non_socket_and_symlink(tmp_path: Path) -> None:
    endpoint = tmp_path / "ordinary-file"
    endpoint.write_text("user draft")
    link = tmp_path / "link"
    link.symlink_to(endpoint)
    for path in (endpoint, link):
        assert (
            llm_bus.wake.adapters.wake("claude:target", 7, "codex:source", claude_socket=str(path))[
                "status"
            ]
            == "failed"
        )
    assert endpoint.read_text() == "user draft"


@pytest.mark.parametrize("sender", ["claude:source", "codex:source"])
def test_codex_wake_queues_message_id_and_sender(
    monkeypatch: pytest.MonkeyPatch, sender: str
) -> None:
    commands: list[list[str]] = []

    def codex_path(_name: str) -> str:
        return "/bin/codex"

    monkeypatch.setattr(shutil, "which", codex_path)

    def run(command: list[str]) -> subprocess.CompletedProcess[str]:
        commands.append(command)
        return subprocess.CompletedProcess(command, 0, "Queued", "")

    monkeypatch.setattr(llm_bus.wake.adapters, "_run", run)
    assert llm_bus.wake.adapters.wake("codex:session-123", 42, sender) == {
        "status": "requested",
        "via": "codex queue",
    }
    assert commands == [
        [
            "/bin/codex",
            "queue",
            "--resume",
            "--thread",
            "session-123",
            "--message",
            f"llm-bus message #42 from {sender}. Read and handle it with `llm-bus inbox`.",
        ]
    ]


def test_codex_legacy_queue_retries_only_rejected_flag(monkeypatch: pytest.MonkeyPatch) -> None:
    commands: list[list[str]] = []

    def codex_path(_name: str) -> str:
        return "/bin/codex"

    def run(command: list[str]) -> subprocess.CompletedProcess[str]:
        commands.append(command.copy())
        if "--resume" in command:
            return subprocess.CompletedProcess(
                command, 2, "", "error: unexpected argument '--resume' found"
            )
        return subprocess.CompletedProcess(command, 0, "Queued", "")

    monkeypatch.setattr(shutil, "which", codex_path)
    monkeypatch.setattr(llm_bus.wake.adapters, "_run", run)
    assert llm_bus.wake.adapters.wake("codex:target", 42, "codex:source")["status"] == "requested"
    assert len(commands) == 2
    assert "--resume" in commands[0]
    assert commands[1] == [arg for arg in commands[0] if arg != "--resume"]


@pytest.mark.parametrize("child_kind", ["multi-agent v2", "unloaded spawned"])
def test_codex_subagent_rejection_is_unsupported(
    monkeypatch: pytest.MonkeyPatch, child_kind: str
) -> None:
    def codex_path(_name: str) -> str:
        return "/bin/codex"

    def run(command: list[str]) -> subprocess.CompletedProcess[str]:
        return subprocess.CompletedProcess(
            command,
            1,
            "",
            f"direct app-server input is not allowed for {child_kind} sub-agents (code -32600)",
        )

    monkeypatch.setattr(shutil, "which", codex_path)
    monkeypatch.setattr(llm_bus.wake.adapters, "_run", run)
    assert llm_bus.wake.adapters.wake("codex:child", 42, "codex:source") == {
        "status": "unsupported",
        "via": "codex queue",
        "reason": "Codex sub-agent wakes are unsupported; address its parent coordinator",
    }


def test_missing_host_and_timeout_report_wake_state(monkeypatch: pytest.MonkeyPatch) -> None:
    def missing_path(_name: str) -> None:
        return None

    monkeypatch.setattr(shutil, "which", missing_path)
    assert llm_bus.wake.adapters.wake("codex:one", 1, "codex:source")["status"] == "failed"
    assert llm_bus.wake.adapters.wake("claude:two", 2, "codex:source")["status"] == "unsupported"

    def codex_path(_name: str) -> str:
        return "/bin/codex"

    monkeypatch.setattr(shutil, "which", codex_path)

    def timeout(command: list[str]) -> subprocess.CompletedProcess[str]:
        raise subprocess.TimeoutExpired(command, 10)

    monkeypatch.setattr(llm_bus.wake.adapters, "_run", timeout)
    assert llm_bus.wake.adapters.wake("codex:one", 1, "codex:source")["status"] == "unknown"


def test_agy_wake_queues_notice_for_exact_conversation_when_idle() -> None:
    with fake_agy_server() as server:
        endpoint = AgyEndpoint(server.address, "session-token")
        assert llm_bus.wake.adapters.wake(
            "agy:conversation", 7, "codex:source", agy_endpoint=endpoint
        ) == {"status": "requested", "via": "Antigravity language server"}
    (request,) = server.requests
    assert request.path == "/exa.language_server_pb.LanguageServerService/SendUserCascadeMessage"
    assert request.token == "session-token"  # noqa: S105 - test value
    assert request.body == {
        "cascadeId": "conversation",
        "items": [{"text": AGY_NOTICE}],
        "deliveryStrategy": "MESSAGE_DELIVERY_STRATEGY_WHEN_IDLE",
    }


def test_agy_wake_reports_rejected_and_unreachable_server_as_failed() -> None:
    with fake_agy_server(status=401) as server:
        result = llm_bus.wake.adapters.wake(
            "agy:conversation", 7, "codex:source", agy_endpoint=AgyEndpoint(server.address, "old")
        )
    assert result["status"] == "failed"
    assert "old" not in result.get("reason", "")
    # The server has shut down: nothing listens at its address any more.
    result = llm_bus.wake.adapters.wake(
        "agy:conversation", 8, "codex:source", agy_endpoint=AgyEndpoint(server.address, "old")
    )
    assert result == {
        "status": "failed",
        "via": "Antigravity language server",
        "reason": llm_bus.wake.adapters.AGY_UNREACHABLE_REASON,
    }
    assert result.get("reason", "").startswith(
        "Antigravity language server could not be reached; message remains pending; "
    )
    assert "`llm-bus inbox`" in result.get("reason", "")


def test_agy_wake_without_endpoint_says_how_to_recover() -> None:
    result = llm_bus.wake.adapters.wake("agy:conversation", 9, "codex:source", agy_endpoint=None)
    assert result["status"] == "unsupported"
    assert "no usable language server" in result.get("reason", "")
    assert "from its own shell tool" in result.get("reason", "")


@pytest.mark.parametrize(
    ("address", "token"),
    [
        ("example.com:80", "token"),
        ("10.0.0.1:5000", "token"),
        ("localhost", "token"),
        ("localhost:0", "token"),
        ("localhost:99999", "token"),
        ("@h:1", "token"),
        ("localhost:5387", ""),
        ("localhost:5387", "a\r\nX-Injected: 1"),
        ("localhost:5387", "a b"),
    ],
)
def test_agy_wake_sends_token_only_to_loopback(
    monkeypatch: pytest.MonkeyPatch, address: str, token: str
) -> None:
    def forbid_network(*_args: object, **_kwargs: object) -> None:
        pytest.fail("A non-loopback endpoint must never receive the token")

    monkeypatch.setattr("http.client.HTTPConnection.connect", forbid_network)
    result = llm_bus.wake.adapters.wake(
        "agy:conversation", 7, "codex:source", agy_endpoint=AgyEndpoint(address, token)
    )
    assert result["status"] == "failed"


def test_agy_wake_bypasses_environment_proxy(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("HTTP_PROXY", "http://127.0.0.1:9")
    monkeypatch.setenv("http_proxy", "http://127.0.0.1:9")
    monkeypatch.delenv("NO_PROXY", raising=False)
    monkeypatch.delenv("no_proxy", raising=False)
    with fake_agy_server() as server:
        result = llm_bus.wake.adapters.wake(
            "agy:conversation", 7, "codex:source", agy_endpoint=AgyEndpoint(server.address, "t")
        )
    assert result["status"] == "requested"
    assert len(server.requests) == 1


def test_agy_wake_never_follows_a_redirect_with_the_token() -> None:
    with fake_agy_server() as elsewhere:
        target = f"http://{elsewhere.address}/collect"
        with fake_agy_server(status=302, location=target) as server:
            result = llm_bus.wake.adapters.wake(
                "agy:conversation", 7, "codex:source", agy_endpoint=AgyEndpoint(server.address, "t")
            )
    assert result["status"] == "failed"
    assert len(server.requests) == 1
    assert elsewhere.requests == []


def test_agy_endpoint_repr_hides_the_token() -> None:
    endpoint = AgyEndpoint("127.0.0.1:5387", "session-token")
    assert "session-token" not in repr(endpoint)
    assert "session-token" not in str(endpoint)


def test_agy_wake_connects_to_bracketed_ipv6_loopback(monkeypatch: pytest.MonkeyPatch) -> None:
    targets: list[tuple[str, int]] = []

    def refuse(connection: http.client.HTTPConnection) -> None:
        targets.append((connection.host, connection.port))
        raise ConnectionRefusedError

    monkeypatch.setattr("http.client.HTTPConnection.connect", refuse)
    result = llm_bus.wake.adapters.wake(
        "agy:conversation", 7, "codex:source", agy_endpoint=AgyEndpoint("[::1]:5387", "t")
    )
    assert targets == [("::1", 5387)]
    assert result["status"] == "failed"
