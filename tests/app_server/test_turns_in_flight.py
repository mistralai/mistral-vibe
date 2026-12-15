"""``session/turnsInFlight/*``: every turn of the owner the process runs, held
by a chat or carried on by the server, read and stopped as one.
"""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from mistralai_vibe_local_harness.protocol import (
    RustCompletionResult,
    RustCompletionResultToolCallPart,
    RustCompletionSucceededEvent,
    RustProvidedToolCall,
    RustProvidedToolCallAction,
    RustRuntimeBuiltinToolCall,
    RustRuntimeBuiltinToolCallAction,
    RustTextContentBlock,
    RustTokenUsage,
)
from mistralai_vibe_local_harness.vibe import (
    UnifiedHarnessSessionBackend,
    UnifiedHarnessSessionBackendHost,
)
from mistralai_vibe_local_harness.vibe._storage import UnifiedSessionStore
from mistralai_vibe_local_harness.vibe._subagents._closed_log import ClosedSubagentLog
from mistralai_vibe_local_harness.vibe._subagents._models import ChildTombstone
from tests.app_server._session_api_harness import api_adapter, forwarding, until
from tests.app_server.test_interrupted_session_listing import (
    DESKTOP,
    OTHER_USER,
    _left_mid_turn_by,
    _persist_sessions,
)
from tests.app_server.test_server_resumes_left_turns import (
    _open_resuming,
    _Resuming,
    _until_running_with_no_client,
    second_lender,
)
from tests.stubs.subagent_programs import spawn_only
from vibe.app_server import _turns_in_flight
from vibe.app_server._left_turns import LeftTurn, LeftTurnsRead
from vibe.app_server._open_sessions import OpenSessions
from vibe.app_server._process_services import ProcessServices
from vibe.app_server._session_backend_port import OwnTurnStatus, TurnFacts
from vibe.app_server._turns_in_flight import (
    HeldTurnState,
    ProcessView,
    held_turn_state,
    holding_owners,
    interrupt_turns_in_flight,
    read_turns_in_flight,
)
from vibe.app_server._unified_harness_backend_adapter import (
    UnifiedHarnessBackendAdapter,
)
from vibe.app_server.events import CallbackRequested
from vibe.app_server.models import (
    ApprovalCallbackOutput,
    ApprovalDecision,
    ApprovalDecisionType,
    IdleSessionStatus,
    RunningSessionStatus,
    TextContentBlock,
)
from vibe.app_server.protocol import (
    CallbackResult,
    CallbackResultParams,
    SessionOptions,
    SessionTextContentBlock,
    TurnEnqueueParams,
    TurnInterruptParams,
    TurnStartParams,
    TurnUserInputEntry,
)

_local_actions = pytest.importorskip("mistralai_vibe_local_harness.vibe._local_actions")


def _hold_model_calls(monkeypatch: pytest.MonkeyPatch) -> asyncio.Event:
    called = asyncio.Event()

    async def execute_completion(*_args: Any, **_kwargs: Any) -> Any:
        called.set()
        await asyncio.Event().wait()

    monkeypatch.setattr(_local_actions, "execute_completion", execute_completion)
    return called


async def _until_listed(server: _Resuming, channel: str) -> None:
    for _ in range(500):
        read = await server.rpc(channel, "session/leftTurns/read", {})
        if read["status"] != "listing":
            return
        await asyncio.sleep(0.02)
    raise AssertionError("the listing never ended")


def _held_root(process_services: ProcessServices, session_id: str) -> Any:
    """The root a chat or the server holds open for ``session_id``."""
    sessions = process_services.open_sessions
    [root] = [
        root
        for root in (
            *(channel.held_root() for channel in sessions.channels()),
            *(parked.root() for parked in sessions.parked_sessions().values()),
        )
        if root is not None and root.session_id == session_id
    ]
    return root


def _holds_its_store(root: Any) -> bool:
    """Whether the root's store lease is held, so its turn facts come from
    memory. A live Runtime holds the lease until it shuts down, and the Host
    evicts only sessions nothing attaches, so a held root keeps it.
    """
    runtime = root._session._runtime
    return runtime is not None and runtime.held_runtime_state is not None


async def _chat_with_a_running_turn(
    server: _Resuming, channel: str, cwd: Path, called: asyncio.Event
) -> str:
    await _open_resuming(server, channel, DESKTOP)
    session_id = await server.start(channel, cwd)
    await server.rpc(
        channel, "session/rename", {"sessionId": session_id, "title": "Fix the build"}
    )
    await server.turn(channel, session_id, "work on it")
    await asyncio.wait_for(called.wait(), 10)
    return session_id


@pytest.mark.asyncio
async def test_a_turn_a_chat_holds_is_read_with_its_title_and_stopped(
    config_dir: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    process_services: ProcessServices,
) -> None:
    # Prepare: alice's chat runs a turn waiting on its model call.
    _persist_sessions(config_dir, tmp_path)
    called = _hold_model_calls(monkeypatch)
    server = _Resuming(process_services)
    session_id = await _chat_with_a_running_turn(server, "1", tmp_path, called)
    await _open_resuming(server, "2", DESKTOP)
    await _until_listed(server, "2")

    # Do: her catalogue channel reads, stops, then reads again.
    read = await server.rpc("2", "session/turnsInFlight/read", {})
    stopped = await server.rpc("2", "session/turnsInFlight/interrupt", {})
    after = await server.rpc("2", "session/turnsInFlight/read", {})
    await server.close()

    # Assert
    assert read == {
        "status": "listed",
        "sessions": [
            {
                "sessionId": session_id,
                "title": "Fix the build",
                "holder": "client",
                "state": "running",
            }
        ],
        "unanswered": [],
    }
    assert stopped["sessions"] == [
        {"sessionId": session_id, "holder": "client", "outcome": "interrupted"}
    ]
    assert after["sessions"] == []


@pytest.mark.asyncio
async def test_another_owner_reads_and_stops_none_of_a_chat_s_turns(
    config_dir: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    process_services: ProcessServices,
) -> None:
    _persist_sessions(config_dir, tmp_path)
    called = _hold_model_calls(monkeypatch)
    server = _Resuming(process_services)
    await _chat_with_a_running_turn(server, "1", tmp_path, called)
    await _open_resuming(server, "2", OTHER_USER)

    read = await server.rpc("2", "session/turnsInFlight/read", {})
    stopped = await server.rpc("2", "session/turnsInFlight/interrupt", {})
    still = await server.rpc("1", "session/turnsInFlight/read", {})
    await server.close()

    assert read["sessions"] == []
    assert stopped["sessions"] == []
    assert [entry["state"] for entry in still["sessions"]] == ["running"]


@pytest.mark.asyncio
async def test_a_turn_a_closed_chat_left_running_is_read_and_stopped(
    config_dir: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    process_services: ProcessServices,
) -> None:
    # Prepare: alice closes the chat mid-turn; the session runs on, parked.
    _persist_sessions(config_dir, tmp_path)
    called = _hold_model_calls(monkeypatch)
    server = _Resuming(process_services)
    session_id = await _chat_with_a_running_turn(server, "1", tmp_path, called)
    await server.client.send({"channelId": "1", "message": None})
    await server.closed("1")
    await _open_resuming(server, "2", DESKTOP)
    parked_holds_its_store = _holds_its_store(_held_root(process_services, session_id))

    # Do
    read = await server.rpc("2", "session/turnsInFlight/read", {})
    stopped = await server.rpc("2", "session/turnsInFlight/interrupt", {})
    await server.close()

    # Assert
    assert parked_holds_its_store
    assert [(e["sessionId"], e["holder"], e["state"]) for e in read["sessions"]] == [
        (session_id, "server", "running")
    ]
    assert stopped["sessions"] == [
        {"sessionId": session_id, "holder": "server", "outcome": "interrupted"}
    ]


@pytest.mark.asyncio
async def test_a_left_turn_the_server_carries_on_is_read_and_stopped_once(
    config_dir: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    process_services: ProcessServices,
) -> None:
    # Prepare: the server carries on alice's left turn, with no client.
    _calls, session_id = await _left_mid_turn_by(
        DESKTOP, config_dir, tmp_path, monkeypatch, process_services
    )
    server = _Resuming(process_services)
    await _open_resuming(server, "1", DESKTOP)
    await _until_running_with_no_client(server, "1")
    root = _held_root(process_services, session_id)

    # Do
    held = await _reported_alike(root)
    holds_its_store = _holds_its_store(root)
    read = await server.rpc("1", "session/turnsInFlight/read", {})
    stopped = await server.rpc("1", "session/turnsInFlight/interrupt", {})
    await server.close()

    # Assert: listed under its left-turn state, not as a client's.
    assert held == "running"
    assert holds_its_store
    assert [(e["sessionId"], e["holder"], e["state"]) for e in read["sessions"]] == [
        (session_id, "server", "running")
    ]
    assert read["status"] == "listed"
    assert stopped["sessions"] == [
        {"sessionId": session_id, "holder": "server", "outcome": "interrupted"}
    ]


@pytest.mark.asyncio
async def test_an_internal_left_turn_channel_does_not_subscribe_to_session_states(
    config_dir: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    process_services: ProcessServices,
) -> None:
    """*Prepare*: A left turn resumed on an internal headless channel when the
    catalogue channel declared both ``resumeLeftTurns`` and ``sessionStates``.
    *Do*: Record every ``SessionStatesWatch.listen`` call while the catalogue
    channel starts and internal left-turn channels list and resume the turn.
    *Assert*: Only the catalogue channel itself subscribes; internal headless
    left-turn channels never subscribe to ``SessionStatesWatch``.
    """
    await _left_mid_turn_by(
        DESKTOP, config_dir, tmp_path, monkeypatch, process_services
    )
    listens = 0
    real_listen = process_services.session_states.listen

    def counting_listen(*args: Any, **kwargs: Any) -> Any:
        nonlocal listens
        if not kwargs.get("settled"):
            listens += 1
        return real_listen(*args, **kwargs)

    monkeypatch.setattr(process_services.session_states, "listen", counting_listen)
    server = _Resuming(process_services)
    await _open_resuming(server, "1", DESKTOP, client_tools={"sessionStates": True})
    await _until_running_with_no_client(server, "1")

    try:
        assert listens == 1
        assert all(
            not srv._server._client_capabilities.session_states
            for srv in server.servers[1:]
        )
    finally:
        await server.rpc("1", "session/turnsInFlight/interrupt", {})
        await server.close()


@pytest.mark.asyncio
async def test_a_connection_with_no_account_is_told_so(
    process_services: ProcessServices,
) -> None:
    server = _Resuming(process_services)
    await server.open("1", entrypoint="desktop", account=None)

    read = await server.rpc("1", "session/turnsInFlight/read", {})
    stopped = await server.rpc("1", "session/turnsInFlight/interrupt", {})
    await server.close()

    assert read == {"status": "no_account", "sessions": [], "unanswered": []}
    assert stopped == {"status": "no_account", "sessions": [], "unanswered": []}


class _Root:
    """A held root session whose own turn ended while a subagent runs on."""

    session_id = "root-1"

    def __init__(self) -> None:
        self.subagents_running = True
        self.interrupted_subagents: list[str] = []

    async def read(self, _params: Any) -> Any:
        children = (
            [SimpleNamespace(status=RunningSessionStatus(active_turn_id="t-child"))]
            if self.subagents_running
            else []
        )
        return SimpleNamespace(
            state=SimpleNamespace(
                session=SimpleNamespace(
                    parent_session_id=None,
                    title=None,
                    preview="Refactor the parser",
                    status=IdleSessionStatus(),
                ),
                child_sessions=children,
            )
        )

    async def dispatch_extension(self, method: str, raw_params: dict[str, Any]) -> Any:
        self.interrupted_subagents.append(method)
        self.subagents_running = False


class _Channel:
    def __init__(self, root: _Root) -> None:
        self.root = root

    def holding_owner(self) -> Any:
        return ("desktop", "org-1", "ws-1", "u-1")

    def held_root(self) -> Any:
        return self.root


async def _no_stored_titles(_session_ids: list[str]) -> dict[str, str | None]:
    return {}


@pytest.mark.asyncio
async def test_a_session_whose_subagent_runs_on_is_read_and_its_subagents_stopped() -> (
    None
):
    root = _Root()
    view = ProcessView(
        channels=[_Channel(root)],
        parked={},
        sessions=None,
        stored_titles=_no_stored_titles,
    )
    owner = ("desktop", "org-1", "ws-1", "u-1")

    read = await read_turns_in_flight(
        owner, view, LeftTurnsRead(status="listed", turns=[])
    )
    stopped = await interrupt_turns_in_flight(owner, view, set())

    assert [(e.title, e.state) for e in read] == [
        ("Refactor the parser", "subagent_running")
    ]
    assert root.interrupted_subagents == ["session/subagents/interrupt"]
    assert [e.outcome for e in stopped] == ["interrupted"]


@pytest.mark.asyncio
async def test_a_server_that_is_not_multiplexed_answers_for_its_own_session(
    config_dir: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    process_services: ProcessServices,
) -> None:
    from vibe.app_server._runtime import HarnessProcess, create_harness_server
    from vibe.app_server.client import AppServerClient
    from vibe.app_server.transport import memory_transport_pair

    _persist_sessions(config_dir, tmp_path)
    called = _hold_model_calls(monkeypatch)
    client_side, server_side = memory_transport_pair()
    server = await create_harness_server(
        server_side,
        transport_kind="stdio",
        process=HarnessProcess(services=process_services),
    )
    client = AppServerClient(client_side, run_peer=server.serve)
    try:
        await client.request(
            "initialize",
            {
                "clientInfo": {"name": "t", "version": "1", "entrypoint": "desktop"},
                "account": DESKTOP["account"],
                "capabilities": {},
            },
        )
        await client.notify("initialized", {})
        started = await client.request(
            "session/start", {"agentConfig": {"cwd": str(tmp_path)}}
        )
        session_id = started["state"]["session"]["id"]
        await client.request(
            "turn/start",
            {"sessionId": session_id, "message": [{"type": "text", "text": "go"}]},
        )
        await asyncio.wait_for(called.wait(), 10)

        read = await client.request("session/turnsInFlight/read", {})
    finally:
        await client.close()

    assert read["status"] == "not_resuming"
    assert [(e["sessionId"], e["holder"]) for e in read["sessions"]] == [
        (session_id, "client")
    ]


@pytest.mark.asyncio
async def test_a_left_turn_a_chat_took_over_is_stopped_by_the_stop(
    config_dir: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    process_services: ProcessServices,
) -> None:
    # Prepare: the server carries alice's left turn on; her chat then opens it.
    _calls, session_id = await _left_mid_turn_by(
        DESKTOP, config_dir, tmp_path, monkeypatch, process_services
    )
    server = _Resuming(process_services)
    await _open_resuming(server, "1", DESKTOP)
    await _until_running_with_no_client(server, "1")
    await _open_resuming(server, "2", DESKTOP)
    await server.rpc("2", "session/resume", {"sessionId": session_id})

    # Do
    stopped = await server.rpc("1", "session/turnsInFlight/interrupt", {})
    after = await server.rpc("1", "session/turnsInFlight/read", {})
    await server.close()

    # Assert: stopped once, as the chat's, and nothing runs after.
    assert stopped["sessions"] == [
        {"sessionId": session_id, "holder": "client", "outcome": "interrupted"}
    ]
    assert after["sessions"] == []


@pytest.mark.asyncio
async def test_a_left_turn_no_chat_holds_is_named_from_its_store(
    config_dir: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    process_services: ProcessServices,
) -> None:
    # Prepare: alice's left turn waits for a lender, so nothing holds it.
    _calls, session_id = await _left_mid_turn_by(
        DESKTOP, config_dir, tmp_path, monkeypatch, process_services
    )
    server = _Resuming(process_services)
    await _open_resuming(server, "1", DESKTOP, credentials="process")
    process_services.platform_credential_lenders.unregister(
        second_lender(process_services)
    )
    async with asyncio.timeout(10):
        while True:
            left = await server.rpc("1", "session/leftTurns/read", {})
            if [t["state"] for t in left["turns"]] == ["waiting_for_lender"]:
                break
            await asyncio.sleep(0.02)

    # Do
    read = await server.rpc("1", "session/turnsInFlight/read", {})
    await server.close()

    # Assert: named by its preview, the first thing alice asked.
    assert [(e["sessionId"], e["title"]) for e in read["sessions"]] == [
        (session_id, "work on it")
    ]


class _ParkedRoot:
    """A session a closed chat left running, as any ParkedSession."""

    def __init__(self, root: _Root) -> None:
        self._root = root

    def keeps_running(self) -> bool:
        return True

    def runs_turn(self) -> bool:
        return True

    async def stop(self) -> None:
        return None

    def owner(self) -> Any:
        return ("desktop", "org-1", "ws-1", "u-1")

    def root(self) -> Any:
        return self._root


def test_a_process_that_tracks_no_channels_names_no_holder() -> None:
    """*Do*: Ask who holds a session in a process no channel registered with
    (one that serves a single channel).
    *Assert*: It cannot say.
    """
    assert holding_owners(OpenSessions(), "root-1") is None


def test_the_owners_whose_channels_hold_a_session_hold_it() -> None:
    """*Prepare*: A process whose one channel, alice's, holds a session.
    *Do*: Ask who holds it, and who holds another session.
    *Assert*: Alice holds the first; nobody holds the other.
    """
    # Prepare
    sessions = OpenSessions()
    sessions.add_channel(_Channel(_Root()))

    # Do
    held = holding_owners(sessions, "root-1")
    other = holding_owners(sessions, "other-1")

    # Assert
    assert held == {("desktop", "org-1", "ws-1", "u-1")}
    assert other == set()


@pytest.mark.asyncio
async def test_any_parked_session_is_read_through_its_owner_and_root() -> None:
    root = _Root()
    view = ProcessView(
        channels=[],
        parked={root.session_id: _ParkedRoot(root)},
        sessions=None,
        stored_titles=_no_stored_titles,
    )

    read = await read_turns_in_flight(
        ("desktop", "org-1", "ws-1", "u-1"),
        view,
        LeftTurnsRead(status="listed", turns=[]),
    )

    assert [(e.session_id, e.holder) for e in read] == [(root.session_id, "server")]


@pytest.mark.asyncio
async def test_a_left_turn_run_by_another_process_is_read_and_stopped_from_either(
    config_dir: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    process_services: ProcessServices,
) -> None:
    from tests.app_server.test_server_resumes_left_turns import _Process
    from tests.stubs.process_services import fake_process_services

    # Prepare: one process carries alice's left turn on; another opts in after.
    _calls, session_id = await _left_mid_turn_by(
        DESKTOP, config_dir, tmp_path, monkeypatch, process_services
    )
    holder = _Process(process_services)
    other = _Process(fake_process_services())
    try:
        await _open_resuming(holder.server, "1", DESKTOP)
        await _until_running_with_no_client(holder.server, "1")
        await _open_resuming(other.server, "1", DESKTOP)
        await _until_listed(other.server, "1")

        # Do: Desktop asks one process, whichever it is.
        reads = [
            await process.server.rpc("1", "session/turnsInFlight/read", {})
            for process in (holder, other)
        ]
        stops = [
            await process.server.rpc("1", "session/turnsInFlight/interrupt", {})
            for process in (other, holder)
        ]
    finally:
        await holder.close()
        await other.close()
        await other.services.close()

    # Assert: each answers for both, and the first stop ends it.
    assert [
        [(e["sessionId"], e["holder"]) for e in read["sessions"]] for read in reads
    ] == [[(session_id, "server")], [(session_id, "server")]]
    assert [read["unanswered"] for read in reads] == [[], []]
    assert reads[1]["status"] == "listed"
    assert [[e["outcome"] for e in stop["sessions"]] for stop in stops] == [
        ["interrupted"],
        [],
    ]


@pytest.mark.asyncio
async def test_a_left_turn_a_chat_of_another_process_took_is_that_chat_s(
    config_dir: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    process_services: ProcessServices,
) -> None:
    from tests.stubs.process_services import fake_process_services
    from vibe.app_server._left_turns import close_left_turns_first

    # Prepare: the server is about to resume alice's left turn when her chat
    # in another process opens it, its turn running there.
    _calls, session_id = await _left_mid_turn_by(
        DESKTOP, config_dir, tmp_path, monkeypatch, process_services
    )
    called = _hold_model_calls(monkeypatch)
    gate = asyncio.Event()
    holder = _Resuming(process_services, gate)
    chat_services = fake_process_services()
    chat = _Resuming(chat_services)
    try:
        await _open_resuming(holder, "1", DESKTOP)
        await asyncio.wait_for(holder.resuming.wait(), 5)
        await chat.open("1", **DESKTOP)
        await chat.rpc("1", "session/resume", {"sessionId": session_id})
        await asyncio.wait_for(called.wait(), 10)
        gate.set()
        async with asyncio.timeout(10):
            while True:
                left = await holder.rpc("1", "session/leftTurns/read", {})
                if [t["state"] for t in left["turns"]] == ["running_elsewhere"]:
                    break
                await asyncio.sleep(0.02)

        # Do: Desktop asks one process, whichever it is.
        reads = [
            await server.rpc("1", "session/turnsInFlight/read", {})
            for server in (holder, chat)
        ]
        stops = [
            await server.rpc("1", "session/turnsInFlight/interrupt", {})
            for server in (holder, chat)
        ]
    finally:
        gate.set()
        await chat.close()
        await close_left_turns_first(
            chat_services.left_turns, chat_services.open_sessions
        )
        await holder.close()
        await chat_services.close()

    # Assert: either process lists it once, as the chat's, the holder from
    # the chat's process; the first stop ends it.
    assert [
        [(e["sessionId"], e["holder"]) for e in read["sessions"]] for read in reads
    ] == [[(session_id, "client")], [(session_id, "client")]]
    assert [
        [(e["sessionId"], e["outcome"]) for e in stop["sessions"]] for stop in stops
    ] == [[(session_id, "interrupted")], [(session_id, "already_ended")]]


@pytest.mark.asyncio
async def test_an_offline_chat_s_turn_is_read_and_stopped_with_no_account(
    config_dir: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    process_services: ProcessServices,
) -> None:
    # Prepare: an app server started as no one (offline); its chat runs a turn
    # no one would resume after a quit.
    _persist_sessions(config_dir, tmp_path)
    called = _hold_model_calls(monkeypatch)
    server = _Resuming(process_services)
    await server.open("1", entrypoint="desktop", account=None)
    session_id = await server.start("1", tmp_path)
    await server.turn("1", session_id, "work on it")
    await asyncio.wait_for(called.wait(), 10)
    await server.open("2", entrypoint="desktop", account=None)

    # Do
    read = await server.rpc("2", "session/turnsInFlight/read", {})
    stopped = await server.rpc("2", "session/turnsInFlight/interrupt", {})
    await server.close()

    # Assert: still `no_account`, so nothing is resumed, but the turn is named.
    assert read["status"] == "no_account"
    assert [(e["sessionId"], e["holder"], e["state"]) for e in read["sessions"]] == [
        (session_id, "client", "running")
    ]
    # Its title may still settle after the interrupt: either answer stops it.
    assert stopped["status"] == "no_account"
    assert [(e["sessionId"], e["holder"]) for e in stopped["sessions"]] == [
        (session_id, "client")
    ]
    assert stopped["sessions"][0]["outcome"] in {"interrupted", "still_running"}


@pytest.mark.asyncio
async def test_a_stop_whose_first_read_fails_still_interrupts_the_turn(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    reads: list[Exception | None] = [RuntimeError("store unavailable"), None]
    interrupted: list[Any] = []

    async def in_flight(root: Any, *, turn_work: bool = True) -> None:
        read = reads.pop(0)
        if read is not None:
            raise read

    async def interrupt(root: Any) -> None:
        interrupted.append(root)

    monkeypatch.setattr(_turns_in_flight, "_in_flight", in_flight)
    monkeypatch.setattr(_turns_in_flight, "interrupt_running_turn", interrupt)
    root: Any = SimpleNamespace(session_id="left")

    assert await _turns_in_flight._stop(root) == "interrupted"
    assert interrupted == [root]


@pytest.mark.asyncio
async def test_a_held_left_turn_whose_read_fails_keeps_its_stored_title(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    root: Any = SimpleNamespace(session_id="left")
    monkeypatch.setattr(
        _turns_in_flight,
        "_held_by",
        lambda owner, view: {"left": _turns_in_flight._Held(root, "client")},
    )

    async def unread(root: Any, *, turn_work: bool = True) -> None:
        return None

    async def stored_titles(session_ids: list[str]) -> dict[str, str | None]:
        return {session_id: "Fix the build" for session_id in session_ids}

    monkeypatch.setattr(_turns_in_flight, "_read_in_flight", unread)
    view = ProcessView(
        channels=[], parked={}, sessions=None, stored_titles=stored_titles
    )
    left = LeftTurnsRead(status="listed", turns=[LeftTurn("left", "running")])

    owner: Any = object()
    [entry] = await read_turns_in_flight(owner, view, left)

    assert entry.title == "Fix the build"


@pytest.mark.asyncio
async def test_a_parked_session_a_chat_took_meanwhile_is_stopped_as_the_chat_s(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    parked_root: Any = SimpleNamespace(session_id="parked")
    chat_root: Any = SimpleNamespace(session_id="parked")
    views = iter([
        {"parked": _turns_in_flight._Held(parked_root, "server")},
        {"parked": _turns_in_flight._Held(chat_root, "client")},
    ])
    monkeypatch.setattr(_turns_in_flight, "_held_by", lambda owner, view: next(views))
    stopped: list[Any] = []

    async def no_longer_parked(sessions: Any, session_id: str) -> None:
        return None

    async def stop(root: Any) -> str:
        stopped.append(root)
        return "interrupted"

    monkeypatch.setattr(_turns_in_flight, "_stop_parked", no_longer_parked)
    monkeypatch.setattr(_turns_in_flight, "_stop", stop)
    sessions: Any = object()
    no_titles: Any = None
    view = ProcessView(
        channels=[], parked={}, sessions=sessions, stored_titles=no_titles
    )

    owner: Any = object()
    entries = await interrupt_turns_in_flight(owner, view, set())

    assert stopped == [chat_root]
    assert [(e.session_id, e.holder, e.outcome) for e in entries] == [
        ("parked", "client", "interrupted")
    ]


def _registry(config_dir: Path) -> Path:
    found = list(config_dir.rglob("app-servers/*.json"))
    assert len(found) == 1, found
    return found[0].parent


def _register_peer(directory: Path, name: str, process_id: int, port: int) -> Any:
    from vibe.core.utils.file_lock import acquire_file_lock

    lock = (directory / f"{name}.lock").open("a+b")
    acquire_file_lock(lock)
    (directory / f"{name}.json").write_text(
        json.dumps({"process_id": process_id, "port": port, "token": "t"})
    )
    return lock


@pytest.mark.asyncio
async def test_a_process_that_cannot_answer_is_named_with_why(
    config_dir: Path, monkeypatch: pytest.MonkeyPatch, process_services: ProcessServices
) -> None:
    from vibe.app_server import _turns_in_flight_peers

    ask_one = _turns_in_flight_peers._ask_one

    async def hung_one_times_out_soon(
        peer: Any,
        owner: Any,
        account: bool,
        method: Any,
        answer: Any,
        timeout: float,
        params: Any = None,
        session_id: str | None = None,
        settled_changed: bool = False,
    ) -> Any:
        if peer.process_id == 101:
            timeout = 0.3
        return await ask_one(
            peer,
            owner,
            account,
            method,
            answer,
            timeout,
            params,
            session_id,
            settled_changed,
        )

    monkeypatch.setattr(_turns_in_flight_peers, "_ask_one", hung_one_times_out_soon)

    # Prepare: beside the process, alice's other processes: one never answers,
    # one is not listening, one answers nonsense; one exited long ago.
    async def silent(reader: asyncio.StreamReader, _w: asyncio.StreamWriter) -> None:
        await reader.read()

    async def nonsense(_r: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        writer.write(b"nonsense\n")
        await writer.drain()
        writer.close()

    hung = await asyncio.start_server(silent, "127.0.0.1", 0)
    broken = await asyncio.start_server(nonsense, "127.0.0.1", 0)
    closed = await asyncio.start_server(silent, "127.0.0.1", 0)
    closed_port = closed.sockets[0].getsockname()[1]
    open_connection = asyncio.open_connection
    refused = 0

    async def refuse_closed_peer(
        host: Any = None, port: Any = None, **kwargs: Any
    ) -> Any:
        nonlocal refused
        if host == "127.0.0.1" and port == closed_port:
            refused += 1
            raise ConnectionRefusedError("The registered peer is not listening")
        return await open_connection(host, port, **kwargs)

    # Refuse this endpoint even if another listener reuses its released port.
    monkeypatch.setattr(asyncio, "open_connection", refuse_closed_peer)
    closed.close()
    await closed.wait_closed()
    server = _Resuming(process_services)
    await _open_resuming(server, "1", DESKTOP)
    directory = _registry(config_dir)
    locks = [
        _register_peer(directory, "hung", 101, hung.sockets[0].getsockname()[1]),
        _register_peer(directory, "gone", 102, closed_port),
        _register_peer(directory, "broken", 103, broken.sockets[0].getsockname()[1]),
    ]
    _register_peer(directory, "exited", 104, closed_port).close()
    try:
        # Do
        read = await server.rpc("1", "session/turnsInFlight/read", {})
        stopped = await server.rpc("1", "session/turnsInFlight/interrupt", {})
    finally:
        for lock in locks:
            lock.close()
        hung.close()
        broken.close()
        await server.close()

    # Assert: one answer, naming each process that could not give its own.
    expected = [
        {"processId": 101, "reason": "timed_out"},
        {"processId": 102, "reason": "unreachable"},
        {"processId": 103, "reason": "failed"},
    ]
    assert refused == 2  # One read and one interrupt reached the connection boundary.
    assert read["sessions"] == []
    assert sorted(read["unanswered"], key=lambda u: u["processId"]) == expected
    assert sorted(stopped["unanswered"], key=lambda u: u["processId"]) == expected
    # Only a process removes its own registration.
    assert (directory / "exited.json").exists()


@pytest.mark.asyncio
async def test_answers_of_several_processes_list_each_session_once_and_named() -> None:
    from vibe.app_server.protocol import TurnInFlightEntry, TurnsInFlightReadResponse

    def entry(session_id: str, title: str | None) -> TurnInFlightEntry:
        return TurnInFlightEntry(
            session_id=session_id, title=title, holder="server", state="running"
        )

    async def stored_titles(session_ids: list[str]) -> dict[str, str | None]:
        return {session_id: f"Stored {session_id}" for session_id in session_ids}

    view = ProcessView(
        channels=[], parked={}, sessions=None, stored_titles=stored_titles
    )
    own = TurnsInFlightReadResponse(
        status="resumed_elsewhere", sessions=[entry("a", "Mine")]
    )
    holder = TurnsInFlightReadResponse(
        status="listed", sessions=[entry("a", "Theirs"), entry("b", None)]
    )

    read = await _turns_in_flight.merged_read(own, [holder], view)

    assert read.status == "listed"
    assert [(e.session_id, e.title) for e in read.sessions] == [
        ("a", "Mine"),
        ("b", "Stored b"),
    ]


@pytest.mark.asyncio
async def test_a_process_closing_answers_the_stop_it_is_running_first(
    tmp_path: Path,
) -> None:
    from vibe.app_server._turns_in_flight_peers import TurnsInFlightPeers
    from vibe.app_server.protocol import TurnsInFlightInterruptResponse

    # Prepare: one process is answering a peer's stop when it closes.
    answering = asyncio.Event()
    release = asyncio.Event()

    async def slow_stop(*_args: Any) -> TurnsInFlightInterruptResponse:
        answering.set()
        await release.wait()
        return TurnsInFlightInterruptResponse(status="listed")

    async def nothing(*_args: Any) -> TurnsInFlightInterruptResponse:
        return TurnsInFlightInterruptResponse(status="listed")

    owner = ("desktop", "org-1", "ws-1", "u-1")
    closing = TurnsInFlightPeers(slow_stop, tmp_path)
    asker = TurnsInFlightPeers(nothing, tmp_path)
    await closing.start()
    stop = asyncio.create_task(asker.interrupt(owner, True))
    await asyncio.wait_for(answering.wait(), 5)

    # Do: another stop comes while it closes.
    close = asyncio.create_task(closing.close())
    await asyncio.sleep(0.1)
    closed_before_the_answer = close.done()
    later = await asker.interrupt(owner, True)
    release.set()
    await close
    answers, unanswered = await stop
    await asker.close()

    # Assert: it closed only once it had answered; asked meanwhile, it could
    # not answer.
    assert not closed_before_the_answer
    assert [u.reason for u in later[1]] == ["unreachable"]
    assert [answer.status for answer in answers] == ["listed"]
    assert unanswered == []


@pytest.mark.asyncio
async def test_a_process_that_exits_while_it_is_asked_is_unanswered(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from vibe.app_server import _turns_in_flight_peers
    from vibe.app_server._turns_in_flight_peers import TurnsInFlightPeers
    from vibe.app_server.protocol import TurnsInFlightReadResponse, UnansweredProcess

    monkeypatch.setattr(_turns_in_flight_peers, "READ_TIMEOUT_S", 0.3)

    # Prepare: a process takes the request and exits before it answers.
    owner = ("desktop", "org-1", "ws-1", "u-1")
    directory = tmp_path
    exiting: list[Any] = []

    async def silent(reader: asyncio.StreamReader, _w: asyncio.StreamWriter) -> None:
        await reader.readline()
        exiting[0].close()
        await reader.read()

    peer = await asyncio.start_server(silent, "127.0.0.1", 0)
    exiting.append(
        _register_peer(directory, "exiting", 101, peer.sockets[0].getsockname()[1])
    )

    async def nothing(*_args: Any) -> TurnsInFlightReadResponse:
        return TurnsInFlightReadResponse(status="listed")

    asker = TurnsInFlightPeers(nothing, tmp_path)

    # Do
    answers, unanswered = await asker.read(owner, True)
    peer.close()
    await asker.close()

    # Assert: its turns may still run.
    assert answers == []
    assert unanswered == [UnansweredProcess(process_id=101, reason="timed_out")]


@pytest.mark.asyncio
async def test_a_multiplexed_process_is_registered_before_any_channel_opens(
    config_dir: Path, process_services: ProcessServices
) -> None:
    server = _Resuming(process_services)
    try:
        # Do: the process serves, no client has initialized a channel yet.
        await server.started()

        # Assert
        assert len(list(config_dir.rglob("app-servers/*.json"))) == 1
    finally:
        await server.close()


@pytest.mark.asyncio
async def test_a_closed_process_leaves_no_registration(tmp_path: Path) -> None:
    from vibe.app_server._turns_in_flight_peers import TurnsInFlightPeers
    from vibe.app_server.protocol import TurnsInFlightReadResponse

    async def nothing(*_args: Any) -> TurnsInFlightReadResponse:
        return TurnsInFlightReadResponse(status="listed")

    peers = TurnsInFlightPeers(nothing, tmp_path)
    await peers.start()
    await peers.start()

    await peers.close()

    assert list(tmp_path.iterdir()) == []


@pytest.mark.asyncio
async def test_tell_states_changed_contacts_only_listening_peers(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """*Prepare*: Two registered peers in the same directory, neither listening
    for session states yet.
    *Do*: Relay a state change; then mark the second peer as listening and
    relay again; then stop listening and relay a third time; finally re-enable
    and close it.
    *Assert*: While no peer listens, zero ``.json`` files are parsed and zero
    TCP connections are opened; while listening, the ``.states`` marker exists
    and the peer receives the relay; unsubscribing and closing remove the
    marker and stop TCP relays again.
    """
    from vibe.app_server import _turns_in_flight_peers
    from vibe.app_server._turns_in_flight_peers import (
        SessionStatesChangeHeard,
        TurnsInFlightPeers,
    )

    owner = ("desktop", "o", "w", "u")
    heard = asyncio.Event()
    calls: list[str] = []

    async def answer_a(*_args: Any) -> SessionStatesChangeHeard:
        return SessionStatesChangeHeard()

    async def answer_b(
        _owner: Any,
        _acct: bool,
        method: str,
        _ans: Any,
        session_id: str | None = None,
        settled_changed: bool = False,
    ) -> Any:
        calls.append(f"{method}:{session_id}:{settled_changed}")
        heard.set()
        return SessionStatesChangeHeard()

    peer_a = TurnsInFlightPeers(answer_a, tmp_path)
    peer_b = TurnsInFlightPeers(answer_b, tmp_path)
    await peer_a.start()
    await peer_b.start()

    parsed = 0
    opened = 0
    real_peer = _turns_in_flight_peers._peer
    real_open = asyncio.open_connection

    def counting_peer(path: Path) -> Any:
        nonlocal parsed
        parsed += 1
        return real_peer(path)

    async def counting_open(*args: Any, **kwargs: Any) -> Any:
        nonlocal opened
        opened += 1
        return await real_open(*args, **kwargs)

    monkeypatch.setattr(_turns_in_flight_peers, "_peer", counting_peer)
    monkeypatch.setattr(asyncio, "open_connection", counting_open)

    try:
        # 1. Neither peer listens: zero .states files, zero json parses, zero TCP.
        assert list(tmp_path.glob("*.states")) == []
        peer_a.tell_states_changed(owner, "s-1")
        if peer_a._telling:
            await asyncio.gather(*tuple(peer_a._telling))
        assert parsed == 0
        assert opened == 0
        assert calls == []

        # 2. Peer B starts listening: marker exists, relay reaches peer B.
        peer_b.set_listening_states(True)
        assert len(list(tmp_path.glob("*.states"))) == 1
        peer_a.tell_states_changed(owner, "s-1")
        await asyncio.wait_for(heard.wait(), timeout=3)
        assert calls == ["states_changed:s-1:False"]
        assert opened == 1

        # 2b. A change of the settled callbacks reaches the peer as one.
        heard.clear()
        peer_a.tell_states_changed(owner, "s-1", settled_changed=True)
        await asyncio.wait_for(heard.wait(), timeout=3)
        assert calls[-1] == "states_changed:s-1:True"

        # 3. Peer B stops listening: marker unlinked, no further TCP / parses.
        parsed_before = parsed
        opened_before = opened
        peer_b.set_listening_states(False)
        assert list(tmp_path.glob("*.states")) == []
        peer_a.tell_states_changed(owner, "s-1")
        if peer_a._telling:
            await asyncio.gather(*tuple(peer_a._telling))
        assert parsed == parsed_before
        assert opened == opened_before

        # 4. Closing a listening peer removes its .states marker too.
        peer_b.set_listening_states(True)
        assert len(list(tmp_path.glob("*.states"))) == 1
    finally:
        await peer_b.close()
        await peer_a.close()

    assert list(tmp_path.iterdir()) == []


@pytest.mark.asyncio
async def test_answer_for_process_forwards_states_changed_without_session_id() -> None:
    """*Prepare*: ``answer_for_process`` wired to a ``states_changed`` callback.
    *Do*: Deliver a ``states_changed`` request with ``session_id=None`` (as an
    older multiplexed peer sends), then one that says the settled callbacks
    changed.
    *Assert*: The callback is invoked with ``(owner, None)``, and hears the
    settled change.
    """
    from vibe.app_server._left_turns import LeftTurns
    from vibe.app_server._open_sessions import OpenSessions
    from vibe.app_server._session_hosts import NO_SESSION_HOSTS
    from vibe.app_server._turns_in_flight import answer_for_process

    owner = ("desktop", "o", "w", "u")
    received: list[tuple[Any, str | None, bool]] = []
    answer = answer_for_process(
        OpenSessions(),
        LeftTurns(),
        NO_SESSION_HOSTS,
        lambda o, sid, settled_changed=False: received.append((
            o,
            sid,
            settled_changed,
        )),
    )

    await answer(owner, False, "states_changed", None, None, False)
    await answer(owner, False, "states_changed", None, "s-1", True)

    assert received == [(owner, None, False), (owner, "s-1", True)]


@pytest.mark.asyncio
async def test_set_listening_false_or_close_during_start_leaves_no_stale_states_marker(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """*Prepare*: A peer that starts while ``set_listening_states(True)`` is
    active, with ``_set_states_marker(..., True)`` paused mid-flight in the
    worker thread.
    *Do*: Call ``set_listening_states(False)`` while ``start()`` is in flight
    (and in a second peer, ``close()`` while ``start()`` is in flight), then
    let the worker thread finish.
    *Assert*: Neither peer leaves a stale ``.states`` marker behind, and the
    closed peer leaves no registration files at all.
    """
    import threading

    from vibe.app_server import _turns_in_flight_peers
    from vibe.app_server._turns_in_flight_peers import (
        SessionStatesChangeHeard,
        TurnsInFlightPeers,
    )

    async def nothing(*_args: Any) -> SessionStatesChangeHeard:
        return SessionStatesChangeHeard()

    real_set_marker = _turns_in_flight_peers._set_states_marker

    # Case 1: set_listening_states(False) races with start()
    dir1 = tmp_path / "case1"
    dir1.mkdir()
    entered = threading.Event()
    release = threading.Event()

    def paused_set_marker(directory: Path, name: str, listening: bool) -> None:
        if listening:
            entered.set()
            release.wait(timeout=3)
        real_set_marker(directory, name, listening)

    monkeypatch.setattr(_turns_in_flight_peers, "_set_states_marker", paused_set_marker)
    peer1 = TurnsInFlightPeers(nothing, dir1)
    peer1.set_listening_states(True)
    starting1 = asyncio.create_task(peer1.start())
    await asyncio.to_thread(entered.wait, 3)
    peer1.set_listening_states(False)
    release.set()
    await starting1
    try:
        assert list(dir1.glob("*.states")) == []
    finally:
        await peer1.close()
    assert list(dir1.iterdir()) == []

    # Case 2: close() races with start()
    dir2 = tmp_path / "case2"
    dir2.mkdir()
    entered.clear()
    release.clear()
    peer2 = TurnsInFlightPeers(nothing, dir2)
    peer2.set_listening_states(True)
    starting2 = asyncio.create_task(peer2.start())
    await asyncio.to_thread(entered.wait, 3)
    closing2 = asyncio.create_task(peer2.close())
    await asyncio.sleep(0)
    release.set()
    await asyncio.gather(starting2, closing2)
    assert list(dir2.iterdir()) == []


@pytest.mark.asyncio
async def test_a_peer_whose_answer_is_too_long_is_unanswered(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from vibe.app_server import _turns_in_flight_peers
    from vibe.app_server._turns_in_flight_peers import TurnsInFlightPeers
    from vibe.app_server.protocol import TurnsInFlightReadResponse, UnansweredProcess

    monkeypatch.setattr(_turns_in_flight_peers, "_LINE_LIMIT", 64)

    async def long_answer(
        reader: asyncio.StreamReader, writer: asyncio.StreamWriter
    ) -> None:
        await reader.readline()
        writer.write(b"x" * 1024 + b"\n")
        await writer.drain()
        writer.close()

    async def nothing(*_args: Any) -> TurnsInFlightReadResponse:
        return TurnsInFlightReadResponse(status="listed")

    peer = await asyncio.start_server(long_answer, "127.0.0.1", 0)
    lock = _register_peer(tmp_path, "long", 101, peer.sockets[0].getsockname()[1])
    asker = TurnsInFlightPeers(nothing, tmp_path)
    try:
        answers, unanswered = await asker.read(("desktop", "o", "w", "u"), True)
    finally:
        lock.close()
        peer.close()
        await asker.close()

    assert answers == []
    assert unanswered == [UnansweredProcess(process_id=101, reason="failed")]


class _Reads:
    """Counts the store loads, session reads and child-record reads made
    while it is on.
    """

    def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
        self.on = False
        self.counts: dict[str, int] = {}
        for owner, name in (
            (UnifiedSessionStore, "load"),
            (UnifiedHarnessSessionBackend, "read"),
            (UnifiedHarnessBackendAdapter, "read"),
            (UnifiedHarnessSessionBackendHost, "child_session_records"),
            (ClosedSubagentLog, "records"),
        ):
            self._count(monkeypatch, owner, name)

    def _count(self, monkeypatch: pytest.MonkeyPatch, owner: Any, name: str) -> None:
        original = getattr(owner, name)
        key = f"{owner.__name__}.{name}"
        reads = self

        def counted(*args: Any, **kwargs: Any) -> Any:
            if reads.on:
                reads.counts[key] = reads.counts.get(key, 0) + 1
            return original(*args, **kwargs)

        monkeypatch.setattr(owner, name, counted)


@pytest.mark.asyncio
async def test_a_read_with_many_held_sessions_reads_no_store_and_no_history(
    config_dir: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    process_services: ProcessServices,
) -> None:
    # Prepare: alice's chats hold six idle sessions and one with a running turn.
    _persist_sessions(config_dir, tmp_path)
    called = _hold_model_calls(monkeypatch)
    server = _Resuming(process_services)
    running = await _chat_with_a_running_turn(server, "1", tmp_path, called)
    for channel in ("2", "3", "4", "5", "6", "7"):
        await _open_resuming(server, channel, DESKTOP)
        await server.start(channel, tmp_path)
    await _open_resuming(server, "8", DESKTOP)
    await _until_listed(server, "8")
    reads = _Reads(monkeypatch)

    # Do
    reads.on = True
    read = await server.rpc("8", "session/turnsInFlight/read", {})
    reads.on = False
    running_holds_its_store = _holds_its_store(_held_root(process_services, running))
    await server.close()

    # Assert
    assert read["sessions"] == [
        {
            "sessionId": running,
            "title": "Fix the build",
            "holder": "client",
            "state": "running",
        }
    ]
    assert reads.counts == {}
    assert running_holds_its_store


async def _reported_alike(adapter: Any) -> Any:
    """The in-flight state from memory, checked against a full read."""
    facts = adapter.turn_facts()
    assert facts == await _turns_in_flight._read_facts(adapter)
    in_flight = _turns_in_flight._in_flight_of(facts)
    return None if in_flight is None else in_flight.state


@pytest.mark.asyncio
async def test_each_turn_state_is_reported_from_memory_as_a_read_reports_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, process_services: ProcessServices
) -> None:
    # Prepare: a real adapter on the Session API path, a model call held.
    release = asyncio.Event()

    async def execute_completion(action: Any, *_args: Any, **_kwargs: Any) -> Any:
        await release.wait()
        return _api_completion(action, text="done")

    monkeypatch.setattr(_local_actions, "execute_completion", execute_completion)
    states: list[Any] = []
    async with (
        api_adapter(tmp_path, process_services=process_services) as harness,
        forwarding(harness) as forwarded,
    ):
        adapter = harness.adapter
        states.append(await _reported_alike(adapter))
        # Do: a turn runs, waits on an approval, then a question, gets a
        # message queued behind it, settles, then the queued one runs and ends.
        await adapter.start_turn(
            TurnStartParams(
                session_id=adapter.session_id, message=[TextContentBlock(text="Go")]
            )
        )
        states.append(await _reported_alike(adapter))
        session = harness.runtime_session
        turn_id = session.active_turn_id
        assert turn_id is not None
        approval = asyncio.create_task(
            session._request_approval(
                RustRuntimeBuiltinToolCallAction(
                    action_id="approval-action",
                    turn_id=turn_id,
                    call_id="approval-call",
                    call=RustRuntimeBuiltinToolCall(
                        name="file_system.bash",
                        arguments={"command": "vibe-test-tool --check"},
                    ),
                )
            )
        )
        await until(
            lambda: any(isinstance(item.event, CallbackRequested) for item in forwarded)
        )
        states.append(await _reported_alike(adapter))
        [callback] = await adapter.read_open_callbacks()
        await adapter.respond_to_callback(
            CallbackResultParams(
                session_id=adapter.session_id,
                result=CallbackResult(
                    callback_id=callback.callback_id,
                    output=ApprovalCallbackOutput(
                        decision=ApprovalDecision(type=ApprovalDecisionType.APPROVE)
                    ).model_dump(mode="json", by_alias=True),
                ),
            )
        )
        await asyncio.wait_for(approval, timeout=5)
        states.append(await _reported_alike(adapter))
        # The Session API path asks the question as a client tool.
        question = asyncio.create_task(
            session.client_tools.call(
                RustProvidedToolCallAction(
                    action_id="question-action",
                    turn_id=turn_id,
                    call_id="question-call",
                    call=RustProvidedToolCall(
                        group_name="ui",
                        tool_name="ask_user_question",
                        arguments={
                            "questions": [
                                {
                                    "question": "Ship it?",
                                    "options": [{"label": "Yes"}, {"label": "No"}],
                                }
                            ]
                        },
                    ),
                )
            )
        )
        await until(lambda: len(session.client_tools.open_callbacks()) == 1)
        states.append(await _reported_alike(adapter))
        question.cancel()
        await until(lambda: not session.client_tools.open_callbacks())
        await adapter.enqueue_turn(
            TurnEnqueueParams(
                session_id=adapter.session_id,
                entries=[
                    TurnUserInputEntry(
                        entry_id="next", content=[SessionTextContentBlock(text="Next")]
                    )
                ],
            )
        )
        states.append(await _reported_alike(adapter))
        runtime = session._runtime
        assert runtime is not None
        settle = runtime.settle_stranded_turn
        settling, settled = asyncio.Event(), asyncio.Event()

        async def held_settle() -> None:
            settling.set()
            await settled.wait()
            await settle()

        monkeypatch.setattr(runtime, "settle_stranded_turn", held_settle)
        release.set()
        await asyncio.wait_for(settling.wait(), 5)
        assert session.active_turn_id is None
        states.append(await _reported_alike(adapter))
        settled.set()
        await until(lambda: not adapter.has_turn_work)
        states.append(await _reported_alike(adapter))

    # Assert
    assert states == [
        None,
        "running",
        "waiting_for_user",
        "running",
        "waiting_for_user",
        "running",
        "running",
        None,
    ]


@pytest.mark.asyncio
async def test_a_paused_queue_is_reported_from_memory_as_a_read_reports_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, process_services: ProcessServices
) -> None:
    # Prepare: a turn waits on its model with a message queued behind it.
    _hold_model_calls(monkeypatch)
    async with (
        api_adapter(tmp_path, process_services=process_services) as harness,
        forwarding(harness),
    ):
        adapter = harness.adapter
        await adapter.start_turn(
            TurnStartParams(
                session_id=adapter.session_id, message=[TextContentBlock(text="Go")]
            )
        )
        session = harness.runtime_session
        turn_id = session.active_turn_id
        assert turn_id is not None
        await adapter.enqueue_turn(
            TurnEnqueueParams(
                session_id=adapter.session_id,
                entries=[
                    TurnUserInputEntry(
                        entry_id="next", content=[SessionTextContentBlock(text="Next")]
                    )
                ],
            )
        )

        # Do: the turn is stopped, which pauses the queue until the user resumes it.
        await adapter.interrupt_turn(
            TurnInterruptParams(session_id=adapter.session_id, expected_turn_id=turn_id)
        )
        await until(
            lambda: session.active_turn_id is None and adapter._queue_view().paused
        )
        state = await _reported_alike(adapter)

    # Assert
    assert state is None


class _RootSpawnsAskingChild:
    """The root spawns subagent "checker" and ends; the subagent's command asks."""

    def __init__(self) -> None:
        self.root = 0

    async def __call__(self, action: Any, *_args: Any, **_kwargs: Any) -> Any:
        if action.turn_id is not None and action.turn_id.startswith("child-"):
            return _api_completion(
                action, "bash", json.dumps({"command": "vibe-test-tool --check"}), "b"
            )
        self.root += 1
        if self.root == 1:
            return _api_completion(
                action,
                "run_typescript",
                json.dumps({"code": spawn_only("checker", "Go")}),
                "program-1",
            )
        return _api_completion(action, text="done")


@pytest.mark.asyncio
async def test_a_subagent_s_turn_is_reported_from_memory_as_a_read_reports_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, process_services: ProcessServices
) -> None:
    # Prepare: the root's turn ends while its subagent waits on an approval.
    monkeypatch.setattr(_local_actions, "execute_completion", _RootSpawnsAskingChild())
    options = SessionOptions(cwd=str(tmp_path), auto_approve=False)
    async with (
        api_adapter(
            tmp_path, options=options, process_services=process_services
        ) as harness,
        forwarding(harness),
    ):
        adapter = harness.adapter
        await adapter.start_turn(
            TurnStartParams(
                session_id=adapter.session_id, message=[TextContentBlock(text="Go")]
            )
        )
        await until(
            lambda: (
                not adapter.has_turn_work
                and any(
                    callback.session_id != adapter.session_id
                    for callback in adapter.open_callbacks()
                )
            )
        )

        reads = _Reads(monkeypatch)

        # Do
        reads.on = True
        adapter.turn_facts()
        reads.on = False
        state = await _reported_alike(adapter)
        holds_its_store = _holds_its_store(adapter)

    # Assert: the subagent's approval is the user's to answer.
    assert state == "waiting_for_user"
    assert reads.counts == {}
    assert holds_its_store


def _tombstoned(state: Any) -> Any:
    for child in state.subagents.children.values():
        child.state = ChildTombstone()
    return state


def _retired(state: Any) -> Any:
    state.subagents.children.clear()
    return state


@pytest.mark.parametrize("child", ["live", "deleted", "retired"])
@pytest.mark.parametrize("lease_held", [True, False], ids=["held", "not-held"])
@pytest.mark.asyncio
async def test_a_subagent_is_told_running_or_gone_with_or_without_the_root_s_store(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    process_services: ProcessServices,
    child: str,
    lease_held: bool,
) -> None:
    # Prepare: the root's turn ended while its subagent waits on an approval.
    # A deleted subagent's record is a tombstone, and a retired one's is only
    # in the closed-subagent log, while its last live state still shows it
    # waiting.
    monkeypatch.setattr(_local_actions, "execute_completion", _RootSpawnsAskingChild())
    options = SessionOptions(cwd=str(tmp_path), auto_approve=False)
    async with (
        api_adapter(
            tmp_path, options=options, process_services=process_services
        ) as harness,
        forwarding(harness),
    ):
        adapter = harness.adapter
        await adapter.start_turn(
            TurnStartParams(
                session_id=adapter.session_id, message=[TextContentBlock(text="Go")]
            )
        )
        await until(
            lambda: (
                not adapter.has_turn_work
                and any(
                    callback.session_id != adapter.session_id
                    for callback in adapter.open_callbacks()
                )
            )
        )
        runtime = harness.runtime_session._runtime
        assert runtime is not None
        if child != "live":
            await runtime.update_runtime_state(_tombstoned)
        if child == "retired":
            subagents = runtime.runtime_state.subagents
            assert subagents is not None
            ClosedSubagentLog(runtime.session_root).append(subagents.children.values())
            await runtime.update_runtime_state(_retired)
        reads = _Reads(monkeypatch)

        # Do: without the lease, only the Host's records can tell.
        with monkeypatch.context() as lease:
            if not lease_held:
                lease.setattr(runtime._store, "_lease_held", lambda: False)
            reads.on = True
            facts = adapter.turn_facts()
            reads.on = False
            read = await _turns_in_flight._read_facts(adapter)

    # Assert
    assert facts is not None
    assert facts == read
    assert facts.subagent_status == ("waiting_for_user" if child == "live" else "none")
    host_queries = reads.counts.get(
        "UnifiedHarnessSessionBackendHost.child_session_records", 0
    )
    assert host_queries == (0 if lease_held else 1)


def _api_completion(
    action: Any,
    tool: str | None = None,
    arguments: str = "",
    call_id: str = "",
    *,
    text: str = "",
) -> Any:
    parts: list[Any] = (
        [
            RustCompletionResultToolCallPart(
                id=call_id, name=tool, arguments_json=arguments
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
async def test_a_request_about_a_session_reaches_the_process_holding_it(
    tmp_path: Path,
) -> None:
    from vibe.app_server._dispatch import RequestFailure
    from vibe.app_server._turns_in_flight_peers import (
        ProcessUnreachable,
        TurnsInFlightPeers,
    )
    from vibe.app_server.protocol import ProtocolErrorCode, TurnsInFlightReadResponse

    async def nothing(*_args: Any) -> TurnsInFlightReadResponse:
        return TurnsInFlightReadResponse(status="listed")

    asked: list[tuple[str, str, dict[str, Any], Any]] = []

    async def held_here(
        session_id: str, method: str, params: dict[str, Any], *, owner: Any = None
    ) -> dict[str, Any] | None:
        asked.append((session_id, method, params, owner))
        if session_id == "refused":
            raise RequestFailure(
                ProtocolErrorCode.CONFLICT, "archived", {"refusal": "archived"}
            )
        return {"queueItemId": "q-1", "waits": True} if session_id == "held" else None

    # Prepare: process 222 holds "held"; process 111 asks.
    holder = TurnsInFlightPeers(nothing, tmp_path, held_here, process_id=222)
    asker = TurnsInFlightPeers(nothing, tmp_path, process_id=111)
    await holder.start()
    await asker.start()
    try:
        # Do
        answered = await asker.answer_held(
            222,
            "held",
            "session/turn/enqueue",
            {"sessionId": "held"},
            owner=("desktop", "org", "ws", "alice"),
        )
        unseen = await asker.answer_held(
            222,
            "held",
            "session/markAsUnseen",
            {"sessionId": "held"},
            owner=("desktop", "org", "ws", "alice"),
        )
        gone = await asker.answer_held(222, "gone", "session/read", {})
        with pytest.raises(RequestFailure) as refused:
            await asker.answer_held(222, "refused", "session/archive", {})
        with pytest.raises(ProcessUnreachable) as unknown:
            await asker.answer_held(333, "held", "session/read", {})
    finally:
        await asker.close()
        await holder.close()

    # Assert: the holder answered as it holds them; no process 333 answers.
    assert answered == {"queueItemId": "q-1", "waits": True}
    assert unseen == {"queueItemId": "q-1", "waits": True}
    assert asked[0] == (
        "held",
        "session/turn/enqueue",
        {"sessionId": "held"},
        ("desktop", "org", "ws", "alice"),
    )
    assert asked[1] == (
        "held",
        "session/markAsUnseen",
        {"sessionId": "held"},
        ("desktop", "org", "ws", "alice"),
    )
    assert gone is None
    assert refused.value.code is ProtocolErrorCode.CONFLICT
    assert refused.value.data == {"refusal": "archived"}
    assert unknown.value.process_id == 333


@pytest.mark.asyncio
async def test_a_holder_that_takes_a_request_then_never_answers_may_have_acted(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from vibe.app_server import _turns_in_flight_peers
    from vibe.app_server._turns_in_flight_peers import (
        ProcessAnswerLost,
        TurnsInFlightPeers,
    )
    from vibe.app_server.protocol import TurnsInFlightReadResponse

    monkeypatch.setattr(_turns_in_flight_peers, "HELD_TIMEOUT_S", 0.2)

    async def nothing(*_args: Any) -> TurnsInFlightReadResponse:
        return TurnsInFlightReadResponse(status="listed")

    took: list[str] = []

    async def slow(
        session_id: str, *_args: Any, **_kwargs: Any
    ) -> dict[str, Any] | None:
        took.append(session_id)
        await asyncio.sleep(5)
        return {}

    holder = TurnsInFlightPeers(nothing, tmp_path, slow, process_id=222)
    asker = TurnsInFlightPeers(nothing, tmp_path, process_id=111)
    await holder.start()
    try:
        # Do: the holder is still settling the session when the asker gives up.
        with pytest.raises(ProcessAnswerLost):
            await asker.answer_held(222, "held", "session/turn/enqueue", {})
        # A request no peer tool makes is never run.
        with pytest.raises(ValueError, match="held session"):
            await asker.answer_held(222, "held", "session/delete", {})
    finally:
        await asker.close()
        await holder.close()

    # Assert: it was taken, so the outcome is unknown, not "not sent".
    assert took == ["held"]


@pytest.mark.parametrize(
    ("own", "has_turn_work", "subagent", "state"),
    [
        ("none", False, "none", None),
        ("running", False, "none", "running"),
        ("none", True, "none", "running"),
        ("none", False, "running", "subagent_running"),
        ("waiting_for_user", False, "none", "waiting_for_user"),
        ("waiting_for_user", False, "running", "waiting_for_user"),
        # The root runs while it calls the subagent as a tool.
        ("running", False, "waiting_for_user", "waiting_for_user"),
        ("none", True, "waiting_for_user", "waiting_for_user"),
        ("none", False, "waiting_for_user", "waiting_for_user"),
    ],
)
def test_a_turn_waits_for_the_user_while_its_session_or_a_subagent_does(
    own: OwnTurnStatus,
    has_turn_work: bool,
    subagent: OwnTurnStatus,
    state: HeldTurnState | None,
) -> None:
    facts = TurnFacts(
        is_root=True,
        title=None,
        status=own,
        has_turn_work=has_turn_work,
        subagent_status=subagent,
    )

    assert held_turn_state(facts) == state


def test_a_subagent_session_has_no_turn_of_its_own_to_report() -> None:
    facts = TurnFacts(
        is_root=False,
        title=None,
        status="running",
        has_turn_work=True,
        subagent_status="waiting_for_user",
    )

    assert held_turn_state(facts) is None
