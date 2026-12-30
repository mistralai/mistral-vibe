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
from vibe.acp.exceptions import TURN_ALREADY_RUNNING
from vibe.app_server.local import LocalHarnessHost, LocalHarnessOptions
from vibe.app_server.session import AppServerSession

_local_actions = pytest.importorskip("mistralai_vibe_local_harness.vibe._local_actions")


class _Peer:
    def __init__(
        self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter
    ) -> None:
        self._reader = reader
        self._writer = writer
        self._next_id = 0
        self._responses: dict[int, asyncio.Future[Any]] = {}
        self._reading = asyncio.create_task(self._read())

    async def _read(self) -> None:
        while line := await self._reader.readline():
            message = json.loads(line)
            if "method" in message:
                continue
            if future := self._responses.get(message.get("id")):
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

    async def prompt(self, session_id: str) -> asyncio.Future[Any]:
        return await self.request(
            "session/prompt",
            {"sessionId": session_id, "prompt": [{"type": "text", "text": "hello"}]},
        )

    def close(self) -> None:
        self._reading.cancel()
        self._writer.close()


class _ClosingGate:
    def __init__(self) -> None:
        self.closing = asyncio.Event()
        self.release = asyncio.Event()
        self.closed = asyncio.Event()
        self.session: AppServerSession | None = None

    async def start(
        self, host: LocalHarnessHost, options: LocalHarnessOptions
    ) -> AppServerSession:
        session = await host.start(options)
        close = session.close

        async def gated_close() -> None:
            self.closing.set()
            await self.release.wait()
            await close()
            self.closed.set()

        session.close = gated_close
        self.session = session
        return session


@pytest_asyncio.fixture
async def harness_host() -> AsyncIterator[LocalHarnessHost]:
    host = LocalHarnessHost()
    yield host
    await host.close()


@pytest.fixture
def gate() -> _ClosingGate:
    gate = _ClosingGate()
    gate.release.set()
    return gate


@pytest_asyncio.fixture
async def peer(
    harness_host: LocalHarnessHost, gate: _ClosingGate
) -> AsyncIterator[_Peer]:
    agent = VibeAcpAgent(
        session_starter=lambda options: gate.start(harness_host, options)
    )
    peer_socket, agent_socket = socket.socketpair()
    peer = _Peer(*await asyncio.open_connection(sock=peer_socket))
    agent_reader, agent_writer = await asyncio.open_connection(sock=agent_socket)
    connection = AgentSideConnection(
        lambda _client: agent, agent_writer, agent_reader, use_unstable_protocol=True
    )
    yield peer
    gate.release.set()
    await connection.close()
    peer.close()
    await agent.close()


async def _new_session(peer: _Peer, cwd: Path) -> str:
    response = await peer.call("session/new", {"cwd": str(cwd), "mcpServers": []})
    return response["result"]["sessionId"]


def _hold_model_calls(monkeypatch: pytest.MonkeyPatch) -> asyncio.Event:
    called = asyncio.Event()

    async def execute_completion(*_args: Any, **_kwargs: Any) -> Any:
        called.set()
        await asyncio.Event().wait()

    monkeypatch.setattr(_local_actions, "execute_completion", execute_completion)
    return called


@pytest.mark.asyncio
async def test_closing_a_session_cancels_its_running_prompt_without_reporting(
    peer: _Peer,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    sentry_events: list[dict[str, Any]],
) -> None:
    model_called = _hold_model_calls(monkeypatch)
    session_id = await _new_session(peer, tmp_path)
    prompt = await peer.prompt(session_id)
    await asyncio.wait_for(model_called.wait(), timeout=10)

    closed = await peer.call("session/close", {"sessionId": session_id})
    response = await asyncio.wait_for(prompt, timeout=10)

    assert "error" not in closed
    assert response.get("error") is None
    assert response["result"]["stopReason"] == "cancelled"
    assert sentry_events == []


@pytest.mark.asyncio
async def test_a_prompt_racing_the_close_answers_session_not_found_without_reporting(
    peer: _Peer, gate: _ClosingGate, tmp_path: Path, sentry_events: list[dict[str, Any]]
) -> None:
    session_id = await _new_session(peer, tmp_path)
    gate.release.clear()
    close = await peer.request("session/close", {"sessionId": session_id})
    await asyncio.wait_for(gate.closing.wait(), timeout=10)

    response = await asyncio.wait_for(await peer.prompt(session_id), timeout=10)
    gate.release.set()

    assert "error" not in await asyncio.wait_for(close, timeout=10)
    assert response["error"]["code"] == -32002
    assert response["error"]["data"] == {"sessionId": session_id}
    assert sentry_events == []


@pytest.mark.asyncio
async def test_closing_a_session_whose_interrupt_never_answers_still_closes_it(
    peer: _Peer,
    gate: _ClosingGate,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    sentry_events: list[dict[str, Any]],
) -> None:
    monkeypatch.setattr("vibe.acp.agent._INTERRUPT_ON_CANCEL_TIMEOUT_SECONDS", 0.1)
    model_called = _hold_model_calls(monkeypatch)
    session_id = await _new_session(peer, tmp_path)

    async def interrupt_never_answers() -> None:
        await asyncio.Event().wait()

    monkeypatch.setattr(gate.session, "interrupt", interrupt_never_answers)
    await peer.prompt(session_id)
    await asyncio.wait_for(model_called.wait(), timeout=10)

    closed = await asyncio.wait_for(
        await peer.request("session/close", {"sessionId": session_id}), timeout=5
    )

    assert "error" not in closed
    assert gate.closed.is_set()
    assert sentry_events == []


@pytest.mark.asyncio
async def test_a_close_landing_after_the_turn_ended_answers_end_turn(
    peer: _Peer,
    gate: _ClosingGate,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    respx_mock: respx.MockRouter,
    sentry_events: list[dict[str, Any]],
) -> None:
    respx_mock.post(f"{MISTRAL_BASE_URL}{CHAT_COMPLETIONS_PATH}").mock(
        return_value=httpx.Response(
            200,
            content=mistral_sse_payload("Hi.", None, finish_reason="stop"),
            headers={"Content-Type": "text/event-stream"},
        )
    )
    session_id = await _new_session(peer, tmp_path)
    assert gate.session is not None
    feedback = gate.session.resources.feedback
    should_show = feedback.should_show
    turn_ended = asyncio.Event()

    async def should_show_once_closed(*, pending_user_messages: int = 0) -> bool:
        turn_ended.set()
        await gate.closed.wait()
        return await should_show(pending_user_messages=pending_user_messages)

    monkeypatch.setattr(feedback, "should_show", should_show_once_closed)
    prompt = await peer.prompt(session_id)
    await asyncio.wait_for(turn_ended.wait(), timeout=10)

    closed = await peer.call("session/close", {"sessionId": session_id})
    response = await asyncio.wait_for(prompt, timeout=10)

    assert "error" not in closed
    assert response.get("error") is None
    assert response["result"]["stopReason"] == "end_turn"
    assert sentry_events == []


@pytest.mark.asyncio
async def test_a_prompt_on_an_open_session_ends_its_turn(
    peer: _Peer, tmp_path: Path, respx_mock: respx.MockRouter
) -> None:
    respx_mock.post(f"{MISTRAL_BASE_URL}{CHAT_COMPLETIONS_PATH}").mock(
        return_value=httpx.Response(
            200,
            content=mistral_sse_payload("Hi.", None, finish_reason="stop"),
            headers={"Content-Type": "text/event-stream"},
        )
    )
    session_id = await _new_session(peer, tmp_path)

    response = await asyncio.wait_for(await peer.prompt(session_id), timeout=10)

    assert response["result"]["stopReason"] == "end_turn"


@pytest.mark.asyncio
async def test_a_prompt_sent_while_a_turn_runs_is_refused_without_reporting(
    peer: _Peer,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    sentry_events: list[dict[str, Any]],
) -> None:
    model_called = _hold_model_calls(monkeypatch)
    session_id = await _new_session(peer, tmp_path)
    await peer.prompt(session_id)
    await asyncio.wait_for(model_called.wait(), timeout=10)

    response = await asyncio.wait_for(await peer.prompt(session_id), timeout=10)

    assert response["error"]["code"] == TURN_ALREADY_RUNNING
    assert "already running" in response["error"]["message"]
    assert sentry_events == []
