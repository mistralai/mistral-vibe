"""Background sessions on the shared app server (VIBE-6433, VIBE-6434): each
connection's keep-running switch (``session/clientLoss/update``), read when
the connection ends without ``session/stop``, and the stop of a background
turn that waits for the user. Taking a background session back with
``session/resume`` (VIBE-6435), and the ``server/closing`` a drain sends each
client (VIBE-7268).

The clients connect to a real listener over its socket, as the CLI does, and
go away either by closing their connection (a quit) or by resetting it (a
crash, ``kill -9``).
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Iterator
from contextlib import asynccontextmanager
import fcntl
import functools
import json
import os
from pathlib import Path
import socket
import struct
import time
import tomllib
from types import SimpleNamespace
from typing import Any, Literal, cast
from uuid import uuid4

import httpx
import pytest
import respx
import tomli_w

from mistralai_vibe_local_harness.protocol import (
    RustCompletionResult,
    RustCompletionResultToolCallPart,
    RustCompletionSucceededEvent,
    RustTextContentBlock,
    RustTokenUsage,
)
from mistralai_vibe_local_harness.vibe import _recovery_attempts as attempts
from mistralai_vibe_local_harness.vibe._storage import UnifiedSessionStore
from tests.app_server._shared_servers import (
    IN_PROCESS_BUILD,
    hello_line,
    listening_setup,
    short_vibe_home,
)
from tests.constants import (
    CHAT_COMPLETIONS_PATH,
    CONNECTORS_BOOTSTRAP_PATH,
    MISTRAL_BASE_URL,
)
from tests.stubs.mistral_responses import mistral_sse_payload
from tests.stubs.subagent_programs import spawn_only
from vibe.app_server import _open_sessions, _parked_sessions
from vibe.app_server._channel_host import ChannelHost
from vibe.app_server._dispatch import DispatchResult
from vibe.app_server._parked_sessions import ParkedChannel
from vibe.app_server._process_services import ProcessServices
from vibe.app_server._released_session_gc import runs_a_turn
from vibe.app_server._runtime_host_port import TARGET_JOURNAL
from vibe.app_server._session_backend_port import (
    SessionBackend,
    SessionBackendResult,
    TurnFacts,
)
from vibe.app_server._shared_server import SharedServerSetup
from vibe.app_server._shared_serving import SharedListenerServer
from vibe.app_server._shared_sessions import read_open_sessions
from vibe.app_server._socket_transport import MAX_LINE_BYTES, SocketJsonRpcTransport
from vibe.app_server._target_recovery import TargetRecoveryTracker
from vibe.app_server.client import AppServerClient, AppServerConnectionClosed
from vibe.app_server.protocol import (
    AppServerResponseError,
    Notification,
    ProtocolErrorCode,
    ServerRequest,
)
from vibe.app_server.server import AppServer
from vibe.app_server.transport import memory_transport_pair
from vibe.core.config import VibeConfigSchema
from vibe.core.config.managed_config_cache import (
    managed_config_cache_key,
    store_cached_managed_config,
)

# A real listener per test, whose park watcher polls every 0.5 s: more than
# the default budget on a loaded runner.
pytestmark = pytest.mark.timeout(30)

_local_actions = pytest.importorskip("mistralai_vibe_local_harness.vibe._local_actions")

_WAIT_S = 10

_QUESTION_CALL = {
    "id": "question-1",
    "index": 0,
    "function": {
        "name": "ask_user_question",
        "arguments": (
            '{"questions":[{"question":"Ship it?",'
            '"options":[{"label":"Yes"},{"label":"No"}]}]}'
        ),
    },
}

_BASH_CALL = {
    "id": "bash-1",
    "index": 0,
    "function": {
        "name": "bash",
        "arguments": '{"command":"touch made-in-the-background"}',
    },
}

type GoneHow = Literal["quit", "crash"]


class _Gated(httpx.AsyncByteStream):
    """A model answer that only comes once ``opened`` is set: its turn runs
    until then.
    """

    def __init__(self, opened: asyncio.Event, payload: bytes) -> None:
        self._opened = opened
        self._payload = payload

    async def __aiter__(self) -> AsyncIterator[bytes]:
        await self._opened.wait()
        yield self._payload


def _sse(
    content: str,
    tool_calls: list[dict[str, Any]] | None = None,
    *,
    after: asyncio.Event | None = None,
) -> httpx.Response:
    payload = mistral_sse_payload(content, tool_calls)
    stream: httpx.AsyncByteStream | httpx.ByteStream = (
        httpx.ByteStream(payload) if after is None else _Gated(after, payload)
    )
    return httpx.Response(
        200, stream=stream, headers={"Content-Type": "text/event-stream"}
    )


@pytest.fixture
def persistent_sessions(config_dir: Path, tmp_path: Path) -> None:
    config_file = config_dir / "config.toml"
    config = tomllib.loads(config_file.read_text(encoding="utf-8"))
    config["session_logging"] = {
        "enabled": True,
        "save_dir": str(tmp_path / "sessions"),
    }
    config_file.write_text(tomli_w.dumps(config), encoding="utf-8")


@pytest.fixture
def model(respx_mock: respx.MockRouter) -> respx.Route:
    respx_mock.get(f"{MISTRAL_BASE_URL}{CONNECTORS_BOOTSTRAP_PATH}").mock(
        return_value=httpx.Response(200, json={"connectors": []})
    )
    respx_mock.get(f"{MISTRAL_BASE_URL}/v1/users/me").mock(
        return_value=httpx.Response(401)
    )
    respx_mock.get("https://console.mistral.ai/api/vibe/whoami").mock(
        return_value=httpx.Response(401)
    )
    return respx_mock.post(f"{MISTRAL_BASE_URL}{CHAT_COMPLETIONS_PATH}")


@pytest.fixture
def listening(host_platform: str) -> Iterator[SharedServerSetup]:
    """A bound socket, whose peers the server checks as on the host."""
    del host_platform
    with short_vibe_home() as home, listening_setup(home, IN_PROCESS_BUILD) as bound:
        yield bound


class _Shared:
    """A shared server run in process: its listener on a real socket, serving
    each connection as a channel of a ``ChannelHost`` that enforces ownership.
    """

    def __init__(
        self,
        services: ProcessServices,
        listener: SharedListenerServer,
        setup: SharedServerSetup,
    ) -> None:
        self.services = services
        self.listener = listener
        self.serving = asyncio.create_task(listener.serve())
        self._path = setup.endpoint.socket

    async def connect(
        self, environment: dict[str, Any] | None = None, *, account: str | None = None
    ) -> _Client:
        reader, writer = await asyncio.open_unix_connection(
            os.fspath(self._path), limit=MAX_LINE_BYTES
        )
        writer.write(hello_line(IN_PROCESS_BUILD, "connect"))
        await writer.drain()
        line = await asyncio.wait_for(reader.readline(), _WAIT_S)
        assert b'"ok":true' in line.replace(b" ", b""), line
        client = _Client(reader, writer)
        await client.initialize(environment, account)
        return client

    def parked(self) -> set[str]:
        return set(self.services.open_sessions.parked_sessions())


@asynccontextmanager
async def _shared(
    setup: SharedServerSetup, *, linger_s: float | None = None
) -> AsyncIterator[_Shared]:
    pytest.importorskip("mistralai_vibe_local_harness.vibe")
    services = ProcessServices.create()
    services.open_sessions.enforce_ownership()
    try:
        async with ChannelHost(
            services,
            additional_builtin_plugin_roots=(),
            transport_kind="local_socket",
            park_on_client_loss=False,
        ) as host:
            listener = SharedListenerServer(
                host,
                setup,
                self_check_interval_s=60,
                linger_s=linger_s,
                runs_turn=functools.partial(runs_a_turn, services.open_sessions),
                sessions=lambda: read_open_sessions(services.open_sessions),
            )
            services.open_sessions.cuts = listener.cuts
            shared = _Shared(services, listener, setup)
            try:
                yield shared
            finally:
                listener.stop()
                await asyncio.wait_for(shared.serving, _WAIT_S)
    finally:
        await services.close()


def _queue_entries(text: str) -> list[dict[str, Any]]:
    return [{"role": "user", "content": [{"type": "text", "text": text}]}]


class _Client:
    """A CLI's connection to the shared server, past its hello."""

    def __init__(
        self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter
    ) -> None:
        self._writer = writer
        self.client = AppServerClient(SocketJsonRpcTransport(reader, writer))

    async def initialize(
        self, environment: dict[str, Any] | None, account: str | None
    ) -> None:
        params: dict[str, Any] = {
            "clientInfo": {"name": "background-test", "version": "1"},
            "capabilities": {"callbackKinds": ["user_input", "approval"]},
        }
        if environment is not None:
            params["environment"] = environment
        if account is not None:
            params["account"] = {
                "organizationId": "org-1",
                "workspaceId": "ws-1",
                "userId": account,
            }
        await self.client.request("initialize", params)
        await self.client.notify("initialized", {})

    async def start(self, cwd: Path, *, auto_approve: bool = False) -> str:
        config: dict[str, Any] = {
            "cwd": str(cwd),
            "enabledTools": ["ask_user_question", "bash", "read_file"],
        }
        if auto_approve:
            config["autoApprove"] = True
        started = await self.client.request("session/start", {"agentConfig": config})
        return started["state"]["session"]["id"]

    async def resume(self, session_id: str, **params: Any) -> dict[str, Any]:
        """``session/resume``, as ``vibe --resume <id>`` sends it: the
        resumed session's state.
        """
        resumed = await self.client.request(
            "session/resume", {"sessionId": session_id, **params}
        )
        return resumed["state"]["session"]

    async def start_turn(self, session_id: str) -> None:
        await self.client.request(
            "turn/start",
            {"sessionId": session_id, "message": [{"type": "text", "text": "go"}]},
        )

    async def enqueue(self, session_id: str, text: str) -> str:
        queued = await self.client.request(
            "session/turn/enqueue",
            {"sessionId": session_id, "entries": _queue_entries(text)},
        )
        return queued["queueItemId"]

    async def keep_running(self, session_id: str, keep: bool) -> dict[str, Any]:
        return await self.client.request(
            "session/clientLoss/update", {"sessionId": session_id, "keepRunning": keep}
        )

    async def wait_on_a_callback(self) -> str:
        """Until the session's turn asks the user, left unanswered: the
        callback's kind.
        """
        async with asyncio.timeout(_WAIT_S):
            async for message in self.client.incoming():
                if (
                    isinstance(message, ServerRequest)
                    and message.method == "callback/call"
                ):
                    params = cast(dict[str, Any], message.params)
                    callback = params["callback"]
                    await self.client.respond(
                        message.id, {"callbackId": callback["callbackId"]}
                    )
                    return callback["detail"]["kind"]
        raise AssertionError("No callback asked")

    async def notification(self, method: str) -> dict[str, Any]:
        """Until the server sends ``method``: its params."""
        async with asyncio.timeout(_WAIT_S):
            async for message in self.client.incoming():
                if isinstance(message, Notification) and message.method == method:
                    return cast(dict[str, Any], message.params)
        raise AssertionError(f"No {method}")

    async def status(self, session_id: str) -> str:
        read = await self.client.request(
            "session/read", {"sessionId": session_id, "history": None, "turns": None}
        )
        return read["state"]["session"]["status"]["type"]

    async def refused(self, method: str, params: dict[str, Any]) -> Any:
        with pytest.raises(AppServerResponseError) as refused:
            await self.client.request(method, params)
        return refused.value.error

    async def go(self, how: GoneHow) -> None:
        """Leave without ``session/stop``: close the connection, as a quit
        does, or reset it, as the end of a killed process may.
        """
        if how == "crash":
            sock = cast(socket.socket, self._writer.get_extra_info("socket"))
            sock.setsockopt(
                socket.SOL_SOCKET, socket.SO_LINGER, struct.pack("ii", 1, 0)
            )
            self._writer.transport.abort()
        await self.client.close()


def _lease(tmp_path: Path, session_id: str) -> Path:
    return tmp_path / "sessions" / "active" / f"{session_id}.lock"


def _held(lock: Path) -> bool:
    if not lock.exists():
        return False
    with lock.open("a") as handle:
        try:
            fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return True
        fcntl.flock(handle, fcntl.LOCK_UN)
        return False


async def _until(condition: Any, what: str) -> None:
    deadline = time.monotonic() + _WAIT_S
    while not condition():
        if time.monotonic() > deadline:
            raise AssertionError(f"Timed out waiting until {what}")
        await asyncio.sleep(0.05)


async def _resumed_asks_again(shared: _Shared, session_id: str) -> str:
    """A resume of the stopped session on a new connection: the kind of the
    callback it asks again.
    """
    client = await shared.connect()
    try:
        resumed = await client.client.request(
            "session/resume", {"sessionId": session_id}
        )
        assert resumed["state"]["session"]["status"]["type"] == "blocked"
        kind = await client.wait_on_a_callback()
        queue = await client.client.request(
            "session/turn/queue/read", {"sessionId": session_id}
        )
        assert queue["queue"]["items"] == []
        return kind
    finally:
        await client.client.request("session/stop", {"sessionId": session_id})
        await client.client.close()


async def _resumed_status(shared: _Shared, session_id: str) -> dict[str, Any]:
    client = await shared.connect()
    try:
        resumed = await client.client.request(
            "session/resume", {"sessionId": session_id}
        )
        return resumed["state"]["session"]["status"]
    finally:
        await client.client.request("session/stop", {"sessionId": session_id})
        await client.client.close()


@pytest.mark.asyncio
@pytest.mark.usefixtures("persistent_sessions")
@pytest.mark.parametrize("how", ["quit", "crash"])
async def test_a_switched_on_connection_leaves_its_turn_running_in_the_background(
    how: GoneHow, model: respx.Route, listening: SharedServerSetup, tmp_path: Path
) -> None:
    # Prepare: a turn that runs until the model answers.
    answer = asyncio.Event()
    model.mock(side_effect=[_sse("Done", after=answer)])
    async with _shared(listening) as shared:
        client = await shared.connect()
        session_id = await client.start(tmp_path)
        assert await client.keep_running(session_id, True) == {}
        await client.start_turn(session_id)

        # Do
        await client.go(how)

        # Assert: it runs on with no holder, and says so to hello status.
        await _until(lambda: session_id in shared.parked(), "the session is parked")
        assert _held(_lease(tmp_path, session_id))
        assert runs_a_turn(shared.services.open_sessions)
        [listed] = await read_open_sessions(shared.services.open_sessions)
        assert (listed.id, listed.state, listed.held) == (session_id, "working", False)

        # Once its turn ends, it stops and its turn is saved as completed.
        answer.set()
        await _until(lambda: not shared.parked(), "the session stops")
        await _until(lambda: not _held(_lease(tmp_path, session_id)), "it is released")
        assert not _record(tmp_path, session_id).exists()
        assert (await _resumed_status(shared, session_id))["type"] == "idle"


@pytest.mark.asyncio
@pytest.mark.usefixtures("persistent_sessions")
@pytest.mark.parametrize("how", ["quit", "crash"])
@pytest.mark.parametrize("switch", [None, False, "switched back off"])
async def test_by_default_a_lost_client_has_its_turn_stopped(
    how: GoneHow,
    switch: bool | str | None,
    model: respx.Route,
    listening: SharedServerSetup,
    tmp_path: Path,
) -> None:
    # Prepare: a turn that would run until the model answers, also once the
    # resume below sends its model call again.
    never = asyncio.Event()
    model.mock(side_effect=lambda _request: _sse("Done", after=never))
    async with _shared(listening) as shared:
        client = await shared.connect()
        session_id = await client.start(tmp_path)
        if switch == "switched back off":
            await client.keep_running(session_id, True)
        if switch is not None:
            await client.keep_running(session_id, False)
        await client.start_turn(session_id)

        # Do
        await client.go(how)

        # Assert: stopped as session/stop would, the turn saved as running.
        await _until(lambda: not _held(_lease(tmp_path, session_id)), "it is released")
        assert shared.parked() == set()
        assert not runs_a_turn(shared.services.open_sessions)
        assert (await _resumed_status(shared, session_id))["type"] == "running"


@pytest.mark.asyncio
@pytest.mark.usefixtures("persistent_sessions")
@pytest.mark.parametrize("how", ["quit", "crash"])
@pytest.mark.parametrize("opened_by", ["session/start", "session/resume"])
async def test_a_session_whose_holder_hangs_up_opens_on_another_connection(
    how: GoneHow,
    opened_by: str,
    model: respx.Route,
    listening: SharedServerSetup,
    tmp_path: Path,
) -> None:
    model.mock(side_effect=lambda _request: _sse("Done"))
    async with _shared(listening) as shared:
        holder = await shared.connect()
        session_id = await holder.start(tmp_path)
        await holder.start_turn(session_id)
        await holder.notification("turn/completed")
        if opened_by == "session/resume":
            await holder.client.request("session/stop", {"sessionId": session_id})
            await holder.client.close()
            await _until(
                lambda: not _held(_lease(tmp_path, session_id)), "it is stopped"
            )
            holder = await shared.connect()
            assert (await holder.resume(session_id))["id"] == session_id
        other = await shared.connect()
        try:
            refused = await other.refused("session/resume", {"sessionId": session_id})
            assert refused.data["reason"] == "held_by_another_connection"

            # Do
            await holder.go(how)

            # Assert: let go, and the other connection opens it.
            await _until(
                lambda: not _held(_lease(tmp_path, session_id)), "the holder lets go"
            )
            resumed = await other.resume(session_id)
            assert (resumed["id"], resumed["status"]["type"]) == (session_id, "idle")
            assert await _held_by(shared) == {session_id: True}
        finally:
            await other.client.close()


@pytest.mark.asyncio
@pytest.mark.usefixtures("persistent_sessions")
async def test_a_background_turn_calls_the_model_with_its_clients_key(
    model: respx.Route, listening: SharedServerSetup, tmp_path: Path
) -> None:
    """The model calls a background turn makes once its client is gone use
    the credential that client's connection selected: its environment's key.
    """
    # Prepare: the first answer reads a file, once the client is gone; the
    # second call is made with no client.
    (tmp_path / "notes.txt").write_text("background", encoding="utf-8")
    read_call = {
        "id": "read-1",
        "index": 0,
        "function": {
            "name": "read_file",
            "arguments": f'{{"path":"{tmp_path / "notes.txt"}"}}',
        },
    }
    gone = asyncio.Event()
    model.mock(side_effect=[_sse("", [read_call], after=gone), _sse("Read it")])
    async with _shared(listening) as shared:
        client = await shared.connect({
            "vars": {"MISTRAL_API_KEY": "key-of-the-cli"},
            "cwd": str(tmp_path),
        })
        session_id = await client.start(tmp_path)
        await client.keep_running(session_id, True)
        await client.start_turn(session_id)
        await client.go("crash")
        await _until(lambda: session_id in shared.parked(), "the session is parked")

        # Do
        gone.set()

        # Assert: the turn completed with its second call, keyed as the CLI.
        await _until(lambda: not shared.parked(), "the session stops")
        assert model.call_count == 2
        keys = {call.request.headers["Authorization"] for call in model.calls}
        assert keys == {"Bearer key-of-the-cli"}
        assert (await _resumed_status(shared, session_id))["type"] == "idle"


@pytest.mark.asyncio
@pytest.mark.usefixtures("persistent_sessions")
async def test_session_stop_never_keeps_a_session_running(
    model: respx.Route, listening: SharedServerSetup, tmp_path: Path
) -> None:
    model.mock(side_effect=[_sse("Done", after=asyncio.Event())])
    async with _shared(listening) as shared:
        client = await shared.connect()
        session_id = await client.start(tmp_path)
        await client.keep_running(session_id, True)
        await client.start_turn(session_id)

        # Do
        stopped = await client.client.request("session/stop", {"sessionId": session_id})

        # Assert
        assert stopped == {"closed": True}
        assert not _record(tmp_path, session_id).exists()
        await client.client.close()
        await _until(lambda: not _held(_lease(tmp_path, session_id)), "it is released")
        assert shared.parked() == set()


@pytest.mark.asyncio
@pytest.mark.usefixtures("persistent_sessions")
async def test_a_client_gone_during_its_session_stop_is_not_kept_running(
    model: respx.Route,
    listening: SharedServerSetup,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The switch is off from the moment a ``session/stop`` starts: a client
    that crashes before the stop ends leaves nothing running.
    """
    # Prepare: a stop that takes its time, as a slow session end hook does.
    model.mock(side_effect=[_sse("Done", after=asyncio.Event())])
    stopping = asyncio.Event()
    stop_may_end = asyncio.Event()
    dispatch = AppServer._dispatch_to_root

    async def slow_stop(
        server: AppServer,
        method: str,
        raw_params: dict[str, Any],
        *,
        from_held: bool = False,
    ) -> DispatchResult:
        if method == "session/stop":
            stopping.set()
            await stop_may_end.wait()
        return await dispatch(server, method, raw_params, from_held=from_held)

    monkeypatch.setattr(AppServer, "_dispatch_to_root", slow_stop)
    async with _shared(listening) as shared:
        client = await shared.connect()
        session_id = await client.start(tmp_path)
        await client.keep_running(session_id, True)
        await client.start_turn(session_id)
        stop = asyncio.create_task(
            client.client.request("session/stop", {"sessionId": session_id})
        )
        await asyncio.wait_for(stopping.wait(), _WAIT_S)

        # Do
        await client.go("crash")

        # Assert
        try:
            await _until(
                lambda: not _held(_lease(tmp_path, session_id)), "it is released"
            )
            assert shared.parked() == set()
        finally:
            stop_may_end.set()
            stop.cancel()
            await asyncio.gather(stop, return_exceptions=True)


@pytest.mark.asyncio
@pytest.mark.usefixtures("persistent_sessions")
async def test_a_switch_update_after_session_stop_keeps_nothing_running(
    model: respx.Route,
    listening: SharedServerSetup,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Pipelined after a ``session/stop``, a ``keepRunning: true`` is
    answered and ignored: a client that crashes before the stop ends leaves
    nothing running.
    """
    model.mock(side_effect=[_sse("Done", after=asyncio.Event())])
    stopping = asyncio.Event()
    stop_may_end = asyncio.Event()
    dispatch = AppServer._dispatch_to_root

    async def slow_stop(
        server: AppServer,
        method: str,
        raw_params: dict[str, Any],
        *,
        from_held: bool = False,
    ) -> DispatchResult:
        if method == "session/stop":
            stopping.set()
            await stop_may_end.wait()
        return await dispatch(server, method, raw_params, from_held=from_held)

    monkeypatch.setattr(AppServer, "_dispatch_to_root", slow_stop)
    async with _shared(listening) as shared:
        client = await shared.connect()
        session_id = await client.start(tmp_path)
        await client.start_turn(session_id)
        stop = asyncio.create_task(
            client.client.request("session/stop", {"sessionId": session_id})
        )
        await asyncio.wait_for(stopping.wait(), _WAIT_S)

        # Do
        assert await client.keep_running(session_id, True) == {}
        await client.go("crash")

        # Assert
        try:
            await _until(
                lambda: not _held(_lease(tmp_path, session_id)), "it is released"
            )
            assert shared.parked() == set()
        finally:
            stop_may_end.set()
            stop.cancel()
            await asyncio.gather(stop, return_exceptions=True)


@pytest.mark.asyncio
@pytest.mark.usefixtures("persistent_sessions")
@pytest.mark.parametrize("who", ["holder", "background"])
async def test_a_drain_stops_switched_on_and_background_sessions(
    who: str, model: respx.Route, listening: SharedServerSetup, tmp_path: Path
) -> None:
    """A drain (``vibe server stop``) stops a session whose holder set the
    switch and one running in the background, without waiting for their
    turns.
    """
    # Prepare: a turn that would run until the model answers.
    model.mock(side_effect=[_sse("Done", after=asyncio.Event())])
    async with _shared(listening) as shared:
        client = await shared.connect()
        session_id = await client.start(tmp_path)
        await client.keep_running(session_id, True)
        await client.start_turn(session_id)
        if who == "background":
            await client.go("crash")
            await _until(lambda: session_id in shared.parked(), "it is parked")

        # Do
        started = time.monotonic()
        reader, writer = await asyncio.open_unix_connection(listening.endpoint.socket)
        try:
            writer.write(hello_line(IN_PROCESS_BUILD, "stop", force=True))
            await writer.drain()
            reply = json.loads(await asyncio.wait_for(reader.readline(), _WAIT_S))
            assert reply["stopping"] is True
            shared.listener.stop("signal")
        finally:
            writer.close()
            await writer.wait_closed()
        await asyncio.wait_for(asyncio.shield(shared.serving), _WAIT_S)
        took = time.monotonic() - started

    # Assert
    assert not _held(_lease(tmp_path, session_id))
    assert took < 5
    assert not _record(tmp_path, session_id).exists()


@pytest.mark.asyncio
@pytest.mark.usefixtures("persistent_sessions")
@pytest.mark.parametrize("how", ["quit", "crash"])
async def test_a_turn_already_waiting_for_the_user_is_stopped_not_kept(
    how: GoneHow, model: respx.Route, listening: SharedServerSetup, tmp_path: Path
) -> None:
    # Prepare: the turn waits on a question nobody answers.
    model.mock(side_effect=[_sse("", [_QUESTION_CALL]), _sse("Shipped")])
    async with _shared(listening) as shared:
        client = await shared.connect()
        session_id = await client.start(tmp_path)
        await client.keep_running(session_id, True)
        await client.start_turn(session_id)
        assert await client.wait_on_a_callback() == "user_input"

        # Do
        await client.go(how)

        # Assert: stopped as session/stop would; a resume asks again.
        await _until(lambda: not _held(_lease(tmp_path, session_id)), "it is released")
        assert shared.parked() == set()
        assert await _resumed_asks_again(shared, session_id) == "user_input"


@pytest.mark.asyncio
@pytest.mark.usefixtures("persistent_sessions")
@pytest.mark.parametrize(
    ("call", "kind"), [(_QUESTION_CALL, "user_input"), (_BASH_CALL, "approval")]
)
@pytest.mark.parametrize("queued", [False, True])
async def test_a_background_turn_that_starts_waiting_for_the_user_is_stopped(
    queued: bool,
    call: dict[str, Any],
    kind: str,
    model: respx.Route,
    listening: SharedServerSetup,
    tmp_path: Path,
) -> None:
    # Prepare: a background turn whose model has yet to ask the user.
    ask = asyncio.Event()
    model.mock(side_effect=[_sse("", [call], after=ask), _sse("Done")])
    async with _shared(listening) as shared:
        client = await shared.connect()
        session_id = await client.start(tmp_path)
        await client.keep_running(session_id, True)
        await client.start_turn(session_id)
        if queued:
            await client.enqueue(session_id, "later")
            before = await client.client.request(
                "session/turn/queue/read", {"sessionId": session_id}
            )
            assert len(before["queue"]["items"]) == 1
            assert not before["queue"]["paused"]
        await client.go("crash")
        await _until(lambda: session_id in shared.parked(), "the session is parked")

        # Do
        ask.set()

        # Assert: nobody may answer it, so it stops, resumable.
        await _until(lambda: not shared.parked(), "the session stops")
        await _until(lambda: not _held(_lease(tmp_path, session_id)), "it is released")
        assert not runs_a_turn(shared.services.open_sessions)
        assert not (tmp_path / "made-in-the-background").exists()
        # The saved turn asks again, but its queue was discarded at stop.
        assert (
            json.loads(_record(tmp_path, session_id).read_bytes())["kind"] == "stopped"
        )
        assert await _resumed_asks_again(shared, session_id) == kind
        assert model.call_count == 1


class _RootWaitsWhileItsSubagentAsks:
    """The root spawns subagent "checker", then its next model call runs until
    the test ends; the subagent's command asks for approval.
    """

    def __init__(self, ends: asyncio.Event) -> None:
        self._ends = ends
        self._root_calls = 0

    async def __call__(self, action: Any, *_args: Any, **_kwargs: Any) -> Any:
        if action.turn_id is not None and action.turn_id.startswith("child-"):
            return _completion(action, "bash", _BASH_CALL["function"]["arguments"])
        self._root_calls += 1
        if self._root_calls == 1:
            return _completion(
                action,
                "run_typescript",
                json.dumps({"code": spawn_only("checker", "Go")}),
            )
        await self._ends.wait()
        return _completion(action, text="done")


def _completion(
    action: Any, tool: str | None = None, arguments: str = "", *, text: str = ""
) -> Any:
    parts: list[Any] = (
        [
            RustCompletionResultToolCallPart(
                id=f"{tool}-1", name=tool, arguments_json=arguments
            )
        ]
        if tool is not None
        else [RustTextContentBlock(text=text)]
    )
    return RustCompletionSucceededEvent(
        action_id=action.action_id,
        result=RustCompletionResult(
            parts=parts,
            finish_reason="tool_call" if tool is not None else "stop",
            usage=RustTokenUsage(input_tokens=10, output_tokens=5, total_tokens=15),
        ),
    )


@pytest.mark.asyncio
@pytest.mark.usefixtures("persistent_sessions")
async def test_a_background_session_whose_subagent_starts_waiting_is_stopped(
    listening: SharedServerSetup, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Prepare: a background turn whose subagent asks for an approval.
    ends = asyncio.Event()
    monkeypatch.setattr(
        _local_actions, "execute_completion", _RootWaitsWhileItsSubagentAsks(ends)
    )
    async with _shared(listening) as shared:
        client = await shared.connect()
        started = await client.client.request(
            "session/start", {"agentConfig": {"cwd": str(tmp_path)}}
        )
        session_id = started["state"]["session"]["id"]
        await client.keep_running(session_id, True)

        # Do
        await client.start_turn(session_id)
        await client.go("crash")

        # Assert: nobody may answer it, so it stops.
        try:
            await _until(
                lambda: not _held(_lease(tmp_path, session_id)), "it is released"
            )
            assert shared.parked() == set()
            assert not (tmp_path / "made-in-the-background").exists()
        finally:
            ends.set()


@pytest.mark.asyncio
@pytest.mark.usefixtures("persistent_sessions")
async def test_a_target_runtime_session_is_not_kept_running(
    model: respx.Route, listening: SharedServerSetup, config_dir: Path, tmp_path: Path
) -> None:
    """A target runtime session tells whether its turn waits for the user only
    by a read, so the server could not stop it once it waits: it is stopped
    when its client goes, the switch on or not.
    """
    # Prepare: a target runtime session, the switch on, during a turn.
    config_file = config_dir / "config.toml"
    config = tomllib.loads(config_file.read_text(encoding="utf-8"))
    config["experimental_target_runtime"] = True
    config_file.write_text(tomli_w.dumps(config), encoding="utf-8")
    model.mock(side_effect=[_sse("Done", after=asyncio.Event())])
    async with _shared(listening) as shared:
        client = await shared.connect()
        session_id = await client.start(tmp_path)
        await client.keep_running(session_id, True)
        await client.start_turn(session_id)
        target_journal = tmp_path / "sessions" / "unified" / session_id / TARGET_JOURNAL
        await _until(target_journal.is_file, "the target runtime saves the session")

        # Do
        await client.go("crash")

        # Assert: stopped as with the switch off.
        await _until(lambda: not _held(_lease(tmp_path, session_id)), "it is released")
        assert shared.parked() == set()
        assert not runs_a_turn(shared.services.open_sessions)
        reader = await shared.connect()
        [cut] = await _cuts(reader)
        assert (cut["sessionId"], cut["kind"]) == (session_id, "stopped")

        # An unreadable journal and a malformed one are both inconclusive.
        record = _record(tmp_path, session_id)
        before = record.read_bytes()
        saved = target_journal.rename(target_journal.with_suffix(".saved"))
        target_journal.mkdir()
        assert await _cuts(reader) == []
        assert record.read_bytes() == before
        target_journal.rmdir()
        target_journal.write_text("{")
        # Other recovery callers still tolerate an unreadable journal.
        tracker = TargetRecoveryTracker(
            tmp_path / "sessions" / "unified", local_live=set
        )
        assert await tracker.saved_left_turns(session_id) == []
        assert await _cuts(reader) == []
        assert record.read_bytes() == before
        saved.replace(target_journal)
        assert await _cuts(reader) == [cut]
        await reader.go("quit")


@pytest.mark.asyncio
@pytest.mark.usefixtures("persistent_sessions")
async def test_only_the_holder_sets_the_switch(
    model: respx.Route, listening: SharedServerSetup, tmp_path: Path
) -> None:
    model.mock(side_effect=[_sse("Done", after=asyncio.Event())])
    async with _shared(listening) as shared:
        holder = await shared.connect()
        other = await shared.connect()
        try:
            session_id = await holder.start(tmp_path)
            await holder.start_turn(session_id)

            # Another connection is refused, naming the holder.
            refused = await other.refused(
                "session/clientLoss/update",
                {"sessionId": session_id, "keepRunning": True},
            )
            assert refused.code == ProtocolErrorCode.CONFLICT
            assert refused.data["reason"] == "held_by_another_connection"
            # A connection that holds no session sets no switch.
            none_held = await other.refused(
                "session/clientLoss/update",
                {"sessionId": "not-a-session", "keepRunning": True},
            )
            assert none_held.code == ProtocolErrorCode.CONFLICT
            # The holder names no session but its own.
            missing = await holder.refused(
                "session/clientLoss/update",
                {"sessionId": "not-a-session", "keepRunning": True},
            )
            assert missing.code == ProtocolErrorCode.NOT_FOUND
            # A value that is not a boolean is refused.
            invalid = await holder.refused(
                "session/clientLoss/update",
                {"sessionId": session_id, "keepRunning": "yes"},
            )
            assert invalid.code == ProtocolErrorCode.INVALID_PARAMS

            # The other connection's refused switch did not keep it running.
            await holder.go("crash")
            await _until(
                lambda: not _held(_lease(tmp_path, session_id)), "it is released"
            )
            assert shared.parked() == set()
        finally:
            await other.client.close()


@pytest.mark.asyncio
@pytest.mark.usefixtures("persistent_sessions")
async def test_nobody_sets_the_switch_of_a_background_session(
    model: respx.Route, listening: SharedServerSetup, tmp_path: Path
) -> None:
    answer = asyncio.Event()
    model.mock(side_effect=[_sse("Done", after=answer)])
    async with _shared(listening) as shared:
        holder = await shared.connect()
        session_id = await holder.start(tmp_path)
        await holder.keep_running(session_id, True)
        await holder.start_turn(session_id)
        await holder.go("quit")
        await _until(lambda: session_id in shared.parked(), "the session is parked")
        other = await shared.connect()
        try:
            refused = await other.refused(
                "session/clientLoss/update",
                {"sessionId": session_id, "keepRunning": False},
            )

            assert refused.data == {"reason": "no_holder", "sessionId": session_id}
            # A continue that picks it is refused, naming it.
            continued = await other.refused(
                "session/continue", {"agentConfig": {"cwd": str(tmp_path)}}
            )
            assert continued.data == {"reason": "no_holder", "sessionId": session_id}
            # Nor deletes or archives it.
            for method, params in (
                ("session/delete", {"sessionId": session_id}),
                ("session/archive", {"sessionId": session_id, "archived": True}),
            ):
                write = await other.refused(method, params)
                assert write.data["reason"] == "no_holder", method
            assert session_id in shared.parked()
        finally:
            answer.set()
            await other.client.close()


@pytest.mark.asyncio
@pytest.mark.usefixtures("persistent_sessions")
async def test_the_switch_stays_set_when_the_connection_opens_another_session(
    model: respx.Route, listening: SharedServerSetup, tmp_path: Path
) -> None:
    answer = asyncio.Event()
    model.mock(side_effect=[_sse("Done", after=answer)])
    async with _shared(listening) as shared:
        client = await shared.connect()
        first = await client.start(tmp_path)
        await client.keep_running(first, True)
        # As the CLI's /new: the connection opens another session.
        second = await client.start(tmp_path)
        assert second != first
        await client.start_turn(second)

        # Do
        await client.go("crash")

        # Assert
        await _until(lambda: second in shared.parked(), "the session is parked")
        answer.set()
        await _until(lambda: not shared.parked(), "the session stops")


@pytest.mark.asyncio
@pytest.mark.usefixtures("persistent_sessions")
async def test_the_server_stays_up_for_a_background_turn_then_exits_after_its_linger(
    model: respx.Route, listening: SharedServerSetup, tmp_path: Path
) -> None:
    # Prepare: a background turn, and no client left.
    linger_s = 0.3
    answer = asyncio.Event()
    model.mock(side_effect=[_sse("Done", after=answer)])
    async with _shared(listening, linger_s=linger_s) as shared:
        client = await shared.connect()
        session_id = await client.start(tmp_path)
        await client.keep_running(session_id, True)
        await client.start_turn(session_id)
        await client.go("crash")
        await _until(lambda: session_id in shared.parked(), "the session is parked")

        # Assert: well past its linger, it still serves.
        await asyncio.sleep(linger_s * 5)
        assert not shared.serving.done()

        # Do: the turn ends.
        answer.set()
        ended = time.monotonic()

        # Assert: it stops by itself, about the linger after the session.
        await asyncio.wait_for(asyncio.shield(shared.serving), _WAIT_S)
        assert shared.listener.exit_reason == "idle"
        assert shared.parked() == set()
        # The park watcher's poll (0.5 s), then the linger, with slack.
        assert time.monotonic() - ended < 0.5 + linger_s + 3


@pytest.mark.asyncio
@pytest.mark.usefixtures("persistent_sessions")
async def test_a_multiplexed_process_ignores_the_switch_and_parks(
    model: respx.Route, tmp_path: Path
) -> None:
    """Desktop's processes keep their behavior: a channel closing mid-turn
    parks its session, whatever its switch says.
    """
    pytest.importorskip("mistralai_vibe_local_harness.vibe")
    answer = asyncio.Event()
    model.mock(side_effect=[_sse("Done", after=answer)])
    services = ProcessServices.create()
    try:
        async with ChannelHost(services, additional_builtin_plugin_roots=()) as host:
            client_side, server_side = memory_transport_pair()

            async def serve() -> None:
                await host.serve(server_side, channel_id="1")

            client = AppServerClient(client_side, run_peer=serve)
            await client.request(
                "initialize",
                {
                    "clientInfo": {"name": "desktop-test", "version": "1"},
                    "capabilities": {},
                },
            )
            await client.notify("initialized", {})
            started = await client.request(
                "session/start", {"agentConfig": {"cwd": str(tmp_path)}}
            )
            session_id = started["state"]["session"]["id"]
            # Accepted and ignored, even for a session it does not hold.
            assert (
                await client.request(
                    "session/clientLoss/update",
                    {"sessionId": session_id, "keepRunning": False},
                )
                == {}
            )
            assert (
                await client.request(
                    "session/clientLoss/update",
                    {"sessionId": "not-a-session", "keepRunning": False},
                )
                == {}
            )
            await client.request(
                "turn/start",
                {"sessionId": session_id, "message": [{"type": "text", "text": "go"}]},
            )

            assert await client.request("session/cut/read", {}) == {"sessions": []}
            # Do
            await client_side.close()

            # Assert
            await _until(
                lambda: session_id in services.open_sessions.parked_sessions(),
                "the session is parked",
            )
            assert not _record(tmp_path, session_id).exists()
            answer.set()
            await _until(
                lambda: not services.open_sessions.parked_sessions(),
                "the session stops",
            )
            await client.close()
    finally:
        await services.close()


class _WaitingRoot:
    """A root whose turn, or a subagent's, waits for the user."""

    session_id = "s"
    has_turn_work = True

    def __init__(self, *, own: bool, subagent: bool) -> None:
        self._own = own
        self._subagent = subagent

    def turn_facts(self) -> TurnFacts:
        return TurnFacts(
            is_root=True,
            title=None,
            status="waiting_for_user" if self._own else "running",
            has_turn_work=True,
            subagent_status="waiting_for_user" if self._subagent else "running",
        )


@pytest.mark.parametrize(
    ("own", "subagent", "shared", "kept"),
    [
        (True, False, True, False),
        (False, True, True, False),
        (False, False, True, True),
        # Desktop's processes, where another channel may answer: kept.
        (True, False, False, True),
        (False, True, False, True),
    ],
)
def test_a_parked_turn_waiting_for_the_user_is_kept_only_where_someone_can_answer(
    *, own: bool, subagent: bool, shared: bool, kept: bool
) -> None:
    parked = ParkedChannel(
        cast(Any, SimpleNamespace(_root=_WaitingRoot(own=own, subagent=subagent))),
        server_resumed=False,
        stops_waiting_for_user=shared,
    )

    assert parked.keeps_running() is kept


# Taking a background session back (VIBE-6435): ``session/resume`` from a
# connection that passed the access checks.


async def _left_in_the_background(
    shared: _Shared,
    cwd: Path,
    *,
    environment: dict[str, Any] | None = None,
    account: str | None = None,
    auto_approve: bool = False,
) -> str:
    """A session whose client set the switch, started a turn and crashed."""
    client = await shared.connect(environment, account=account)
    session_id = await client.start(cwd, auto_approve=auto_approve)
    await client.keep_running(session_id, True)
    await client.start_turn(session_id)
    await client.go("crash")
    await _until(lambda: session_id in shared.parked(), "the session is parked")
    return session_id


async def _held_by(shared: _Shared) -> dict[str, bool]:
    """Each open session, and whether a connection holds it."""
    return {
        listed.id: listed.held
        for listed in await read_open_sessions(shared.services.open_sessions)
    }


async def _until_settled(shared: _Shared, session_id: str) -> None:
    """Until the session's ended turn has settled: the server lists it idle."""
    deadline = time.monotonic() + _WAIT_S
    while any(
        listed.id == session_id and listed.state == "working"
        for listed in await read_open_sessions(shared.services.open_sessions)
    ):
        if time.monotonic() > deadline:
            raise AssertionError(f"Timed out waiting until {session_id} settles")
        await asyncio.sleep(0.01)


@pytest.mark.asyncio
@pytest.mark.usefixtures("persistent_sessions")
async def test_a_fresh_connection_takes_a_background_session_back(
    model: respx.Route, listening: SharedServerSetup, tmp_path: Path
) -> None:
    answer = asyncio.Event()
    model.mock(side_effect=[_sse("Done", after=answer)])
    async with _shared(listening) as shared:
        session_id = await _left_in_the_background(shared, tmp_path)
        taker = await shared.connect()
        other = await shared.connect()
        try:
            # Do: by its short id, as ``vibe --resume <id>`` may name it.
            assert _record(tmp_path, session_id).exists()
            session = await taker.resume(session_id[:8])
            assert not _record(tmp_path, session_id).exists()

            # Assert: attached with its turn running, announced as for any
            # resume, and the taker is its holder.
            assert session["id"] == session_id
            assert session["status"]["type"] == "running"
            announced = await taker.notification("turn/started")
            assert announced["turn"]["id"] == session["status"]["activeTurnId"]
            assert shared.parked() == set()
            assert await _held_by(shared) == {session_id: True}
            refused = await other.refused(
                "session/clientLoss/update",
                {"sessionId": session_id, "keepRunning": True},
            )
            assert refused.data["reason"] == "held_by_another_connection"
            # The turn runs on, and ends for its new holder.
            answer.set()
            await taker.notification("turn/completed")
            assert await taker.status(session_id) == "idle"
        finally:
            await other.client.close()
            await taker.client.close()


@pytest.mark.asyncio
@pytest.mark.usefixtures("persistent_sessions")
async def test_taking_back_an_ended_turn_does_not_announce_it_again(
    model: respx.Route,
    listening: SharedServerSetup,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Keep the session parked between the turn ending and the next idle poll.
    monkeypatch.setattr(_open_sessions, "_PARK_POLL_S", 60.0)
    answer = asyncio.Event()
    model.mock(side_effect=[_sse("Done", after=answer), _sse("Next")])
    async with _shared(listening) as shared:
        session_id = await _left_in_the_background(shared, tmp_path)
        taker = await shared.connect()
        try:
            answer.set()
            await _until_settled(shared, session_id)
            assert session_id in shared.parked()

            session = await taker.resume(session_id)

            assert session["status"]["type"] == "idle"
            # Use the next start as a boundary, not a timeout for silence.
            started = await taker.client.request(
                "turn/start",
                {
                    "sessionId": session_id,
                    "message": [{"type": "text", "text": "next"}],
                },
            )
            first = await taker.notification("turn/started")
            assert first["turn"]["id"] == started["turn"]["id"]
        finally:
            await taker.client.close()


@pytest.mark.asyncio
@pytest.mark.usefixtures("persistent_sessions")
async def test_only_a_resume_takes_a_background_session_back(
    model: respx.Route, listening: SharedServerSetup, tmp_path: Path
) -> None:
    """Watching it (``viewing``), forking it or answering its callbacks is
    no take-back: still ``no_holder``.
    """
    answer = asyncio.Event()
    model.mock(side_effect=[_sse("Done", after=answer)])
    async with _shared(listening) as shared:
        session_id = await _left_in_the_background(shared, tmp_path)
        other = await shared.connect()
        try:
            for method, params in (
                ("session/resume", {"sessionId": session_id, "viewing": True}),
                ("session/resume", {"sessionId": session_id[:8], "viewing": True}),
                ("session/fork", {"sourceSessionId": session_id}),
                (
                    "session/pendingCallback/answer",
                    {"sessionId": session_id, "callbackId": "c", "output": {}},
                ),
                ("turn/interrupt", {"sessionId": session_id}),
            ):
                refused = await other.refused(method, params)
                assert refused.data == {
                    "reason": "no_holder",
                    "sessionId": session_id,
                }, method
            assert session_id in shared.parked()
        finally:
            answer.set()
            await other.client.close()


@pytest.mark.asyncio
@pytest.mark.usefixtures("persistent_sessions")
async def test_a_connection_lets_its_idle_session_go_to_take_one_back(
    model: respx.Route, listening: SharedServerSetup, tmp_path: Path
) -> None:
    answer = asyncio.Event()
    model.mock(side_effect=[_sse("Done", after=answer), _sse("Hi")])
    async with _shared(listening) as shared:
        background = await _left_in_the_background(shared, tmp_path)
        taker = await shared.connect()
        other = await shared.connect()
        try:
            # Its own session, saved with a turn that ended: idle.
            own = await taker.start(tmp_path)
            await taker.start_turn(own)
            await taker.notification("turn/completed")
            await _until_settled(shared, own)

            # Do
            session = await taker.resume(background)

            # Assert: its own session stopped as a replacing resume stops it
            # (its lease free, another connection opens it), the background
            # one is held by it.
            assert session["id"] == background
            assert not _held(_lease(tmp_path, own))
            assert await _held_by(shared) == {background: True}
            assert (await other.resume(own))["status"]["type"] == "idle"
            assert await _held_by(shared) == {background: True, own: True}
            # The taker keeps its host: a session it opens next is still
            # listed and its own.
            answer.set()
            await taker.notification("turn/completed")
            await other.client.request("session/stop", {"sessionId": own})
            later = await taker.start(tmp_path)
            assert (await _held_by(shared))[later] is True
            refused = await (await shared.connect()).refused(
                "session/clientLoss/update", {"sessionId": later, "keepRunning": True}
            )
            assert refused.data["reason"] == "held_by_another_connection"
        finally:
            await other.client.close()
            await taker.client.close()


@pytest.mark.asyncio
@pytest.mark.usefixtures("persistent_sessions")
async def test_a_connection_whose_session_is_busy_takes_nothing_back(
    model: respx.Route, listening: SharedServerSetup, tmp_path: Path
) -> None:
    background_answer, own_answer = asyncio.Event(), asyncio.Event()
    model.mock(
        side_effect=[
            _sse("Done", after=background_answer),
            _sse("Done", after=own_answer),
        ]
    )
    async with _shared(listening) as shared:
        background = await _left_in_the_background(shared, tmp_path)
        taker = await shared.connect()
        try:
            own = await taker.start(tmp_path)
            await taker.start_turn(own)

            # Do
            refused = await taker.refused("session/resume", {"sessionId": background})

            # Assert: refused; both sessions as they were.
            assert refused.code == ProtocolErrorCode.CONFLICT
            assert f"Session {own}, which this connection holds, is busy" in (
                refused.message
            )
            assert background in shared.parked()
            assert await _held_by(shared) == {background: False, own: True}
            assert await taker.status(own) == "running"
        finally:
            background_answer.set()
            own_answer.set()
            await taker.client.close()


@pytest.mark.asyncio
@pytest.mark.usefixtures("persistent_sessions")
async def test_take_back_is_refused_while_the_held_session_is_being_deleted(
    model: respx.Route,
    listening: SharedServerSetup,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from mistralai_vibe_local_harness.vibe._session_api_transport import (
        LocalSessionApiHost,
    )

    deleting, proceed, answer = asyncio.Event(), asyncio.Event(), asyncio.Event()
    request = LocalSessionApiHost.request

    async def slow_delete(
        host: LocalSessionApiHost, method: str, params: Any, result_type: Any
    ) -> Any:
        if method == "app_server/catalog/delete":
            deleting.set()
            await proceed.wait()
        return await request(host, method, params, result_type)

    monkeypatch.setattr(LocalSessionApiHost, "request", slow_delete)
    model.mock(side_effect=[_sse("Background", after=answer), _sse("Done")])
    async with _shared(listening) as shared:
        background = await _left_in_the_background(shared, tmp_path)
        await _until(
            lambda: model.call_count == 1, "the background turn reaches the model"
        )
        taker = await shared.connect()
        try:
            own = await taker.start(tmp_path)
            await taker.start_turn(own)
            await taker.notification("turn/completed")
            await _until_settled(shared, own)

            pending = asyncio.create_task(
                taker.client.request("session/delete", {"sessionId": own})
            )
            try:
                await asyncio.wait_for(deleting.wait(), _WAIT_S)
                refused = await taker.refused(
                    "session/resume", {"sessionId": background}
                )
                assert refused.code == ProtocolErrorCode.CONFLICT
                assert background in shared.parked()
                assert _held(_lease(tmp_path, own))
            finally:
                proceed.set()
                deleted = await pending

            # The host stayed alive to finish the delete. The same connection
            # can now take the background session back.
            assert deleted == {}
            missing = await taker.refused("session/resume", {"sessionId": own})
            assert missing.code == ProtocolErrorCode.NOT_FOUND
            assert (await taker.resume(background))["id"] == background
            assert await _held_by(shared) == {background: True}
        finally:
            answer.set()
            await taker.client.close()


@pytest.mark.asyncio
@pytest.mark.usefixtures("persistent_sessions")
async def test_another_account_takes_nothing_back(
    model: respx.Route, listening: SharedServerSetup, tmp_path: Path
) -> None:
    answer = asyncio.Event()
    model.mock(side_effect=[_sse("Done", after=answer)])
    async with _shared(listening) as shared:
        background = await _left_in_the_background(shared, tmp_path, account="alice")
        taker = await shared.connect(account="bob")
        try:
            own = await taker.start(tmp_path)

            # Do
            refused = await taker.refused("session/resume", {"sessionId": background})

            # Assert: checked before its own session is let go.
            assert refused.code == ProtocolErrorCode.CONFLICT
            assert "another account" in refused.message
            assert (
                json.loads(_record(tmp_path, background).read_bytes())["kind"] == "kept"
            )
            assert background in shared.parked()
            assert await _held_by(shared) == {background: False, own: True}
        finally:
            answer.set()
            await taker.client.close()


@pytest.mark.asyncio
@pytest.mark.usefixtures("persistent_sessions")
async def test_a_second_take_back_finds_the_session_held(
    model: respx.Route, listening: SharedServerSetup, tmp_path: Path
) -> None:
    answer = asyncio.Event()
    model.mock(side_effect=[_sse("Done", after=answer)])
    async with _shared(listening) as shared:
        background = await _left_in_the_background(shared, tmp_path)
        first, second = await shared.connect(), await shared.connect()
        try:
            owns = [await first.start(tmp_path), await second.start(tmp_path)]

            # Do: both at once.
            outcomes = await asyncio.gather(
                first.resume(background),
                second.resume(background),
                return_exceptions=True,
            )

            # Assert: one holds it; the other is told who does, and keeps
            # its own session.
            taken = [not isinstance(outcome, BaseException) for outcome in outcomes]
            assert sorted(taken) == [False, True]
            loser = taken.index(False)
            error = cast(AppServerResponseError, outcomes[loser]).error
            assert cast(dict[str, Any], error.data)["reason"] == (
                "held_by_another_connection"
            )
            assert await _held_by(shared) == {background: True, owns[loser]: True}
        finally:
            answer.set()
            await first.client.close()
            await second.client.close()


@pytest.mark.asyncio
@pytest.mark.usefixtures("persistent_sessions")
async def test_a_failed_take_back_leaves_the_session_in_the_background(
    model: respx.Route,
    listening: SharedServerSetup,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The attach fails once the taker let its own session go: the taker
    holds no session, and its next one is still its own.
    """
    answer = asyncio.Event()
    model.mock(side_effect=[_sse("Done", after=answer)])
    async with _shared(listening) as shared:
        background = await _left_in_the_background(shared, tmp_path)
        taker = await shared.connect()
        other = await shared.connect()
        try:
            own = await taker.start(tmp_path)

            async def fail(*_args: Any) -> None:
                raise RuntimeError("The attach failed")

            with monkeypatch.context() as patched:
                patched.setattr(_parked_sessions, "_take_over", fail)

                # Do
                await taker.refused("session/resume", {"sessionId": background})

            # Assert
            assert background in shared.parked()
            assert await _held_by(shared) == {background: False}
            assert not _held(_lease(tmp_path, own))
            no_session = await taker.refused(
                "session/clientLoss/update", {"sessionId": own, "keepRunning": True}
            )
            assert no_session.code == ProtocolErrorCode.CONFLICT
            later = await taker.start(tmp_path)
            assert await _held_by(shared) == {background: False, later: True}
            refused = await other.refused(
                "session/clientLoss/update", {"sessionId": later, "keepRunning": True}
            )
            assert refused.data["reason"] == "held_by_another_connection"
            # Another connection takes it back.
            assert (await other.resume(background))["id"] == background
        finally:
            answer.set()
            await other.client.close()
            await taker.client.close()


@pytest.mark.asyncio
@pytest.mark.usefixtures("persistent_sessions")
async def test_a_taken_back_session_keeps_the_environment_and_folder_it_started_with(
    model: respx.Route, listening: SharedServerSetup, tmp_path: Path
) -> None:
    """Its next model call and its commands, once taken back from another
    folder with another environment, use the ones of the client that started
    it.
    """
    started_in, taken_from = tmp_path / "started", tmp_path / "taken"
    started_in.mkdir()
    taken_from.mkdir()
    taken = asyncio.Event()
    mark_call = {
        "id": "bash-1",
        "index": 0,
        "function": {
            "name": "bash",
            "arguments": json.dumps({"command": 'printf %s "$MARK" > mark.txt'}),
        },
    }
    model.mock(
        side_effect=[
            _sse("", [mark_call], after=taken),
            _sse("Marked"),
            _sse("", [mark_call]),
            _sse("Marked again"),
        ]
    )
    async with _shared(listening) as shared:
        session_id = await _left_in_the_background(
            shared,
            started_in,
            environment={
                "vars": {"MISTRAL_API_KEY": "key-of-the-first-cli", "MARK": "first"},
                "cwd": str(started_in),
            },
            auto_approve=True,
        )
        taker = await shared.connect({
            "vars": {"MISTRAL_API_KEY": "key-of-the-second-cli", "MARK": "second"},
            "cwd": str(taken_from),
        })
        try:
            await taker.resume(session_id)

            # Do
            taken.set()

            # Assert: the turn it took back, then one it starts.
            await taker.notification("turn/completed")
            assert (started_in / "mark.txt").read_text(encoding="utf-8") == "first"
            (started_in / "mark.txt").unlink()
            await taker.start_turn(session_id)
            await taker.notification("turn/completed")
            assert model.call_count == 4
            keys = [call.request.headers["Authorization"] for call in model.calls]
            assert keys == ["Bearer key-of-the-first-cli"] * 4
            assert (started_in / "mark.txt").read_text(encoding="utf-8") == "first"
            assert not (taken_from / "mark.txt").exists()
        finally:
            await taker.client.close()


@pytest.mark.asyncio
@pytest.mark.usefixtures("persistent_sessions")
@pytest.mark.parametrize("yields", range(6))
async def test_a_turn_request_in_flight_keeps_its_session_from_being_let_go(
    yields: int, model: respx.Route, listening: SharedServerSetup, tmp_path: Path
) -> None:
    """A ``turn/start`` on the connection's idle session sent with a
    take-back, in either order: never both accepted, or the turn would be
    stopped unseen.
    """
    background_answer, own_answer = asyncio.Event(), asyncio.Event()
    model.mock(
        side_effect=[
            _sse("Done", after=background_answer),
            _sse("Own", after=own_answer),
        ]
    )
    async with _shared(listening) as shared:
        background = await _left_in_the_background(shared, tmp_path)
        taker = await shared.connect()
        own = await taker.start(tmp_path)
        try:
            for _ in range(yields):
                await asyncio.sleep(0)

            # Do
            outcomes = await asyncio.gather(
                taker.resume(background), taker.start_turn(own), return_exceptions=True
            )

            # Assert
            accepted = [not isinstance(outcome, BaseException) for outcome in outcomes]
            assert accepted != [True, True], outcomes
        finally:
            background_answer.set()
            own_answer.set()
            await taker.client.close()


async def _request_turn(client: _Client, session_id: str, starter: str) -> None:
    if starter == "loops/run":
        created = await client.client.request(
            "loops/create",
            {"sessionId": session_id, "interval": "1h", "prompt": "Ping"},
        )
        await client.client.request(
            "loops/run", {"sessionId": session_id, "loopId": created["loop"]["id"]}
        )
    elif starter == "goal/set":
        await client.client.request(
            "goal/set", {"sessionId": session_id, "objective": "Keep going"}
        )
    else:
        await client.start_turn(session_id)


@pytest.mark.asyncio
@pytest.mark.usefixtures("persistent_sessions")
@pytest.mark.parametrize(
    ("when", "starter"),
    [
        ("during the checks", "turn/start"),
        ("in flight", "turn/start"),
        ("in flight", "loops/run"),
        ("in flight", "goal/set"),
    ],
)
async def test_a_turn_started_meanwhile_keeps_the_session_from_being_let_go(
    when: str,
    starter: str,
    model: respx.Route,
    listening: SharedServerSetup,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The take-back must not discard a turn that started during its checks
    or whose request is still in flight, even if a scheduler starts the turn.
    """
    background_answer, own_answer = asyncio.Event(), asyncio.Event()
    model.mock(
        side_effect=[
            _sse("Done", after=background_answer),
            _sse("Own", after=own_answer),
        ]
    )
    reached, may_go_on = asyncio.Event(), asyncio.Event()
    held_back: set[str] = set()
    if when == "during the checks":
        check_attach = _parked_sessions._check_attach

        async def slow_check(*args: Any) -> None:
            reached.set()
            await may_go_on.wait()
            await check_attach(*args)

        monkeypatch.setattr(_parked_sessions, "_check_attach", slow_check)
    else:
        dispatch = AppServer._dispatch_to_root

        async def slow_turn_start(
            server: AppServer,
            method: str,
            raw_params: dict[str, Any],
            *,
            from_held: bool = False,
        ) -> DispatchResult:
            if method == starter and raw_params.get("sessionId") in held_back:
                reached.set()
                await may_go_on.wait()
            return await dispatch(server, method, raw_params, from_held=from_held)

        monkeypatch.setattr(AppServer, "_dispatch_to_root", slow_turn_start)
    async with _shared(listening) as shared:
        background = await _left_in_the_background(shared, tmp_path)
        taker = await shared.connect()
        own = await taker.start(tmp_path)
        held_back.add(own)
        try:
            # Do
            if when == "during the checks":
                taking = asyncio.create_task(taker.resume(background))
                await asyncio.wait_for(reached.wait(), _WAIT_S)
                await taker.start_turn(own)
                may_go_on.set()
                with pytest.raises(AppServerResponseError) as refused:
                    await taking
            else:
                starting = asyncio.create_task(_request_turn(taker, own, starter))
                try:
                    await asyncio.wait_for(reached.wait(), _WAIT_S)
                    with pytest.raises(AppServerResponseError) as refused:
                        await taker.resume(background)
                finally:
                    may_go_on.set()
                    await starting

            # Assert
            assert refused.value.error.code == ProtocolErrorCode.CONFLICT
            assert f"Session {own}, which this connection holds, is busy" in (
                refused.value.error.message
            )
            assert background in shared.parked()
            assert await _held_by(shared) == {background: False, own: True}
            await taker.notification("turn/started")
            assert await taker.status(own) == "running"
        finally:
            may_go_on.set()
            background_answer.set()
            own_answer.set()
            await taker.client.close()


@pytest.mark.asyncio
@pytest.mark.usefixtures("persistent_sessions")
@pytest.mark.parametrize("action", ["save", "cancel"])
async def test_finishing_a_queue_edit_keeps_the_session_from_being_let_go(
    action: str,
    model: respx.Route,
    listening: SharedServerSetup,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    background_answer, first_answer = asyncio.Event(), asyncio.Event()
    model.mock(
        side_effect=[
            _sse("Background", after=background_answer),
            _sse("First", after=first_answer),
            _sse("Queued"),
        ]
    )
    async with _shared(listening) as shared:
        background = await _left_in_the_background(shared, tmp_path)
        await _until(
            lambda: model.call_count == 1, "the background turn reaches the model"
        )
        taker = await shared.connect()
        try:
            # The first turn ends while the next prompt is being edited. Only
            # the edit hold keeps this unpaused queue from running.
            own = await taker.start(tmp_path)
            await taker.start_turn(own)
            await taker.notification("turn/started")
            item = await taker.enqueue(own, "later")
            edit: dict[str, Any] = {
                "sessionId": own,
                "queueItemId": item,
                "editId": str(uuid4()),
            }
            await taker.client.request("session/turn/queue/edit/start", edit)
            first_answer.set()
            await taker.notification("turn/completed")
            await _until_settled(shared, own)
            before = await taker.client.request(
                "session/turn/queue/read", {"sessionId": own}
            )
            assert not before["queue"]["paused"]
            assert before["queue"]["editing"]["queueItemId"] == item
            assert await taker.status(own) == "idle"

            if action == "save":
                (tmp_path / "note.txt").write_text("a note", encoding="utf-8")
                edit.update(
                    entries=_queue_entries("summarize @note.txt"), idempotencyKey="save"
                )

            # Race the take-back against the edit after dispatch has selected
            # the held session, without relying on file preparation timing.
            reached, proceed = asyncio.Event(), asyncio.Event()
            dispatch = AppServer._dispatch_backend_queued_edit

            async def slow_edit(
                root: SessionBackend, method: str, raw_params: dict[str, Any]
            ) -> SessionBackendResult[Any]:
                reached.set()
                await proceed.wait()
                return await dispatch(root, method, raw_params)

            monkeypatch.setattr(
                AppServer, "_dispatch_backend_queued_edit", staticmethod(slow_edit)
            )
            finishing = asyncio.create_task(
                taker.client.request(f"session/turn/queue/edit/{action}", edit)
            )
            try:
                await asyncio.wait_for(reached.wait(), _WAIT_S)
                refused = await taker.refused(
                    "session/resume", {"sessionId": background}
                )
            finally:
                proceed.set()
                await finishing

            assert refused.code == ProtocolErrorCode.CONFLICT
            assert (
                f"Session {own}, which this connection holds, is busy"
                in refused.message
            )
            assert background in shared.parked()
            assert await _held_by(shared) == {background: False, own: True}
            started = await taker.notification("turn/started")
            assert started["sessionId"] == own
            assert started["turn"]["queueItemId"] == item
            completed = await taker.notification("turn/completed")
            assert completed["turn"]["id"] == started["turn"]["id"]
            assert completed["turn"]["status"] == "completed"
            assert model.call_count == 3
        finally:
            first_answer.set()
            background_answer.set()
            await taker.client.close()


@pytest.mark.asyncio
@pytest.mark.usefixtures("persistent_sessions")
async def test_a_session_being_let_go_opens_elsewhere_once_released(
    model: respx.Route,
    listening: SharedServerSetup,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Another connection's resume of the session a take-back lets go waits
    for its lease rather than fail ``session_busy``.
    """
    answer = asyncio.Event()
    model.mock(side_effect=[_sse("Done", after=answer), _sse("Hi")])
    async with _shared(listening) as shared:
        background = await _left_in_the_background(shared, tmp_path)
        taker = await shared.connect()
        other = await shared.connect()
        try:
            own = await taker.start(tmp_path)
            await taker.start_turn(own)
            await taker.notification("turn/completed")
            await _until_settled(shared, own)
            letting_go, may_end = asyncio.Event(), asyncio.Event()
            let_go = AppServer._let_go_of_root

            async def slow_let_go(server: AppServer) -> None:
                root = server._root
                assert root is not None
                shutdown = root.shutdown

                async def slow_shutdown() -> None:
                    letting_go.set()
                    await may_end.wait()
                    await shutdown()

                monkeypatch.setattr(root, "shutdown", slow_shutdown)
                await let_go(server)

            monkeypatch.setattr(AppServer, "_let_go_of_root", slow_let_go)
            taking = asyncio.create_task(taker.resume(background))
            await asyncio.wait_for(letting_go.wait(), _WAIT_S)

            # Do
            reopening = asyncio.create_task(other.resume(own))
            await asyncio.sleep(0.2)
            may_end.set()

            # Assert
            assert (await taking)["id"] == background
            assert (await reopening)["status"]["type"] == "idle"
        finally:
            answer.set()
            await other.client.close()
            await taker.client.close()


@pytest.mark.asyncio
@pytest.mark.usefixtures("persistent_sessions")
@pytest.mark.parametrize("stop_old", [False, True])
async def test_a_stop_during_take_back_does_not_park_the_incoming_session(
    stop_old: bool,
    model: respx.Route,
    listening: SharedServerSetup,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    answer = asyncio.Event()
    model.mock(side_effect=[_sse("Done", after=answer)])
    async with _shared(listening) as shared:
        background = await _left_in_the_background(shared, tmp_path)
        taker = await shared.connect()
        own = await taker.start(tmp_path)
        await taker.keep_running(own, True)

        # Dispatch the stop after releasing the old root but before attaching
        # the new one. It waits for the take-back to finish.
        between_roots, stopping = asyncio.Event(), asyncio.Event()
        take_over = _parked_sessions._take_over
        dispatch = AppServer._dispatch_request

        async def slow_take_over(*args: Any) -> None:
            between_roots.set()
            await asyncio.wait_for(stopping.wait(), _WAIT_S)
            await take_over(*args)

        async def observe_stop(
            server: AppServer, method: str, raw_params: dict[str, Any]
        ) -> DispatchResult:
            if method == "session/stop":
                stopping.set()
            return await dispatch(server, method, raw_params)

        # Check at the wire boundary: by the time the client reads the reply,
        # closing the connection could already have released the lease.
        held_at_reply: list[bool] = []
        send = SocketJsonRpcTransport.send

        async def observe_reply(
            transport: SocketJsonRpcTransport, message: dict[str, Any]
        ) -> None:
            if message.get("result") == {"closed": True}:
                held_at_reply.append(_held(_lease(tmp_path, background)))
            await send(transport, message)

        monkeypatch.setattr(SocketJsonRpcTransport, "send", observe_reply)
        monkeypatch.setattr(_parked_sessions, "_take_over", slow_take_over)
        monkeypatch.setattr(AppServer, "_dispatch_request", observe_stop)
        taking = asyncio.create_task(taker.resume(background))
        try:
            await asyncio.wait_for(between_roots.wait(), _WAIT_S)
            if stop_old:
                refused = await taker.refused("session/stop", {"sessionId": own})
                assert refused.code == ProtocolErrorCode.NOT_FOUND
            else:
                stopped = await taker.client.request(
                    "session/stop", {"sessionId": background}
                )
                assert stopped == {"closed": True}
                assert held_at_reply == [False]
            assert (await taking)["id"] == background
            await _until(
                lambda: (
                    background in shared.parked()
                    or not _held(_lease(tmp_path, background))
                ),
                "the connection closes",
            )
            assert background not in shared.parked()
            assert not _held(_lease(tmp_path, background))
        finally:
            stopping.set()
            answer.set()
            await taker.client.close()
            await asyncio.gather(taking, return_exceptions=True)


@pytest.mark.asyncio
@pytest.mark.usefixtures("persistent_sessions")
@pytest.mark.parametrize("keep", [True, False])
async def test_the_switch_keeps_its_value_across_a_take_back(
    keep: bool, model: respx.Route, listening: SharedServerSetup, tmp_path: Path
) -> None:
    """The taker's own switch, set before, applies to the session it took
    back when it goes away in turn.
    """
    answer = asyncio.Event()
    model.mock(side_effect=[_sse("Done", after=answer)])
    async with _shared(listening) as shared:
        background = await _left_in_the_background(shared, tmp_path)
        taker = await shared.connect()
        own = await taker.start(tmp_path)
        await taker.keep_running(own, keep)
        await taker.resume(background)

        # Do
        await taker.go("crash")

        # Assert
        if keep:
            await _until(lambda: background in shared.parked(), "it is parked again")
            answer.set()
            await _until(lambda: not shared.parked(), "the session stops")
            assert (await _resumed_status(shared, background))["type"] == "idle"
        else:
            await _until(
                lambda: not _held(_lease(tmp_path, background)), "it is released"
            )
            assert shared.parked() == set()
            assert (await _resumed_status(shared, background))["type"] == "running"
            answer.set()


# ``server/closing`` (VIBE-7268).


@pytest.mark.asyncio
@pytest.mark.parametrize("reason", ["stop", "signal"])
async def test_each_client_hears_why_the_server_closes_before_its_end_of_stream(
    reason: Literal["stop", "signal"], listening: SharedServerSetup
) -> None:
    async with _shared(listening) as shared:
        clients = [await shared.connect(), await shared.connect()]

        # Do
        shared.listener.stop(reason)

        # Assert: once each, then the end of its stream.
        for client in clients:
            heard: list[tuple[str, Any]] = []
            with pytest.raises(AppServerConnectionClosed):
                async with asyncio.timeout(_WAIT_S):
                    async for message in client.client.incoming():
                        if isinstance(message, Notification):
                            heard.append((message.method, message.params))
            assert [
                params for method, params in heard if method == "server/closing"
            ] == [{"reason": reason}]
            assert heard[-1][0] == "server/closing"
            await client.client.close()


async def _cuts(client: _Client) -> list[dict[str, Any]]:
    response = await client.client.request("session/cut/read", {})
    return response["sessions"]


def _record(tmp_path: Path, session_id: str) -> Path:
    return (
        tmp_path / "sessions" / "active" / "background-sessions" / f"{session_id}.json"
    )


@pytest.mark.asyncio
@pytest.mark.usefixtures("persistent_sessions")
@pytest.mark.parametrize("keep", [False, True])
@pytest.mark.parametrize(
    ("call", "kind"), [(_QUESTION_CALL, "user_input"), (_BASH_CALL, "approval")]
)
async def test_lost_while_waiting_offers_the_saved_turn_until_recovery(
    keep: bool,
    call: dict[str, Any],
    kind: str,
    model: respx.Route,
    listening: SharedServerSetup,
    tmp_path: Path,
) -> None:
    model.mock(side_effect=[_sse("", [call]), _sse("Done")])
    async with _shared(listening) as shared:
        reader = await shared.connect()
        client = await shared.connect()
        session_id = await client.start(tmp_path)
        await client.keep_running(session_id, keep)
        await client.start_turn(session_id)
        assert await client.wait_on_a_callback() == kind
        await client.go("crash")
        await _until(lambda: not _held(_lease(tmp_path, session_id)), "it is released")

        [cut] = await _cuts(reader)
        path = _record(tmp_path, session_id)
        assert path.parent.stat().st_mode & 0o777 == 0o700
        assert json.loads(path.read_bytes()) == {
            "kind": "stopped",
            "at": cut["at"],
            "build": IN_PROCESS_BUILD,
            "cwd": str(tmp_path),
        }
        assert cut == {
            "sessionId": session_id,
            "title": "go",
            "cwd": str(tmp_path),
            "kind": "stopped",
            "at": cut["at"],
        }
        assert await _cuts(reader) == [cut]
        assert not _held(_lease(tmp_path, session_id))
        assert await _resumed_asks_again(shared, session_id) == kind
        assert not path.exists()
        await reader.go("quit")


class _GatedTree:
    def __init__(self) -> None:
        self.spawned = False
        self.child_started = asyncio.Event()
        self.root_waits = asyncio.Event()
        self.finish_child = asyncio.Event()
        self.finish_root = asyncio.Event()

    async def start(self, client: _Client, cwd: Path, *, keep: bool) -> str:
        started = await client.client.request(
            "session/start", {"agentConfig": {"cwd": str(cwd)}}
        )
        session_id = started["state"]["session"]["id"]
        await client.keep_running(session_id, keep)
        await client.start_turn(session_id)
        await asyncio.wait_for(self.child_started.wait(), _WAIT_S)
        await asyncio.wait_for(self.root_waits.wait(), _WAIT_S)
        return session_id

    async def __call__(self, action: Any, *_args: Any, **_kwargs: Any) -> Any:
        if action.turn_id is not None and action.turn_id.startswith("child-"):
            self.child_started.set()
            await self.finish_child.wait()
        elif not self.spawned:
            self.spawned = True
            return _completion(
                action,
                "run_typescript",
                json.dumps({"code": spawn_only("checker", "Go")}),
            )
        else:
            self.root_waits.set()
            await self.finish_root.wait()
        return _completion(action, text="done")


@pytest.mark.asyncio
@pytest.mark.usefixtures("persistent_sessions")
@pytest.mark.parametrize("exhaust", ["root", "child"])
async def test_one_exhausted_turn_excludes_the_whole_cut_tree(
    exhaust: str,
    listening: SharedServerSetup,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    tree = _GatedTree()
    monkeypatch.setattr(_local_actions, "execute_completion", tree)
    async with _shared(listening) as shared:
        reader = await shared.connect()
        client = await shared.connect(account="owner")
        session_id = await tree.start(client, tmp_path, keep=False)
        await client.go("crash")
        await _until(lambda: not _held(_lease(tmp_path, session_id)), "tree released")
        [cut] = await _cuts(reader)
        assert cut["sessionId"] == session_id

        owner = await shared.connect(account="owner")
        listed = await owner.client.request("session/list", {"interrupted": True})
        assert [row["id"] for row in listed["items"]] == [session_id]
        store = tmp_path / "sessions"
        root = UnifiedSessionStore(store, session_id)
        saved = root.load()
        assert attempts.interrupted_turn_id(saved) is not None
        assert saved.runtime_state.subagents is not None
        [child] = saved.runtime_state.subagents.children.values()
        child_store = UnifiedSessionStore(store, child.child_session_id)
        assert attempts.interrupted_turn_id(child_store.load()) is not None
        member = root if exhaust == "root" else child_store
        turn_id = attempts.interrupted_turn_id(member.load())
        assert turn_id is not None
        for _ in range(attempts.MAX_RECOVERY_ATTEMPTS):
            attempts.record_recovery_attempt(member.session_root, turn_id)
        listed = await owner.client.request("session/list", {"interrupted": True})
        assert listed["items"] == []
        assert await _cuts(reader) == []
        await owner.go("quit")
        await reader.go("quit")


@pytest.mark.asyncio
@pytest.mark.usefixtures("persistent_sessions")
@pytest.mark.parametrize(
    ("park", "keep", "child_first"),
    [
        (True, True, False),
        (True, True, True),
        (False, False, False),
        (False, True, False),
    ],
)
async def test_cut_follows_the_whole_tree_without_extending_parking(
    *,
    park: bool,
    keep: bool,
    child_first: bool,
    listening: SharedServerSetup,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    tree = _GatedTree()
    monkeypatch.setattr(_local_actions, "execute_completion", tree)
    async with _shared(listening) as shared:
        reader = await shared.connect()
        client = await shared.connect()
        session_id = await tree.start(client, tmp_path, keep=keep)
        path = _record(tmp_path, session_id)
        if park:
            await client.go("crash")
            await _until(lambda: session_id in shared.parked(), "parked")
            assert json.loads(path.read_bytes())["kind"] == "kept"
            assert await _cuts(reader) == []
        if child_first:
            tree.finish_child.set()
            async with asyncio.timeout(_WAIT_S):
                while True:
                    state = (
                        await reader.client.request(
                            "session/read", {"sessionId": session_id}
                        )
                    )["state"]
                    if any(
                        c["status"]["type"] == "idle" for c in state["childSessions"]
                    ):
                        break
                    await asyncio.sleep(0.02)
        tree.finish_root.set()
        if not park:
            await client.notification("turn/completed")
            await _until(
                lambda: not runs_a_turn(shared.services.open_sessions), "root settled"
            )
            await client.go("quit")
        await _until(
            lambda: not _held(_lease(tmp_path, session_id)), "the root is released"
        )
        assert not shared.parked()
        if child_first:
            assert not path.exists()
            assert await _cuts(reader) == []
        else:
            assert list(path.parent.glob("*.json")) == [path]
            assert json.loads(path.read_bytes())["kind"] == "stopped"
            [cut] = await _cuts(reader)
            assert (cut["sessionId"], cut["kind"]) == (session_id, "stopped")
        tree.finish_child.set()
        await reader.go("quit")


async def _left_stopped(
    shared: _Shared, tmp_path: Path, *, account: str | None = None
) -> str:
    client = await shared.connect(account=account)
    session_id = await client.start(tmp_path)
    await client.start_turn(session_id)
    await client.go("crash")
    await _until(
        lambda: not _held(_lease(tmp_path, session_id)), "the session is released"
    )
    return session_id


@pytest.mark.asyncio
@pytest.mark.usefixtures("persistent_sessions")
@pytest.mark.parametrize("account", ["owner", None])
async def test_view_that_resumes_a_saved_turn_clears_the_offer(
    account: str | None,
    model: respx.Route,
    listening: SharedServerSetup,
    tmp_path: Path,
) -> None:
    model.mock(side_effect=[_sse("", [_QUESTION_CALL])])
    async with _shared(listening) as shared:
        client = await shared.connect(account=account)
        session_id = await client.start(tmp_path)
        await client.start_turn(session_id)
        assert await client.wait_on_a_callback() == "user_input"
        await client.go("crash")
        await _until(lambda: not _held(_lease(tmp_path, session_id)), "released")
        path = _record(tmp_path, session_id)
        assert path.exists()
        viewer = await shared.connect(account=account)
        await viewer.resume(session_id, viewing=True)
        assert await viewer.wait_on_a_callback() == "user_input"
        assert not path.exists()
        await viewer.client.request("session/stop", {"sessionId": session_id})
        await viewer.client.close()


@pytest.mark.asyncio
@pytest.mark.usefixtures("persistent_sessions")
@pytest.mark.parametrize("method", ["session/resume", "session/continue", "view"])
async def test_releasing_another_owners_unrecovered_turn_preserves_the_offer(
    method: str, model: respx.Route, listening: SharedServerSetup, tmp_path: Path
) -> None:
    model.mock(side_effect=[_sse("Done", after=asyncio.Event())])
    async with _shared(listening) as shared:
        session_id = await _left_stopped(shared, tmp_path, account="owner")
        path = _record(tmp_path, session_id)
        before = path.read_bytes()
        reader = await shared.connect()
        [cut] = await _cuts(reader)
        visitor = await shared.connect(account="other")
        if method == "session/continue":
            await visitor.client.request(
                method, {"agentConfig": {"cwd": str(tmp_path)}}
            )
        else:
            await visitor.resume(session_id, viewing=method == "view")
        assert await _cuts(reader) == []
        assert path.read_bytes() == before
        await visitor.client.request("session/stop", {"sessionId": session_id})
        await visitor.client.close()
        assert path.read_bytes() == before
        assert await _cuts(reader) == [cut]
        other = await shared.connect(account="other")
        opened = await other.client.request("session/resume", {"sessionId": session_id})
        await other.client.request(
            "turn/interrupt",
            {
                "sessionId": session_id,
                "expectedTurnId": opened["state"]["turns"][-1]["id"],
            },
        )
        assert not path.exists()
        await other.client.request("session/stop", {"sessionId": session_id})
        await other.client.close()
        await reader.go("quit")


@pytest.mark.asyncio
@pytest.mark.usefixtures("persistent_sessions")
async def test_signal_preserves_kept_and_records_held_even_with_the_switch_on(
    model: respx.Route, listening: SharedServerSetup, tmp_path: Path
) -> None:
    model.mock(side_effect=[_sse("Done", after=asyncio.Event()) for _ in range(2)])
    async with _shared(listening) as shared:
        parked = await _left_in_the_background(shared, tmp_path)
        before = _record(tmp_path, parked).read_bytes()
        holder = await shared.connect()
        held = await holder.start(tmp_path)
        await holder.keep_running(held, True)
        await holder.start_turn(held)
        shared.listener.stop("signal")
        shared.listener.stop("stop")
        await asyncio.wait_for(asyncio.shield(shared.serving), _WAIT_S)
    assert _record(tmp_path, parked).read_bytes() == before
    assert json.loads(_record(tmp_path, held).read_bytes())["kind"] == "stopped"
    assert not _held(_lease(tmp_path, held))
    assert not _held(_lease(tmp_path, parked))


@pytest.mark.asyncio
@pytest.mark.usefixtures("persistent_sessions")
@pytest.mark.parametrize(
    "method", ["session/delete", "storage/sessions/delete", "session/resume"]
)
async def test_deletion_and_ending_a_left_turn_clear_the_cut(
    method: str, model: respx.Route, listening: SharedServerSetup, tmp_path: Path
) -> None:
    model.mock(side_effect=[_sse("Done", after=asyncio.Event())])
    async with _shared(listening) as shared:
        session_id = await _left_stopped(shared, tmp_path)
        path = _record(tmp_path, session_id)
        assert path.exists()
        reader = await shared.connect()
        if method == "session/resume":
            await reader.resume(session_id, interruptLeftTurn=True)
        elif method == "storage/sessions/delete":
            response = await reader.client.request(method, {"sessionIds": [session_id]})
            assert response["removed"] == [session_id]
        else:
            await reader.client.request(method, {"sessionId": session_id})
        assert not path.exists()
        await reader.go("quit")


@pytest.mark.asyncio
@pytest.mark.usefixtures("persistent_sessions")
async def test_cut_read_uses_user_store_even_while_holding_a_project_session(
    model: respx.Route, listening: SharedServerSetup, tmp_path: Path
) -> None:
    model.mock(side_effect=[_sse("Done", after=asyncio.Event()) for _ in range(2)])
    project = tmp_path / "project"
    folder = project / ".vibe"
    folder.mkdir(parents=True)
    store = tmp_path / "project-store"
    (folder / "config.toml").write_text(
        tomli_w.dumps({"session_logging": {"save_dir": str(store)}})
    )
    async with _shared(listening) as shared:
        user_id = await _left_stopped(shared, tmp_path)
        project_client = await shared.connect({
            "vars": {"MISTRAL_API_KEY": "test"},
            "cwd": str(project),
        })
        started = await project_client.client.request(
            "session/start",
            {"agentConfig": {"cwd": str(project), "trustWorkspace": True}},
        )
        session_id = started["state"]["session"]["id"]
        await project_client.start_turn(session_id)
        assert _held(store / "active" / f"{session_id}.lock")
        [cut] = await _cuts(project_client)
        assert cut["sessionId"] == user_id
        await project_client.go("crash")
        await _until(
            lambda: not _held(store / "active" / f"{session_id}.lock"),
            "project session released",
        )
        record = store / "active" / "background-sessions" / f"{session_id}.json"
        assert record.exists()
        reader = await shared.connect()
        assert await _cuts(reader) == [cut]
        assert record.exists()
        await reader.go("quit")


@pytest.mark.asyncio
@pytest.mark.usefixtures("persistent_sessions")
async def test_cut_read_follows_an_enforced_store(
    model: respx.Route, listening: SharedServerSetup, tmp_path: Path
) -> None:
    enforced = tmp_path / "enforced"
    store_cached_managed_config(
        managed_config_cache_key(VibeConfigSchema()),
        tomli_w.dumps({"session_logging": {"save_dir": str(enforced)}}),
    )
    model.mock(side_effect=[_sse("Done", after=asyncio.Event())])
    async with _shared(listening) as shared:
        client = await shared.connect()
        session_id = await client.start(tmp_path)
        await client.start_turn(session_id)
        lease = enforced / "active" / f"{session_id}.lock"
        assert _held(lease)
        await client.go("crash")
        await _until(lambda: not _held(lease), "the session is released")
        reader = await shared.connect()
        [cut] = await _cuts(reader)
        assert cut["sessionId"] == session_id
        await reader.go("quit")


@pytest.mark.asyncio
@pytest.mark.usefixtures("persistent_sessions")
async def test_cut_read_skips_live_and_unreadable_records_and_prunes_stale_records(
    model: respx.Route, listening: SharedServerSetup, tmp_path: Path
) -> None:
    model.mock(
        side_effect=[_sse("Done", after=asyncio.Event()) for _ in range(2)]
        + [_sse("Done")]
    )
    async with _shared(listening) as shared:
        first = await _left_stopped(shared, tmp_path)
        second = await _left_stopped(shared, tmp_path)
        finished = await shared.connect()
        done = await finished.start(tmp_path)
        await finished.start_turn(done)
        await finished.notification("turn/completed")
        await _until_settled(shared, done)
        await finished.go("quit")
        await _until(
            lambda: not _held(_lease(tmp_path, done)), "completed session released"
        )
        assert not _record(tmp_path, done).exists()
        record = _record(tmp_path, first)
        old = json.loads(record.read_bytes())
        old.update(
            kind="future",
            build="old-build",
            extra=True,
            cwd="outdated",
            at=old["at"] - 1000,
        )
        record.write_text(json.dumps(old))
        for stale in [done, "missing"]:
            _record(tmp_path, stale).write_bytes(record.read_bytes())
        broken = _record(tmp_path, "broken")
        broken.write_text("{")
        reader = await shared.connect()
        with _lease(tmp_path, first).open("a") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            assert [row["sessionId"] for row in await _cuts(reader)] == [second]
            assert record.exists()
        rows = await _cuts(reader)
        assert [row["sessionId"] for row in rows] == [second, first]
        assert rows[1]["kind"] == "future"
        assert rows[1]["cwd"] == str(tmp_path)
        assert broken.exists()
        assert not _record(tmp_path, done).exists()
        assert not _record(tmp_path, "missing").exists()
        record.write_text(json.dumps({**old, "at": 0}))
        assert await _cuts(reader) == rows[:1]
        assert not record.exists()
        await reader.go("quit")


@pytest.mark.asyncio
@pytest.mark.usefixtures("persistent_sessions")
async def test_deliberate_stop_while_waiting_makes_no_offer(
    model: respx.Route, listening: SharedServerSetup, tmp_path: Path
) -> None:
    model.mock(side_effect=[_sse("", [_QUESTION_CALL])])
    async with _shared(listening) as shared:
        client = await shared.connect()
        session_id = await client.start(tmp_path)
        await client.keep_running(session_id, True)
        await client.start_turn(session_id)
        assert await client.wait_on_a_callback() == "user_input"
        await client.client.request("session/stop", {"sessionId": session_id})
        await client.client.close()
        assert not _record(tmp_path, session_id).exists()


@pytest.mark.asyncio
@pytest.mark.usefixtures("persistent_sessions")
@pytest.mark.parametrize("keep", [True, False])
async def test_logging_disabled_writes_no_cut(
    *,
    keep: bool,
    config_dir: Path,
    model: respx.Route,
    listening: SharedServerSetup,
    tmp_path: Path,
) -> None:
    config_file = config_dir / "config.toml"
    config = tomllib.loads(config_file.read_text(encoding="utf-8"))
    config["session_logging"]["enabled"] = False
    config_file.write_text(tomli_w.dumps(config), encoding="utf-8")
    model.mock(side_effect=[_sse("Done", after=asyncio.Event())])
    async with _shared(listening) as shared:
        reader = await shared.connect()
        client = await shared.connect()
        session_id = await client.start(tmp_path)
        await client.keep_running(session_id, keep)
        await client.start_turn(session_id)
        await client.go("crash")
        await _until(lambda: shared.listener.clients == 1, "client gone")
        assert (session_id in shared.parked()) == keep
        assert await _cuts(reader) == []
        assert not _record(tmp_path, session_id).parent.exists()
        await reader.go("quit")


@pytest.mark.asyncio
@pytest.mark.usefixtures("persistent_sessions")
async def test_unwritable_cut_folder_never_prevents_stop(
    model: respx.Route, listening: SharedServerSetup, tmp_path: Path
) -> None:
    model.mock(side_effect=[_sse("Done", after=asyncio.Event())])
    async with _shared(listening) as shared:
        client = await shared.connect()
        session_id = await client.start(tmp_path)
        await client.start_turn(session_id)
        path = _record(tmp_path, session_id)
        path.parent.write_text("unchanged")
        await client.go("crash")
        await _until(
            lambda: not _held(_lease(tmp_path, session_id)), "session released"
        )
        assert path.parent.read_text() == "unchanged"
