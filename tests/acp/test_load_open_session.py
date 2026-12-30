from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
import json
import os
from pathlib import Path, PureWindowsPath
import shutil
import socket
from typing import Any, cast
from unittest.mock import MagicMock

from acp.agent.connection import AgentSideConnection
import httpx
import pytest
import pytest_asyncio
import respx

from tests.app_server.test_interrupted_session_listing import (
    _pausable_stores,
    _persist_sessions,
)
from tests.constants import CHAT_COMPLETIONS_PATH, MISTRAL_BASE_URL
from tests.stubs.mistral_responses import mistral_sse_payload
from vibe.acp.agent import VibeAcpAgent, _paths_match
from vibe.acp.session import AcpSession
from vibe.app_server.client import AppServerConnectionClosed
from vibe.app_server.host import AppServerHost
from vibe.app_server.local import LocalHarnessHost, ResumeSessionIntent
from vibe.app_server.session import AppServerSession

_local_actions = pytest.importorskip("mistralai_vibe_local_harness.vibe._local_actions")


class _Editor:
    def __init__(
        self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter
    ) -> None:
        self._reader = reader
        self._writer = writer
        self._next_id = 0
        self._responses: dict[int, asyncio.Future[Any]] = {}
        self.updates: list[dict[str, Any]] = []
        self._reading = asyncio.create_task(self._read())

    async def _read(self) -> None:
        while line := await self._reader.readline():
            message = json.loads(line)
            if message.get("method") == "session/update":
                self.updates.append(message["params"]["update"])
            elif future := self._responses.get(message.get("id")):
                future.set_result(message)

    async def request(self, method: str, params: dict[str, Any]) -> asyncio.Future[Any]:
        self._next_id += 1
        response = asyncio.get_running_loop().create_future()
        self._responses[self._next_id] = response
        message = {"jsonrpc": "2.0", "id": self._next_id, "method": method}
        self._writer.write(json.dumps({**message, "params": params}).encode() + b"\n")
        await self._writer.drain()
        return response

    async def call(self, method: str, params: dict[str, Any]) -> Any:
        return await asyncio.wait_for(await self.request(method, params), timeout=10)

    async def new_session(self, cwd: Path) -> str:
        response = await self.call("session/new", {"cwd": str(cwd), "mcpServers": []})
        return response["result"]["sessionId"]

    async def load_session(self, session_id: str, cwd: Path | str) -> Any:
        return await self.open_existing("session/load", session_id, cwd)

    async def open_existing(self, method: str, session_id: str, cwd: Path | str) -> Any:
        return await self.call(
            method, {"sessionId": session_id, "cwd": str(cwd), "mcpServers": []}
        )

    async def close_session(self, session_id: str) -> Any:
        return await self.call("session/close", {"sessionId": session_id})

    async def resume_session(self, session_id: str, cwd: Path) -> Any:
        return await self.call(
            "session/resume",
            {"sessionId": session_id, "cwd": str(cwd), "mcpServers": []},
        )

    async def prompt(self, session_id: str) -> asyncio.Future[Any]:
        return await self.request(
            "session/prompt",
            {"sessionId": session_id, "prompt": [{"type": "text", "text": "hello"}]},
        )

    def replayed_messages(self) -> list[tuple[str, str]]:
        return [
            (update["sessionUpdate"], update["content"]["text"])
            for update in self.updates
            if update["sessionUpdate"] in {"user_message_chunk", "agent_message_chunk"}
        ]

    def close(self) -> None:
        self._reading.cancel()
        self._writer.close()


@pytest_asyncio.fixture
async def connect() -> AsyncIterator[Any]:
    teardowns: list[Any] = []

    async def open_editor() -> _Editor:
        host = LocalHarnessHost()
        agent = VibeAcpAgent(session_starter=host.start)
        editor_socket, agent_socket = socket.socketpair()
        editor = _Editor(*await asyncio.open_connection(sock=editor_socket))
        agent_reader, agent_writer = await asyncio.open_connection(sock=agent_socket)
        connection = AgentSideConnection(
            lambda _client: agent,
            agent_writer,
            agent_reader,
            use_unstable_protocol=True,
        )

        async def teardown() -> None:
            await connection.close()
            editor.close()
            await agent.close()
            await host.close()

        teardowns.append(teardown)
        return editor

    yield open_editor
    for teardown in reversed(teardowns):
        await teardown()


def _answer_hi(respx_mock: respx.MockRouter) -> None:
    respx_mock.post(f"{MISTRAL_BASE_URL}{CHAT_COMPLETIONS_PATH}").mock(
        return_value=httpx.Response(
            200,
            content=mistral_sse_payload("Hi.", None, finish_reason="stop"),
            headers={"Content-Type": "text/event-stream"},
        )
    )


def _hold_model_calls(
    monkeypatch: pytest.MonkeyPatch,
) -> tuple[asyncio.Event, asyncio.Event]:
    called = asyncio.Event()
    release = asyncio.Event()
    complete = _local_actions.execute_completion

    async def execute_completion(*args: Any, **kwargs: Any) -> Any:
        called.set()
        await release.wait()
        return await complete(*args, **kwargs)

    monkeypatch.setattr(_local_actions, "execute_completion", execute_completion)
    return called, release


@pytest.mark.asyncio
async def test_loading_a_session_the_editor_already_has_open_replays_its_history(
    connect: Any,
    tmp_path: Path,
    respx_mock: respx.MockRouter,
    sentry_events: list[dict[str, Any]],
) -> None:
    _answer_hi(respx_mock)
    editor = await connect()
    session_id = await editor.new_session(tmp_path)
    await asyncio.wait_for(await editor.prompt(session_id), timeout=10)
    editor.updates.clear()

    response = await editor.load_session(session_id, tmp_path)

    assert response.get("error") is None
    assert "modes" in response["result"]
    assert editor.replayed_messages() == [
        ("user_message_chunk", "hello"),
        ("agent_message_chunk", "Hi."),
    ]
    assert sentry_events == []


@pytest.mark.asyncio
async def test_loading_a_session_mid_turn_replays_it_and_keeps_the_turn_running(
    connect: Any,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    respx_mock: respx.MockRouter,
    sentry_events: list[dict[str, Any]],
) -> None:
    _answer_hi(respx_mock)
    editor = await connect()
    session_id = await editor.new_session(tmp_path)
    await asyncio.wait_for(await editor.prompt(session_id), timeout=10)
    model_called, release_model = _hold_model_calls(monkeypatch)
    prompt = await editor.prompt(session_id)
    await asyncio.wait_for(model_called.wait(), timeout=10)
    editor.updates.clear()

    response = await editor.load_session(session_id, tmp_path)
    replayed = editor.replayed_messages()
    release_model.set()
    finished = await asyncio.wait_for(prompt, timeout=10)

    assert response.get("error") is None
    assert replayed[:2] == [
        ("user_message_chunk", "hello"),
        ("agent_message_chunk", "Hi."),
    ]
    assert finished["result"]["stopReason"] == "end_turn"
    assert editor.replayed_messages()[-1] == ("agent_message_chunk", "Hi.")
    assert sentry_events == []


@pytest.mark.asyncio
async def test_loading_a_session_another_process_holds_names_its_pid_without_reporting(
    connect: Any, tmp_path: Path, sentry_events: list[dict[str, Any]]
) -> None:
    holder = await connect()
    session_id = await holder.new_session(tmp_path)
    other = await connect()

    response = await other.load_session(session_id, tmp_path)

    assert response["error"]["code"] == -31011
    assert response["error"]["data"]["process_id"] == os.getpid()
    assert response["error"]["message"] == (
        f"This session is open in another Vibe process (pid {os.getpid()}). "
        "Close it there, or end that process, then try again."
    )
    assert sentry_events == []


@pytest.mark.asyncio
@pytest.mark.parametrize("method", ["session/load", "session/resume"])
@pytest.mark.parametrize("close_first", [False, True], ids=["warm", "cold"])
async def test_reopening_session_rejects_mismatched_cwd(
    connect: Any,
    tmp_path: Path,
    respx_mock: respx.MockRouter,
    sentry_events: list[dict[str, Any]],
    method: str,
    close_first: bool,
) -> None:
    _answer_hi(respx_mock)
    workspace_a = tmp_path / "workspace-a"
    workspace_b = tmp_path / "workspace-b"
    workspace_a.mkdir()
    workspace_b.mkdir()
    # Give workspace-b project config so its trust details differ from workspace-a.
    (workspace_b / ".vibe").mkdir()
    (workspace_b / ".vibe" / "config.toml").write_text("", encoding="utf-8")

    editor = await connect()
    session_id = await editor.new_session(workspace_a)
    await asyncio.wait_for(await editor.prompt(session_id), timeout=10)
    if close_first:
        assert (await editor.close_session(session_id)).get("error") is None
    editor.updates.clear()

    rejected = await editor.open_existing(method, session_id, workspace_b)

    assert "result" not in rejected
    assert rejected["error"]["code"] == -32602
    assert editor.replayed_messages() == []
    assert sentry_events == []

    # Warm session stays intact / cold open released its lease; workspace-a succeeds.
    accepted = await editor.open_existing(method, session_id, workspace_a)

    assert accepted.get("error") is None
    assert accepted["result"]["_meta"]["workspace_trust"]["details"] is None
    if method == "session/load":
        assert editor.replayed_messages() == [
            ("user_message_chunk", "hello"),
            ("agent_message_chunk", "Hi."),
        ]
    assert sentry_events == []


@pytest.mark.asyncio
@pytest.mark.parametrize("method", ["session/load", "session/resume"])
async def test_cold_reopen_with_mismatched_cwd_fails_before_resuming(
    connect: Any,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    respx_mock: respx.MockRouter,
    sentry_events: list[dict[str, Any]],
    method: str,
) -> None:
    # A cold resume settles a turn left running: a rejected open must not reach it.
    _answer_hi(respx_mock)
    workspace_a = tmp_path / "workspace-a"
    workspace_b = tmp_path / "workspace-b"
    workspace_a.mkdir()
    workspace_b.mkdir()
    resumes: list[str] = []
    original_start = LocalHarnessHost.start

    async def recording_start(self: LocalHarnessHost, options: Any) -> Any:
        if isinstance(options.session, ResumeSessionIntent):
            resumes.append(options.session.session_id)
        return await original_start(self, options)

    monkeypatch.setattr(LocalHarnessHost, "start", recording_start)
    editor = await connect()
    session_id = await editor.new_session(workspace_a)
    await asyncio.wait_for(await editor.prompt(session_id), timeout=10)
    assert (await editor.close_session(session_id)).get("error") is None

    rejected = await editor.open_existing(method, session_id, workspace_b)

    assert rejected["error"]["code"] == -32602
    assert resumes == []
    assert sentry_events == []


@pytest.mark.asyncio
@pytest.mark.parametrize("method", ["session/load", "session/resume"])
async def test_cold_reopen_falls_back_to_the_open_check_when_the_stored_read_fails(
    connect: Any,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    respx_mock: respx.MockRouter,
    sentry_events: list[dict[str, Any]],
    method: str,
) -> None:
    _answer_hi(respx_mock)
    workspace_a = tmp_path / "workspace-a"
    workspace_b = tmp_path / "workspace-b"
    workspace_a.mkdir()
    workspace_b.mkdir()

    async def closed_read(*_args: Any, **_kwargs: Any) -> Any:
        raise AppServerConnectionClosed

    monkeypatch.setattr(AppServerHost, "read_session", closed_read)
    editor = await connect()
    session_id = await editor.new_session(workspace_a)
    await asyncio.wait_for(await editor.prompt(session_id), timeout=10)
    assert (await editor.close_session(session_id)).get("error") is None

    rejected = await editor.open_existing(method, session_id, workspace_b)
    accepted = await editor.open_existing(method, session_id, workspace_a)

    assert rejected["error"]["code"] == -32602
    assert accepted.get("error") is None
    assert sentry_events == []


@pytest.mark.asyncio
@pytest.mark.parametrize("method", ["session/load", "session/resume"])
async def test_reusing_open_session_accepts_symlinked_equivalent_cwd(
    connect: Any, tmp_path: Path, sentry_events: list[dict[str, Any]], method: str
) -> None:
    workspace_a = tmp_path / "workspace-a"
    workspace_a.mkdir()
    link_to_a = tmp_path / "link-to-a"
    link_to_a.symlink_to(workspace_a, target_is_directory=True)

    editor = await connect()
    session_id = await editor.new_session(workspace_a)

    response = await editor.open_existing(method, session_id, link_to_a)

    assert response.get("error") is None
    assert "modes" in response["result"]
    assert sentry_events == []


@pytest.mark.asyncio
@pytest.mark.parametrize("method", ["session/load", "session/resume"])
async def test_reusing_open_session_rejects_empty_cwd(
    connect: Any,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    sentry_events: list[dict[str, Any]],
    method: str,
) -> None:
    workspace_a = tmp_path / "workspace-a"
    workspace_a.mkdir()
    monkeypatch.chdir(workspace_a)

    editor = await connect()
    session_id = await editor.new_session(workspace_a)

    rejected = await editor.open_existing(method, session_id, "")

    assert "result" not in rejected
    assert rejected["error"]["code"] == -32602
    assert sentry_events == []


def test_acp_session_cwd_tracks_app_server_state_cwd(tmp_path: Path) -> None:
    requested = tmp_path / "requested"
    actual = tmp_path / "actual-worktree"
    moved = tmp_path / "moved-worktree"

    app_server = MagicMock(spec=AppServerSession)
    app_server.state = MagicMock()
    app_server.state.session = MagicMock()
    app_server.state.session.cwd = str(actual)

    session = AcpSession(
        session_id="session-1",
        app_server=app_server,
        cwd=requested.resolve(),
        commands=MagicMock(),
    )
    assert session.cwd == actual.resolve()

    app_server.state.session.cwd = str(moved)
    assert session.cwd == moved.resolve()


def test_paths_match_prefers_samefile_and_exact_string_fallback(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    workspace = (tmp_path / "workspace").resolve()
    workspace.mkdir()

    monkeypatch.setattr(os.path, "samefile", lambda _a, _b: False)
    assert not _paths_match(workspace, workspace)

    def raise_not_found(_a: object, _b: object) -> bool:
        raise FileNotFoundError

    monkeypatch.setattr(os.path, "samefile", raise_not_found)
    upper = cast(Path, PureWindowsPath(r"C:\repo\Foo"))
    lower = cast(Path, PureWindowsPath(r"C:\repo\foo"))
    assert upper == lower
    assert _paths_match(upper, upper)
    assert not _paths_match(lower, upper)


@pytest.mark.asyncio
@pytest.mark.parametrize("method", ["session/load", "session/resume"])
async def test_cold_acp_reopen_settles_a_turn_left_in_progress_by_a_crashed_process(
    connect: Any,
    config_dir: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    respx_mock: respx.MockRouter,
    sentry_events: list[dict[str, Any]],
    method: str,
) -> None:
    """A session whose previous process died mid-turn must settle the left turn
    on cold ACP load/resume so subsequent prompts succeed immediately instead
    of resurrecting the dead turn or failing with a turn conflict.
    """
    _answer_hi(respx_mock)
    stores = _pausable_stores(monkeypatch)
    _persist_sessions(config_dir, tmp_path)

    first = await connect()
    session_id = await first.new_session(tmp_path)
    await asyncio.wait_for(await first.prompt(session_id), timeout=10)

    original_complete = _local_actions.execute_completion
    model_called, release_model = _hold_model_calls(monkeypatch)
    in_flight = await first.prompt(session_id)
    await asyncio.wait_for(model_called.wait(), timeout=10)

    # Snapshot the persisted session store mid-turn without its active lease,
    # matching the on-disk state left behind by a hard-killed process.
    with stores:
        shutil.copytree(tmp_path / "logs", tmp_path / "dead")
    release_model.set()
    await asyncio.wait_for(in_flight, timeout=10)

    # Point a fresh ACP agent at the crashed snapshot and count every model call:
    # if cold load/resume failed to interrupt the left turn, the resurrected
    # turn would invoke the model before the client's follow-up prompt.
    _persist_sessions(config_dir, tmp_path, "dead")
    _answer_hi(respx_mock)
    completion_calls = 0

    async def counting_completion(*args: Any, **kwargs: Any) -> Any:
        nonlocal completion_calls
        completion_calls += 1
        return await original_complete(*args, **kwargs)

    monkeypatch.setattr(_local_actions, "execute_completion", counting_completion)
    second = await connect()
    reopen = (
        await second.load_session(session_id, tmp_path)
        if method == "session/load"
        else await second.resume_session(session_id, tmp_path)
    )
    assert reopen.get("error") is None

    follow_up = await asyncio.wait_for(await second.prompt(session_id), timeout=10)
    assert follow_up.get("error") is None
    assert follow_up["result"]["stopReason"] == "end_turn"
    assert completion_calls == 1
    assert sentry_events == []
