from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
import json
from pathlib import Path
import socket
from typing import Any

from acp.agent.connection import AgentSideConnection
import httpx
import pytest
import pytest_asyncio
import respx

from tests.constants import CHAT_COMPLETIONS_PATH, MISTRAL_BASE_URL
from tests.stubs.mistral_responses import mistral_sse_payload
from vibe.acp.agent import VibeAcpAgent
from vibe.app_server.local import LocalHarnessHost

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

    async def load_session(self, session_id: str, cwd: Path) -> Any:
        return await self.call(
            "session/load", {"sessionId": session_id, "cwd": str(cwd), "mcpServers": []}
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
async def test_loading_a_session_another_window_holds_says_so_without_reporting(
    connect: Any, tmp_path: Path, sentry_events: list[dict[str, Any]]
) -> None:
    holder = await connect()
    session_id = await holder.new_session(tmp_path)
    other_window = await connect()

    response = await other_window.load_session(session_id, tmp_path)

    assert response["error"]["code"] == -31011
    assert response["error"]["message"] == (
        "This session is open in another Vibe window. Close it there, then try again."
    )
    assert sentry_events == []
