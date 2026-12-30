from __future__ import annotations

import asyncio
from collections.abc import Callable
import contextlib
import os
from pathlib import Path
import sys
import time

import httpx
import pytest
import respx

from tests.app_server.backend_contract.conftest import (
    BackendContractConnection,
    connect_backend_contract_host,
    refused,
)
from vibe.app_server._process_services import ProcessServices
from vibe.app_server._runtime import HarnessProcess, create_harness_server
from vibe.app_server.client import AppServerClient
from vibe.app_server.events import HistoryEntryAdded, HistoryEntryUpdated, TurnCompleted
from vibe.app_server.host import AppServerHost
from vibe.app_server.models import (
    CancelledEffectState,
    CompletedEffectState,
    FailedEffectState,
    PublicEffectEntry,
    RunningEffectState,
)
from vibe.app_server.protocol import (
    AppServerResponseError,
    ClientCapabilities,
    ClientInfo,
    ProtocolErrorCode,
    SessionOptions,
    SessionShellCommandParams,
)
from vibe.app_server.session import AppServerSession
from vibe.app_server.transport import memory_transport_pair
from vibe.utils.tool_presentation import ToolEffectKind


@pytest.mark.both_paths
@pytest.mark.skipif(sys.platform == "win32", reason="uses POSIX shell commands")
@pytest.mark.asyncio
async def test_manual_shell_command_streams_one_effect_entry_to_the_timeline(
    backend_contract_session: AppServerSession,
) -> None:
    events = [
        event
        async for event in backend_contract_session.resources.shell.run(
            "printf 'hello from the shell'"
        )
    ]

    added = next(event for event in events if isinstance(event, HistoryEntryAdded))
    assert isinstance(added.entry, PublicEffectEntry), (
        "the terminal has no shell effect to draw"
    )
    assert added.entry.detail.kind is ToolEffectKind.SHELL
    updates = [event for event in events if isinstance(event, HistoryEntryUpdated)]
    assert updates, "the effect never reported an outcome"
    assert all(update.entry.id == added.entry.id for update in updates)

    final = updates[-1].entry
    assert isinstance(final, PublicEffectEntry)
    assert isinstance(final.state, CompletedEffectState)
    assert final.state.output_text == "hello from the shell"
    assert any(entry.id == final.id for entry in backend_contract_session.history)


@pytest.mark.both_paths
@pytest.mark.skipif(sys.platform == "win32", reason="uses POSIX shell commands")
@pytest.mark.asyncio
async def test_manual_shell_command_injects_its_output_as_model_context(
    backend_contract_mistral_api: respx.Route,
    backend_contract_mistral_response: Callable[[str], httpx.Response],
    backend_contract_session: AppServerSession,
) -> None:
    backend_contract_mistral_api.mock(
        side_effect=[backend_contract_mistral_response("answer")]
    )

    _ = [
        event
        async for event in backend_contract_session.resources.shell.run(
            "printf 'hello from the shell'"
        )
    ]
    _ = [event async for event in backend_contract_session.act("what did that print?")]

    sent = backend_contract_mistral_api.calls.last.request.content.decode()
    assert "Manual `!` command result" in sent, (
        "the shell result never reached the model as context"
    )
    assert "hello from the shell" in sent


@pytest.mark.one_path
@pytest.mark.skipif(sys.platform == "win32", reason="uses POSIX shell commands")
@pytest.mark.asyncio
async def test_manual_shell_command_reports_the_exit_code_of_a_failure(
    backend_contract_mistral_api: respx.Route,
    backend_contract_mistral_response: Callable[[str], httpx.Response],
    backend_contract_session: AppServerSession,
) -> None:
    backend_contract_mistral_api.mock(
        side_effect=[backend_contract_mistral_response("answer")]
    )

    _ = [
        event
        async for event in backend_contract_session.resources.shell.run(
            "printf 'nope' >&2; exit 3"
        )
    ]
    _ = [event async for event in backend_contract_session.act("what happened?")]

    sent = backend_contract_mistral_api.calls.last.request.content.decode()
    assert "Exit code: 3" in sent
    assert "nope" in sent


@pytest.mark.skipif(sys.platform == "win32", reason="uses POSIX shell commands")
@pytest.mark.asyncio
async def test_a_prompt_queued_during_a_manual_shell_command_waits_for_its_output(
    backend_contract_mistral_api: respx.Route,
    backend_contract_mistral_response: Callable[[str], httpx.Response],
    backend_contract_session: AppServerSession,
    tmp_path: Path,
) -> None:
    """*Prepare*: A manual `!` command that runs until the test releases it.
    *Do*: Queue a prompt while it runs, then release the command.
    *Assert*: The prompt stays queued while the command runs, and its Turn
    reaches the model with the command's output in context.
    """
    # Prepare
    backend_contract_mistral_api.mock(
        side_effect=[backend_contract_mistral_response("answer")]
    )
    session = backend_contract_session
    release = tmp_path / "release"
    stream = session.resources.shell.run(
        f"while [ ! -e '{release}' ]; do sleep 0.05; done; printf 'hello from the shell'"
    )
    assert isinstance(await anext(stream), HistoryEntryAdded)

    # Do
    queued = await session.enqueue("what did that print?")
    await asyncio.sleep(0.3)
    held = await session.read_turn_queue()
    calls_during = backend_contract_mistral_api.call_count
    release.touch()
    _ = [event async for event in stream]
    async with asyncio.timeout(10):
        async for event in session.events():
            if isinstance(event, TurnCompleted):
                break

    # Assert
    assert [item.id for item in held.items] == [queued.id]
    assert calls_during == 0, "the queued prompt started before the command ended"
    sent = backend_contract_mistral_api.calls.last.request.content.decode()
    assert "hello from the shell" in sent
    assert "what did that print?" in sent


@pytest.mark.both_paths
@pytest.mark.skipif(sys.platform == "win32", reason="uses POSIX shell commands")
@pytest.mark.asyncio
async def test_a_prompt_sent_during_a_manual_shell_command_on_the_direct_path_is_refused(
    session_api_path: bool,
    backend_contract_mistral_api: respx.Route,
    backend_contract_session: AppServerSession,
    tmp_path: Path,
) -> None:
    """*Prepare*: The local runtime owns the queue; a manual `!` command runs.
    *Do*: Send a prompt while it runs.
    *Assert*: It is refused, so no Turn starts without the command's output.
    """
    if session_api_path:
        pytest.skip("the app server's queue holds the prompt instead")
    # Prepare
    session = backend_contract_session
    release = tmp_path / "release"
    stream = session.resources.shell.run(
        f"while [ ! -e '{release}' ]; do sleep 0.05; done"
    )
    assert isinstance(await anext(stream), HistoryEntryAdded)

    # Do
    error = await refused(session.enqueue("what did that print?"))
    release.touch()
    _ = [event async for event in stream]

    # Assert
    assert error.code is ProtocolErrorCode.CONFLICT
    assert backend_contract_mistral_api.call_count == 0


@pytest.mark.both_paths
@pytest.mark.skipif(sys.platform == "win32", reason="uses POSIX shell commands")
@pytest.mark.asyncio
async def test_a_prompt_sent_while_a_manual_shell_command_runs_beside_a_turn_is_queued(
    backend_contract_gated_mistral_response: Callable[..., httpx.Response],
    backend_contract_mistral_response: Callable[[str], httpx.Response],
    backend_contract_mistral_api: respx.Route,
    backend_contract_session: AppServerSession,
    tmp_path: Path,
) -> None:
    """*Prepare*: A turn held open, and a manual `!` command running beside it.
    *Do*: Send a prompt, then let the command and the turn end.
    *Assert*: The prompt is accepted and runs as the next Turn, which never
    sees the output of the command that ended during the first one.
    """
    # Prepare
    started = asyncio.Event()
    release_turn = asyncio.Event()
    backend_contract_mistral_api.mock(
        side_effect=[
            backend_contract_gated_mistral_response(
                "finished", started=started, release=release_turn
            ),
            backend_contract_mistral_response("answer"),
        ]
    )
    session = backend_contract_session

    async def consume_turn() -> None:
        _ = [event async for event in session.act("wait")]

    turn = asyncio.create_task(consume_turn())
    release_shell = tmp_path / "release"
    try:
        await asyncio.wait_for(started.wait(), timeout=5)
        stream = session.resources.shell.run(
            f"while [ ! -e '{release_shell}' ]; do sleep 0.05; done; "
            "printf 'side output'"
        )
        assert isinstance(await anext(stream), HistoryEntryAdded)

        # Do
        queued = await session.enqueue("what next?")
        release_shell.touch()
        _ = [event async for event in stream]
    finally:
        release_turn.set()
        await turn
    async with asyncio.timeout(10):
        async for event in session.events():
            if isinstance(event, TurnCompleted):
                break

    # Assert
    assert queued.id
    assert backend_contract_mistral_api.call_count == 2
    sent = backend_contract_mistral_api.calls.last.request.content.decode()
    assert "what next?" in sent
    assert "side output" not in sent


@pytest.mark.skipif(sys.platform == "win32", reason="uses POSIX shell commands")
@pytest.mark.asyncio
async def test_an_interrupted_manual_shell_command_pauses_the_prompt_behind_it(
    backend_contract_connection: BackendContractConnection,
    backend_contract_mistral_api: respx.Route,
    backend_contract_session: AppServerSession,
) -> None:
    """*Prepare*: A prompt queued behind a running manual `!` command.
    *Do*: Interrupt the command.
    *Assert*: The queue pauses with the prompt in it, and no Turn starts.
    """
    # Prepare
    session = backend_contract_session
    stream = session.resources.shell.run("sleep 30")
    added = await anext(stream)
    assert isinstance(added, HistoryEntryAdded)
    queued = await session.enqueue("what did that print?")

    # Do
    await backend_contract_connection.client.request(
        "session/shellCommand",
        SessionShellCommandParams(
            session_id=session.session_id,
            operation_id=added.entry.id,
            action="interrupt",
        ),
    )
    _ = [event async for event in stream]
    await asyncio.sleep(0.3)
    held = await session.read_turn_queue()

    # Assert
    assert held.paused
    assert [item.id for item in held.items] == [queued.id]
    assert backend_contract_mistral_api.call_count == 0


@pytest.mark.skipif(sys.platform == "win32", reason="uses POSIX shell commands")
@pytest.mark.asyncio
async def test_a_manual_shell_request_refused_before_running_leaves_the_queue_going(
    backend_contract_connection: BackendContractConnection,
    backend_contract_mistral_api: respx.Route,
    backend_contract_mistral_response: Callable[[str], httpx.Response],
    backend_contract_session: AppServerSession,
    tmp_path: Path,
) -> None:
    """*Prepare*: A prompt queued behind a running manual `!` command.
    *Do*: Send a second command with the running one's operation ID, then
    release the first.
    *Assert*: The second is refused without pausing the queue, and the prompt
    starts once the first command ends.
    """
    # Prepare
    backend_contract_mistral_api.mock(
        side_effect=[backend_contract_mistral_response("answer")]
    )
    session = backend_contract_session
    release = tmp_path / "release"
    stream = session.resources.shell.run(
        f"while [ ! -e '{release}' ]; do sleep 0.05; done"
    )
    added = await anext(stream)
    assert isinstance(added, HistoryEntryAdded)
    await session.enqueue("what did that print?")

    # Do
    error = await refused(
        backend_contract_connection.client.request(
            "session/shellCommand",
            SessionShellCommandParams(
                session_id=session.session_id,
                command="true",
                operation_id=added.entry.id,
                action="run",
            ),
        )
    )
    held = await session.read_turn_queue()
    release.touch()
    _ = [event async for event in stream]
    async with asyncio.timeout(10):
        async for event in session.events():
            if isinstance(event, TurnCompleted):
                break

    # Assert
    assert error.code is ProtocolErrorCode.CONFLICT
    assert held.paused is False
    assert backend_contract_mistral_api.call_count == 1


@pytest.mark.both_paths
@pytest.mark.skipif(sys.platform == "win32", reason="uses POSIX shell commands")
@pytest.mark.asyncio
async def test_manual_shell_command_during_a_turn_runs_but_skips_injection(
    backend_contract_gated_mistral_response: Callable[..., httpx.Response],
    backend_contract_mistral_api: respx.Route,
    backend_contract_connection: BackendContractConnection,
    backend_contract_session: AppServerSession,
) -> None:
    """*Prepare*: A turn held open by a gated model response.
    *Do*: Run a manual `!` command while the turn is active.
    *Assert*: The command completes and records its effect, but the response
    reports ``contextInjected=False`` and the output never reaches the model.
    """
    # Prepare
    started = asyncio.Event()
    release = asyncio.Event()
    backend_contract_mistral_api.mock(
        return_value=backend_contract_gated_mistral_response(
            "finished", started=started, release=release
        )
    )

    async def consume_turn() -> None:
        _ = [event async for event in backend_contract_session.act("wait")]

    turn = asyncio.create_task(consume_turn())
    try:
        await asyncio.wait_for(started.wait(), timeout=5)

        # Do
        response = await backend_contract_connection.client.request(
            "session/shellCommand",
            SessionShellCommandParams(
                session_id=backend_contract_session.session_id,
                command="printf 'side output'",
                action="run",
                operation_id="shell-mid-turn",
            ),
        )

        # Assert
        assert response["contextInjected"] is False, (
            "a shell during a turn must report that the model saw nothing"
        )
        assert response["accepted"] is True
        restored = _shell_history(backend_contract_session)
        assert [entry.id for entry in restored] == ["shell-mid-turn"]
        assert isinstance(restored[0].state, CompletedEffectState)
        assert restored[0].state.output_text == "side output"
    finally:
        release.set()
        await turn

    sent = backend_contract_mistral_api.calls.last.request.content.decode()
    assert "side output" not in sent, (
        "the mid-turn shell output must not be injected into the model's context"
    )


async def _run_manual_shell(
    session: AppServerSession, command: str
) -> PublicEffectEntry:
    events = [event async for event in session.resources.shell.run(command)]
    return _final_shell_entry(events)


@pytest.mark.skipif(sys.platform == "win32", reason="uses POSIX shell commands")
@pytest.mark.asyncio
async def test_manual_shell_command_without_output_completes_with_empty_streams(
    backend_contract_session: AppServerSession,
) -> None:
    final = await _run_manual_shell(backend_contract_session, "true")

    assert isinstance(final.state, CompletedEffectState)
    assert final.state.output == {"stdout": "", "stderr": "", "output": ""}
    assert final.state.output_text == ""
    assert final.state.display is not None
    assert final.state.display.success is True


@pytest.mark.skipif(sys.platform == "win32", reason="uses POSIX shell commands")
@pytest.mark.asyncio
async def test_manual_shell_command_with_a_non_zero_exit_settles_as_failed(
    backend_contract_session: AppServerSession,
) -> None:
    final = await _run_manual_shell(backend_contract_session, "exit 7")

    assert isinstance(final.state, FailedEffectState)
    assert final.state.error.message == "Command exited with status 7"
    assert final.state.display is not None
    assert final.state.display.success is False


@pytest.mark.skipif(sys.platform == "win32", reason="uses POSIX shell commands")
@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("command", "stream"),
    [("printf '\\377\\376'", "stdout"), ("printf '\\377\\376' >&2", "stderr")],
)
async def test_manual_shell_command_replaces_invalid_utf8_output(
    backend_contract_session: AppServerSession, command: str, stream: str
) -> None:
    final = await _run_manual_shell(backend_contract_session, command)

    assert isinstance(final.state, CompletedEffectState)
    assert isinstance(final.state.output, dict)
    assert final.state.output[stream] == "\ufffd\ufffd"


@pytest.mark.asyncio
async def test_manual_shell_command_is_confined_to_the_workspace(
    backend_contract_connection: BackendContractConnection,
    backend_contract_session: AppServerSession,
) -> None:
    # The filesystem root can never be inside the session's workspace.
    outside = Path(Path.cwd().anchor)

    with pytest.raises(AppServerResponseError, match="outside the workspace"):
        _ = await backend_contract_connection.client.request(
            "session/shellCommand",
            SessionShellCommandParams(
                session_id=backend_contract_session.session_id,
                command="pwd",
                action="run",
                cwd=str(outside),
            ),
        )


def _final_shell_entry(
    events: list[HistoryEntryAdded | HistoryEntryUpdated],
) -> PublicEffectEntry:
    updates = [
        event.entry
        for event in events
        if isinstance(event, HistoryEntryUpdated)
        and isinstance(event.entry, PublicEffectEntry)
    ]
    assert updates, "the effect never reported an outcome"
    return updates[-1]


def _shell_history(session: AppServerSession) -> list[PublicEffectEntry]:
    return [
        entry
        for entry in session.history
        if isinstance(entry, PublicEffectEntry)
        and entry.detail.kind is ToolEffectKind.SHELL
    ]


async def _resume_on_a_new_host(
    session_id: str, *, process_services: ProcessServices
) -> tuple[AppServerSession, BackendContractConnection]:
    """Resume a stored session through a brand-new Host, as a restart would."""
    connection = await connect_backend_contract_host(
        session_options=SessionOptions(),
        capabilities=ClientCapabilities(),
        process_services=process_services,
    )
    session = await connection.host.resume_session(session_id)
    return session, connection


@pytest.mark.both_paths
@pytest.mark.skipif(sys.platform == "win32", reason="uses POSIX shell commands")
@pytest.mark.asyncio
async def test_manual_shell_command_survives_a_new_host(
    backend_contract_persistent_connection: BackendContractConnection,
    process_services: ProcessServices,
) -> None:
    """*Prepare*: A persistent session that ran one manual shell command.
    *Do*: Close it, resume it through a brand-new Host, and read the history.
    *Assert*: The shell effect restores once, with the same id and terminal state.
    """
    session = await backend_contract_persistent_connection.host.open_session()
    events = [
        event
        async for event in session.resources.shell.run("printf 'hello from the shell'")
    ]
    final = _final_shell_entry(events)
    assert isinstance(final.state, CompletedEffectState)
    session_id = session.session_id
    await session.close()

    resumed, resumed_connection = await _resume_on_a_new_host(
        session_id, process_services=process_services
    )
    try:
        restored = _shell_history(resumed)
        assert len(restored) == 1, (
            "the shell effect duplicated or vanished across the restart"
        )
        assert restored[0].id == final.id
        assert restored[0].title == final.title
        assert restored[0].detail == final.detail
        assert isinstance(restored[0].state, CompletedEffectState)
        assert restored[0].state.output_text == final.state.output_text
        assert restored[0].state.duration_ms == final.state.duration_ms
    finally:
        await resumed.close()
        await resumed_connection.host.close()


@pytest.mark.skipif(sys.platform == "win32", reason="uses POSIX shell commands")
@pytest.mark.asyncio
async def test_manual_shell_command_timeout_state_survives_a_new_host(
    backend_contract_persistent_connection: BackendContractConnection,
    process_services: ProcessServices,
) -> None:
    """*Prepare*: A persistent session whose manual shell command timed out.
    *Do*: Close it and resume it through a brand-new Host.
    *Assert*: The restored effect reports the timed-out failure, not a phantom run.
    """
    session = await backend_contract_persistent_connection.host.open_session()
    events = [
        event
        async for event in session.resources.shell.run(
            "printf 'slow'; sleep 5", timeout_seconds=0.2
        )
    ]
    final = _final_shell_entry(events)
    assert isinstance(final.state, FailedEffectState)
    assert final.state.error.message == "Command timed out"
    session_id = session.session_id
    await session.close()

    resumed, resumed_connection = await _resume_on_a_new_host(
        session_id, process_services=process_services
    )
    try:
        restored = _shell_history(resumed)
        assert len(restored) == 1
        assert restored[0].id == final.id
        assert isinstance(restored[0].state, FailedEffectState)
        assert restored[0].state.error.message == "Command timed out"
        assert restored[0].state.output_text == "slow"
    finally:
        await resumed.close()
        await resumed_connection.host.close()


@pytest.mark.skipif(sys.platform == "win32", reason="uses POSIX shell commands")
@pytest.mark.asyncio
async def test_manual_shell_command_interrupt_state_survives_a_new_host(
    backend_contract_persistent_connection: BackendContractConnection,
    process_services: ProcessServices,
) -> None:
    """*Prepare*: A persistent session whose manual shell command was
    interrupted by the user mid-run.
    *Do*: Close it and resume it through a brand-new Host.
    *Assert*: The restored effect reports the interruption, not a phantom run.
    """
    session = await backend_contract_persistent_connection.host.open_session()
    stream = session.resources.shell.run("printf 'slow'; sleep 30")
    added = await anext(stream)
    assert isinstance(added, HistoryEntryAdded), "the terminal has no live effect"
    operation_id = added.entry.id
    events: list[HistoryEntryAdded | HistoryEntryUpdated] = [added]
    # Interrupt only once the streamed output landed, so the recorded state is
    # deterministic instead of racing the command's first write.
    async for event in stream:
        events.append(event)
        if (
            isinstance(event, HistoryEntryUpdated)
            and isinstance(event.entry, PublicEffectEntry)
            and isinstance(event.entry.state, RunningEffectState)
            and event.entry.state.output_text
        ):
            break
    await backend_contract_persistent_connection.client.request(
        "session/shellCommand",
        SessionShellCommandParams(
            session_id=session.session_id, operation_id=operation_id, action="interrupt"
        ),
    )
    events.extend([event async for event in stream])
    final = _final_shell_entry(events)
    assert isinstance(final.state, CancelledEffectState)
    assert final.state.reason == "Command interrupted"
    session_id = session.session_id
    await session.close()

    resumed, resumed_connection = await _resume_on_a_new_host(
        session_id, process_services=process_services
    )
    try:
        restored = _shell_history(resumed)
        assert len(restored) == 1
        assert restored[0].id == operation_id
        assert isinstance(restored[0].state, CancelledEffectState)
        assert restored[0].state.reason == "Command interrupted"
        assert restored[0].state.output_text == "slow"
    finally:
        await resumed.close()
        await resumed_connection.host.close()


@pytest.mark.skipif(sys.platform == "win32", reason="uses POSIX shell commands")
@pytest.mark.asyncio
async def test_manual_shell_command_output_is_capped_in_the_stored_record(
    backend_contract_persistent_connection: BackendContractConnection,
    process_services: ProcessServices,
) -> None:
    """*Prepare*: A persistent Unified session whose command printed past the
    model limit.
    *Do*: Close it and resume it through a brand-new Host.
    *Assert*: The stored record holds no more output than the model saw, while
    the live entry showed everything. The legacy log deliberately stores the
    full output, so this bound is Unified-specific.
    """
    limit = 16_000
    marker = "\n... [truncated]"

    session = await backend_contract_persistent_connection.host.open_session()
    events = [
        event async for event in session.resources.shell.run("yes x | head -c 20000")
    ]
    final = _final_shell_entry(events)
    assert isinstance(final.state, CompletedEffectState)
    full_output = final.state.output_text
    assert len(full_output) == 20_000, "the live stream must stay uncapped"
    session_id = session.session_id
    await session.close()

    resumed, resumed_connection = await _resume_on_a_new_host(
        session_id, process_services=process_services
    )
    try:
        restored = _shell_history(resumed)
        assert len(restored) == 1
        assert isinstance(restored[0].state, CompletedEffectState)
        assert restored[0].state.output_text == full_output[:limit] + marker
        output = restored[0].state.output
        assert isinstance(output, dict)
        assert output["truncated"] is True
    finally:
        await resumed.close()
        await resumed_connection.host.close()


@pytest.mark.skipif(sys.platform == "win32", reason="uses POSIX shell commands")
@pytest.mark.asyncio
async def test_manual_shell_command_past_the_client_cap_keeps_its_stored_output(
    backend_contract_persistent_connection: BackendContractConnection,
    process_services: ProcessServices,
) -> None:
    """*Prepare*: A persistent Unified session whose command printed past the
    client-facing output cap.
    *Do*: Close it and resume it through a brand-new Host.
    *Assert*: The stored record still holds the model-limit stdout and its
    truncation flag, not the output the client cap dropped.
    """
    limit = 16_000
    marker = "\n... [truncated]"

    session = await backend_contract_persistent_connection.host.open_session()
    events = [
        event async for event in session.resources.shell.run("yes x | head -c 120000")
    ]
    assert isinstance(_final_shell_entry(events).state, CompletedEffectState)
    session_id = session.session_id
    await session.close()

    resumed, resumed_connection = await _resume_on_a_new_host(
        session_id, process_services=process_services
    )
    try:
        restored = _shell_history(resumed)
        assert len(restored) == 1
        assert isinstance(restored[0].state, CompletedEffectState)
        output = restored[0].state.output
        assert isinstance(output, dict)
        assert output["stdout"] == "x\n" * (limit // 2) + marker
        assert output["truncated"] is True
    finally:
        await resumed.close()
        await resumed_connection.host.close()


@pytest.mark.skipif(sys.platform == "win32", reason="uses POSIX shell commands")
@pytest.mark.asyncio
async def test_manual_shell_command_rejects_a_reused_operation_id_after_restart(
    backend_contract_persistent_connection: BackendContractConnection,
    process_services: ProcessServices,
) -> None:
    """*Prepare*: A persistent session holding one recorded shell effect.
    *Do*: Resume through a brand-new Host and rerun the same operation id.
    *Assert*: The rerun is rejected and the history still holds one entry.
    """
    session = await backend_contract_persistent_connection.host.open_session()
    _ = await backend_contract_persistent_connection.client.request(
        "session/shellCommand",
        SessionShellCommandParams(
            session_id=session.session_id,
            command="printf 'first run'",
            action="run",
            operation_id="shell-op-1",
        ),
    )
    session_id = session.session_id
    await session.close()

    resumed, resumed_connection = await _resume_on_a_new_host(
        session_id, process_services=process_services
    )
    try:
        with pytest.raises(AppServerResponseError, match="shell-op-1"):
            _ = await resumed_connection.client.request(
                "session/shellCommand",
                SessionShellCommandParams(
                    session_id=resumed.session_id,
                    command="printf 'second run'",
                    action="run",
                    operation_id="shell-op-1",
                ),
            )
        assert [entry.id for entry in _shell_history(resumed)] == ["shell-op-1"]
    finally:
        await resumed.close()
        await resumed_connection.host.close()


@pytest.mark.skipif(sys.platform == "win32", reason="uses POSIX shell commands")
@pytest.mark.asyncio
async def test_client_transport_eof_kills_a_running_shell_process(
    tmp_path: Path,
    backend_contract_session_options: SessionOptions,
    backend_contract_capabilities: ClientCapabilities,
    backend_contract_mistral_api: respx.Route,
    process_services: ProcessServices,
) -> None:
    """*Prepare*: A session whose manual `!` command is still running.
    *Do*: Close the client transport without session/stop, like a client that
    died (VIBE-4913). A stdio-kind harness is not reconnectable, so EOF closes
    the server exactly like the production stdio transport.
    *Assert*: The server peer task ends and the running command's process dies.
    """
    client_transport, server_transport = memory_transport_pair()
    harness = await create_harness_server(
        server_transport,
        transport_kind="stdio",
        process=HarnessProcess(services=process_services),
    )
    client = AppServerClient(client_transport, run_peer=harness.serve)
    host = await AppServerHost.connect(
        client,
        client_info=ClientInfo(name="backend-contract-test", version="0"),
        capabilities=backend_contract_capabilities,
        session_options=backend_contract_session_options,
    )
    session = await host.open_session()
    pid_file = tmp_path / "shell.pid"
    stream = session.resources.shell.run(f"echo $$ > {pid_file}; sleep 60")

    async def drain() -> None:
        async for _event in stream:
            pass

    # Cancelling a foreground read of the stream would interrupt (and kill) the
    # shell command, masking a broken EOF teardown; consume in the background
    # and poll only the pid file.
    reader = asyncio.create_task(drain())
    try:
        deadline = time.monotonic() + 5
        while not (pid_file.exists() and pid_file.read_text().strip()):
            if time.monotonic() > deadline:
                pytest.fail("the shell effect never spawned its process")
            if reader.done():
                pytest.fail("the shell stream ended before the process spawned")
            await asyncio.sleep(0.05)

        # The client dies without session/stop: transport EOF must close the
        # server and kill the running command's process group.
        await client_transport.close()
        peer = client._peer_task
        assert peer is not None
        await asyncio.wait_for(peer, timeout=5)

        pid = int(pid_file.read_text())
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline:
            try:
                os.kill(pid, 0)
            except ProcessLookupError:
                break
            await asyncio.sleep(0.05)
        else:
            pytest.fail("the running shell process outlived the EOF teardown")
    finally:
        reader.cancel()
        with contextlib.suppress(asyncio.CancelledError, Exception):
            await reader
        with contextlib.suppress(Exception):
            await stream.aclose()
        with contextlib.suppress(Exception):
            await client.close()


def _manual_shell_events(
    telemetry_events: list[dict[str, object]],
) -> list[dict[str, object]]:
    return [
        event
        for event in telemetry_events
        if event["event_name"] == "vibe.command.done"
    ]


@pytest.mark.both_paths
@pytest.mark.skipif(sys.platform == "win32", reason="uses POSIX shell commands")
@pytest.mark.asyncio
async def test_manual_shell_command_emits_content_free_telemetry_per_run(
    backend_contract_session: AppServerSession,
    telemetry_events: list[dict[str, object]],
) -> None:
    """*Prepare*: A session running three manual `!` commands (success, failure,
    and a repeat success) with sensitive strings in command and output.
    *Do*: Run all three through ``session/shellCommand``.
    *Assert*: Three ``vibe.command.done`` events fire (zero
    ``vibe.tool_call_finished``), with exact status/error_type/timing fields and
    no command, output, or path leaked.
    """
    _ = await _run_manual_shell(
        backend_contract_session, "printf 'SECRET_STDOUT_TOKEN'"
    )
    _ = await _run_manual_shell(
        backend_contract_session, "printf 'SECRET_STDERR_TOKEN' >&2; exit 3"
    )
    _ = await _run_manual_shell(backend_contract_session, "true")

    assert not [
        e for e in telemetry_events if e["event_name"] == "vibe.tool_call_finished"
    ]
    shell_events = _manual_shell_events(telemetry_events)
    assert len(shell_events) == 3

    expected_outcomes = [
        ("success", None, False),
        ("error", "nonzero_exit", True),
        ("success", None, False),
    ]
    for event, (status, error_type, is_exit_nonzero) in zip(
        shell_events, expected_outcomes, strict=True
    ):
        props = event["properties"]
        assert isinstance(props, dict)
        assert props["command_kind"] == "manual_shell"
        assert props["status"] == status
        assert props["is_exit_nonzero"] is is_exit_nonzero
        assert props["command_environment"] == "unix"
        assert isinstance(props["duration_ms"], int)
        assert not isinstance(props["duration_ms"], bool)
        assert props["duration_ms"] >= 0
        assert props["session_id"] == backend_contract_session.session_id
        assert props["client_name"] == "backend-contract-test"
        if error_type is None:
            assert "error_type" not in props
        else:
            assert props["error_type"] == error_type
        serialized = str(props)
        assert "SECRET_STDOUT_TOKEN" not in serialized
        assert "SECRET_STDERR_TOKEN" not in serialized
        assert "printf" not in serialized


@pytest.mark.both_paths
@pytest.mark.skipif(sys.platform == "win32", reason="uses POSIX shell commands")
@pytest.mark.asyncio
async def test_manual_shell_command_emits_timeout_and_interrupt_telemetry(
    backend_contract_connection: BackendContractConnection,
    backend_contract_session: AppServerSession,
    telemetry_events: list[dict[str, object]],
) -> None:
    """*Prepare*: A session running one command that times out and one that is
    interrupted via ``action="interrupt"``.
    *Do*: Run both through ``session/shellCommand``.
    *Assert*: Timeout emits ``status="error"`` with ``error_type="timeout"`` and
    ``is_exit_nonzero=True``; interrupt emits one ``status="cancelled"`` event
    (none for the interrupt RPC itself).
    """
    _ = [
        event
        async for event in backend_contract_session.resources.shell.run(
            "sleep 5", timeout_seconds=0.1
        )
    ]

    stream = backend_contract_session.resources.shell.run("printf 'ready'; sleep 30")
    added = await anext(stream)
    assert isinstance(added, HistoryEntryAdded), "the terminal has no live effect"
    operation_id = added.entry.id
    async for event in stream:
        if (
            isinstance(event, HistoryEntryUpdated)
            and isinstance(event.entry, PublicEffectEntry)
            and isinstance(event.entry.state, RunningEffectState)
            and event.entry.state.output_text
        ):
            break
    _ = await backend_contract_connection.client.request(
        "session/shellCommand",
        SessionShellCommandParams(
            session_id=backend_contract_session.session_id,
            operation_id=operation_id,
            action="interrupt",
        ),
    )
    _ = [event async for event in stream]

    shell_events = _manual_shell_events(telemetry_events)
    assert len(shell_events) == 2

    timeout_props = shell_events[0]["properties"]
    assert isinstance(timeout_props, dict)
    assert timeout_props["status"] == "error"
    assert timeout_props["error_type"] == "timeout"
    assert timeout_props["is_exit_nonzero"] is True

    interrupt_props = shell_events[1]["properties"]
    assert isinstance(interrupt_props, dict)
    assert interrupt_props["status"] == "cancelled"
    assert "error_type" not in interrupt_props
    assert interrupt_props["is_exit_nonzero"] is None


@pytest.mark.both_paths
@pytest.mark.skipif(sys.platform == "win32", reason="uses POSIX shell commands")
@pytest.mark.asyncio
async def test_manual_shell_telemetry_skips_rejections_and_resume_replay(
    backend_contract_persistent_connection: BackendContractConnection,
    process_services: ProcessServices,
    telemetry_events: list[dict[str, object]],
) -> None:
    """*Prepare*: A persistent session rejecting invalid shell requests, then
    running one valid command and resuming on a brand-new Host.
    *Do*: Trigger empty-command and outside-workspace rejections, run one valid
    command, resume, and retry the same operation id.
    *Assert*: Only the single executed command emits ``vibe.command.done`` —
    neither pre-execution rejections nor session resume re-emit.
    """
    session = await backend_contract_persistent_connection.host.open_session()

    with pytest.raises(AppServerResponseError):
        _ = await backend_contract_persistent_connection.client.request(
            "session/shellCommand",
            {"sessionId": session.session_id, "command": "   ", "action": "run"},
        )
    with pytest.raises(AppServerResponseError, match="outside the workspace"):
        _ = await backend_contract_persistent_connection.client.request(
            "session/shellCommand",
            SessionShellCommandParams(
                session_id=session.session_id,
                command="pwd",
                action="run",
                cwd=str(Path(Path.cwd().anchor)),
            ),
        )
    assert _manual_shell_events(telemetry_events) == []

    _ = await backend_contract_persistent_connection.client.request(
        "session/shellCommand",
        SessionShellCommandParams(
            session_id=session.session_id,
            command="true",
            action="run",
            operation_id="shell-telemetry-once",
        ),
    )
    assert len(_manual_shell_events(telemetry_events)) == 1
    session_id = session.session_id
    await session.close()

    resumed, resumed_connection = await _resume_on_a_new_host(
        session_id, process_services=process_services
    )
    try:
        assert len(_shell_history(resumed)) == 1
        assert len(_manual_shell_events(telemetry_events)) == 1
        with pytest.raises(AppServerResponseError, match="shell-telemetry-once"):
            _ = await resumed_connection.client.request(
                "session/shellCommand",
                SessionShellCommandParams(
                    session_id=resumed.session_id,
                    command="true",
                    action="run",
                    operation_id="shell-telemetry-once",
                ),
            )
        assert len(_manual_shell_events(telemetry_events)) == 1
    finally:
        await resumed.close()
        await resumed_connection.host.close()


@pytest.mark.both_paths
@pytest.mark.skipif(sys.platform == "win32", reason="uses POSIX shell commands")
@pytest.mark.asyncio
async def test_manual_shell_command_succeeds_when_telemetry_fails(
    backend_contract_session: AppServerSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    """*Prepare*: A session whose telemetry recorder raises unexpectedly.
    *Do*: Run a manual `!` command.
    *Assert*: Telemetry errors are isolated and the command still completes.
    """
    from vibe.core.telemetry.session import SessionTelemetry

    def _boom(*_args: object, **_kwargs: object) -> None:
        raise RuntimeError("telemetry unavailable")

    monkeypatch.setattr(SessionTelemetry, "record_manual_shell_done", _boom)

    final = await _run_manual_shell(backend_contract_session, "printf 'still ok'")

    assert isinstance(final.state, CompletedEffectState)
    assert final.state.output_text == "still ok"


@pytest.mark.both_paths
@pytest.mark.asyncio
async def test_manual_shell_command_emits_execution_error_without_raw_message(
    backend_contract_connection: BackendContractConnection,
    backend_contract_session: AppServerSession,
    telemetry_events: list[dict[str, object]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """*Prepare*: A shell runner whose spawn fails with an OS error carrying a
    private path.
    *Do*: Invoke ``session/shellCommand``.
    *Assert*: One ``vibe.command.done`` event fires with
    ``status="error"``, ``error_type="execution_error"``,
    ``is_exit_nonzero=None``, and no raw error text.
    """
    import vibe.app_server._shell as app_shell

    async def _fail_spawn(*_args: object, **_kwargs: object) -> object:
        raise OSError("PRIVATE_OS_PATH missing")

    monkeypatch.setattr(app_shell, "spawn_shell_command", _fail_spawn)

    with pytest.raises(AppServerResponseError):
        _ = await backend_contract_connection.client.request(
            "session/shellCommand",
            SessionShellCommandParams(
                session_id=backend_contract_session.session_id,
                command="printf 'never ran'",
                action="run",
            ),
        )

    shell_events = _manual_shell_events(telemetry_events)
    assert len(shell_events) == 1
    props = shell_events[0]["properties"]
    assert isinstance(props, dict)
    assert props["command_kind"] == "manual_shell"
    assert props["status"] == "error"
    assert props["error_type"] == "execution_error"
    assert props["is_exit_nonzero"] is None
    assert "PRIVATE_OS_PATH" not in str(props)
    assert "never ran" not in str(props)


@pytest.mark.both_paths
@pytest.mark.asyncio
async def test_manual_shell_command_emits_cancelled_telemetry_on_task_cancellation(
    backend_contract_session: AppServerSession,
    telemetry_events: list[dict[str, object]],
    opened_backends: list[object],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """*Prepare*: A shell run whose task is cancelled mid-flight while
    ``_record_shell_effect`` is also cancelled (as during shutdown/teardown).
    *Do*: Call ``_run_manual_shell`` directly on the opened backend.
    *Assert*: ``asyncio.CancelledError`` propagates and one
    ``vibe.command.done`` event fires with ``status="cancelled"``,
    ``is_exit_nonzero=None``, and no ``error_type``.
    """
    from vibe.app_server._unified_harness_backend_adapter import (
        UnifiedHarnessBackendAdapter,
    )
    from vibe.app_server.protocol import ShellRunParams

    backend = next(
        b for b in opened_backends if isinstance(b, UnifiedHarnessBackendAdapter)
    )

    async def _cancel_run(*_args: object, **_kwargs: object) -> object:
        raise asyncio.CancelledError

    async def _cancel_record(*_args: object, **_kwargs: object) -> None:
        raise asyncio.CancelledError

    monkeypatch.setattr(backend._host_shell.controller, "run", _cancel_run)
    monkeypatch.setattr(backend, "_record_shell_effect", _cancel_record)

    with pytest.raises(asyncio.CancelledError):
        _ = await backend._run_manual_shell(
            ShellRunParams(
                session_id=backend_contract_session.session_id,
                operation_id="cancelled-shell-op",
                command="sleep 60",
                timeout_seconds=30.0,
            )
        )

    shell_events = _manual_shell_events(telemetry_events)
    assert len(shell_events) == 1
    props = shell_events[0]["properties"]
    assert isinstance(props, dict)
    assert props["command_kind"] == "manual_shell"
    assert props["status"] == "cancelled"
    assert "error_type" not in props
    assert props["is_exit_nonzero"] is None
    assert isinstance(props["duration_ms"], int)
    assert not isinstance(props["duration_ms"], bool)
    assert props["duration_ms"] >= 0
