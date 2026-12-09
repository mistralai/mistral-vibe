"""No Turn starts while a Session is being forked or moved to another folder.

The app server holds new Turns back itself, with no help from the runtime: a
fork holds them until the source is copied, and a move until it lands, so a
Turn never starts in the folder a move leaves. Turns the Session opens on its
own, such as its queued prompts, are held too.
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Callable
import json
from pathlib import Path
import time
from typing import Any

from git import Repo
import httpx
import pytest
import pytest_asyncio
import respx

from mistralai_vibe_local_harness.vibe import (
    UnifiedHarnessSessionBackend,
    UnifiedHarnessSessionBackendHost,
)
from tests.app_server.backend_contract.conftest import (
    BackendContractConnection,
    connect_backend_contract_host,
)
from vibe.app_server._process_services import ProcessServices
from vibe.app_server._unified_harness_backend_adapter import (
    UnifiedHarnessBackendAdapter,
    UnifiedHarnessBackendHostAdapter,
)
from vibe.app_server.models import (
    PublicMessageEntry,
    SessionTextContentBlock,
    TextContentBlock,
    TurnUserInputEntry,
)
from vibe.app_server.protocol import (
    AppServerResponseError,
    ClientCapabilities,
    NewWorktreeInput,
    ProtocolErrorCode,
    SessionMessageSender,
    SessionOptions,
    TurnEnqueueParams,
    TurnStartParams,
)
from vibe.app_server.session import AppServerSession
from vibe.core.git.worktree import WorktreeRepository

# Each test runs a fork or a move against a real repository and waits for it
# to land; under a loaded parallel run that exceeds the default ten seconds.
pytestmark = [pytest.mark.both_paths, pytest.mark.timeout(30)]

_SLOW = "prepared slowly"


def _texts(entries: list | None) -> list[str]:
    return [
        entry.text for entry in entries or [] if isinstance(entry, PublicMessageEntry)
    ]


async def _act(session: AppServerSession, prompt: str) -> None:
    _ = [event async for event in session.act(prompt)]


def _relocation_repo(tmp_path: Path) -> tuple[Path, Path]:
    origin = tmp_path / "repository"
    origin.mkdir()
    repository = Repo.init(origin, initial_branch="main")
    repository.config_writer().set_value("user", "name", "Tester").release()
    repository.config_writer().set_value("user", "email", "t@example.com").release()
    (origin / "file.txt").write_text("hello\n", encoding="utf-8")
    repository.index.add(["file.txt"])
    repository.index.commit("initial")
    with WorktreeRepository.open(origin) as worktrees:
        destination = worktrees.prepare("relocation-target").path
    return origin.resolve(), destination.resolve()


def _without_runtime_turn_callback(monkeypatch: pytest.MonkeyPatch) -> None:
    """Leave only the app server's own lock to hold a Turn back.

    The local runtime calls the app server back before it opens a Turn
    (`configure_turn_settlement`), and that callback waits for a fork or a move
    too. The target runtime has no such callback.
    """
    monkeypatch.setattr(
        UnifiedHarnessSessionBackend,
        "configure_turn_settlement",
        lambda _self, _settle: None,
    )


def _record_turn_start_folders(monkeypatch: pytest.MonkeyPatch) -> list[str | None]:
    """The folder each Turn starts in, once the runtime accepted it, on either path."""
    folders: list[str | None] = []
    start_turn = UnifiedHarnessSessionBackend.start_turn

    async def recording(self: UnifiedHarnessSessionBackend, params: object) -> object:
        result = await start_turn(self, params)
        folders.append(self.cwd)
        return result

    monkeypatch.setattr(UnifiedHarnessSessionBackend, "start_turn", recording)
    return folders


def _forbid_private_runtime_boundaries(monkeypatch: pytest.MonkeyPatch) -> None:
    """Fail a test whose app server reaches the local runtime's move guard.

    The app server must hold Turns back itself: the target runtime and the
    Session API have no such guard. Only the runtime's own Host may still run
    it, as the check it makes when it commits a move.
    """
    guard_relocation = UnifiedHarnessSessionBackend._guard_relocation
    relocate_live_session = UnifiedHarnessSessionBackendHost._relocate_live_session
    host_relocating = 0

    async def host_relocation(self: Any, *args: Any, **kwargs: Any) -> Any:
        nonlocal host_relocating
        host_relocating += 1
        try:
            return await relocate_live_session(self, *args, **kwargs)
        finally:
            host_relocating -= 1

    async def host_only_guard(self: UnifiedHarnessSessionBackend) -> object:
        if not host_relocating:
            raise AssertionError("the app server called the runtime's move guard")
        return await guard_relocation(self)

    monkeypatch.setattr(
        UnifiedHarnessSessionBackendHost, "_relocate_live_session", host_relocation
    )
    monkeypatch.setattr(
        UnifiedHarnessSessionBackend, "_guard_relocation", host_only_guard
    )


def _paused(
    monkeypatch: pytest.MonkeyPatch, owner: type, name: str
) -> tuple[asyncio.Event, asyncio.Event]:
    """Pause ``owner.name`` until released; the first event says it is paused."""
    paused, release = asyncio.Event(), asyncio.Event()
    original = getattr(owner, name)

    async def pausing(self: object, *args: Any, **kwargs: Any) -> Any:
        paused.set()
        await release.wait()
        return await original(self, *args, **kwargs)

    monkeypatch.setattr(owner, name, pausing)
    return paused, release


@pytest.mark.asyncio
async def test_a_turn_started_during_a_fork_waits_for_the_fork(
    backend_contract_mistral_api: respx.Route,
    backend_contract_mistral_response: Callable[..., httpx.Response],
    backend_contract_persistent_connection: BackendContractConnection,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """*Prepare*: A Session with one Turn, whose fork pauses while it prepares
    the fork's folder. The runtime does not call the app server back before it
    opens a Turn, as the target runtime will not.
    *Do*: Start a Turn on the source during that pause, then let the fork go on.
    *Assert*: The Turn starts only once the fork ends, and the fork holds no
    part of it.
    """
    # Prepare
    _forbid_private_runtime_boundaries(monkeypatch)
    _without_runtime_turn_callback(monkeypatch)
    backend_contract_mistral_api.mock(
        side_effect=[
            backend_contract_mistral_response("First answer"),
            backend_contract_mistral_response("After answer"),
        ]
    )
    session = await backend_contract_persistent_connection.host.open_session()
    await _act(session, "First")
    preparing, release = _paused(
        monkeypatch, UnifiedHarnessBackendHostAdapter, "_pin_for_fork"
    )
    fork = asyncio.create_task(session.resources.sessions.fork(attach=False))
    turn: asyncio.Task[None] | None = None
    try:
        await asyncio.wait_for(preparing.wait(), timeout=5)

        # Do
        turn = asyncio.create_task(_act(session, "After"))
        await asyncio.sleep(0.3)
        started_during_fork = backend_contract_mistral_api.call_count > 1
        release.set()
        forked = await asyncio.wait_for(fork, timeout=10)
        await asyncio.wait_for(turn, timeout=10)
    finally:
        release.set()
        pending: list[asyncio.Task[Any]] = [fork] if turn is None else [fork, turn]
        await asyncio.gather(*pending, return_exceptions=True)

    # Assert
    assert not started_during_fork
    assert _texts(forked.state.history) == ["First", "First answer"]
    assert _texts(session.history) == ["First", "First answer", "After", "After answer"]


@pytest.mark.asyncio
async def test_a_queued_prompt_waits_for_a_fork(
    backend_contract_mistral_api: respx.Route,
    backend_contract_mistral_response: Callable[..., httpx.Response],
    backend_contract_gated_mistral_response: Callable[..., httpx.Response],
    backend_contract_persistent_session: AppServerSession,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """*Prepare*: A running Turn with a prompt queued behind it, and a fork of
    the Session that pauses while it prepares the fork's folder.
    *Do*: End the running Turn during that pause, then let the fork go on.
    *Assert*: The queued prompt starts only once the fork ends.
    """
    # Prepare
    _forbid_private_runtime_boundaries(monkeypatch)
    running, finish = asyncio.Event(), asyncio.Event()
    # Never held back: the event only tells the test the queued Turn started.
    queued, unblocked = asyncio.Event(), asyncio.Event()
    unblocked.set()
    backend_contract_mistral_api.mock(
        side_effect=[
            backend_contract_mistral_response("First answer"),
            backend_contract_gated_mistral_response(
                "Running answer", started=running, release=finish
            ),
            backend_contract_gated_mistral_response(
                "Queued answer", started=queued, release=unblocked
            ),
        ]
    )
    session = backend_contract_persistent_session
    await _act(session, "First")
    preparing, release = _paused(
        monkeypatch, UnifiedHarnessBackendHostAdapter, "_pin_for_fork"
    )
    turn = asyncio.create_task(_act(session, "Running"))
    fork: asyncio.Task[Any] | None = None
    try:
        await asyncio.wait_for(running.wait(), timeout=5)
        await session.enqueue("Queued")
        fork = asyncio.create_task(session.resources.sessions.fork(attach=False))
        await asyncio.wait_for(preparing.wait(), timeout=5)

        # Do
        finish.set()
        for _ in range(20):
            await asyncio.sleep(0.1)
            if backend_contract_mistral_api.call_count > 2:
                break
        started_during_fork = backend_contract_mistral_api.call_count > 2
        release.set()
        await asyncio.wait_for(fork, timeout=10)
        # The client's act returns when its own Turn ends. The runtime starts
        # the queued Turn from a task it schedules when that Turn ends; the task
        # waits for the fork to release the Session, so wait for its model call.
        await asyncio.wait_for(turn, timeout=10)
        try:
            await asyncio.wait_for(queued.wait(), timeout=10)
        except TimeoutError:
            pytest.fail("The queued prompt did not start within 10s of the fork ending")
    finally:
        finish.set()
        release.set()
        pending = [task for task in (turn, fork) if task is not None]
        await asyncio.gather(*pending, return_exceptions=True)

    # Assert
    assert not started_during_fork
    assert backend_contract_mistral_api.call_count == 3


@pytest.mark.asyncio
async def test_a_scheduled_loop_waits_for_a_fork(
    backend_contract_mistral_api: respx.Route,
    backend_contract_mistral_response: Callable[..., httpx.Response],
    backend_contract_persistent_connection: BackendContractConnection,
    opened_backends: list[Any],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """*Prepare*: A Session with a scheduled loop, whose fork pauses while it
    prepares the fork's folder. The runtime does not call the app server back
    before it opens the loop's Turn, as the target runtime will not.
    *Do*: Make the loop due during that pause, then let the fork go on.
    *Assert*: The loop's Turn starts only once the fork ends.
    """
    # Prepare
    _forbid_private_runtime_boundaries(monkeypatch)
    _without_runtime_turn_callback(monkeypatch)
    backend_contract_mistral_api.mock(
        side_effect=[
            backend_contract_mistral_response("First answer"),
            backend_contract_mistral_response("Loop answer"),
        ]
    )
    session = await backend_contract_persistent_connection.host.open_session()
    await _act(session, "First")
    await session.resources.loops.create("30s", "scheduled prompt")
    [backend] = [
        opened for opened in opened_backends if opened.session_id == session.session_id
    ]
    preparing, release = _paused(
        monkeypatch, UnifiedHarnessBackendHostAdapter, "_pin_for_fork"
    )
    fork = asyncio.create_task(session.resources.sessions.fork(attach=False))
    try:
        await asyncio.wait_for(preparing.wait(), timeout=5)

        # Do
        loops = await backend._scheduled_loops.list()
        await backend._scheduled_loops.replace([
            loops[0].model_copy(update={"next_fire_at": time.time() - 1})
        ])
        for _ in range(25):
            await asyncio.sleep(0.1)
            if backend_contract_mistral_api.call_count > 1:
                break
        started_during_fork = backend_contract_mistral_api.call_count > 1
        release.set()
        await asyncio.wait_for(fork, timeout=10)
        async with asyncio.timeout(10):
            while backend_contract_mistral_api.call_count < 2:
                await asyncio.sleep(0.05)
    finally:
        release.set()
        await asyncio.gather(fork, return_exceptions=True)

    # Assert
    assert not started_during_fork
    assert backend_contract_mistral_api.call_count == 2


@pytest.mark.asyncio
async def test_a_move_is_refused_while_a_background_process_runs(
    tmp_path: Path,
    backend_contract_persistent_config: None,
    backend_contract_mistral_api: respx.Route,
    backend_contract_mistral_response: Callable[..., httpx.Response],
    process_services: ProcessServices,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """*Prepare*: An idle Session in a repository whose last Turn left a
    background process running.
    *Do*: Move the Session to a worktree.
    *Assert*: The move is refused as a conflict, naming the process, and the
    Session stays where it was.
    """
    # Prepare
    _forbid_private_runtime_boundaries(monkeypatch)

    def respond(request: httpx.Request) -> httpx.Response:
        messages = json.dumps(json.loads(request.content).get("messages", []))
        if "call_start" in messages:
            return backend_contract_mistral_response("Started.")
        return backend_contract_mistral_response(
            "",
            tool_calls=[
                {
                    "id": "call_start",
                    "index": 0,
                    "function": {
                        "name": "run_typescript",
                        "arguments": json.dumps({
                            "code": (
                                "async function main() { return tools.process.start("
                                "{command: 'sleep 30'}); }"
                            )
                        }),
                    },
                }
            ],
        )

    origin, destination = _relocation_repo(tmp_path)
    backend_contract_mistral_api.mock(side_effect=respond)
    connection = await connect_backend_contract_host(
        session_options=SessionOptions(
            cwd=str(origin), workspace_roots=[str(origin)], auto_approve=True
        ),
        capabilities=ClientCapabilities(),
        process_services=process_services,
    )
    try:
        session = await connection.host.open_session()
        await _act(session, "start a background process")

        # Do
        with pytest.raises(AppServerResponseError) as refused:
            await session.resources.sessions.relocate(str(destination))
    finally:
        await connection.host.close()

    # Assert
    assert refused.value.error.code is ProtocolErrorCode.CONFLICT
    assert "background process" in refused.value.error.message
    assert session.state.session.cwd == str(origin)


@pytest.mark.asyncio
async def test_a_turn_starting_when_a_move_begins_starts_in_the_new_folder(
    tmp_path: Path,
    backend_contract_persistent_config: None,
    backend_contract_mistral_api: respx.Route,
    backend_contract_mistral_response: Callable[..., httpx.Response],
    process_services: ProcessServices,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """*Prepare*: A Session in a repository, a Turn start still preparing its
    prompt, and a move to a worktree that pauses once it has reserved the
    Session.
    *Do*: Let the Turn start finish preparing during the move, then let the
    move land.
    *Assert*: The move lands, and the Turn waits for it and starts in the new
    folder, never in the one the Session left.
    """
    # Prepare
    origin, destination = _relocation_repo(tmp_path)
    backend_contract_mistral_api.mock(
        side_effect=[
            backend_contract_mistral_response("First answer"),
            backend_contract_mistral_response("Moved answer"),
        ]
    )
    folders = _record_turn_start_folders(monkeypatch)
    _forbid_private_runtime_boundaries(monkeypatch)
    _without_runtime_turn_callback(monkeypatch)
    connection = await connect_backend_contract_host(
        session_options=SessionOptions(cwd=str(origin), workspace_roots=[str(origin)]),
        capabilities=ClientCapabilities(),
        process_services=process_services,
    )
    preparing, prepared = asyncio.Event(), asyncio.Event()
    prepared_turn_params = UnifiedHarnessBackendAdapter._prepared_turn_params

    async def slow_turn_params(
        self: UnifiedHarnessBackendAdapter, params: Any, **kwargs: Any
    ) -> Any:
        if _SLOW in str(params.message):
            preparing.set()
            await prepared.wait()
        return await prepared_turn_params(self, params, **kwargs)

    monkeypatch.setattr(
        UnifiedHarnessBackendAdapter, "_prepared_turn_params", slow_turn_params
    )
    moving, move_on = _paused(
        monkeypatch, UnifiedHarnessBackendHostAdapter, "_relocation_destination"
    )
    turn: asyncio.Task[None] | None = None
    move: asyncio.Task[Any] | None = None
    try:
        session = await connection.host.open_session()
        await _act(session, "First")
        turn = asyncio.create_task(_act(session, f"Moved, {_SLOW}"))
        await asyncio.wait_for(preparing.wait(), timeout=5)
        move = asyncio.create_task(
            session.resources.sessions.relocate(str(destination))
        )
        await asyncio.wait_for(moving.wait(), timeout=5)

        # Do
        prepared.set()
        await asyncio.sleep(0.3)
        started_during_move = backend_contract_mistral_api.call_count > 1
        move_on.set()
        moved = await asyncio.wait_for(move, timeout=10)
        await asyncio.wait_for(turn, timeout=10)
    finally:
        prepared.set()
        move_on.set()
        pending = [task for task in (turn, move) if task is not None]
        await asyncio.gather(*pending, return_exceptions=True)
        await connection.host.close()

    # Assert
    assert not started_during_move
    assert moved.state.session.cwd == str(destination)
    assert folders == [str(origin), str(destination)]
    assert _texts(session.history)[-2:] == [f"Moved, {_SLOW}", "Moved answer"]


@pytest.fixture
def relocation_repo(tmp_path: Path) -> tuple[Path, Path]:
    return _relocation_repo(tmp_path)


@pytest_asyncio.fixture
async def repo_connection(
    relocation_repo: tuple[Path, Path],
    backend_contract_persistent_config: None,
    process_services: ProcessServices,
    monkeypatch: pytest.MonkeyPatch,
) -> AsyncIterator[BackendContractConnection]:
    _forbid_private_runtime_boundaries(monkeypatch)
    origin, _ = relocation_repo
    connection = await connect_backend_contract_host(
        session_options=SessionOptions(cwd=str(origin), workspace_roots=[str(origin)]),
        capabilities=ClientCapabilities(),
        process_services=process_services,
    )
    try:
        yield connection
    finally:
        await connection.host.close()


@pytest.mark.asyncio
async def test_a_move_is_refused_while_a_turn_runs(
    relocation_repo: tuple[Path, Path],
    repo_connection: BackendContractConnection,
    backend_contract_mistral_api: respx.Route,
    backend_contract_gated_mistral_response: Callable[..., httpx.Response],
) -> None:
    """*Prepare*: A Session in a repository whose Turn is still answering.
    *Do*: Move the Session to a worktree.
    *Assert*: The move is refused as a conflict naming the running Turn, and the
    Session stays where it was.
    """
    # Prepare
    origin, destination = relocation_repo
    started, release = asyncio.Event(), asyncio.Event()
    backend_contract_mistral_api.mock(
        side_effect=[
            backend_contract_gated_mistral_response(
                "Running answer", started=started, release=release
            )
        ]
    )
    session = await repo_connection.host.open_session()
    turn = asyncio.create_task(_act(session, "Running"))
    try:
        await asyncio.wait_for(started.wait(), timeout=5)

        # Do
        with pytest.raises(AppServerResponseError) as refused:
            await session.resources.sessions.relocate(str(destination))
    finally:
        release.set()
        await asyncio.wait_for(turn, timeout=10)

    # Assert
    assert refused.value.error.code is ProtocolErrorCode.CONFLICT
    assert "turn is already running" in refused.value.error.message
    assert session.state.session.cwd == str(origin)


@pytest.mark.asyncio
async def test_a_move_is_refused_while_prompts_are_queued(
    relocation_repo: tuple[Path, Path],
    repo_connection: BackendContractConnection,
    backend_contract_mistral_api: respx.Route,
    backend_contract_mistral_response: Callable[..., httpx.Response],
    backend_contract_gated_mistral_response: Callable[..., httpx.Response],
) -> None:
    """*Prepare*: A Session in a repository with a prompt queued behind a Turn
    that is then interrupted, which pauses the queue and leaves the prompt in it.
    *Do*: Move the Session to a worktree.
    *Assert*: The move is refused as a conflict naming the queued prompts, and
    the Session stays where it was.
    """
    # Prepare
    origin, destination = relocation_repo
    started, release = asyncio.Event(), asyncio.Event()
    backend_contract_mistral_api.mock(
        side_effect=[
            backend_contract_gated_mistral_response(
                "Running answer", started=started, release=release
            ),
            backend_contract_mistral_response("Queued answer"),
        ]
    )
    session = await repo_connection.host.open_session()
    turn = asyncio.create_task(_act(session, "Running"))
    try:
        await asyncio.wait_for(started.wait(), timeout=5)
        await session.enqueue("Queued")
        await session.interrupt()
    finally:
        release.set()
        await asyncio.gather(turn, return_exceptions=True)
    async with asyncio.timeout(5):
        while not (await session.read_turn_queue()).paused:
            await asyncio.sleep(0.05)

    # Do
    with pytest.raises(AppServerResponseError) as refused:
        await session.resources.sessions.relocate(str(destination))

    # Assert
    assert refused.value.error.code is ProtocolErrorCode.CONFLICT
    assert "queued" in refused.value.error.message
    assert session.state.session.cwd == str(origin)


@pytest.mark.asyncio
async def test_a_move_is_refused_while_a_compaction_runs(
    relocation_repo: tuple[Path, Path],
    repo_connection: BackendContractConnection,
    backend_contract_mistral_api: respx.Route,
    backend_contract_mistral_response: Callable[..., httpx.Response],
    backend_contract_gated_mistral_response: Callable[..., httpx.Response],
) -> None:
    """*Prepare*: A Session in a repository compacting its history, with the
    compaction's model call held open.
    *Do*: Move the Session to a worktree.
    *Assert*: The move is refused as a conflict naming the compaction, and the
    Session stays where it was.
    """
    # Prepare
    origin, destination = relocation_repo
    compacting, release = asyncio.Event(), asyncio.Event()
    backend_contract_mistral_api.mock(
        side_effect=[
            backend_contract_mistral_response("First answer"),
            backend_contract_gated_mistral_response(
                "Summary", started=compacting, release=release
            ),
        ]
    )
    session = await repo_connection.host.open_session()
    await _act(session, "First")
    compaction = asyncio.create_task(session.compact())
    try:
        await asyncio.wait_for(compacting.wait(), timeout=5)

        # Do
        with pytest.raises(AppServerResponseError) as refused:
            await session.resources.sessions.relocate(str(destination))
    finally:
        release.set()
        await asyncio.gather(compaction, return_exceptions=True)

    # Assert
    assert refused.value.error.code is ProtocolErrorCode.CONFLICT
    assert "compaction" in refused.value.error.message.lower()
    assert session.state.session.cwd == str(origin)


@pytest.mark.asyncio
async def test_a_turn_sent_during_a_move_is_refused(
    relocation_repo: tuple[Path, Path],
    repo_connection: BackendContractConnection,
    backend_contract_mistral_api: respx.Route,
    backend_contract_mistral_response: Callable[..., httpx.Response],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """*Prepare*: An idle Session in a repository, and a move to a worktree that
    pauses once it has reserved the Session.
    *Do*: Send a Turn during that pause, then let the move land.
    *Assert*: The Turn is refused as a conflict and reaches no model, and the
    move lands.
    """
    # Prepare
    _, destination = relocation_repo
    backend_contract_mistral_api.mock(
        side_effect=[backend_contract_mistral_response("First answer")]
    )
    moving, move_on = _paused(
        monkeypatch, UnifiedHarnessBackendHostAdapter, "_relocation_destination"
    )
    session = await repo_connection.host.open_session()
    await _act(session, "First")
    move = asyncio.create_task(session.resources.sessions.relocate(str(destination)))
    try:
        await asyncio.wait_for(moving.wait(), timeout=5)

        # Do
        with pytest.raises(AppServerResponseError) as refused:
            await _act(session, "During the move")
        move_on.set()
        moved = await asyncio.wait_for(move, timeout=10)
    finally:
        move_on.set()
        await asyncio.gather(move, return_exceptions=True)

    # Assert
    assert refused.value.error.code is ProtocolErrorCode.CONFLICT
    assert backend_contract_mistral_api.call_count == 1
    assert moved.state.session.cwd == str(destination)


@pytest.mark.asyncio
async def test_a_move_requested_during_a_fork_waits_for_the_fork(
    relocation_repo: tuple[Path, Path],
    repo_connection: BackendContractConnection,
    backend_contract_mistral_api: respx.Route,
    backend_contract_mistral_response: Callable[..., httpx.Response],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """*Prepare*: An idle Session in a repository, whose fork pauses while it
    prepares the fork's folder.
    *Do*: Move the Session to a worktree during that pause, then let the fork
    go on.
    *Assert*: The move waits until the fork ends, the fork copies the Session
    from the folder it started in, and the move then lands.
    """
    # Prepare
    origin, destination = relocation_repo
    backend_contract_mistral_api.mock(
        side_effect=[backend_contract_mistral_response("First answer")]
    )
    preparing, release = _paused(
        monkeypatch, UnifiedHarnessBackendHostAdapter, "_pin_for_fork"
    )
    session = await repo_connection.host.open_session()
    await _act(session, "First")
    fork = asyncio.create_task(session.resources.sessions.fork(attach=False))
    move: asyncio.Task[Any] | None = None
    try:
        await asyncio.wait_for(preparing.wait(), timeout=5)

        # Do
        move = asyncio.create_task(
            session.resources.sessions.relocate(str(destination))
        )
        await asyncio.sleep(0.3)
        moved_during_fork = move.done()
        release.set()
        forked = await asyncio.wait_for(fork, timeout=10)
        moved = await asyncio.wait_for(move, timeout=10)
    finally:
        release.set()
        pending = [task for task in (fork, move) if task is not None]
        await asyncio.gather(*pending, return_exceptions=True)

    # Assert
    assert not moved_during_fork
    assert _texts(forked.state.history) == ["First", "First answer"]
    assert forked.state.session.cwd == str(origin)
    assert moved.state.session.cwd == str(destination)


@pytest.mark.asyncio
async def test_a_goal_continuation_waits_for_a_fork(
    backend_contract_mistral_api: respx.Route,
    backend_contract_mistral_response: Callable[..., httpx.Response],
    backend_contract_persistent_connection: BackendContractConnection,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """*Prepare*: An idle Session whose fork pauses while it prepares the fork's
    folder. The runtime does not call the app server back before it opens a
    Turn, as the target runtime will not.
    *Do*: Set a goal during that pause, which starts a continuation Turn, then
    let the fork go on.
    *Assert*: The continuation reaches the model only once the fork ends.
    """
    # Prepare
    _forbid_private_runtime_boundaries(monkeypatch)
    _without_runtime_turn_callback(monkeypatch)
    released = asyncio.Event()
    calls_before_release: list[bool] = []

    def respond(_request: httpx.Request) -> httpx.Response:
        calls_before_release.append(not released.is_set())
        return backend_contract_mistral_response("noted")

    backend_contract_mistral_api.mock(side_effect=respond)
    session = await backend_contract_persistent_connection.host.open_session()
    await _act(session, "First")
    preparing, release = _paused(
        monkeypatch, UnifiedHarnessBackendHostAdapter, "_pin_for_fork"
    )
    fork = asyncio.create_task(session.resources.sessions.fork(attach=False))
    try:
        await asyncio.wait_for(preparing.wait(), timeout=5)

        # Do
        goal = await session.resources.goal.set(objective="Keep going")
        # Long enough for an ungated continuation to reach the model.
        await asyncio.sleep(2)
        released.set()
        release.set()
        await asyncio.wait_for(fork, timeout=10)
        async with asyncio.timeout(10):
            while len(calls_before_release) < 2:
                await asyncio.sleep(0.05)
        await session.resources.goal.clear(goal.goal_id)
    finally:
        release.set()
        await asyncio.gather(fork, return_exceptions=True)

    # Assert
    assert calls_before_release[0] is True  # the first Turn, before the fork
    assert not any(calls_before_release[1:])


@pytest.mark.asyncio
async def test_a_message_from_another_session_waits_for_a_fork(
    backend_contract_mistral_api: respx.Route,
    backend_contract_mistral_response: Callable[..., httpx.Response],
    backend_contract_persistent_connection: BackendContractConnection,
    opened_backends: list[Any],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """*Prepare*: An idle Session whose fork pauses while it prepares the
    fork's folder. The runtime does not call the app server back before it
    opens a Turn, as the target runtime will not.
    *Do*: Another Session sends it a message during that pause, then the fork
    goes on.
    *Assert*: The message's Turn is accepted, and reaches the model, only once
    the fork ends.
    """
    # Prepare
    _forbid_private_runtime_boundaries(monkeypatch)
    _without_runtime_turn_callback(monkeypatch)
    released = asyncio.Event()
    calls_before_release: list[bool] = []

    def respond(_request: httpx.Request) -> httpx.Response:
        calls_before_release.append(not released.is_set())
        return backend_contract_mistral_response("answer")

    backend_contract_mistral_api.mock(side_effect=respond)
    session = await backend_contract_persistent_connection.host.open_session()
    await _act(session, "First")
    [backend] = [
        opened for opened in opened_backends if opened.session_id == session.session_id
    ]
    preparing, release = _paused(
        monkeypatch, UnifiedHarnessBackendHostAdapter, "_pin_for_fork"
    )
    fork = asyncio.create_task(session.resources.sessions.fork(attach=False))
    message: asyncio.Task[Any] | None = None
    try:
        await asyncio.wait_for(preparing.wait(), timeout=5)

        # Do
        message = asyncio.create_task(
            backend.enqueue_turn(
                TurnEnqueueParams(
                    session_id=session.session_id,
                    entries=[
                        TurnUserInputEntry(
                            content=[SessionTextContentBlock(text="From a peer")]
                        )
                    ],
                    sender=SessionMessageSender(session_id="peer", title="Peer"),
                )
            )
        )
        await asyncio.sleep(0.5)
        accepted_during_fork = message.done()
        released.set()
        release.set()
        await asyncio.wait_for(fork, timeout=10)
        result = await asyncio.wait_for(message, timeout=10)
        if result.after_response is not None:
            result.after_response()
        async with asyncio.timeout(10):
            while len(calls_before_release) < 2:
                await asyncio.sleep(0.05)
    finally:
        release.set()
        pending = [task for task in (fork, message) if task is not None]
        await asyncio.gather(*pending, return_exceptions=True)

    # Assert
    assert not accepted_during_fork
    assert result.response.turn_id is not None
    assert calls_before_release == [True, False]


@pytest.mark.asyncio
async def test_a_steer_is_not_held_by_a_fork(
    backend_contract_mistral_api: respx.Route,
    backend_contract_mistral_response: Callable[..., httpx.Response],
    backend_contract_gated_mistral_response: Callable[..., httpx.Response],
    backend_contract_persistent_session: AppServerSession,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """*Prepare*: A running Turn, and a fork of the Session that pauses while it
    prepares the fork's folder.
    *Do*: Steer the running Turn during that pause.
    *Assert*: The steer is accepted while the fork is still paused: steering
    starts no Turn, so a fork does not hold it.
    """
    # Prepare
    _forbid_private_runtime_boundaries(monkeypatch)
    started, finish = asyncio.Event(), asyncio.Event()
    backend_contract_mistral_api.mock(
        side_effect=[
            backend_contract_mistral_response("First answer"),
            backend_contract_gated_mistral_response(
                "Running answer", started=started, release=finish
            ),
            backend_contract_mistral_response("Steered answer"),
        ]
    )
    session = backend_contract_persistent_session
    await _act(session, "First")
    preparing, release = _paused(
        monkeypatch, UnifiedHarnessBackendHostAdapter, "_pin_for_fork"
    )
    turn = asyncio.create_task(_act(session, "Running"))
    fork: asyncio.Task[Any] | None = None
    try:
        await asyncio.wait_for(started.wait(), timeout=5)
        fork = asyncio.create_task(session.resources.sessions.fork(attach=False))
        await asyncio.wait_for(preparing.wait(), timeout=5)

        # Do: a steer that raised nothing was accepted by the running Turn.
        await asyncio.wait_for(
            session.inject_user_context(
                "Steer", as_message=True, require_active_turn=True
            ),
            timeout=5,
        )
        fork_still_paused = not fork.done()
    finally:
        finish.set()
        release.set()
        pending = [task for task in (turn, fork) if task is not None]
        await asyncio.gather(*pending, return_exceptions=True)

    # Assert
    assert fork_still_paused


@pytest.mark.asyncio
async def test_a_queued_prompt_settled_before_a_fork_never_starts_during_it(
    backend_contract_mistral_api: respx.Route,
    backend_contract_mistral_response: Callable[..., httpx.Response],
    backend_contract_gated_mistral_response: Callable[..., httpx.Response],
    backend_contract_persistent_session: AppServerSession,
    monkeypatch: pytest.MonkeyPatch,
    session_api_path: bool,
) -> None:
    """*Prepare*: A running Turn with a prompt queued behind it. When the Turn
    ends, the local runtime settles the next Turn with the app server, then
    pauses before it opens the queued prompt.
    *Do*: Fork the Session during that pause, then let the runtime go on.
    *Assert*: The queued prompt starts before the fork holds the Session, never
    while the fork prepares its folder.
    """
    if session_api_path:
        pytest.skip(
            "Direct-path only: on the Session API path the app server owns "
            "the prompt queue, so UnifiedHarnessSessionBackend._start_queued_turn "
            "does not run"
        )
    # Prepare
    _forbid_private_runtime_boundaries(monkeypatch)
    running, finish = asyncio.Event(), asyncio.Event()
    backend_contract_mistral_api.mock(
        side_effect=[
            backend_contract_mistral_response("First answer"),
            backend_contract_gated_mistral_response(
                "Running answer", started=running, release=finish
            ),
            backend_contract_mistral_response("Queued answer"),
        ]
    )
    session = backend_contract_persistent_session
    await _act(session, "First")
    armed, settled, opening = False, asyncio.Event(), asyncio.Event()
    publish = UnifiedHarnessSessionBackend._publish_deferred_integration_snapshots

    async def pause_after_settling(self: UnifiedHarnessSessionBackend) -> None:
        if armed:
            settled.set()
            await opening.wait()
        await publish(self)

    monkeypatch.setattr(
        UnifiedHarnessSessionBackend,
        "_publish_deferred_integration_snapshots",
        pause_after_settling,
    )
    preparing, release = _paused(
        monkeypatch, UnifiedHarnessBackendHostAdapter, "_pin_for_fork"
    )
    started_while_forking: list[bool] = []
    start_queued_turn = UnifiedHarnessSessionBackend._start_queued_turn

    def recording(self: UnifiedHarnessSessionBackend, *args: Any) -> None:
        started_while_forking.append(preparing.is_set() and not release.is_set())
        start_queued_turn(self, *args)

    monkeypatch.setattr(UnifiedHarnessSessionBackend, "_start_queued_turn", recording)
    turn = asyncio.create_task(_act(session, "Running"))
    fork: asyncio.Task[Any] | None = None
    try:
        await asyncio.wait_for(running.wait(), timeout=5)
        await session.enqueue("Queued")
        armed = True
        finish.set()
        await asyncio.wait_for(settled.wait(), timeout=5)

        # Do
        fork = asyncio.create_task(session.resources.sessions.fork(attach=False))
        await asyncio.sleep(0.3)
        opening.set()
        async with asyncio.timeout(10):
            while not started_while_forking:
                await asyncio.sleep(0.02)
        release.set()
        await asyncio.wait_for(fork, timeout=10)
        await asyncio.wait_for(turn, timeout=10)
    finally:
        finish.set()
        opening.set()
        release.set()
        pending = [task for task in (turn, fork) if task is not None]
        await asyncio.gather(*pending, return_exceptions=True)

    # Assert
    assert started_while_forking == [False]


@pytest.mark.asyncio
async def test_a_fork_does_not_wait_for_a_compaction_model_call(
    backend_contract_mistral_api: respx.Route,
    backend_contract_mistral_response: Callable[..., httpx.Response],
    backend_contract_gated_mistral_response: Callable[..., httpx.Response],
    backend_contract_persistent_session: AppServerSession,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """*Prepare*: A Session running a compaction whose model call is held open.
    *Do*: Fork the Session while that model call is still in flight.
    *Assert*: The fork finishes while the compaction's model call is still
    held open, and copies the history from before the compaction.
    """
    # Prepare
    _forbid_private_runtime_boundaries(monkeypatch)
    compacting, finish_compaction = asyncio.Event(), asyncio.Event()
    backend_contract_mistral_api.mock(
        side_effect=[
            backend_contract_mistral_response("First answer"),
            backend_contract_gated_mistral_response(
                "Compacted summary", started=compacting, release=finish_compaction
            ),
        ]
    )
    session = backend_contract_persistent_session
    await _act(session, "First")
    compaction = asyncio.create_task(session.compact())
    try:
        await asyncio.wait_for(compacting.wait(), timeout=5)

        # Do
        forked = await asyncio.wait_for(
            session.resources.sessions.fork(attach=False), timeout=5
        )
        compaction_still_running = not compaction.done()
    finally:
        finish_compaction.set()
        await asyncio.gather(compaction, return_exceptions=True)

    # Assert
    assert compaction_still_running
    assert _texts(forked.state.history) == ["First", "First answer"]


@pytest.mark.asyncio
async def test_a_fork_waits_for_a_reserved_first_turn_to_promote(
    tmp_path: Path,
    backend_contract_persistent_config: None,
    backend_contract_mistral_api: respx.Route,
    backend_contract_mistral_response: Callable[..., httpx.Response],
    backend_contract_gated_mistral_response: Callable[..., httpx.Response],
    process_services: ProcessServices,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """*Prepare*: A worktree-start Session whose first Turn is reserved: the
    worktree checkout finished, and the Turn's preparation is paused in its
    first-Turn fetches before promoting the Runtime.
    *Do*: Fork the Session in that window, then let the fetches finish.
    *Assert*: The fork waits until the reserved Turn has promoted the Session
    rather than racing the promotion and taking the unsaved-Session fork path.
    """
    # Prepare
    _forbid_private_runtime_boundaries(monkeypatch)
    origin, _ = _relocation_repo(tmp_path)
    turn_running, finish_turn = asyncio.Event(), asyncio.Event()
    backend_contract_mistral_api.mock(
        side_effect=[
            backend_contract_gated_mistral_response(
                "First answer", started=turn_running, release=finish_turn
            )
        ]
    )
    fetching, release_fetches = _paused(
        monkeypatch, UnifiedHarnessBackendAdapter, "_wait_for_first_turn_fetches"
    )
    unsaved_fork_calls: list[bool] = []
    unsaved_identity = UnifiedHarnessSessionBackend._unsaved_fork_identity

    def recording_unsaved(self: UnifiedHarnessSessionBackend) -> Any:
        result = unsaved_identity(self)
        unsaved_fork_calls.append(result is not None)
        return result

    monkeypatch.setattr(
        UnifiedHarnessSessionBackend, "_unsaved_fork_identity", recording_unsaved
    )
    connection = await connect_backend_contract_host(
        session_options=SessionOptions(
            cwd=str(origin),
            workspace_roots=[str(origin)],
            worktree=NewWorktreeInput(branch="har/reserved-fork", name="reserved-fork"),
        ),
        capabilities=ClientCapabilities(),
        process_services=process_services,
    )
    fork: asyncio.Task[Any] | None = None
    try:
        session = await connection.host.start_session()
        await connection.client.request(
            "turn/start",
            TurnStartParams(
                session_id=session.session_id,
                message=[TextContentBlock(text="First")],
                client_user_message_id="message-1",
            ),
        )
        await asyncio.wait_for(fetching.wait(), timeout=5)

        # Do
        fork = asyncio.create_task(session.resources.sessions.fork(attach=False))
        for _ in range(15):
            if fork.done() or unsaved_fork_calls:
                break
            await asyncio.sleep(0.05)
        fork_entered_before_promotion = fork.done() or bool(unsaved_fork_calls)
        release_fetches.set()
        await asyncio.wait_for(turn_running.wait(), timeout=10)
        forked = await asyncio.wait_for(fork, timeout=10)
    finally:
        release_fetches.set()
        finish_turn.set()
        if fork is not None:
            await asyncio.gather(fork, return_exceptions=True)
        await connection.host.close()

    # Assert
    assert not fork_entered_before_promotion
    assert unsaved_fork_calls == [False]
    assert forked.state.session.id != session.session_id


@pytest.mark.asyncio
async def test_a_fork_waiting_on_a_reserved_first_turn_wakes_when_promotion_fails(
    tmp_path: Path,
    backend_contract_persistent_config: None,
    process_services: ProcessServices,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """*Prepare*: A worktree-start Session whose reserved first Turn pauses in
    its fetches and then fails when promoting the Runtime.
    *Do*: Start a fork during the fetches, then let the fetches finish so
    promotion raises.
    *Assert*: The fork wakes up instead of hanging and completes cleanly.
    """
    # Prepare
    _forbid_private_runtime_boundaries(monkeypatch)
    origin, _ = _relocation_repo(tmp_path)
    fetching, release_fetches = _paused(
        monkeypatch, UnifiedHarnessBackendAdapter, "_wait_for_first_turn_fetches"
    )
    promote_failed = False
    runtime_for_turn = UnifiedHarnessSessionBackend._runtime_for_turn_locked

    async def failing_promote(
        self: UnifiedHarnessSessionBackend, *args: Any, **kwargs: Any
    ) -> Any:
        nonlocal promote_failed
        if not promote_failed:
            promote_failed = True
            raise RuntimeError("disk full during promotion")
        return await runtime_for_turn(self, *args, **kwargs)

    monkeypatch.setattr(
        UnifiedHarnessSessionBackend, "_runtime_for_turn_locked", failing_promote
    )
    connection = await connect_backend_contract_host(
        session_options=SessionOptions(
            cwd=str(origin),
            workspace_roots=[str(origin)],
            worktree=NewWorktreeInput(
                branch="har/reserved-fork-fail", name="reserved-fork-fail"
            ),
        ),
        capabilities=ClientCapabilities(),
        process_services=process_services,
    )
    fork: asyncio.Task[Any] | None = None
    try:
        session = await connection.host.start_session()
        await connection.client.request(
            "turn/start",
            TurnStartParams(
                session_id=session.session_id,
                message=[TextContentBlock(text="First")],
                client_user_message_id="message-1",
            ),
        )
        await asyncio.wait_for(fetching.wait(), timeout=5)

        # Do
        fork = asyncio.create_task(session.resources.sessions.fork(attach=False))
        await asyncio.sleep(0.2)
        fork_done_before_release = fork.done()
        release_fetches.set()
        forked = await asyncio.wait_for(fork, timeout=10)
    finally:
        release_fetches.set()
        if fork is not None:
            await asyncio.gather(fork, return_exceptions=True)
        await connection.host.close()

    # Assert
    assert not fork_done_before_release
    assert promote_failed
    assert forked.state.session.id != session.session_id
