"""Background sessions on the shared app server (VIBE-6433, VIBE-6434): each
connection's keep-running switch (``session/clientLoss/update``), read when
the connection ends without ``session/stop``, and the stop of a background
turn that waits for the user.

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
from vibe.app_server._channel_host import ChannelHost
from vibe.app_server._dispatch import DispatchResult
from vibe.app_server._parked_sessions import ParkedChannel
from vibe.app_server._process_services import ProcessServices
from vibe.app_server._released_session_gc import runs_a_turn
from vibe.app_server._runtime_host_port import TARGET_JOURNAL
from vibe.app_server._session_backend_port import TurnFacts
from vibe.app_server._shared_server import SharedServerSetup
from vibe.app_server._shared_serving import SharedListenerServer
from vibe.app_server._shared_sessions import read_open_sessions
from vibe.app_server._socket_transport import MAX_LINE_BYTES, SocketJsonRpcTransport
from vibe.app_server.client import AppServerClient
from vibe.app_server.protocol import (
    AppServerResponseError,
    ProtocolErrorCode,
    ServerRequest,
)
from vibe.app_server.server import AppServer
from vibe.app_server.transport import memory_transport_pair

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

    async def connect(self, environment: dict[str, Any] | None = None) -> _Client:
        reader, writer = await asyncio.open_unix_connection(
            os.fspath(self._path), limit=MAX_LINE_BYTES
        )
        writer.write(hello_line(IN_PROCESS_BUILD, "connect"))
        await writer.drain()
        line = await asyncio.wait_for(reader.readline(), _WAIT_S)
        assert b'"ok":true' in line.replace(b" ", b""), line
        client = _Client(reader, writer)
        await client.initialize(environment)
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
            shared = _Shared(services, listener, setup)
            try:
                yield shared
            finally:
                listener.stop()
                await asyncio.wait_for(shared.serving, _WAIT_S)
    finally:
        await services.close()


class _Client:
    """A CLI's connection to the shared server, past its hello."""

    def __init__(
        self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter
    ) -> None:
        self._writer = writer
        self.client = AppServerClient(SocketJsonRpcTransport(reader, writer))

    async def initialize(self, environment: dict[str, Any] | None) -> None:
        params: dict[str, Any] = {
            "clientInfo": {"name": "background-test", "version": "1"},
            "capabilities": {"callbackKinds": ["user_input", "approval"]},
        }
        if environment is not None:
            params["environment"] = environment
        await self.client.request("initialize", params)
        await self.client.notify("initialized", {})

    async def start(self, cwd: Path) -> str:
        started = await self.client.request(
            "session/start",
            {
                "agentConfig": {
                    "cwd": str(cwd),
                    "enabledTools": ["ask_user_question", "bash", "read_file"],
                }
            },
        )
        return started["state"]["session"]["id"]

    async def start_turn(self, session_id: str) -> None:
        await self.client.request(
            "turn/start",
            {"sessionId": session_id, "message": [{"type": "text", "text": "go"}]},
        )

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
        return await client.wait_on_a_callback()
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
    # Prepare: a turn that would run until the model answers.
    model.mock(side_effect=[_sse("Done", after=asyncio.Event())])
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
        shared.listener.stop("stop")
        await asyncio.wait_for(asyncio.shield(shared.serving), _WAIT_S)
        took = time.monotonic() - started

    # Assert
    assert not _held(_lease(tmp_path, session_id))
    assert took < 5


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
async def test_a_background_turn_that_starts_waiting_for_the_user_is_stopped(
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
        await client.go("crash")
        await _until(lambda: session_id in shared.parked(), "the session is parked")

        # Do
        ask.set()

        # Assert: nobody may answer it, so it stops, resumable.
        await _until(lambda: not shared.parked(), "the session stops")
        await _until(lambda: not _held(_lease(tmp_path, session_id)), "it is released")
        assert not runs_a_turn(shared.services.open_sessions)
        assert not (tmp_path / "made-in-the-background").exists()
        assert await _resumed_asks_again(shared, session_id) == kind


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

            # Do
            await client_side.close()

            # Assert
            await _until(
                lambda: session_id in services.open_sessions.parked_sessions(),
                "the session is parked",
            )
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
