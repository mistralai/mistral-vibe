from __future__ import annotations

import asyncio
from collections.abc import AsyncGenerator, AsyncIterator, Awaitable, Callable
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
from vibe.acp.session import AcpSession
from vibe.app_server.events import AppServerEvent
from vibe.app_server.local import LocalHarnessHost, LocalHarnessOptions
from vibe.app_server.models import PublicTurnStatus
from vibe.app_server.protocol import (
    AppServerResponseError,
    LoopsRunParams,
    ProtocolError,
    ProtocolErrorCode,
)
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
        self.updates: list[dict[str, Any]] = []
        self._reading = asyncio.create_task(self._read())

    async def _read(self) -> None:
        while line := await self._reader.readline():
            message = json.loads(line)
            if message.get("method") == "session/update":
                self.updates.append(message["params"]["update"])
            if "method" in message:
                continue
            if future := self._responses.get(message.get("id")):
                future.set_result(message)

    async def _send(self, message: dict[str, Any]) -> None:
        self._writer.write(json.dumps({"jsonrpc": "2.0", **message}).encode() + b"\n")
        await self._writer.drain()

    async def request(self, method: str, params: dict[str, Any]) -> asyncio.Future[Any]:
        self._next_id += 1
        response = asyncio.get_running_loop().create_future()
        self._responses[self._next_id] = response
        await self._send({"id": self._next_id, "method": method, "params": params})
        return response

    async def notify(self, method: str, params: dict[str, Any]) -> None:
        await self._send({"method": method, "params": params})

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


class _Sessions:
    def __init__(self) -> None:
        self.session: AppServerSession | None = None

    async def start(
        self, host: LocalHarnessHost, options: LocalHarnessOptions
    ) -> AppServerSession:
        self.session = await host.start(options)
        return self.session

    @property
    def current(self) -> AppServerSession:
        assert self.session is not None
        return self.session


class _HeldModel:
    def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
        self.called = asyncio.Event()
        self.release = asyncio.Event()
        self.fail_first_call = False
        execute_completion = _local_actions.execute_completion

        async def hold_first_call(*args: Any, **kwargs: Any) -> Any:
            if not self.called.is_set():
                self.called.set()
                await self.release.wait()
                if self.fail_first_call:
                    raise RuntimeError("model failed")
            return await execute_completion(*args, **kwargs)

        monkeypatch.setattr(_local_actions, "execute_completion", hold_first_call)


@pytest_asyncio.fixture
async def harness_host() -> AsyncIterator[LocalHarnessHost]:
    host = LocalHarnessHost()
    yield host
    await host.close()


@pytest.fixture
def sessions() -> _Sessions:
    return _Sessions()


@pytest.fixture
def model(monkeypatch: pytest.MonkeyPatch, respx_mock: respx.MockRouter) -> _HeldModel:
    respx_mock.post(f"{MISTRAL_BASE_URL}{CHAT_COMPLETIONS_PATH}").mock(
        side_effect=lambda _request: httpx.Response(
            200,
            content=mistral_sse_payload("Hi.", None, finish_reason="stop"),
            headers={"Content-Type": "text/event-stream"},
        )
    )
    return _HeldModel(monkeypatch)


@pytest_asyncio.fixture
async def peer(
    harness_host: LocalHarnessHost, sessions: _Sessions, model: _HeldModel
) -> AsyncIterator[_Peer]:
    agent = VibeAcpAgent(
        session_starter=lambda options: sessions.start(harness_host, options)
    )
    peer_socket, agent_socket = socket.socketpair()
    peer = _Peer(*await asyncio.open_connection(sock=peer_socket))
    agent_reader, agent_writer = await asyncio.open_connection(sock=agent_socket)
    connection = AgentSideConnection(
        lambda _client: agent, agent_writer, agent_reader, use_unstable_protocol=True
    )
    yield peer
    model.release.set()
    await connection.close()
    peer.close()
    await agent.close()


async def _new_session(peer: _Peer, cwd: Path) -> str:
    response = await peer.call("session/new", {"cwd": str(cwd), "mcpServers": []})
    return response["result"]["sessionId"]


async def _start_loop_turn(sessions: _Sessions, model: _HeldModel) -> None:
    app_server = sessions.current
    loop = await app_server.resources.loops.create("10m", "loop prompt")
    client = await app_server._ensure_attached()
    await client.request(
        "loops/run", LoopsRunParams(session_id=app_server.session_id, loop_id=loop.id)
    )
    await asyncio.wait_for(model.called.wait(), timeout=10)


def _signal_when_prompt_prepared(
    sessions: _Sessions, monkeypatch: pytest.MonkeyPatch
) -> asyncio.Event:
    prepared = asyncio.Event()
    workspace = sessions.current.resources.workspace
    prepare_prompt = workspace.prepare_prompt

    async def prepare_and_signal(*args: Any, **kwargs: Any) -> Any:
        result = await prepare_prompt(*args, **kwargs)
        prepared.set()
        return result

    monkeypatch.setattr(workspace, "prepare_prompt", prepare_and_signal)
    return prepared


@pytest.mark.asyncio
async def test_a_prompt_sent_during_a_loop_turn_runs_once_that_turn_ends(
    peer: _Peer,
    sessions: _Sessions,
    model: _HeldModel,
    tmp_path: Path,
    sentry_events: list[dict[str, Any]],
) -> None:
    session_id = await _new_session(peer, tmp_path)
    await _start_loop_turn(sessions, model)

    prompt = await peer.prompt(session_id)
    model.release.set()
    response = await asyncio.wait_for(prompt, timeout=10)

    assert response.get("error") is None
    assert response["result"]["stopReason"] == "end_turn"
    assert response["result"]["usage"]["outputTokens"] == 50
    assert sentry_events == []


@pytest.mark.asyncio
async def test_a_prompt_the_server_refuses_as_busy_runs_once_the_turn_ends(
    peer: _Peer,
    sessions: _Sessions,
    model: _HeldModel,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    sentry_events: list[dict[str, Any]],
) -> None:
    session_id = await _new_session(peer, tmp_path)
    refused = _refuse_first_turn_start(
        sessions.current, monkeypatch, lambda: _start_loop_turn(sessions, model)
    )

    prompt = await peer.prompt(session_id)
    await asyncio.wait_for(model.called.wait(), timeout=10)
    model.release.set()
    response = await asyncio.wait_for(prompt, timeout=10)

    assert refused
    assert response.get("error") is None
    assert response["result"]["stopReason"] == "end_turn"
    assert sentry_events == []


def _refuse_first_turn_start(
    app_server: AppServerSession,
    monkeypatch: pytest.MonkeyPatch,
    before_refusing: Callable[[], Awaitable[None]],
) -> list[bool]:
    act = app_server.act
    refused: list[bool] = []

    async def refuse() -> AsyncGenerator[AppServerEvent]:
        await before_refusing()
        raise AppServerResponseError(
            ProtocolError(
                code=ProtocolErrorCode.CONFLICT,
                message="A turn is already running",
                data={"harnessCode": "turn_conflict"},
            )
        )
        yield

    def act_refused_once(*args: Any, **kwargs: Any) -> AsyncGenerator[AppServerEvent]:
        if refused:
            return act(*args, **kwargs)
        refused.append(True)
        return refuse()

    monkeypatch.setattr(app_server, "act", act_refused_once)
    return refused


@pytest.mark.asyncio
async def test_a_turn_conflict_with_no_turn_running_retries_instead_of_hanging(
    peer: _Peer,
    sessions: _Sessions,
    model: _HeldModel,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    sentry_events: list[dict[str, Any]],
) -> None:
    model.release.set()
    session_id = await _new_session(peer, tmp_path)

    async def nothing() -> None:
        return None

    # The server has not released this client's last turn yet.
    refused = _refuse_first_turn_start(sessions.current, monkeypatch, nothing)

    response = await asyncio.wait_for(await peer.prompt(session_id), timeout=5)

    assert refused
    assert response.get("error") is None
    assert response["result"]["stopReason"] == "end_turn"
    assert sentry_events == []


@pytest.mark.asyncio
async def test_a_prompt_sent_during_a_loop_turn_runs_once_that_turn_fails(
    peer: _Peer,
    sessions: _Sessions,
    model: _HeldModel,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    sentry_events: list[dict[str, Any]],
) -> None:
    model.fail_first_call = True
    session_id = await _new_session(peer, tmp_path)
    prepared = _signal_when_prompt_prepared(sessions, monkeypatch)
    await _start_loop_turn(sessions, model)
    prompt = await peer.prompt(session_id)
    await asyncio.wait_for(prepared.wait(), timeout=10)

    model.release.set()
    response = await asyncio.wait_for(prompt, timeout=10)

    assert response.get("error") is None
    assert response["result"]["stopReason"] == "end_turn"
    assert (sessions.current.state.turns or [])[0].status is PublicTurnStatus.FAILED
    assert sentry_events == []


@pytest.mark.asyncio
async def test_a_prompt_sent_during_a_loop_turn_runs_once_that_turn_is_interrupted(
    peer: _Peer,
    sessions: _Sessions,
    model: _HeldModel,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    sentry_events: list[dict[str, Any]],
) -> None:
    session_id = await _new_session(peer, tmp_path)
    prepared = _signal_when_prompt_prepared(sessions, monkeypatch)
    await _start_loop_turn(sessions, model)
    prompt = await peer.prompt(session_id)
    await asyncio.wait_for(prepared.wait(), timeout=10)
    async with asyncio.timeout(10):
        while sessions.current.active_turn_id is None:
            await asyncio.sleep(0)

    await sessions.current.interrupt()
    model.release.set()
    response = await asyncio.wait_for(prompt, timeout=10)

    assert response.get("error") is None
    assert response["result"]["stopReason"] == "end_turn"
    assert (sessions.current.state.turns or [])[
        0
    ].status is PublicTurnStatus.INTERRUPTED
    assert sentry_events == []


@pytest.mark.asyncio
async def test_cancelling_a_prompt_waiting_for_a_loop_turn_answers_cancelled(
    peer: _Peer,
    sessions: _Sessions,
    model: _HeldModel,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    sentry_events: list[dict[str, Any]],
) -> None:
    session_id = await _new_session(peer, tmp_path)
    prepared = _signal_when_prompt_prepared(sessions, monkeypatch)
    await _start_loop_turn(sessions, model)
    prompt = await peer.prompt(session_id)
    await asyncio.wait_for(prepared.wait(), timeout=10)

    await peer.notify("session/cancel", {"sessionId": session_id})
    response = await asyncio.wait_for(prompt, timeout=10)

    assert response.get("error") is None
    assert response["result"]["stopReason"] == "cancelled"
    assert response["result"]["usage"]["totalTokens"] == 0
    # The client sees the loop turn's updates while its prompt waits, so cancel stops it too.
    async with asyncio.timeout(10):
        while sessions.current.turn_active:
            await asyncio.sleep(0)
    assert (sessions.current.state.turns or [])[
        0
    ].status is PublicTurnStatus.INTERRUPTED
    assert sentry_events == []


@pytest.mark.asyncio
async def test_a_second_prompt_while_one_waits_is_refused_without_reporting(
    peer: _Peer,
    sessions: _Sessions,
    model: _HeldModel,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    sentry_events: list[dict[str, Any]],
) -> None:
    session_id = await _new_session(peer, tmp_path)
    prepared = _signal_when_prompt_prepared(sessions, monkeypatch)
    await _start_loop_turn(sessions, model)
    first = await peer.prompt(session_id)
    await asyncio.wait_for(prepared.wait(), timeout=10)

    second = await asyncio.wait_for(await peer.prompt(session_id), timeout=10)
    model.release.set()
    response = await asyncio.wait_for(first, timeout=10)

    assert second["error"]["code"] == TURN_ALREADY_RUNNING
    assert response["result"]["stopReason"] == "end_turn"
    assert sentry_events == []


def _turn_conflict() -> AppServerResponseError:
    return AppServerResponseError(
        ProtocolError(
            code=ProtocolErrorCode.CONFLICT,
            message="A turn is already running",
            data={"harnessCode": "turn_conflict"},
        )
    )


@pytest.mark.asyncio
async def test_a_turn_conflict_that_never_clears_is_refused_without_reporting(
    peer: _Peer,
    sessions: _Sessions,
    model: _HeldModel,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    sentry_events: list[dict[str, Any]],
) -> None:
    model.release.set()
    session_id = await _new_session(peer, tmp_path)

    async def always_refuse(
        *_args: Any, **_kwargs: Any
    ) -> AsyncGenerator[AppServerEvent]:
        raise _turn_conflict()
        yield

    monkeypatch.setattr(sessions.current, "act", always_refuse)

    response = await asyncio.wait_for(await peer.prompt(session_id), timeout=5)

    assert response["error"]["code"] == TURN_ALREADY_RUNNING
    assert sentry_events == []


@pytest.mark.asyncio
async def test_a_loop_turn_that_wins_the_turn_start_race_streams_in_order(
    peer: _Peer,
    sessions: _Sessions,
    model: _HeldModel,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    sentry_events: list[dict[str, Any]],
) -> None:
    session_id = await _new_session(peer, tmp_path)
    app_server = sessions.current
    client = await app_server._ensure_attached()
    request = client.request
    refused: list[bool] = []

    async def lose_first_turn_start(method: str, *args: Any, **kwargs: Any) -> Any:
        if method != "turn/start" or refused:
            return await request(method, *args, **kwargs)
        refused.append(True)
        await _start_loop_turn(sessions, model)
        async with asyncio.timeout(10):
            while app_server.active_turn_id is None:
                await asyncio.sleep(0)
        raise _turn_conflict()

    monkeypatch.setattr(client, "request", lose_first_turn_start)

    prompt = await peer.prompt(session_id)
    async with asyncio.timeout(10):
        while not refused:
            await asyncio.sleep(0)
    model.release.set()
    response = await asyncio.wait_for(prompt, timeout=10)

    messages = [
        (update["sessionUpdate"], update["content"]["text"])
        for update in peer.updates
        if update["sessionUpdate"] in {"user_message_chunk", "agent_message_chunk"}
    ]
    assert messages == [
        ("user_message_chunk", "loop prompt"),
        ("agent_message_chunk", "Hi."),
        ("agent_message_chunk", "Hi."),
    ]
    assert response.get("error") is None
    assert response["result"]["stopReason"] == "end_turn"
    assert sentry_events == []


@pytest.mark.asyncio
async def test_a_cancel_sent_while_the_prompt_is_prepared_cancels_it(
    peer: _Peer,
    sessions: _Sessions,
    model: _HeldModel,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    sentry_events: list[dict[str, Any]],
) -> None:
    model.release.set()
    session_id = await _new_session(peer, tmp_path)
    preparing = asyncio.Event()
    cancelled = asyncio.Event()
    cancel_prompt = AcpSession.cancel_prompt

    async def cancel_and_signal(self: AcpSession) -> None:
        await cancel_prompt(self)
        cancelled.set()

    monkeypatch.setattr(AcpSession, "cancel_prompt", cancel_and_signal)
    workspace = sessions.current.resources.workspace
    prepare_prompt = workspace.prepare_prompt

    async def prepare_after_cancel(*args: Any, **kwargs: Any) -> Any:
        preparing.set()
        await cancelled.wait()
        return await prepare_prompt(*args, **kwargs)

    monkeypatch.setattr(workspace, "prepare_prompt", prepare_after_cancel)
    prompt = await peer.prompt(session_id)
    await asyncio.wait_for(preparing.wait(), timeout=10)

    await peer.notify("session/cancel", {"sessionId": session_id})
    response = await asyncio.wait_for(prompt, timeout=10)

    assert response["result"]["stopReason"] == "cancelled"
    assert not sessions.current.state.turns
    assert sentry_events == []


@pytest.mark.asyncio
async def test_a_prompt_runs_when_a_loop_turn_ends_without_waking_it(
    peer: _Peer,
    sessions: _Sessions,
    model: _HeldModel,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    sentry_events: list[dict[str, Any]],
) -> None:
    session_id = await _new_session(peer, tmp_path)
    prepared = _signal_when_prompt_prepared(sessions, monkeypatch)
    await _start_loop_turn(sessions, model)
    prompt = await peer.prompt(session_id)
    await asyncio.wait_for(prepared.wait(), timeout=10)

    monkeypatch.setattr(AcpSession, "unsolicited_event_arrived", lambda _self: None)
    model.release.set()
    response = await asyncio.wait_for(prompt, timeout=5)

    assert response["result"]["stopReason"] == "end_turn"
    assert sentry_events == []


@pytest.mark.asyncio
async def test_a_prompt_waits_for_the_loop_turn_to_settle_before_it_starts(
    peer: _Peer,
    sessions: _Sessions,
    model: _HeldModel,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    sentry_events: list[dict[str, Any]],
) -> None:
    session_id = await _new_session(peer, tmp_path)
    prepared = _signal_when_prompt_prepared(sessions, monkeypatch)
    await _start_loop_turn(sessions, model)
    prompt = await peer.prompt(session_id)
    await asyncio.wait_for(prepared.wait(), timeout=10)
    runtime = sessions.current.resources.runtime
    refresh = runtime.refresh
    slowed: list[bool] = []
    settled: list[bool] = []

    async def slow_first_refresh(*args: Any, **kwargs: Any) -> Any:
        if slowed:
            return await refresh(*args, **kwargs)
        slowed.append(True)
        # Longer than the wait's recheck, so it sees the turn ended meanwhile.
        await asyncio.sleep(1.5)
        result = await refresh(*args, **kwargs)
        settled.append(True)
        return result

    monkeypatch.setattr(runtime, "refresh", slow_first_refresh)
    model.release.set()
    response = await asyncio.wait_for(prompt, timeout=10)

    assert settled
    assert response["result"]["stopReason"] == "end_turn"
    assert response["result"]["usage"]["outputTokens"] == 50
    assert sentry_events == []


def _end_event_stream(monkeypatch: pytest.MonkeyPatch) -> None:
    async def no_events(_self: AppServerSession) -> AsyncGenerator[AppServerEvent]:
        return
        yield

    monkeypatch.setattr(AppServerSession, "events", no_events)


@pytest.mark.asyncio
async def test_a_prompt_waits_for_a_loop_turn_after_the_event_stream_ended(
    peer: _Peer,
    sessions: _Sessions,
    model: _HeldModel,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    sentry_events: list[dict[str, Any]],
) -> None:
    _end_event_stream(monkeypatch)
    session_id = await _new_session(peer, tmp_path)
    prepared = _signal_when_prompt_prepared(sessions, monkeypatch)
    await _start_loop_turn(sessions, model)
    prompt = await peer.prompt(session_id)
    await asyncio.wait_for(prepared.wait(), timeout=10)

    model.release.set()
    response = await asyncio.wait_for(prompt, timeout=10)

    assert response.get("error") is None
    assert response["result"]["stopReason"] == "end_turn"
    assert sentry_events == []


@pytest.mark.asyncio
async def test_a_turn_still_running_after_the_event_stream_ended_refuses_the_prompt(
    peer: _Peer,
    sessions: _Sessions,
    model: _HeldModel,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    sentry_events: list[dict[str, Any]],
) -> None:
    _end_event_stream(monkeypatch)
    monkeypatch.setattr("vibe.acp.session._ENDED_EVENTS_TURN_WAIT_SECONDS", 0.0)
    session_id = await _new_session(peer, tmp_path)
    await _start_loop_turn(sessions, model)

    response = await asyncio.wait_for(await peer.prompt(session_id), timeout=10)

    assert response["error"]["code"] == TURN_ALREADY_RUNNING
    assert sessions.current.turn_active
    assert sentry_events == []


@pytest.mark.asyncio
async def test_a_prompt_sent_while_the_session_compacts_runs_once_compaction_ends(
    peer: _Peer, model: _HeldModel, tmp_path: Path, sentry_events: list[dict[str, Any]]
) -> None:
    model.release.set()
    session_id = await _new_session(peer, tmp_path)
    assert (await asyncio.wait_for(await peer.prompt(session_id), timeout=10))[
        "result"
    ]["stopReason"] == "end_turn"
    # Hold the compaction's model call.
    model.called.clear()
    model.release.clear()
    compact = await peer.request(
        "session/prompt",
        {"sessionId": session_id, "prompt": [{"type": "text", "text": "/compact"}]},
    )
    await asyncio.wait_for(model.called.wait(), timeout=10)

    prompt = await peer.prompt(session_id)
    # Time for the prompt's turn/start to be refused by the compaction.
    await asyncio.sleep(0.5)
    model.release.set()
    compacted = await asyncio.wait_for(compact, timeout=10)
    response = await asyncio.wait_for(prompt, timeout=10)

    assert compacted.get("error") is None
    assert response.get("error") is None
    assert response["result"]["stopReason"] == "end_turn"
    assert sentry_events == []
