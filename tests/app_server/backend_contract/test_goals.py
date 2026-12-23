from __future__ import annotations

import asyncio
from collections.abc import Callable
import json
from pathlib import Path

import httpx
import pytest
import respx

from tests.app_server.backend_contract.conftest import (
    BackendContractConnection,
    connect_backend_contract_host,
)
from vibe.app_server._goal_notice_store import read_stored_goal_notices
from vibe.app_server._process_services import ProcessServices
from vibe.app_server._session_projection import HISTORY_PAGE_WINDOW
from vibe.app_server.models import (
    GoalNoticeDetail,
    GoalStatus,
    GoalStatusReason,
    PublicMessageEntry,
    PublicNoticeEntry,
    PublicTurnStatus,
)
from vibe.app_server.protocol import (
    AppServerResponseError,
    ClientCapabilities,
    ProtocolErrorCode,
    SessionOptions,
)
from vibe.app_server.session import AppServerSession


async def _wait_for_goal(session: AppServerSession, *, present: bool) -> None:
    async with asyncio.timeout(3):
        while (session.state.session.goal is not None) != present:
            await asyncio.sleep(0.01)


@pytest.mark.asyncio
async def test_goal_resource_supports_set_edit_and_clear(
    backend_contract_session: AppServerSession,
) -> None:
    """*Prepare*: An attached session with no goal.
    *Do*: Set, edit, pause and clear the goal through the public resource.
    *Assert*: Each mutation returns the authoritative goal, and the session
    state follows it without a re-read.
    """
    # Prepare
    resource = backend_contract_session.resources.goal
    assert await resource.get() is None

    # Do
    created = await resource.set(objective="Make CI green", token_budget=50_000)
    await _wait_for_goal(backend_contract_session, present=True)
    live = backend_contract_session.state.session.goal
    edited = await resource.set(
        objective="Make CI green on Linux", expected_revision=created.revision
    )
    paused = await resource.set(status="paused")
    cleared = await resource.clear(paused.goal_id)
    await _wait_for_goal(backend_contract_session, present=False)

    # Assert
    assert created.status is GoalStatus.ACTIVE
    assert live == created
    assert edited.goal_id == created.goal_id
    assert edited.token_budget == 50_000
    assert edited.objective_revision == created.objective_revision + 1
    assert paused.status is GoalStatus.PAUSED
    assert cleared is True
    assert await resource.get() is None


@pytest.mark.asyncio
async def test_a_stale_goal_edit_is_rejected_with_conflict(
    backend_contract_session: AppServerSession,
) -> None:
    """*Prepare*: A goal edited once since the client read it.
    *Do*: Send an edit expecting the old revision.
    *Assert*: The server rejects it with a conflict and keeps the newer goal.
    """
    # Prepare
    resource = backend_contract_session.resources.goal
    created = await resource.set(objective="First")
    newer = await resource.set(objective="Second")

    # Do
    with pytest.raises(AppServerResponseError) as exc_info:
        await resource.set(objective="Stale", expected_revision=created.revision)

    # Assert
    assert exc_info.value.error.code is ProtocolErrorCode.CONFLICT
    assert await resource.get() == newer


@pytest.mark.asyncio
async def test_an_edit_or_clear_of_a_replaced_goal_is_rejected_with_conflict(
    backend_contract_session: AppServerSession,
) -> None:
    """*Prepare*: Goal A, replaced by goal B from another client; both start at
    revision 1.
    *Do*: Edit and clear expecting A's id and revision, as A's open edit form
    and clear confirmation do.
    *Assert*: Both are conflicts, and B is untouched.
    """
    # Prepare
    resource = backend_contract_session.resources.goal
    first = await resource.set(objective="Goal A")
    second = await resource.set(
        objective="Goal B", replace=True, expected_goal_id=first.goal_id
    )
    assert second.revision == first.revision

    # Do
    with pytest.raises(AppServerResponseError) as edit_error:
        await resource.set(
            objective="Goal A, edited",
            expected_goal_id=first.goal_id,
            expected_revision=first.revision,
        )
    with pytest.raises(AppServerResponseError) as clear_error:
        await resource.clear(first.goal_id)

    # Assert
    assert edit_error.value.error.code is ProtocolErrorCode.CONFLICT
    assert clear_error.value.error.code is ProtocolErrorCode.CONFLICT
    assert await resource.get() == second


@pytest.mark.asyncio
async def test_an_edit_of_a_cleared_goal_is_rejected_with_conflict(
    backend_contract_session: AppServerSession,
) -> None:
    """*Prepare*: A goal the client read, then cleared elsewhere.
    *Do*: Save the client's edit, which expects that goal's revision.
    *Assert*: A conflict, and no goal was created.
    """
    # Prepare
    resource = backend_contract_session.resources.goal
    created = await resource.set(objective="Goal")
    await resource.clear(created.goal_id)

    # Do
    with pytest.raises(AppServerResponseError) as exc_info:
        await resource.set(
            objective="Edited",
            expected_goal_id=created.goal_id,
            expected_revision=created.revision,
        )

    # Assert
    assert exc_info.value.error.code is ProtocolErrorCode.CONFLICT
    assert await resource.get() is None


@pytest.mark.asyncio
async def test_an_oversized_objective_is_rejected(
    backend_contract_session: AppServerSession,
) -> None:
    # Do
    with pytest.raises(AppServerResponseError) as exc_info:
        await backend_contract_session.resources.goal.set(objective="x" * 4001)

    # Assert
    assert exc_info.value.error.code is ProtocolErrorCode.INVALID_PARAMS


@pytest.mark.one_path
@pytest.mark.asyncio
async def test_an_active_goal_comes_back_paused_after_resume(
    backend_contract_mistral_api: respx.Route,
    backend_contract_mistral_response: Callable[[str], httpx.Response],
    backend_contract_persistent_connection: BackendContractConnection,
    process_services: ProcessServices,
) -> None:
    """*Prepare*: A persisted session with an active goal, closed.
    *Do*: Resume it from a fresh Host, and list sessions.
    *Assert*: The goal is restored paused (suspended), and the catalogue row
    reports it.
    """
    # Prepare
    backend_contract_mistral_api.mock(
        return_value=backend_contract_mistral_response("stored")
    )
    session = await backend_contract_persistent_connection.host.open_session()
    _ = [event async for event in session.act("persist the session")]
    created = await session.resources.goal.set(objective="Keep going")
    session_id = session.session_id
    await session.close()
    resumed_connection = await connect_backend_contract_host(
        session_options=SessionOptions(),
        capabilities=ClientCapabilities(),
        process_services=process_services,
    )

    # Do
    resumed = await resumed_connection.host.resume_session(session_id)
    try:
        restored = await resumed.resources.goal.get()
        state_goal = resumed.state.session.goal
    finally:
        await resumed.close()
    passive_connection = await connect_backend_contract_host(
        session_options=SessionOptions(),
        capabilities=ClientCapabilities(),
        process_services=process_services,
    )
    try:
        listed = await passive_connection.host.list_sessions()
    finally:
        await passive_connection.host.close()

    # Assert
    assert restored is not None
    assert restored.goal_id == created.goal_id
    assert restored.status is GoalStatus.PAUSED
    assert restored.status_reason is GoalStatusReason.SUSPENDED
    assert state_goal == restored
    row = next(item for item in listed if item.id == session_id)
    assert row.goal is not None
    assert row.goal.goal_id == created.goal_id


@pytest.mark.asyncio
async def test_clear_history_starts_without_a_goal(
    backend_contract_persistent_session: AppServerSession,
) -> None:
    # Prepare
    await backend_contract_persistent_session.resources.goal.set(objective="Goal")

    # Do
    await backend_contract_persistent_session.clear_history()

    # Assert
    assert await backend_contract_persistent_session.resources.goal.get() is None
    assert backend_contract_persistent_session.state.session.goal is None


@pytest.mark.one_path
@pytest.mark.asyncio
async def test_a_fork_starts_without_a_goal(
    backend_contract_mistral_api: respx.Route,
    backend_contract_mistral_response: Callable[[str], httpx.Response],
    backend_contract_persistent_session: AppServerSession,
) -> None:
    # Prepare
    backend_contract_mistral_api.mock(
        return_value=backend_contract_mistral_response("stored")
    )
    _ = [event async for event in backend_contract_persistent_session.act("persist")]
    await backend_contract_persistent_session.resources.goal.set(objective="Goal")

    # Do
    fork = await backend_contract_persistent_session.resources.sessions.fork()

    # Assert: the session now runs the fork, which has no goal.
    assert fork.source_session_id != fork.state.session.id
    assert fork.state.session.goal is None
    assert await backend_contract_persistent_session.resources.goal.get() is None


@pytest.mark.one_path
@pytest.mark.asyncio
async def test_a_rewind_keeps_a_goal_set_before_the_rewound_message(
    backend_contract_mistral_api: respx.Route,
    backend_contract_mistral_response: Callable[[str], httpx.Response],
    backend_contract_persistent_session: AppServerSession,
) -> None:
    """*Prepare*: A paused goal set between two turns.
    *Do*: Rewind in place to the second turn.
    *Assert*: The session still has the same goal, with its counters, and the
    notice recorded before the rewound message stays.
    """
    # Prepare
    backend_contract_mistral_api.mock(
        return_value=backend_contract_mistral_response("answer")
    )
    session = backend_contract_persistent_session
    _ = [event async for event in session.act("First", client_message_id="u-1")]
    created = await session.resources.goal.set(objective="Goal", status="paused")
    _ = [event async for event in session.act("Second", client_message_id="u-2")]
    second = next(
        entry.id
        for entry in session.history
        if isinstance(entry, PublicMessageEntry) and entry.text == "Second"
    )

    # Do
    await session.resources.sessions.rewind(second, restore_files=False, inplace=True)
    after = await session.resources.goal.get()

    # Assert
    assert after is not None
    assert after.goal_id == created.goal_id
    assert after.tokens_used == created.tokens_used
    assert [event for event, _ in _goal_notices(session)] == ["set"]


@pytest.mark.one_path
@pytest.mark.asyncio
async def test_a_rewind_to_before_the_goal_clears_it(
    backend_contract_mistral_api: respx.Route,
    backend_contract_mistral_response: Callable[[str], httpx.Response],
    backend_contract_persistent_session: AppServerSession,
) -> None:
    """*Prepare*: A session with two turns, then a goal set after both.
    *Do*: Rewind in place to the second turn.
    *Assert*: The rewound conversation never had the goal: the session has
    none, and the transcript no longer shows its notice.
    """
    # Prepare
    backend_contract_mistral_api.mock(
        return_value=backend_contract_mistral_response("answer")
    )
    session = backend_contract_persistent_session
    _ = [event async for event in session.act("First", client_message_id="u-1")]
    _ = [event async for event in session.act("Second", client_message_id="u-2")]
    await session.resources.goal.set(objective="Goal", status="paused")
    second = next(
        entry.id
        for entry in session.history
        if isinstance(entry, PublicMessageEntry) and entry.text == "Second"
    )

    # Do
    await session.resources.sessions.rewind(second, restore_files=False, inplace=True)
    await _wait_for_goal(session, present=False)

    # Assert
    assert await session.resources.goal.get() is None
    assert _goal_notices(session) == []


@pytest.mark.one_path
@pytest.mark.asyncio
async def test_a_fork_rewind_to_before_the_goal_leaves_it_with_the_source(
    backend_contract_mistral_api: respx.Route,
    backend_contract_mistral_response: Callable[[str], httpx.Response],
    backend_contract_persistent_session: AppServerSession,
) -> None:
    """*Prepare*: A session with two turns, then a goal set after both.
    *Do*: Rewind into a fork at the second turn.
    *Assert*: The fork, whose conversation predates the goal, starts without it.
    """
    # Prepare
    backend_contract_mistral_api.mock(
        return_value=backend_contract_mistral_response("answer")
    )
    session = backend_contract_persistent_session
    _ = [event async for event in session.act("First", client_message_id="u-1")]
    _ = [event async for event in session.act("Second", client_message_id="u-2")]
    await session.resources.goal.set(objective="Goal", status="paused")
    second = next(
        entry.id
        for entry in session.history
        if isinstance(entry, PublicMessageEntry) and entry.text == "Second"
    )

    # Do
    await session.resources.sessions.rewind(second, restore_files=False, inplace=False)

    # Assert
    assert await session.resources.goal.get() is None
    assert session.state.session.goal is None


@pytest.mark.one_path
@pytest.mark.asyncio
async def test_a_fork_rewind_carries_no_goal_notice_it_cannot_place(
    backend_contract_mistral_api: respx.Route,
    backend_contract_mistral_response: Callable[[str], httpx.Response],
    backend_contract_persistent_session: AppServerSession,
) -> None:
    """*Prepare*: A goal set between two turns, which records a notice.
    *Do*: Rewind into a fork at the second turn.
    *Assert*: The fork keeps the goal, but its history starts with the first
    message: the copied entries have no turn ids or times to place the
    source's notices against.
    """
    # Prepare
    backend_contract_mistral_api.mock(
        return_value=backend_contract_mistral_response("answer")
    )
    session = backend_contract_persistent_session
    _ = [event async for event in session.act("First", client_message_id="u-1")]
    created = await session.resources.goal.set(objective="Goal", status="paused")
    _ = [event async for event in session.act("Second", client_message_id="u-2")]
    second = next(
        entry.id
        for entry in session.history
        if isinstance(entry, PublicMessageEntry) and entry.text == "Second"
    )

    # Do
    await session.resources.sessions.rewind(second, restore_files=False, inplace=False)
    after = await session.resources.goal.get()

    # Assert
    assert after is not None
    assert after.goal_id == created.goal_id
    assert _goal_notices(session) == []
    first = session.history[0]
    assert isinstance(first, PublicMessageEntry)
    assert first.text == "First"


def _tool_call(
    call_id: str, name: str, arguments: dict[str, object]
) -> dict[str, object]:
    return {
        "id": call_id,
        "index": 0,
        "function": {"name": name, "arguments": json.dumps(arguments)},
    }


def _tools_until_seen(
    text: str,
    build: Callable[..., httpx.Response],
    *,
    first: httpx.Response | None = None,
) -> Callable[[httpx.Request], httpx.Response]:
    """A model that calls ``get_goal`` until a request carries ``text``, then
    answers. It waits on the hidden note itself, not on a timer.
    """
    held = [] if first is None else [first]
    count = 0

    def reply(request: httpx.Request) -> httpx.Response:
        nonlocal count
        count += 1
        if held:
            return held.pop()
        if text in request.content.decode() or count > 200:
            return build("Wrapped up.")
        return build("", tool_calls=[_tool_call(f"get-{count}", "get_goal", {})])

    return reply


def _notices(session: AppServerSession, event: str) -> list[PublicNoticeEntry]:
    return [
        entry
        for entry in session.history
        if isinstance(entry, PublicNoticeEntry)
        and isinstance(entry.detail, GoalNoticeDetail)
        and entry.detail.event == event
    ]


async def _wait_for_status(
    session: AppServerSession, status: GoalStatus, *, timeout: float = 10
) -> None:
    async with asyncio.timeout(timeout):
        while (
            session.state.session.goal is None
            or session.state.session.goal.status is not status
        ):
            await asyncio.sleep(0.02)


@pytest.mark.both_paths
@pytest.mark.asyncio
async def test_continuations_run_until_the_model_completes_the_goal(
    backend_contract_mistral_api: respx.Route,
    backend_contract_mistral_response: Callable[..., httpx.Response],
    backend_contract_persistent_session: AppServerSession,
) -> None:
    """*Prepare*: A session whose model works for two turns, then completes.
    *Do*: Set a goal and let the session run on its own.
    *Assert*: The goal completes after continuation turns and then leaves the
    session; the completion notice carries the final counts and its turn, no
    user bubble appears, and the model saw the hidden continuation message.
    """
    # Prepare
    session = backend_contract_persistent_session
    backend_contract_mistral_api.mock(
        return_value=backend_contract_mistral_response("stored")
    )
    _ = [event async for event in session.act("persist")]
    backend_contract_mistral_api.mock(
        side_effect=[
            backend_contract_mistral_response("Working on step one."),
            backend_contract_mistral_response(
                "",
                tool_calls=[
                    _tool_call("goal-1", "update_goal", {"status": "complete"})
                ],
            ),
            backend_contract_mistral_response("Done: every requirement is met."),
        ]
    )
    user_messages_before = sum(
        isinstance(entry, PublicMessageEntry) and entry.role == "user"
        for entry in session.history
    )

    # Do
    await session.resources.goal.set(objective="Finish the two steps")
    await _wait_for_status(session, GoalStatus.COMPLETE)
    # The goal's removal and its completion notice arrive as two events.
    async with asyncio.timeout(10):
        while session.state.session.goal is not None or not _notices(
            session, "completed"
        ):
            await asyncio.sleep(0.02)

    # Assert
    [completed] = _notices(session, "completed")
    assert isinstance(completed.detail, GoalNoticeDetail)
    assert completed.detail.status_reason is GoalStatusReason.MODEL
    assert completed.detail.tokens_used > 0
    assert completed.detail.objective == "Finish the two steps"
    assert completed.message == "Goal complete: Finish the two steps"
    assert completed.turn_id is not None
    assert await session.resources.goal.get() is None
    user_messages_after = sum(
        isinstance(entry, PublicMessageEntry) and entry.role == "user"
        for entry in session.history
    )
    assert user_messages_after == user_messages_before
    sent = json.dumps(
        json.loads(backend_contract_mistral_api.calls[-1].request.content)
    )
    assert "Continue working toward the session goal" in sent


@pytest.mark.both_paths
@pytest.mark.asyncio
async def test_continuations_that_only_report_keep_the_goal_running(
    backend_contract_mistral_api: respx.Route,
    backend_contract_mistral_response: Callable[..., httpx.Response],
    backend_contract_persistent_session: AppServerSession,
) -> None:
    """*Prepare*: A model that answers four continuations with a report and no
    tool call, then completes the goal.
    *Do*: Set a goal and let the session run on its own.
    *Assert*: The reports do not block the goal: it runs until the model
    completes it, with no "Goal blocked" notice.
    """
    # Prepare
    session = backend_contract_persistent_session
    backend_contract_mistral_api.mock(
        return_value=backend_contract_mistral_response("stored")
    )
    _ = [event async for event in session.act("persist")]
    backend_contract_mistral_api.mock(
        side_effect=[
            *(
                backend_contract_mistral_response(
                    f"Status: item {index} of 4 is next. Which one should I tackle?"
                )
                for index in range(1, 5)
            ),
            backend_contract_mistral_response(
                "",
                tool_calls=[
                    _tool_call("goal-1", "update_goal", {"status": "complete"})
                ],
            ),
            backend_contract_mistral_response("Done."),
        ]
    )

    # Do
    await session.resources.goal.set(objective="Work through the four items")
    async with asyncio.timeout(15):
        while not _notices(session, "completed"):
            await asyncio.sleep(0.02)

    # Assert
    events = [event for event, _ in _goal_notices(session)]
    assert "blocked" not in events
    assert events.count("continued") == 5


@pytest.mark.both_paths
@pytest.mark.asyncio
async def test_empty_continuations_block_the_goal_and_say_why(
    backend_contract_mistral_api: respx.Route,
    backend_contract_mistral_response: Callable[..., httpx.Response],
    backend_contract_persistent_session: AppServerSession,
) -> None:
    """*Prepare*: A model that answers every continuation with nothing.
    *Do*: Set a goal and let it run.
    *Assert*: After three empty continuations the goal is blocked for lack of
    progress, no continuation follows, and the notice says why and how to
    resume.
    """
    # Prepare
    session = backend_contract_persistent_session
    backend_contract_mistral_api.mock(
        return_value=backend_contract_mistral_response("stored")
    )
    _ = [event async for event in session.act("persist")]
    backend_contract_mistral_api.mock(
        return_value=backend_contract_mistral_response("")
    )

    # Do
    await session.resources.goal.set(objective="Keep going")
    await _wait_for_status(session, GoalStatus.BLOCKED)
    async with asyncio.timeout(5):
        while not _notices(session, "blocked"):
            await asyncio.sleep(0.02)
    calls = len(backend_contract_mistral_api.calls)
    await asyncio.sleep(1.5)

    # Assert
    goal = session.state.session.goal
    assert goal is not None
    assert goal.status_reason is GoalStatusReason.NO_PROGRESS
    assert len(backend_contract_mistral_api.calls) == calls
    events = [event for event, _ in _goal_notices(session)]
    assert events == ["set", "continued", "continued", "continued", "blocked"]
    [blocked] = _notices(session, "blocked")
    assert blocked.message == (
        "Goal blocked: the last 3 automatic turns ended without an answer or a "
        "tool call. Run /goal resume to continue."
    )
    assert isinstance(blocked.detail, GoalNoticeDetail)
    assert blocked.detail.error is not None


@pytest.mark.both_paths
@pytest.mark.asyncio
async def test_interrupting_a_goal_turn_pauses_the_goal(
    backend_contract_gated_mistral_response: Callable[..., httpx.Response],
    backend_contract_mistral_api: respx.Route,
    backend_contract_mistral_response: Callable[..., httpx.Response],
    backend_contract_persistent_session: AppServerSession,
) -> None:
    """*Prepare*: An active goal whose continuation turn is in flight.
    *Do*: Interrupt the turn, as Esc does.
    *Assert*: The goal is paused with the interrupted reason, and no new
    continuation starts.
    """
    # Prepare
    session = backend_contract_persistent_session
    backend_contract_mistral_api.mock(
        return_value=backend_contract_mistral_response("stored")
    )
    _ = [event async for event in session.act("persist")]
    started = asyncio.Event()
    release = asyncio.Event()
    backend_contract_mistral_api.mock(
        return_value=backend_contract_gated_mistral_response(
            "never", started=started, release=release
        )
    )
    await session.resources.goal.set(objective="Long work")
    try:
        await asyncio.wait_for(started.wait(), timeout=10)
        # The client interrupts the turn it sees, as a user's Esc does.
        async with asyncio.timeout(5):
            while (
                session.state.latest_turn is None
                or session.state.latest_turn.status != "in_progress"
            ):
                await asyncio.sleep(0.02)

        # Do
        await session.interrupt()
        await _wait_for_status(session, GoalStatus.PAUSED)
    finally:
        release.set()
    calls = len(backend_contract_mistral_api.calls)
    await asyncio.sleep(1.5)

    # Assert
    goal = session.state.session.goal
    assert goal is not None
    assert goal.status_reason is GoalStatusReason.INTERRUPTED
    assert len(backend_contract_mistral_api.calls) == calls


@pytest.mark.both_paths
@pytest.mark.asyncio
async def test_a_goal_stops_at_its_token_budget(
    backend_contract_mistral_api: respx.Route,
    backend_contract_mistral_response: Callable[..., httpx.Response],
    backend_contract_persistent_session: AppServerSession,
) -> None:
    """*Prepare*: A goal whose budget is smaller than one model call.
    *Do*: Let it run.
    *Assert*: After one turn it is budget limited, with its usage recorded.
    """
    # Prepare
    session = backend_contract_persistent_session
    backend_contract_mistral_api.mock(
        return_value=backend_contract_mistral_response("stored")
    )
    _ = [event async for event in session.act("persist")]
    backend_contract_mistral_api.mock(
        side_effect=lambda _request: backend_contract_mistral_response("Some progress.")
    )

    # Do
    await session.resources.goal.set(objective="Big work", token_budget=10)
    await _wait_for_status(session, GoalStatus.BUDGET_LIMITED)

    # Assert
    goal = session.state.session.goal
    assert goal is not None
    assert goal.tokens_used >= 10


@pytest.mark.both_paths
@pytest.mark.asyncio
async def test_a_turn_that_reaches_the_budget_is_asked_to_wrap_up(
    backend_contract_mistral_api: respx.Route,
    backend_contract_mistral_response: Callable[..., httpx.Response],
    backend_contract_persistent_session: AppServerSession,
) -> None:
    """*Prepare*: A goal whose budget is smaller than one model call, and a
    model that keeps calling a tool until it reads the wrap-up note.
    *Do*: Let the goal run until the budget stops it mid-turn.
    *Assert*: A later model call of that same turn carries the hidden wrap-up
    note, and the transcript shows no message for it.
    """
    # Prepare
    session = backend_contract_persistent_session
    backend_contract_mistral_api.mock(
        return_value=backend_contract_mistral_response("stored")
    )
    _ = [event async for event in session.act("persist")]
    note = "Wrap up this turn soon"
    backend_contract_mistral_api.mock(
        side_effect=_tools_until_seen(note, backend_contract_mistral_response)
    )

    # Do
    await session.resources.goal.set(objective="Big work", token_budget=10)
    async with asyncio.timeout(20):
        while not _notices(session, "budget_limited"):
            await asyncio.sleep(0.02)

    # Assert
    requests = [
        call.request.content.decode() for call in backend_contract_mistral_api.calls[1:]
    ]
    # The budget stops the goal on the first call, and no continuation
    # follows a budget stop: a call that carries the note is of that turn.
    assert note not in requests[0]
    carried = next(request for request in requests if note in request)
    assert "reached its token budget" in carried
    assert len(requests) < 200
    assert not any(
        isinstance(entry, PublicMessageEntry) and note in entry.text
        for entry in session.history
    )


@pytest.mark.both_paths
@pytest.mark.asyncio
async def test_a_new_objective_reaches_the_running_turn(
    backend_contract_mistral_api: respx.Route,
    backend_contract_mistral_response: Callable[..., httpx.Response],
    backend_contract_gated_mistral_response: Callable[..., httpx.Response],
    backend_contract_persistent_session: AppServerSession,
) -> None:
    """*Prepare*: A goal whose first turn calls a tool, its first reply held,
    and a model that keeps calling a tool until it reads the new objective.
    *Do*: Change the objective while the reply is held, then release it.
    *Assert*: A later model call of that same turn carries the new
    objective's hidden note, which the transcript does not show.
    """
    # Prepare
    session = backend_contract_persistent_session
    backend_contract_mistral_api.mock(
        return_value=backend_contract_mistral_response("stored")
    )
    _ = [event async for event in session.act("persist")]
    note = "The objective below replaces the previous one"
    started, release = asyncio.Event(), asyncio.Event()
    backend_contract_mistral_api.mock(
        side_effect=_tools_until_seen(
            note,
            backend_contract_mistral_response,
            first=backend_contract_gated_mistral_response(
                "",
                started=started,
                release=release,
                tool_calls=[_tool_call("get-0", "get_goal", {})],
            ),
        )
    )
    created = await session.resources.goal.set(objective="Port the parser")
    async with asyncio.timeout(10):
        await started.wait()

    # Do
    await session.resources.goal.set(
        objective="Port the parser and the lexer", expected_revision=created.revision
    )
    release.set()
    async with asyncio.timeout(20):
        while not any(
            note in call.request.content.decode()
            for call in backend_contract_mistral_api.calls
        ):
            await asyncio.sleep(0.02)
    goal = await session.resources.goal.get()
    assert goal is not None
    await session.resources.goal.clear(goal.goal_id)

    # Assert
    seen = next(
        json.loads(call.request.content)["messages"]
        for call in backend_contract_mistral_api.calls
        if note in call.request.content.decode()
    )
    [steered] = [m for m in seen if note in str(m.get("content"))]
    assert "Port the parser and the lexer" in str(steered["content"])
    # It reached the first turn after a tool result, not the next turn's start.
    assert sum("Continue working toward" in str(m.get("content")) for m in seen) == 1
    assert seen.index(steered) > next(
        i for i, m in enumerate(seen) if m["role"] == "tool"
    )
    assert not any(
        isinstance(entry, PublicMessageEntry) and note in entry.text
        for entry in session.history
    )


@pytest.mark.both_paths
@pytest.mark.asyncio
async def test_a_paused_goal_starts_no_continuation(
    backend_contract_mistral_api: respx.Route,
    backend_contract_mistral_response: Callable[..., httpx.Response],
    backend_contract_persistent_session: AppServerSession,
) -> None:
    # Prepare
    session = backend_contract_persistent_session
    backend_contract_mistral_api.mock(
        return_value=backend_contract_mistral_response("stored")
    )
    _ = [event async for event in session.act("persist")]
    backend_contract_mistral_api.mock(
        side_effect=lambda _request: backend_contract_mistral_response("noted")
    )
    calls = len(backend_contract_mistral_api.calls)

    # Do
    await session.resources.goal.set(objective="Later", status="paused")
    await asyncio.sleep(1.5)

    # Assert
    assert len(backend_contract_mistral_api.calls) == calls


async def _wait_for_model_pause(session: AppServerSession) -> None:
    """Until the model paused the goal and the turn that paused it ended."""
    async with asyncio.timeout(10):
        while not any(
            isinstance(entry.detail, GoalNoticeDetail)
            and entry.detail.status_reason is GoalStatusReason.MODEL
            for entry in _notices(session, "paused")
        ) or (
            session.state.latest_turn is not None
            and session.state.latest_turn.status is PublicTurnStatus.IN_PROGRESS
        ):
            await asyncio.sleep(0.02)


def _goal_notices(session: AppServerSession) -> list[tuple[str, str]]:
    return [
        (entry.detail.event, entry.message)
        for entry in session.history
        if isinstance(entry, PublicNoticeEntry)
        and isinstance(entry.detail, GoalNoticeDetail)
    ]


@pytest.mark.both_paths
@pytest.mark.asyncio
async def test_the_transcript_shows_goal_actions_and_continuations(
    backend_contract_mistral_api: respx.Route,
    backend_contract_mistral_response: Callable[..., httpx.Response],
    backend_contract_persistent_connection: BackendContractConnection,
    process_services: ProcessServices,
    tmp_path: Path,
) -> None:
    """*Prepare*: A session whose model works one turn, then completes the goal.
    *Do*: Set a goal, let it run to completion, then resume the session.
    *Assert*: The transcript records the set, each continuation and the
    completion, in order; the resumed session shows the same notices, which
    the app server keeps beside the session.
    """
    # Prepare
    session = await backend_contract_persistent_connection.host.open_session()
    backend_contract_mistral_api.mock(
        return_value=backend_contract_mistral_response("stored")
    )
    _ = [event async for event in session.act("persist")]
    backend_contract_mistral_api.mock(
        side_effect=[
            backend_contract_mistral_response("Step one."),
            backend_contract_mistral_response(
                "",
                tool_calls=[
                    _tool_call("goal-1", "update_goal", {"status": "complete"})
                ],
            ),
            backend_contract_mistral_response("Done."),
        ]
    )

    # Do
    try:
        await session.resources.goal.set(objective="Two steps")
        await _wait_for_status(session, GoalStatus.COMPLETE)
        async with asyncio.timeout(5):
            while not any(event == "completed" for event, _ in _goal_notices(session)):
                await asyncio.sleep(0.02)
        live = _goal_notices(session)
        session_id = session.session_id
    finally:
        await session.close()
    resumed_connection = await connect_backend_contract_host(
        session_options=SessionOptions(),
        capabilities=ClientCapabilities(),
        process_services=process_services,
    )
    resumed = await resumed_connection.host.resume_session(session_id)
    try:
        stored = _goal_notices(resumed)
    finally:
        await resumed.close()

    # Assert
    assert [event for event, _ in live] == [
        "set",
        "continued",
        "continued",
        "completed",
    ]
    assert live[0] == ("set", "Goal set: Two steps")
    assert stored == live
    session_dir = tmp_path / "sessions" / "unified" / session_id
    assert len(read_stored_goal_notices(session_dir)) == len(live)


@pytest.mark.both_paths
@pytest.mark.asyncio
@pytest.mark.parametrize("inplace", [True, False])
async def test_a_rewind_to_the_start_of_a_goal_keeps_the_turns_before_it(
    backend_contract_mistral_api: respx.Route,
    backend_contract_mistral_response: Callable[..., httpx.Response],
    backend_contract_persistent_session: AppServerSession,
    inplace: bool,
) -> None:
    """*Prepare*: A user turn, then a goal whose two continuations end with the
    model pausing it.
    *Do*: Rewind in place to the goal's "Goal set" notice.
    *Assert*: The user turn stays and everything the goal did is gone: its
    turns, its notices and the goal itself. The client gets back the command
    that sets the goal again.
    """
    # Prepare
    session = backend_contract_persistent_session
    backend_contract_mistral_api.mock(
        return_value=backend_contract_mistral_response("First answer.")
    )
    _ = [event async for event in session.act("First", client_message_id="u-1")]
    backend_contract_mistral_api.mock(
        side_effect=[
            backend_contract_mistral_response("Step one."),
            backend_contract_mistral_response(
                "",
                tool_calls=[_tool_call("goal-1", "update_goal", {"status": "paused"})],
            ),
            backend_contract_mistral_response("Paused."),
        ]
    )
    await session.resources.goal.set(objective="Two steps")
    await _wait_for_model_pause(session)
    [goal_set] = _notices(session, "set")
    preview = await session.resources.sessions.rewind_preview(goal_set.id)

    # Do
    response = await session.resources.sessions.rewind(
        goal_set.id, restore_files=True, inplace=inplace
    )
    await _wait_for_goal(session, present=False)

    # Assert
    assert preview == []
    assert response.restore_errors == []
    assert response.message == "/goal Two steps"
    assert await session.resources.goal.get() is None
    assert _goal_notices(session) == []
    texts = [
        entry.text for entry in session.history if isinstance(entry, PublicMessageEntry)
    ]
    assert texts == ["First", "First answer."]


@pytest.mark.both_paths
@pytest.mark.asyncio
async def test_a_rewind_to_a_goal_whose_first_turn_showed_nothing_keeps_the_turns_before_it(
    backend_contract_gated_mistral_response: Callable[..., httpx.Response],
    backend_contract_mistral_api: respx.Route,
    backend_contract_mistral_response: Callable[..., httpx.Response],
    backend_contract_persistent_session: AppServerSession,
) -> None:
    """*Prepare*: A user turn, a goal whose first continuation is interrupted
    before it shows anything, then another user turn.
    *Do*: Rewind in place to the goal's "Goal set" notice.
    *Assert*: Only the first user turn stays: the rewind finds where the silent
    continuation started from the turn that followed it.
    """
    # Prepare
    session = backend_contract_persistent_session
    backend_contract_mistral_api.mock(
        return_value=backend_contract_mistral_response("First answer.")
    )
    _ = [event async for event in session.act("First", client_message_id="u-1")]
    started = asyncio.Event()
    release = asyncio.Event()
    backend_contract_mistral_api.mock(
        return_value=backend_contract_gated_mistral_response(
            "never", started=started, release=release
        )
    )
    await session.resources.goal.set(objective="Long work")
    try:
        await asyncio.wait_for(started.wait(), timeout=10)
        async with asyncio.timeout(5):
            while (
                session.state.latest_turn is None
                or session.state.latest_turn.status != "in_progress"
            ):
                await asyncio.sleep(0.02)
        await session.interrupt()
        await _wait_for_status(session, GoalStatus.PAUSED)
    finally:
        release.set()
    backend_contract_mistral_api.mock(
        return_value=backend_contract_mistral_response("Second answer.")
    )
    _ = [event async for event in session.act("Second", client_message_id="u-2")]
    [goal_set] = _notices(session, "set")

    # Do
    response = await session.resources.sessions.rewind(
        goal_set.id, restore_files=False, inplace=True
    )
    await _wait_for_goal(session, present=False)

    # Assert
    assert response.message == "/goal Long work"
    assert _goal_notices(session) == []
    texts = [
        entry.text for entry in session.history if isinstance(entry, PublicMessageEntry)
    ]
    assert texts == ["First", "First answer."]


@pytest.mark.both_paths
@pytest.mark.parametrize("inplace", [True, False], ids=["in-place", "fork"])
@pytest.mark.asyncio
async def test_a_rewind_to_a_goal_whose_turns_all_showed_nothing_keeps_the_turns_before_it(
    backend_contract_gated_mistral_response: Callable[..., httpx.Response],
    backend_contract_mistral_api: respx.Route,
    backend_contract_mistral_response: Callable[..., httpx.Response],
    backend_contract_persistent_session: AppServerSession,
    inplace: bool,
) -> None:
    """*Prepare*: A user turn, then a goal whose first continuation, and the
    one after it is resumed, are interrupted before they show anything.
    *Do*: Rewind to the goal's "Goal set" notice.
    *Assert*: Only the first user turn stays: nothing follows the silent
    continuations, so the rewind cuts at the end of what the user sees.
    """
    # Prepare
    session = backend_contract_persistent_session
    backend_contract_mistral_api.mock(
        return_value=backend_contract_mistral_response("First answer.")
    )
    _ = [event async for event in session.act("First", client_message_id="u-1")]
    for start in (
        lambda: session.resources.goal.set(objective="Long work"),
        lambda: session.resources.goal.set(status="active"),
    ):
        started = asyncio.Event()
        release = asyncio.Event()
        backend_contract_mistral_api.mock(
            return_value=backend_contract_gated_mistral_response(
                "never", started=started, release=release
            )
        )
        await start()
        try:
            await asyncio.wait_for(started.wait(), timeout=10)
            async with asyncio.timeout(5):
                while (
                    session.state.latest_turn is None
                    or session.state.latest_turn.status != "in_progress"
                ):
                    await asyncio.sleep(0.02)
            await session.interrupt()
            await _wait_for_status(session, GoalStatus.PAUSED)
        finally:
            release.set()
    [goal_set] = _notices(session, "set")

    # Do
    response = await session.resources.sessions.rewind(
        goal_set.id, restore_files=False, inplace=inplace
    )
    if inplace:
        await _wait_for_goal(session, present=False)

    # Assert
    assert response.message == "/goal Long work"
    texts = [
        entry.text for entry in session.history if isinstance(entry, PublicMessageEntry)
    ]
    assert texts == ["First", "First answer."]


@pytest.mark.both_paths
@pytest.mark.asyncio
async def test_a_history_page_shows_the_silent_start_of_a_goal_it_holds(
    backend_contract_gated_mistral_response: Callable[..., httpx.Response],
    backend_contract_mistral_api: respx.Route,
    backend_contract_mistral_response: Callable[..., httpx.Response],
    backend_contract_persistent_session: AppServerSession,
) -> None:
    """*Prepare*: Two user turns, a goal whose first continuation is interrupted
    before it shows anything, then a user turn.
    *Do*: Read the latest history page, too short to reach the first entry.
    *Assert*: The page holds the "Goal set" notice and the silent continuation
    that starts the goal, so a client offers the goal as a rewind target.
    """
    # Prepare
    session = backend_contract_persistent_session
    backend_contract_mistral_api.mock(
        return_value=backend_contract_mistral_response("Answer.")
    )
    for index in range(2):
        _ = [event async for event in session.act(f"Turn {index}")]
    started = asyncio.Event()
    release = asyncio.Event()
    backend_contract_mistral_api.mock(
        return_value=backend_contract_gated_mistral_response(
            "never", started=started, release=release
        )
    )
    await session.resources.goal.set(objective="Long work")
    try:
        await asyncio.wait_for(started.wait(), timeout=10)
        async with asyncio.timeout(5):
            while (
                session.state.latest_turn is None
                or session.state.latest_turn.status != "in_progress"
            ):
                await asyncio.sleep(0.02)
        await session.interrupt()
        await _wait_for_status(session, GoalStatus.PAUSED)
    finally:
        release.set()
    backend_contract_mistral_api.mock(
        return_value=backend_contract_mistral_response("After answer.")
    )
    _ = [event async for event in session.act("After", client_message_id="u-after")]

    # Do
    page = await session.resources.sessions.get_session_history(
        session.session_id, history_limit=3
    )

    # Assert
    goal_events = [
        (entry.detail.event, entry.detail.starts_goal)
        for entry in page
        if isinstance(entry, PublicNoticeEntry)
        and isinstance(entry.detail, GoalNoticeDetail)
    ]
    assert ("set", None) in goal_events
    assert ("continued", True) in goal_events


@pytest.mark.one_path
# More turns than one history read holds take longer than the default timeout.
@pytest.mark.timeout(60)
@pytest.mark.asyncio
async def test_a_rewind_to_a_silent_goal_start_beyond_the_read_window_drops_its_turn(
    backend_contract_gated_mistral_response: Callable[..., httpx.Response],
    backend_contract_mistral_api: respx.Route,
    backend_contract_mistral_response: Callable[..., httpx.Response],
    backend_contract_persistent_session: AppServerSession,
) -> None:
    """*Prepare*: More turns than one history read holds, then a goal whose
    first continuation is interrupted before it shows anything, then a user
    turn.
    *Do*: Rewind in place to the goal's "Goal set" notice, then send a message.
    *Assert*: The model no longer sees the continuation's hidden message: the
    rewind cut before the silent continuation, not before the later message.
    """
    # Prepare
    session = backend_contract_persistent_session
    backend_contract_mistral_api.mock(
        return_value=backend_contract_mistral_response("Answer.")
    )
    for index in range(HISTORY_PAGE_WINDOW // 2 + 1):
        _ = [event async for event in session.act(f"Turn {index}")]
    started = asyncio.Event()
    release = asyncio.Event()
    backend_contract_mistral_api.mock(
        return_value=backend_contract_gated_mistral_response(
            "never", started=started, release=release
        )
    )
    await session.resources.goal.set(objective="Long work")
    try:
        await asyncio.wait_for(started.wait(), timeout=10)
        async with asyncio.timeout(5):
            while (
                session.state.latest_turn is None
                or session.state.latest_turn.status != "in_progress"
            ):
                await asyncio.sleep(0.02)
        await session.interrupt()
        await _wait_for_status(session, GoalStatus.PAUSED)
    finally:
        release.set()
    backend_contract_mistral_api.mock(
        return_value=backend_contract_mistral_response("After answer.")
    )
    _ = [event async for event in session.act("After", client_message_id="u-after")]
    [goal_set] = _notices(session, "set")

    # Do
    await session.resources.sessions.rewind(
        goal_set.id, restore_files=False, inplace=True
    )
    await _wait_for_goal(session, present=False)
    _ = [event async for event in session.act("Next", client_message_id="u-next")]

    # Assert
    messages = json.loads(backend_contract_mistral_api.calls.last.request.content)[
        "messages"
    ]
    user_texts = [
        message["content"]
        if isinstance(message["content"], str)
        else "".join(
            block.get("text", "")
            for block in message["content"]
            if isinstance(block, dict)
        )
        for message in messages
        if message["role"] == "user"
    ]
    assert user_texts[-1] == "Next"
    assert "After" not in user_texts
    assert not any(
        text.startswith("Continue working toward the session goal")
        for text in user_texts
    )


@pytest.mark.both_paths
@pytest.mark.asyncio
async def test_a_fork_after_goal_turns_shows_none_of_their_hidden_messages(
    backend_contract_mistral_api: respx.Route,
    backend_contract_mistral_response: Callable[..., httpx.Response],
    backend_contract_persistent_session: AppServerSession,
) -> None:
    """*Prepare*: A user turn, a goal that runs one continuation and pauses,
    then another user turn.
    *Do*: Rewind into a fork at the last user turn, send a message in the fork,
    then rewind into a fork of the fork at that message.
    *Assert*: Each fork shows the same messages as its source did: neither the
    note telling the model about the goal nor the continuation's message, also
    once they come from a fork's own copy of the conversation.
    """
    # Prepare
    session = backend_contract_persistent_session
    backend_contract_mistral_api.mock(
        return_value=backend_contract_mistral_response("First answer.")
    )
    _ = [event async for event in session.act("First", client_message_id="u-1")]
    backend_contract_mistral_api.mock(
        side_effect=[
            backend_contract_mistral_response(
                "",
                tool_calls=[_tool_call("goal-1", "update_goal", {"status": "paused"})],
            ),
            backend_contract_mistral_response("Paused."),
        ]
    )
    await session.resources.goal.set(objective="Two steps")
    await _wait_for_model_pause(session)
    backend_contract_mistral_api.mock(
        return_value=backend_contract_mistral_response("Second answer.")
    )
    _ = [event async for event in session.act("Second", client_message_id="u-2")]
    second = next(
        entry.id
        for entry in session.history
        if isinstance(entry, PublicMessageEntry) and entry.text == "Second"
    )
    shown = [
        entry.text
        for entry in session.history
        if isinstance(entry, PublicMessageEntry) and entry.role == "user"
    ]

    # Do
    await session.resources.sessions.rewind(second, restore_files=False, inplace=False)
    forked = [
        entry.text
        for entry in session.history
        if isinstance(entry, PublicMessageEntry) and entry.role == "user"
    ]
    backend_contract_mistral_api.mock(
        return_value=backend_contract_mistral_response("Third answer.")
    )
    _ = [event async for event in session.act("Third", client_message_id="u-3")]
    third = next(
        entry.id
        for entry in session.history
        if isinstance(entry, PublicMessageEntry) and entry.text == "Third"
    )
    await session.resources.sessions.rewind(third, restore_files=False, inplace=False)

    # Assert
    forked_again = [
        entry.text
        for entry in session.history
        if isinstance(entry, PublicMessageEntry) and entry.role == "user"
    ]
    assert shown == ["First", "Second"]
    assert forked == ["First"]
    assert forked_again == ["First"]


@pytest.mark.both_paths
@pytest.mark.asyncio
async def test_a_rewind_to_a_goal_set_before_a_message_goes_back_to_before_it(
    backend_contract_mistral_api: respx.Route,
    backend_contract_mistral_response: Callable[..., httpx.Response],
    backend_contract_persistent_session: AppServerSession,
) -> None:
    """*Prepare*: A user turn, a goal set paused, another user turn, then the
    goal resumed: it runs one continuation and the model pauses it.
    *Do*: Rewind in place to the goal's "Goal set" notice.
    *Assert*: Only the turn before the goal stays: the rewind goes back to
    where the goal was set, not to its first continuation.
    """
    # Prepare
    session = backend_contract_persistent_session
    backend_contract_mistral_api.mock(
        return_value=backend_contract_mistral_response("First answer.")
    )
    _ = [event async for event in session.act("First", client_message_id="u-1")]
    await session.resources.goal.set(objective="Two steps", status="paused")
    _ = [event async for event in session.act("Second", client_message_id="u-2")]
    backend_contract_mistral_api.mock(
        side_effect=[
            backend_contract_mistral_response(
                "",
                tool_calls=[_tool_call("goal-1", "update_goal", {"status": "paused"})],
            ),
            backend_contract_mistral_response("Paused."),
        ]
    )
    await session.resources.goal.set(status="active")
    await _wait_for_model_pause(session)
    [goal_set] = _notices(session, "set")

    # Do
    response = await session.resources.sessions.rewind(
        goal_set.id, restore_files=False, inplace=True
    )
    await _wait_for_goal(session, present=False)

    # Assert
    assert response.message == "/goal Two steps"
    texts = [
        entry.text for entry in session.history if isinstance(entry, PublicMessageEntry)
    ]
    assert texts == ["First", "First answer."]


@pytest.mark.both_paths
@pytest.mark.asyncio
async def test_a_goal_the_model_set_is_undone_by_a_rewind_to_the_message_asking_for_it(
    backend_contract_mistral_api: respx.Route,
    backend_contract_mistral_response: Callable[..., httpx.Response],
    backend_contract_persistent_session: AppServerSession,
) -> None:
    """*Prepare*: A user turn, then a turn where the model creates a goal; the
    goal's continuation pauses it.
    *Do*: Rewind to the goal's "Goal set" notice, then to the message that
    asked for the goal.
    *Assert*: The notice is no rewind target. The message is: only the first
    turn stays, and the goal is gone.
    """
    # Prepare
    session = backend_contract_persistent_session
    backend_contract_mistral_api.mock(
        return_value=backend_contract_mistral_response("First answer.")
    )
    _ = [event async for event in session.act("First", client_message_id="u-1")]
    backend_contract_mistral_api.mock(
        side_effect=[
            backend_contract_mistral_response(
                "",
                tool_calls=[
                    _tool_call("goal-1", "create_goal", {"objective": "Write a.txt"})
                ],
            ),
            backend_contract_mistral_response("Goal created."),
            backend_contract_mistral_response(
                "",
                tool_calls=[_tool_call("goal-2", "update_goal", {"status": "paused"})],
            ),
            backend_contract_mistral_response("Paused."),
        ]
    )
    _ = [
        event
        async for event in session.act(
            "Set yourself a goal: write a.txt", client_message_id="u-2"
        )
    ]
    await _wait_for_model_pause(session)
    [goal_set] = _notices(session, "set")
    asked = next(
        entry.id
        for entry in session.history
        if isinstance(entry, PublicMessageEntry)
        and entry.text == "Set yourself a goal: write a.txt"
    )

    # Do
    with pytest.raises(AppServerResponseError) as notice_error:
        await session.resources.sessions.rewind(
            goal_set.id, restore_files=False, inplace=True
        )
    await session.resources.sessions.rewind(asked, restore_files=False, inplace=True)
    await _wait_for_goal(session, present=False)

    # Assert
    assert notice_error.value.error.code is ProtocolErrorCode.NOT_FOUND
    assert _goal_notices(session) == []
    texts = [
        entry.text for entry in session.history if isinstance(entry, PublicMessageEntry)
    ]
    assert texts == ["First", "First answer."]


@pytest.mark.both_paths
@pytest.mark.asyncio
async def test_a_rewind_to_a_goal_the_user_set_after_one_the_model_set_keeps_the_models(
    backend_contract_mistral_api: respx.Route,
    backend_contract_mistral_response: Callable[..., httpx.Response],
    backend_contract_persistent_session: AppServerSession,
) -> None:
    """*Prepare*: A turn where the model creates and completes a goal, then a
    goal the user sets, whose continuation pauses it.
    *Do*: Rewind in place to the user's goal's "Goal set" notice.
    *Assert*: The model's turn stays; only the user's goal is undone.
    """
    # Prepare
    session = backend_contract_persistent_session
    backend_contract_mistral_api.mock(
        return_value=backend_contract_mistral_response("stored")
    )
    _ = [event async for event in session.act("persist", client_message_id="u-0")]
    backend_contract_mistral_api.mock(
        side_effect=[
            backend_contract_mistral_response(
                "",
                tool_calls=[
                    _tool_call("goal-1", "create_goal", {"objective": "Write a.txt"})
                ],
            ),
            backend_contract_mistral_response(
                "",
                tool_calls=[
                    _tool_call("goal-2", "update_goal", {"status": "complete"})
                ],
            ),
            backend_contract_mistral_response("Done."),
        ]
    )
    _ = [
        event
        async for event in session.act(
            "Set yourself a goal: write a.txt", client_message_id="u-1"
        )
    ]
    async with asyncio.timeout(10):
        while not _notices(session, "completed"):
            await asyncio.sleep(0.02)
    await _wait_for_goal(session, present=False)
    backend_contract_mistral_api.mock(
        side_effect=[
            backend_contract_mistral_response(
                "",
                tool_calls=[_tool_call("goal-3", "update_goal", {"status": "paused"})],
            ),
            backend_contract_mistral_response("Paused."),
        ]
    )
    await session.resources.goal.set(objective="Write b.txt")
    await _wait_for_model_pause(session)
    user_set = next(
        entry
        for entry in _notices(session, "set")
        if isinstance(entry.detail, GoalNoticeDetail)
        and entry.detail.objective == "Write b.txt"
    )

    # Do
    response = await session.resources.sessions.rewind(
        user_set.id, restore_files=False, inplace=True
    )
    await _wait_for_goal(session, present=False)

    # Assert
    assert response.message == "/goal Write b.txt"
    texts = [
        entry.text
        for entry in session.history
        if isinstance(entry, PublicMessageEntry) and entry.role == "user"
    ]
    assert texts == ["persist", "Set yourself a goal: write a.txt"]


@pytest.mark.one_path
@pytest.mark.asyncio
async def test_a_goal_that_never_ran_cannot_be_rewound_to(
    backend_contract_mistral_api: respx.Route,
    backend_contract_mistral_response: Callable[[str], httpx.Response],
    backend_contract_persistent_session: AppServerSession,
) -> None:
    """*Prepare*: A goal set paused, then a user turn: no continuation ran.
    *Do*: Read and rewind to the goal's "Goal set" notice.
    *Assert*: Both are refused as not found, and the session keeps its turn
    and its goal.
    """
    # Prepare
    backend_contract_mistral_api.mock(
        return_value=backend_contract_mistral_response("answer")
    )
    session = backend_contract_persistent_session
    created = await session.resources.goal.set(objective="Goal", status="paused")
    _ = [event async for event in session.act("After", client_message_id="u-1")]
    [goal_set] = _notices(session, "set")

    # Do
    with pytest.raises(AppServerResponseError) as read_error:
        await session.resources.sessions.rewind_preview(goal_set.id)
    with pytest.raises(AppServerResponseError) as rewind_error:
        await session.resources.sessions.rewind(
            goal_set.id, restore_files=False, inplace=True
        )

    # Assert
    assert read_error.value.error.code is ProtocolErrorCode.NOT_FOUND
    assert rewind_error.value.error.code is ProtocolErrorCode.NOT_FOUND
    after = await session.resources.goal.get()
    assert after is not None
    assert after.goal_id == created.goal_id


@pytest.mark.both_paths
@pytest.mark.asyncio
async def test_a_goal_the_model_creates_shows_and_is_charged_its_turn(
    backend_contract_mistral_api: respx.Route,
    backend_contract_mistral_response: Callable[..., httpx.Response],
    backend_contract_persistent_session: AppServerSession,
) -> None:
    """*Prepare*: A model that creates a goal, then completes it in the same turn.
    *Do*: Send the user turn that asks for it.
    *Assert*: The transcript shows the goal set, then its completion with the
    tokens of the turn that created it, and the goal leaves the session.
    """
    # Prepare
    session = backend_contract_persistent_session
    # A first turn takes the session's title request, so it never consumes one
    # of the scripted answers below.
    backend_contract_mistral_api.mock(
        return_value=backend_contract_mistral_response("stored")
    )
    _ = [event async for event in session.act("persist")]
    backend_contract_mistral_api.mock(
        side_effect=[
            backend_contract_mistral_response(
                "",
                tool_calls=[
                    _tool_call("goal-1", "create_goal", {"objective": "Write a.txt"})
                ],
            ),
            backend_contract_mistral_response(
                "",
                tool_calls=[
                    _tool_call("goal-2", "update_goal", {"status": "complete"})
                ],
            ),
            backend_contract_mistral_response("Done."),
        ]
    )

    # Do
    _ = [event async for event in session.act("Set yourself a goal: write a.txt")]
    async with asyncio.timeout(10):
        while not any(event == "completed" for event, _ in _goal_notices(session)):
            await asyncio.sleep(0.02)

    # Assert
    assert [event for event, _ in _goal_notices(session)] == ["set", "completed"]
    [completed] = [
        entry.detail
        for entry in session.history
        if isinstance(entry, PublicNoticeEntry)
        and isinstance(entry.detail, GoalNoticeDetail)
        and entry.detail.event == "completed"
    ]
    assert isinstance(completed, GoalNoticeDetail)
    assert completed.tokens_used > 0
    await _wait_for_goal(session, present=False)


@pytest.mark.both_paths
@pytest.mark.asyncio
async def test_a_failed_goal_turn_blocks_the_goal_and_starts_no_continuation(
    backend_contract_mistral_api: respx.Route,
    backend_contract_mistral_response: Callable[..., httpx.Response],
    backend_contract_persistent_session: AppServerSession,
) -> None:
    """*Prepare*: A model that answers one continuation, then rejects the next
    request with a 400 that would fail again.
    *Do*: Set a goal and let it run.
    *Assert*: The goal is blocked by the failed turn, no continuation starts
    after it, no "Working on the goal" notice follows the stop, and the
    "Goal blocked" notice quotes the error and points away from resuming.
    """
    # Prepare
    session = backend_contract_persistent_session
    backend_contract_mistral_api.mock(
        return_value=backend_contract_mistral_response("stored")
    )
    _ = [event async for event in session.act("persist")]
    backend_contract_mistral_api.mock(
        side_effect=[
            backend_contract_mistral_response("Step one."),
            httpx.Response(
                400, json={"message": "image dimensions exceed max allowed size"}
            ),
            backend_contract_mistral_response("Should never be asked."),
        ]
    )

    # Do
    await session.resources.goal.set(objective="Two steps")
    await _wait_for_status(session, GoalStatus.BLOCKED)
    async with asyncio.timeout(5):
        while not any(event == "blocked" for event, _ in _goal_notices(session)):
            await asyncio.sleep(0.02)
    calls = len(backend_contract_mistral_api.calls)
    await asyncio.sleep(1.5)

    # Assert
    goal = session.state.session.goal
    assert goal is not None
    assert goal.status_reason is GoalStatusReason.TURN_FAILED
    assert len(backend_contract_mistral_api.calls) == calls
    events = [event for event, _ in _goal_notices(session)]
    assert events == ["set", "continued", "continued", "blocked"]
    [blocked] = [
        entry
        for entry in session.history
        if isinstance(entry, PublicNoticeEntry)
        and isinstance(entry.detail, GoalNoticeDetail)
        and entry.detail.event == "blocked"
    ]
    assert isinstance(blocked.detail, GoalNoticeDetail)
    assert blocked.detail.error is not None
    assert "image dimensions exceed" in blocked.message
    assert "/rewind" in blocked.message
    assert "Two steps" not in blocked.message
