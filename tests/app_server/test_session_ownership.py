"""Session ownership on the shared app server (ADR 0023): only the connection
holding a session writes to it.
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
import json
import os
from pathlib import Path
import socket
from typing import Any, Protocol, cast, runtime_checkable

import httpx
import pytest
import respx

from tests.app_server.test_interrupted_session_listing import _persist_sessions
from tests.app_server.test_server_reopens_loop_sessions import _prompts
from tests.constants import (
    CHAT_COMPLETIONS_PATH,
    CONNECTORS_BOOTSTRAP_PATH,
    MISTRAL_BASE_URL,
)
from tests.stubs.mistral_responses import mistral_sse_payload
from vibe.app_server import _session_ownership, server as server_module
from vibe.app_server._channel_host import ChannelHost
from vibe.app_server._dispatch import RequestFailure
from vibe.app_server._left_turns import LeftTurn, LeftTurnsRead
from vibe.app_server._open_sessions import OpenSessions
from vibe.app_server._process_services import ProcessServices
from vibe.app_server._session_ownership import (
    HolderLabel,
    describe_client,
    is_write,
    parse_ps_line,
)
from vibe.app_server._session_peer_routing import answer_held_session
from vibe.app_server._socket_transport import SocketJsonRpcTransport
from vibe.app_server._turns_in_flight_peers import TurnsInFlightPeers
from vibe.app_server.client import AppServerClient
from vibe.app_server.protocol import (
    AppServerResponseError,
    ProtocolErrorCode,
    ServerRequest,
    TurnInFlightEntry,
    TurnsInFlightReadResponse,
)
from vibe.app_server.server import AppServer
from vibe.app_server.transport import CONNECTION_RESYNC_METHOD, memory_transport_pair

_WAIT_S = 10
_HOLDER_PID = 4242
_LINE_LIMIT = 16 * 1024 * 1024


def test_every_request_naming_a_session_is_a_write_unless_listed() -> None:
    assert not is_write("events/read", {})
    assert not is_write("session/read", {})
    assert not is_write("session/turnsInFlight/read", {})
    assert not is_write("session/scratchpad/read", {})
    assert not is_write("session/rename", {})
    assert not is_write("session/archive", {"requireIdle": True})
    assert is_write("session/archive", {})
    assert is_write("session/archive", {"requireIdle": False})
    assert is_write("turn/start", {})
    assert is_write("callback/result", {})
    assert is_write("session/pendingCallback/answer", {})
    assert is_write("session/resume", {})
    # A method the list does not know is a write.
    assert is_write("session/somethingNew", {})


def test_the_holder_label_comes_from_ps() -> None:
    mac = parse_ps_line(7, "ttys003  /Applications/Vibe CLI/bin/vibe-rs\n")
    linux = parse_ps_line(7, "pts/2    vibe-rs\n")
    detached = parse_ps_line(7, "??       /usr/local/bin/vibe-rs\n")

    assert mac == HolderLabel(7, executable="vibe-rs", terminal="ttys003")
    assert linux == HolderLabel(7, executable="vibe-rs", terminal="pts/2")
    assert detached == HolderLabel(7, executable="vibe-rs", terminal=None)
    # ``ucomm``: the name alone, padded.
    assert parse_ps_line(7, "ttys004  vibe-rs         \n") == HolderLabel(
        7, executable="vibe-rs", terminal="ttys004"
    )
    assert parse_ps_line(7, "") == HolderLabel(7)
    assert mac.wire() == {
        "clientPid": 7,
        "executable": "vibe-rs",
        "terminal": "ttys003",
    }


class _HangingPs:
    """A ``ps`` that never answers, and is gone when killed late."""

    def __init__(self, *, gone: bool = False) -> None:
        self.returncode: int | None = None
        self.killed = False
        self._gone = gone

    async def communicate(self) -> tuple[bytes, bytes]:
        await asyncio.Event().wait()
        raise AssertionError("unreachable")

    def kill(self) -> None:
        if self._gone:
            raise ProcessLookupError
        self.killed = True

    async def wait(self) -> int:
        self.returncode = -9
        return -9


def _ps_is(monkeypatch: pytest.MonkeyPatch, ps: _HangingPs) -> None:
    async def spawn(*_args: object, **_kwargs: object) -> _HangingPs:
        return ps

    monkeypatch.setattr(asyncio, "create_subprocess_exec", spawn)


@pytest.mark.asyncio
async def test_a_cancelled_label_lookup_leaves_no_ps_behind(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ps = _HangingPs()
    _ps_is(monkeypatch, ps)
    lookup = asyncio.create_task(describe_client(_HOLDER_PID))
    await asyncio.sleep(0.05)

    lookup.cancel()
    with pytest.raises(asyncio.CancelledError):
        await lookup

    assert ps.killed
    assert ps.returncode is not None


@pytest.mark.asyncio
async def test_a_ps_gone_as_the_label_lookup_times_out_gives_the_pid_alone(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _ps_is(monkeypatch, _HangingPs(gone=True))
    monkeypatch.setattr(_session_ownership, "_DESCRIBE_TIMEOUT_S", 0.05)

    assert await describe_client(_HOLDER_PID) == HolderLabel(_HOLDER_PID)


class _Holder:
    def __init__(self, session_id: str, label: HolderLabel | None) -> None:
        self._session_id = session_id
        self._label = label

    def holds_session(self, session_id: str) -> bool:
        return session_id == self._session_id

    async def holder_label(self) -> HolderLabel | None:
        return self._label

    def holding_owner(self) -> None:
        return None

    def held_root(self) -> None:
        return None


class _Parked:
    def keeps_running(self) -> bool:
        return True

    def runs_turn(self) -> bool:
        return True

    async def stop(self) -> None:
        pass

    def owner(self) -> None:
        return None

    def root(self) -> None:
        return None


def _reason(failure: RequestFailure | None) -> object:
    assert failure is not None
    assert failure.code is ProtocolErrorCode.CONFLICT
    assert isinstance(failure.data, dict)
    return failure.data["reason"]


@pytest.mark.asyncio
async def test_open_sessions_name_the_holder_of_a_session_only_when_enforced() -> None:
    sessions = OpenSessions()
    holder = _Holder("held", HolderLabel(_HOLDER_PID, "vibe-rs", "ttys001"))
    asker = _Holder("mine", HolderLabel(1))
    sessions.add_channel(holder)
    sessions.add_channel(asker)

    assert await sessions.ownership_refusal("held", asker=asker) is None
    sessions.enforce_ownership()

    refused = await sessions.ownership_refusal("held", asker=asker)
    assert _reason(refused) == "held_by_another_connection"
    assert refused is not None
    assert isinstance(refused.data, dict)
    assert refused.data["holder"] == {
        "clientPid": _HOLDER_PID,
        "executable": "vibe-rs",
        "terminal": "ttys001",
    }
    assert await sessions.ownership_refusal("held", asker=holder) is None
    # A session no channel here has open: opening it is no take-over.
    assert await sessions.ownership_refusal("stored", asker=asker) is None


@pytest.mark.asyncio
async def test_a_session_open_with_no_holder_refuses_every_write() -> None:
    sessions = OpenSessions()
    sessions.enforce_ownership()
    sessions.add_channel(_Holder("own", None))
    sessions.park("parked", _Parked())
    try:
        assert _reason(await sessions.ownership_refusal("own")) == "no_holder"
        assert _reason(await sessions.ownership_refusal("parked")) == "no_holder"
        with pytest.raises(RequestFailure) as refused:
            async with sessions.opening("parked"):
                pass
        assert _reason(refused.value) == "no_holder"
    finally:
        await sessions.close()


@pytest.mark.asyncio
async def test_another_process_may_read_a_held_session_but_not_write_to_it() -> None:
    sessions = OpenSessions()
    sessions.enforce_ownership()
    sessions.add_channel(_Holder("held", HolderLabel(_HOLDER_PID)))

    with pytest.raises(RequestFailure) as refused:
        await sessions.answer_held("held", "session/turn/enqueue", {})

    assert _reason(refused.value) == "held_by_another_connection"
    # The fake holder answers no read: the read is not refused.
    assert await sessions.answer_held("held", "session/read", {}) is None


@pytest.mark.asyncio
async def test_a_session_its_holder_is_closing_opens_once_let_go() -> None:
    sessions = OpenSessions()
    sessions.enforce_ownership()
    opened = asyncio.Event()

    async def open_it() -> None:
        async with sessions.opening("closing"):
            opened.set()

    with sessions.closing("closing"):
        opening = asyncio.create_task(open_it())
        await asyncio.sleep(0.05)
        # The holder still flushes and releases the session.
        assert not opened.is_set()
    await asyncio.wait_for(opening, _WAIT_S)

    assert opened.is_set()


class _ReleasingHolder(_Holder):
    """A holder that lets its session go while its label is looked up."""

    def __init__(self, session_id: str) -> None:
        super().__init__(session_id, HolderLabel(_HOLDER_PID))
        self.holding = True

    def holds_session(self, session_id: str) -> bool:
        return self.holding and super().holds_session(session_id)

    async def holder_label(self) -> HolderLabel | None:
        await asyncio.sleep(0)
        self.holding = False
        return await super().holder_label()


@pytest.mark.asyncio
async def test_a_holder_that_lets_go_while_its_label_is_read_refuses_nothing() -> None:
    # The first label runs ps, which can take seconds.
    sessions = OpenSessions()
    sessions.enforce_ownership()
    holder = _ReleasingHolder("s1")
    sessions.add_channel(holder)

    assert await sessions.ownership_refusal("s1", asker=object()) is None


class _Opener:
    """A channel that holds its session once its open is done."""

    def __init__(self, session_id: str) -> None:
        self._session_id = session_id
        self.holding = False
        self.answered: list[str] = []

    def holds_session(self, session_id: str) -> bool:
        return self.holding and session_id == self._session_id

    async def holder_label(self) -> HolderLabel | None:
        return HolderLabel(_HOLDER_PID)

    def holding_owner(self) -> None:
        return None

    def held_root(self) -> None:
        return None

    async def answer_held(
        self,
        session_id: str,
        method: str,
        _params: dict[str, Any],
        *,
        owner: Any = None,
    ) -> dict[str, Any] | None:
        if not self.holds_session(session_id):
            return None
        self.answered.append(method)
        return {"answered": method}


@pytest.mark.asyncio
async def test_a_write_asked_while_another_channel_opens_the_session_is_refused() -> (
    None
):
    # Checked once the open is done: it was free when asked.
    sessions = OpenSessions()
    sessions.enforce_ownership()
    opener = _Opener("s1")
    sessions.add_channel(opener)
    opened, release = asyncio.Event(), asyncio.Event()

    async def open_it() -> None:
        async with sessions.opening("s1"):
            opened.set()
            await release.wait()
            opener.holding = True

    opening = asyncio.create_task(open_it())
    await opened.wait()
    write = asyncio.create_task(
        sessions.answer_held("s1", "session/relocate", {"sessionId": "s1"})
    )
    await asyncio.sleep(0.05)
    release.set()
    await opening

    with pytest.raises(RequestFailure) as refused:
        await write
    assert _reason(refused.value) == "held_by_another_connection"
    assert opener.answered == []


@pytest.mark.asyncio
async def test_a_holder_opening_its_own_session_again_is_not_refused() -> None:
    sessions = OpenSessions()
    sessions.enforce_ownership()
    holder = _Holder("held", HolderLabel(_HOLDER_PID))
    sessions.add_channel(holder)

    async with sessions.opening("held", asker=holder):
        pass
    with pytest.raises(RequestFailure):
        async with sessions.opening("held"):
            pass


class _Client:
    """One connection to a shared-mode host."""

    def __init__(self, host: ChannelHost, channel_id: str, client_pid: int) -> None:
        client_side, server_side = memory_transport_pair()

        async def serve() -> None:
            await host.serve(server_side, channel_id=channel_id, client_pid=client_pid)

        self.transport = client_side
        self.client = AppServerClient(client_side, run_peer=serve)

    async def initialize(self, **params: Any) -> None:
        await self.client.request(
            "initialize",
            {
                "clientInfo": {"name": "ownership-test", "version": "1"},
                "capabilities": {"callbackKinds": ["user_input"]},
                **params,
            },
        )
        await self.client.notify("initialized", {})

    async def start(self, **agent_config: Any) -> str:
        started = await self.client.request(
            "session/start", {"agentConfig": agent_config}
        )
        return started["state"]["session"]["id"]

    async def refused(self, method: str, params: dict[str, Any]) -> dict[str, Any]:
        with pytest.raises(AppServerResponseError) as refused:
            await self.client.request(method, params)
        error = refused.value.error
        assert error.code == ProtocolErrorCode.CONFLICT, error
        assert isinstance(error.data, dict)
        return error.data


@asynccontextmanager
async def _shared_host(
    *, enforced: bool = True
) -> AsyncIterator[tuple[ProcessServices, ChannelHost]]:
    pytest.importorskip("mistralai_vibe_local_harness.vibe")
    services = ProcessServices.create()
    if enforced:
        services.open_sessions.enforce_ownership()
    try:
        async with ChannelHost(
            services,
            additional_builtin_plugin_roots=(),
            transport_kind="local_socket",
            park_on_client_loss=False,
        ) as host:
            yield services, host
    finally:
        await services.close()


@pytest.mark.asyncio
@pytest.mark.usefixtures("fake_model_config")
async def test_another_connection_renames_but_cannot_write(tmp_path: Path) -> None:
    async with _shared_host() as (_services, host):
        holder = _Client(host, "1", os.getpid())
        other = _Client(host, "2", os.getpid())
        await holder.initialize()
        # The reserved field is accepted, and ignored.
        await other.initialize(holdToken="reserved")
        session_id = await holder.start(cwd=str(tmp_path))
        try:
            # A holder-routed metadata change passes.
            await other.client.request(
                "session/rename", {"sessionId": session_id, "title": "Renamed"}
            )

            # Writes are refused, naming the holder.
            message = [{"type": "text", "text": "hi"}]
            turn = await other.refused(
                "turn/start", {"sessionId": session_id, "message": message}
            )
            assert turn["reason"] == "held_by_another_connection"
            assert turn["holder"]["clientPid"] == os.getpid()
            archive = await other.refused(
                "session/archive", {"sessionId": session_id, "archived": True}
            )
            assert archive["reason"] == "held_by_another_connection"
            # Refused, its connection stays open: the requests below are answered.
            stop = await other.refused("session/stop", {"sessionId": session_id})
            assert stop["reason"] == "held_by_another_connection"

            # A second open is refused before it reaches the store.
            resume = await other.refused("session/resume", {"sessionId": session_id})
            assert resume["reason"] == "held_by_another_connection"
            # A fork of it too, before it touches the live session.
            fork = await other.refused("session/fork", {"sourceSessionId": session_id})
            assert fork["reason"] == "held_by_another_connection"
            assert fork["holder"] == turn["holder"]
            # Its holder opening it again is not refused for itself.
            await holder.client.request("session/resume", {"sessionId": session_id})

            # The holder still writes.
            stopped = await holder.client.request(
                "session/stop", {"sessionId": session_id}
            )
            assert stopped == {"closed": True}
        finally:
            await holder.client.close()
            await other.client.close()


@pytest.mark.asyncio
@pytest.mark.usefixtures("fake_model_config")
async def test_another_connection_s_scratchpad_read_is_not_refused_as_a_write(
    tmp_path: Path,
) -> None:
    """The ownership gate lets it through as it lets `session/context/read`: the
    answer is the one a connection without the session gets, not a refusal
    naming the holder.
    """
    async with _shared_host() as (_services, host):
        holder = _Client(host, "1", os.getpid())
        other = _Client(host, "2", os.getpid())
        await holder.initialize()
        await other.initialize()
        session_id = await holder.start(cwd=str(tmp_path))
        try:
            errors = []
            for method in ("session/context/read", "session/scratchpad/read"):
                with pytest.raises(AppServerResponseError) as answered:
                    await other.client.request(method, {"sessionId": session_id})
                errors.append(answered.value.error)

            context_error, scratchpad_error = errors
            # An ownership refusal names its reason and the holder.
            assert scratchpad_error.data is None
            assert scratchpad_error == context_error
        finally:
            await holder.client.close()
            await other.client.close()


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


@pytest.fixture
def model(respx_mock: respx.MockRouter) -> None:
    respx_mock.get(f"{MISTRAL_BASE_URL}{CONNECTORS_BOOTSTRAP_PATH}").mock(
        return_value=httpx.Response(200, json={"connectors": []})
    )
    respx_mock.get(f"{MISTRAL_BASE_URL}/v1/users/me").mock(
        return_value=httpx.Response(401)
    )
    respx_mock.get("https://console.mistral.ai/api/vibe/whoami").mock(
        return_value=httpx.Response(401)
    )
    respx_mock.post(f"{MISTRAL_BASE_URL}{CHAT_COMPLETIONS_PATH}").mock(
        return_value=httpx.Response(
            200,
            stream=httpx.ByteStream(stream=mistral_sse_payload("", [_QUESTION_CALL])),
            headers={"Content-Type": "text/event-stream"},
        )
    )


async def _wait_on_a_question(client: _Client, session_id: str) -> str:
    """The callback id of the question the session's turn asks."""
    await client.client.request(
        "turn/start",
        {"sessionId": session_id, "message": [{"type": "text", "text": "ask me"}]},
    )
    async with asyncio.timeout(_WAIT_S):
        async for message in client.client.incoming():
            if isinstance(message, ServerRequest) and message.method == "callback/call":
                params = cast(dict[str, Any], message.params)
                callback_id = params["callback"]["callbackId"]
                await client.client.respond(message.id, {"callbackId": callback_id})
                assert isinstance(callback_id, str)
                return callback_id
    raise AssertionError("No question asked")


@pytest.mark.asyncio
@pytest.mark.usefixtures("model")
async def test_a_short_id_of_a_held_session_is_refused_as_its_full_id_is() -> None:
    """`vibe --resume <short id>` in another terminal takes no held session over."""
    async with _shared_host() as (_services, host):
        holder = _Client(host, "1", os.getpid())
        other = _Client(host, "2", os.getpid())
        await holder.initialize()
        await other.initialize()
        try:
            session_id = await holder.start(enabledTools=["ask_user_question"])
            await _wait_on_a_question(holder, session_id)

            resume = await other.refused(
                "session/resume", {"sessionId": session_id[-8:]}
            )

            assert resume["reason"] == "held_by_another_connection"
        finally:
            await holder.client.close()
            await other.client.close()


@pytest.mark.asyncio
@pytest.mark.usefixtures("model")
async def test_another_connection_reads_but_neither_lists_nor_answers_callbacks() -> (
    None
):
    async with _shared_host() as (_services, host):
        holder = _Client(host, "1", os.getpid())
        other = _Client(host, "2", os.getpid())
        await holder.initialize()
        await other.initialize()
        try:
            session_id = await holder.start(enabledTools=["ask_user_question"])
            callback_id = await _wait_on_a_question(holder, session_id)

            # A read passes: the turn saved the session.
            read = await other.client.request("session/read", {"sessionId": session_id})
            assert read["state"]["session"]["id"] == session_id

            # Every terminal without an account shares one owner: still, only
            # the holder lists its callbacks.
            listed_by_holder = await holder.client.request(
                "session/pendingCallbacks/read", {}
            )
            listed_by_other = await other.client.request(
                "session/pendingCallbacks/read", {}
            )
            assert [entry["sessionId"] for entry in listed_by_holder["entries"]] == [
                session_id
            ]
            assert listed_by_other["entries"] == []

            answer = {
                "sessionId": session_id,
                "callbackId": callback_id,
                "kind": "user_input",
                "output": {
                    "type": "user_input",
                    "result": {"answers": [{"question": "Ship it?", "answer": "Yes"}]},
                },
            }
            refused = await other.refused("session/pendingCallback/answer", answer)
            assert refused["reason"] == "held_by_another_connection"

            # A continue that picks it, the latest session here, is refused
            # before it opens it.
            continued = await other.refused("session/continue", {"agentConfig": {}})
            assert continued["reason"] == "held_by_another_connection"
            assert continued["holder"]["clientPid"] == os.getpid()

            # An owner-wide interrupt from another connection leaves it alone,
            # answered as running elsewhere.
            interrupted = await other.client.request(
                "session/turnsInFlight/interrupt", {}
            )
            assert interrupted["sessions"] == [
                {
                    "sessionId": session_id,
                    "holder": "client",
                    "outcome": "running_elsewhere",
                }
            ]
            listed_again = await holder.client.request(
                "session/pendingCallbacks/read", {}
            )
            assert len(listed_again["entries"]) == 1
        finally:
            await holder.client.close()
            await other.client.close()


@pytest.mark.asyncio
@pytest.mark.usefixtures("model")
async def test_an_interrupt_answers_another_connection_s_turn_running_elsewhere() -> (
    None
):
    account = {"organizationId": "org", "workspaceId": "ws", "userId": "me"}
    async with _shared_host() as (_services, host):
        first = _Client(host, "1", os.getpid())
        second = _Client(host, "2", os.getpid())
        await first.initialize(account=account)
        await second.initialize(account=account)
        try:
            mine = await first.start(enabledTools=["ask_user_question"])
            theirs = await second.start(enabledTools=["ask_user_question"])
            await _wait_on_a_question(first, mine)
            await _wait_on_a_question(second, theirs)
            listed = await first.client.request("session/turnsInFlight/read", {})
            assert {entry["sessionId"] for entry in listed["sessions"]} == {
                mine,
                theirs,
            }

            left = await first.client.request("session/leftTurns/interrupt", {})
            interrupted = await first.client.request(
                "session/turnsInFlight/interrupt", {}
            )

            assert left["turns"] == [
                {"sessionId": theirs, "outcome": "running_elsewhere"}
            ]
            outcomes = {
                entry["sessionId"]: entry["outcome"]
                for entry in interrupted["sessions"]
            }
            assert outcomes == {mine: "interrupted", theirs: "running_elsewhere"}
            # The other connection's turn still runs, its question still open.
            still = await second.client.request("session/pendingCallbacks/read", {})
            assert [entry["sessionId"] for entry in still["entries"]] == [theirs]
        finally:
            await first.client.close()
            await second.client.close()


@pytest.mark.asyncio
@pytest.mark.usefixtures("model")
async def test_a_connection_neither_answers_nor_interrupts_in_other_processes(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async with _shared_host() as (services, host):
        asked: list[str] = []
        peers = services.turns_in_flight_peers

        async def interrupt(*_args: object) -> tuple[list[object], list[object]]:
            asked.append("interrupt")
            return [], []

        async def answer_pending_callback(
            *_args: object,
        ) -> tuple[list[object], list[object]]:
            asked.append("pending_callback_answer")
            return [], []

        async def read(
            *_args: object,
        ) -> tuple[list[TurnsInFlightReadResponse], list[object]]:
            # Desktop runs a turn of the same owner.
            running = TurnInFlightEntry(
                session_id="desktop-session",
                title=None,
                holder="client",
                state="running",
            )
            return [TurnsInFlightReadResponse(status="listed", sessions=[running])], []

        monkeypatch.setattr(peers, "interrupt", interrupt)
        monkeypatch.setattr(peers, "answer_pending_callback", answer_pending_callback)
        monkeypatch.setattr(peers, "read", read)
        client = _Client(host, "1", os.getpid())
        await client.initialize()
        try:
            # A session no connection here holds: on Desktop, the process
            # holding it would be asked.
            answered = await client.client.request(
                "session/pendingCallback/answer",
                {
                    "sessionId": "held-by-another-process",
                    "callbackId": "callback-1",
                    "kind": "user_input",
                    "output": {"type": "user_input", "result": {"answers": []}},
                },
            )
            interrupted = await client.client.request(
                "session/turnsInFlight/interrupt", {}
            )

            assert answered["answered"] is False
            # Listed, and left to the process that runs it.
            assert interrupted["sessions"] == [
                {
                    "sessionId": "desktop-session",
                    "holder": "client",
                    "outcome": "running_elsewhere",
                }
            ]
            assert asked == []
        finally:
            await client.client.close()


class _SocketClient:
    """A client over a real socket, as the shared server serves one."""

    def __init__(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter):
        self._reader = reader
        self._writer = writer
        self._next_id = 0
        self.seen: list[dict[str, Any]] = []

    async def write(self, message: dict[str, Any]) -> None:
        self._writer.write(json.dumps({"jsonrpc": "2.0", **message}).encode() + b"\n")
        await self._writer.drain()

    async def read(self) -> dict[str, Any]:
        line = await asyncio.wait_for(self._reader.readline(), _WAIT_S)
        assert line, "the server ended the connection"
        message = json.loads(line)
        self.seen.append(message)
        return message

    async def request(self, method: str, params: dict[str, Any]) -> dict[str, Any]:
        self._next_id += 1
        request_id = f"c{self._next_id}"
        await self.write({"id": request_id, "method": method, "params": params})
        while True:
            message = await self.read()
            if message.get("id") == request_id and "method" not in message:
                assert "error" not in message, message
                return message["result"]
            await self.acknowledge(message)

    async def acknowledge(self, message: dict[str, Any]) -> None:
        """Takes a question without answering it: it stays open."""
        if message.get("method") == "callback/call":
            callback_id = message["params"]["callback"]["callbackId"]
            await self.write({
                "id": message["id"],
                "result": {"callbackId": callback_id},
            })


@pytest.mark.asyncio
@pytest.mark.usefixtures("model")
# A shared host, a session and a model turn, with a resync after every
# notification: 3 to 5 s on a loaded laptop, over the default 10 s on a loaded
# CI agent. Each read still fails after ``_WAIT_S``.
@pytest.mark.timeout(30)
async def test_a_resync_sends_the_open_callbacks_again() -> None:
    async with _shared_host() as (_services, host):
        server_side, client_side = socket.socketpair()
        reader, writer = await asyncio.open_connection(sock=server_side)
        # Every notification fills the backlog: each is followed by a resync.
        transport = SocketJsonRpcTransport(reader, writer, notification_backlog_bytes=1)
        serving = asyncio.create_task(
            host.serve(transport, channel_id="1", client_pid=os.getpid())
        )
        client = _SocketClient(
            *await asyncio.open_connection(sock=client_side, limit=_LINE_LIMIT)
        )
        try:
            await client.request(
                "initialize",
                {
                    "clientInfo": {"name": "ownership-test", "version": "1"},
                    "capabilities": {"callbackKinds": ["user_input"]},
                },
            )
            await client.write({"method": "initialized", "params": {}})
            started = await client.request(
                "session/start",
                {"agentConfig": {"enabledTools": ["ask_user_question"]}},
            )
            session_id = started["state"]["session"]["id"]
            await client.request(
                "turn/start",
                {"sessionId": session_id, "message": [{"type": "text", "text": "ask"}]},
            )

            calls: list[str] = []
            resynced_after_call = False
            renamed = False
            while len(calls) < 2 or not resynced_after_call or not renamed:
                message = await client.read()
                await client.acknowledge(message)
                if message.get("method") == "callback/call":
                    calls.append(message["params"]["callback"]["callbackId"])
                    if len(calls) == 1:
                        # A notification once the question is open: it is
                        # withheld, so a resync follows the question. One
                        # the turn sends may have been dropped already, by a
                        # resync that went out before the question did.
                        await client.write({
                            "id": "rename",
                            "method": "session/rename",
                            "params": {"sessionId": session_id, "title": "Asked"},
                        })
                elif message.get("method") == CONNECTION_RESYNC_METHOD and calls:
                    resynced_after_call = True
                elif message.get("id") == "rename":
                    # A refused rename withholds nothing: fail now, not at
                    # the timeout.
                    assert "error" not in message, message
                    renamed = True

            # The open question, sent again after a resync.
            assert calls[0] == calls[-1]
        finally:
            client._writer.close()
            await asyncio.wait_for(serving, _WAIT_S)


@pytest.mark.asyncio
@pytest.mark.usefixtures("model")
async def test_a_continued_session_stays_claimed_until_it_is_held(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async with _shared_host() as (services, host):
        first = _Client(host, "1", os.getpid())
        await first.initialize()
        session_id = await first.start(enabledTools=["ask_user_question"])
        await _wait_on_a_question(first, session_id)
        # Its sessions stop with its connection: the session is free again.
        await first.client.close()
        claimed_while_activated: list[bool] = []
        activate = AppServer._activate_lifecycle_backend

        async def spy(
            server: AppServer, method: str, backend: Any, history_limit: int
        ) -> Any:
            if method == "session/continue":
                claimed_while_activated.append(
                    services.open_sessions.settling(backend.session_id)
                )
            return await activate(server, method, backend, history_limit)

        monkeypatch.setattr(AppServer, "_activate_lifecycle_backend", spy)
        second = _Client(host, "2", os.getpid())
        await second.initialize()
        try:
            continued = await second.client.request(
                "session/continue", {"agentConfig": {}}
            )

            assert continued["state"]["session"]["id"] == session_id
            # No other connection opens it between the open and the hold.
            assert claimed_while_activated == [True]
        finally:
            await second.client.close()


@runtime_checkable
class _NoHostImplements(Protocol):
    def not_a_method_of_any_host(self) -> None: ...


@pytest.mark.asyncio
@pytest.mark.usefixtures("fake_model_config")
async def test_continue_is_refused_on_a_host_that_cannot_gate_it(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Its ungated continue could open a session another connection holds.
    monkeypatch.setattr(
        server_module, "SessionBackendHostGatedContinue", _NoHostImplements
    )
    async with _shared_host() as (_services, host):
        client = _Client(host, "1", os.getpid())
        await client.initialize()
        try:
            with pytest.raises(AppServerResponseError) as refused:
                await client.client.request("session/continue", {"agentConfig": {}})

            assert refused.value.error.code == ProtocolErrorCode.NOT_IMPLEMENTED
        finally:
            await client.client.close()


class _OtherProcess:
    """Another app-server process holding sessions (Desktop)."""

    def __init__(self) -> None:
        self.forwarded: list[str] = []

    async def answer_held(
        self,
        process_id: int,
        session_id: str,
        method: str,
        params: dict[str, Any],
        *,
        owner: Any = None,
    ) -> dict[str, Any] | None:
        self.forwarded.append(method)
        return {"answered": method}


async def _held_elsewhere(_session_id: str) -> tuple[bool, int | None]:
    return True, os.getpid() + 1


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "method",
    ["session/relocate", "session/move", "session/stop", "session/turn/enqueue"],
)
async def test_a_write_to_a_session_another_process_holds_is_not_forwarded(
    method: str,
) -> None:
    sessions = OpenSessions()
    sessions.enforce_ownership()
    other = _OtherProcess()

    with pytest.raises(RequestFailure) as refused:
        await answer_held_session(
            "desktop-session",
            method,
            {"sessionId": "desktop-session"},
            open_sessions=sessions,
            process_peers=cast(TurnsInFlightPeers, other),
            lease_holder=_held_elsewhere,
        )

    assert _reason(refused.value) == "held_by_another_process"
    assert other.forwarded == []


@pytest.mark.asyncio
@pytest.mark.parametrize("enforced", [True, False])
async def test_a_rename_of_a_session_another_process_holds_is_forwarded(
    enforced: bool,
) -> None:
    sessions = OpenSessions()
    if enforced:
        sessions.enforce_ownership()
    other = _OtherProcess()

    answered = await answer_held_session(
        "desktop-session",
        "session/rename",
        {"sessionId": "desktop-session", "title": "Renamed"},
        open_sessions=sessions,
        process_peers=cast(TurnsInFlightPeers, other),
        lease_holder=_held_elsewhere,
    )

    assert answered == {"answered": "session/rename"}
    assert other.forwarded == ["session/rename"]


@pytest.mark.asyncio
async def test_a_desktop_process_still_forwards_writes() -> None:
    other = _OtherProcess()

    await answer_held_session(
        "desktop-session",
        "session/relocate",
        {"sessionId": "desktop-session"},
        open_sessions=OpenSessions(),
        process_peers=cast(TurnsInFlightPeers, other),
        lease_holder=_held_elsewhere,
    )

    assert other.forwarded == ["session/relocate"]


@pytest.mark.asyncio
@pytest.mark.usefixtures("fake_model_config")
@pytest.mark.parametrize("enforced", [True, False])
async def test_the_shared_server_resumes_no_left_turn(
    monkeypatch: pytest.MonkeyPatch, enforced: bool
) -> None:
    # Not even another process's (Desktop's): no connection lends it a
    # channel. A private server still does.
    async with _shared_host(enforced=enforced) as (services, host):
        resumes: list[object] = []
        monkeypatch.setattr(
            services.left_turns,
            "resume_once",
            lambda owner, *_args, **_kwargs: resumes.append(owner),
        )
        client = _Client(host, "1", os.getpid())
        try:
            await client.initialize(
                account={"organizationId": "org", "workspaceId": "ws", "userId": "me"},
                capabilities={"resumeLeftTurns": True},
            )
            await client.client.request("session/leftTurns/read", {})

            assert (resumes == []) is enforced
        finally:
            await client.client.close()


@pytest.mark.asyncio
@pytest.mark.usefixtures("fake_model_config")
async def test_left_turns_another_process_runs_are_answered_running_elsewhere(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async with _shared_host() as (services, host):
        interrupted: list[object] = []

        async def read(_owner: object) -> LeftTurnsRead:
            return LeftTurnsRead(
                status="resumed_elsewhere",
                turns=[LeftTurn("desktop-session", "running_elsewhere")],
            )

        async def interrupt(owner: object) -> None:
            interrupted.append(owner)

        monkeypatch.setattr(services.left_turns, "read", read)
        monkeypatch.setattr(services.left_turns, "interrupt", interrupt)
        client = _Client(host, "1", os.getpid())
        try:
            await client.initialize(
                account={"organizationId": "org", "workspaceId": "ws", "userId": "me"}
            )

            stopped = await client.client.request("session/leftTurns/interrupt", {})

            assert stopped["turns"] == [
                {"sessionId": "desktop-session", "outcome": "running_elsewhere"}
            ]
            assert interrupted == []
        finally:
            await client.client.close()


@pytest.mark.asyncio
async def test_a_held_session_s_loop_still_fires_on_the_shared_server(
    config_dir: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # The shared server reopens no session for a due loop in milestone 1,
    # but the loop of a session a connection holds fires in it as before.
    _persist_sessions(config_dir, tmp_path)
    prompts = _prompts(monkeypatch)
    async with _shared_host() as (services, host):
        holder = _Client(host, "1", os.getpid())
        try:
            await holder.initialize(
                account={"organizationId": "org", "workspaceId": "ws", "userId": "me"},
                capabilities={"resumeLeftTurns": True},
            )
            # Its first listing answered, a private server would now reopen
            # the owner's loop sessions.
            await holder.client.request("session/leftTurns/read", {})
            session_id = await holder.start(cwd=str(tmp_path))
            created = await holder.client.request(
                "loops/create",
                {"sessionId": session_id, "interval": "1h", "prompt": "check the PR"},
            )
            prompts.clear()

            await holder.client.request(
                "loops/run", {"sessionId": session_id, "loopId": created["loop"]["id"]}
            )

            async with asyncio.timeout(_WAIT_S):
                while not prompts:
                    await asyncio.sleep(0.02)
            assert "check the PR" in prompts[0]
            assert not services.scheduled_loops.manages_owner((
                "unknown",
                "org",
                "ws",
                "me",
            ))
        finally:
            await holder.client.close()


@pytest.mark.asyncio
@pytest.mark.usefixtures("fake_model_config")
async def test_a_delete_asked_while_another_channel_opens_the_session_is_refused(
    config_dir: Path, tmp_path: Path
) -> None:
    # Checked once the delete's waits are over: it was free when asked.
    _persist_sessions(config_dir, tmp_path)
    async with _shared_host() as (services, host):
        starter = _Client(host, "1", os.getpid())
        deleter = _Client(host, "2", os.getpid())
        try:
            await starter.initialize()
            session_id = await starter.start(cwd=str(tmp_path))
            await starter.client.request("session/stop", {"sessionId": session_id})
            await deleter.initialize()
            sessions = services.open_sessions
            opener = _Opener(session_id)
            sessions.add_channel(opener)
            opened, release = asyncio.Event(), asyncio.Event()

            async def open_it() -> None:
                async with sessions.opening(session_id):
                    opened.set()
                    await release.wait()
                    opener.holding = True

            opening = asyncio.create_task(open_it())
            await opened.wait()
            delete = asyncio.create_task(
                deleter.refused("session/delete", {"sessionId": session_id})
            )
            await asyncio.sleep(0.05)
            release.set()
            await opening

            refused = await asyncio.wait_for(delete, _WAIT_S)
            assert refused["reason"] == "held_by_another_connection"
        finally:
            await starter.client.close()
            await deleter.client.close()


@pytest.mark.asyncio
@pytest.mark.usefixtures("fake_model_config")
async def test_a_fork_asked_while_another_channel_opens_its_source_is_refused(
    config_dir: Path, tmp_path: Path
) -> None:
    # Checked again once the open is done, before the store is read: the
    # source was free when asked.
    _persist_sessions(config_dir, tmp_path)
    async with _shared_host() as (services, host):
        starter = _Client(host, "1", os.getpid())
        forker = _Client(host, "2", os.getpid())
        try:
            await starter.initialize()
            session_id = await starter.start(cwd=str(tmp_path))
            await starter.client.request("session/stop", {"sessionId": session_id})
            await forker.initialize()
            sessions = services.open_sessions
            opener = _Opener(session_id)
            sessions.add_channel(opener)
            opened, release = asyncio.Event(), asyncio.Event()

            async def open_it() -> None:
                async with sessions.opening(session_id):
                    opened.set()
                    await release.wait()
                    opener.holding = True

            opening = asyncio.create_task(open_it())
            await opened.wait()
            fork = asyncio.create_task(
                forker.refused("session/fork", {"sourceSessionId": session_id})
            )
            await asyncio.sleep(0.05)
            release.set()
            await opening

            refused = await asyncio.wait_for(fork, _WAIT_S)
            assert refused["reason"] == "held_by_another_connection"
        finally:
            await starter.client.close()
            await forker.client.close()
