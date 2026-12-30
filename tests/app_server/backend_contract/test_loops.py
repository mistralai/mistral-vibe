from __future__ import annotations

import asyncio
from collections.abc import Callable
import json
from pathlib import Path
import time

import httpx
import pytest
import respx

from tests.app_server.backend_contract.conftest import (
    BackendContractConnection,
    connect_backend_contract_host,
)
from vibe.app_server._process_services import ProcessServices
from vibe.app_server._session_capabilities import LOCAL_SESSION_CAPABILITIES
from vibe.app_server.models import (
    CompletedEffectState,
    PublicEffectEntry,
    PublicMessageEntry,
    PublicNoticeEntry,
    ScheduledLoopFiredNoticeDetail,
)
from vibe.app_server.protocol import (
    AppServerResponseError,
    ClientCapabilities,
    ProtocolErrorCode,
    ScheduledLoopSchedule,
    SessionOptions,
    SessionReadParams,
    SessionReadResponse,
)
from vibe.app_server.session import AppServerSession


@pytest.mark.asyncio
async def test_loop_resource_supports_crud(
    backend_contract_session: AppServerSession,
) -> None:
    """*Prepare*: An attached session with no scheduled loops.
    *Do*: Create, list, delete, and clear loops through the public resource.
    *Assert*: Every mutation returns the typed loop state shared by both backends.
    """
    # Prepare
    assert await backend_contract_session.resources.loops.list() == []

    # Do
    first = await backend_contract_session.resources.loops.create("30s", "first")
    second = await backend_contract_session.resources.loops.create("1m", "second")
    listed = await backend_contract_session.resources.loops.list()
    deleted = await backend_contract_session.resources.loops.delete(first.id)
    cleared = await backend_contract_session.resources.loops.clear()

    # Assert
    assert listed == [first, second]
    assert deleted == first
    assert cleared == 1
    assert await backend_contract_session.resources.loops.list() == []


@pytest.mark.both_paths
@pytest.mark.asyncio
async def test_loop_update_keeps_the_legacy_string_schedule_without_a_base(
    backend_contract_connection: BackendContractConnection,
    backend_contract_session: AppServerSession,
) -> None:
    """*Prepare*: A loop, edited elsewhere since an older CLI listed it.
    *Do*: Send that CLI's `interval` string update, which carries no base.
    *Assert*: The edit applies, as it did before typed schedules.
    """
    session = backend_contract_session
    original = await session.resources.loops.create("10m", "original")
    edited = ScheduledLoopSchedule(interval_seconds=600, cron=None)
    await session.resources.loops.update(
        original.id,
        "edited elsewhere",
        schedule=edited,
        expected_prompt="original",
        expected_schedule=edited,
    )

    response = await backend_contract_connection.client.request(
        "loops/update",
        {
            "sessionId": session.session_id,
            "loopId": original.id,
            "interval": "1h",
            "prompt": "legacy edit",
        },
    )

    assert (response["loop"]["prompt"], response["loop"]["intervalSeconds"]) == (
        "legacy edit",
        3600,
    )


@pytest.mark.both_paths
@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("schedule", "expected"),
    [
        ({"schedule": {"intervalSeconds": 600, "cron": None}}, (600, None)),
        (
            {"schedule": {"intervalSeconds": None, "cron": "0  9 * * 1-5"}},
            (None, "0 9 * * 1-5"),
        ),
        ({"interval": "10m"}, (600, None)),
        ({"cron": "0  9 * * 1-5"}, (None, "0 9 * * 1-5")),
    ],
)
async def test_loop_create_takes_a_typed_or_an_older_clients_string_schedule(
    backend_contract_connection: BackendContractConnection,
    backend_contract_session: AppServerSession,
    schedule: dict[str, object],
    expected: tuple[int | None, str | None],
) -> None:
    """*Prepare*: An attached session with no loops.
    *Do*: Create a loop with a typed schedule, or the strings older CLIs send.
    *Assert*: Both shapes create the same loop.
    """
    session = backend_contract_session

    response = await backend_contract_connection.client.request(
        "loops/create", {"sessionId": session.session_id, "prompt": "check", **schedule}
    )

    loop = response["loop"]
    assert (loop["intervalSeconds"], loop.get("cron")) == expected
    assert [item.id for item in await session.resources.loops.list()] == [loop["id"]]


@pytest.mark.both_paths
@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("params", "reason"),
    [
        (
            {"schedule": {"intervalSeconds": 600, "cron": None}, "interval": "10m"},
            "not both",
        ),
        (
            {
                "schedule": {"intervalSeconds": None, "cron": "0 9 * * *"},
                "cron": "0 9 * * *",
            },
            "not both",
        ),
        ({"schedule": {"intervalSeconds": 366 * 86_400, "cron": None}}, "at most 365d"),
        ({"interval": "366d"}, "at most 365d"),
        ({"schedule": {"intervalSeconds": None, "cron": "0 0 30 2 *"}}, "Invalid cron"),
        ({"cron": "0 0 30 2 *"}, "Invalid cron"),
        (
            {"schedule": {"intervalSeconds": 600, "cron": None}, "prompt": "/x"},
            "start with '/'",
        ),
        ({"interval": "10m", "prompt": "/x"}, "start with '/'"),
    ],
)
async def test_loop_create_validates_typed_and_string_schedules_alike(
    backend_contract_connection: BackendContractConnection,
    backend_contract_session: AppServerSession,
    params: dict[str, object],
    reason: str,
) -> None:
    """*Prepare*: An attached session with no loops.
    *Do*: Create loops that are invalid, in either schedule shape or both at once.
    *Assert*: Each is invalid params with the same reason, and no loop exists.
    """
    session = backend_contract_session

    with pytest.raises(AppServerResponseError) as exc_info:
        await backend_contract_connection.client.request(
            "loops/create",
            {"sessionId": session.session_id, "prompt": "check", **params},
        )

    assert exc_info.value.error.code is ProtocolErrorCode.INVALID_PARAMS
    assert reason in str(exc_info.value)
    assert await session.resources.loops.list() == []


@pytest.mark.both_paths
@pytest.mark.asyncio
@pytest.mark.parametrize(
    "change",
    [
        {"expectedPrompt": None},
        {"expectedSchedule": None},
        {"schedule": None},
        {"interval": "1h"},
    ],
)
async def test_loop_update_rejects_a_typed_edit_without_its_base(
    backend_contract_connection: BackendContractConnection,
    backend_contract_session: AppServerSession,
    change: dict[str, object],
) -> None:
    """*Prepare*: A loop.
    *Do*: Send a typed update missing its schedule or base, or mixing in a string.
    *Assert*: It is invalid and the loop is unchanged.
    """
    session = backend_contract_session
    original = await session.resources.loops.create("10m", "original")
    wire_schedule = {"intervalSeconds": 600, "cron": None}
    params: dict[str, object] = {
        "sessionId": session.session_id,
        "loopId": original.id,
        "prompt": "edited",
        "schedule": wire_schedule,
        "expectedPrompt": "original",
        "expectedSchedule": wire_schedule,
    }
    params.update(change)
    params = {key: value for key, value in params.items() if value is not None}

    with pytest.raises(AppServerResponseError) as exc_info:
        await backend_contract_connection.client.request("loops/update", params)

    assert exc_info.value.error.code is ProtocolErrorCode.INVALID_PARAMS
    assert await session.resources.loops.list() == [original]


@pytest.mark.both_paths
@pytest.mark.asyncio
async def test_a_stale_legacy_loop_update_with_a_base_conflicts(
    backend_contract_connection: BackendContractConnection,
    backend_contract_session: AppServerSession,
) -> None:
    """*Prepare*: A loop, then edited elsewhere.
    *Do*: Update it with an older client's `interval` string and the prompt it
    last read as `expectedPrompt`.
    *Assert*: The update conflicts rather than overwriting the other edit.
    """
    # Prepare
    session = backend_contract_session
    loops = session.resources.loops
    original = await loops.create("10m", "original")
    schedule = ScheduledLoopSchedule(interval_seconds=600, cron=None)
    edited = await loops.update(
        original.id,
        "edited elsewhere",
        schedule=schedule,
        expected_prompt="original",
        expected_schedule=schedule,
    )

    # Do
    with pytest.raises(AppServerResponseError) as exc_info:
        await backend_contract_connection.client.request(
            "loops/update",
            {
                "sessionId": session.session_id,
                "loopId": original.id,
                "prompt": "stale edit",
                "interval": "1h",
                "expectedPrompt": "original",
            },
        )

    # Assert
    assert exc_info.value.error.code is ProtocolErrorCode.CONFLICT
    assert await loops.list() == [edited]


@pytest.mark.both_paths
@pytest.mark.asyncio
@pytest.mark.parametrize("cron", [None, "0 9 * * 1-5"])
async def test_loop_update_rpc_is_prompt_only_and_retry_safe(
    backend_contract_connection: BackendContractConnection,
    backend_contract_session: AppServerSession,
    cron: str | None,
) -> None:
    """The real camelCase RPC edits in place, rejects stale edits and permits retries."""
    session = backend_contract_session
    loops = session.resources.loops
    original = await loops.create(
        "10m" if cron is None else None, "original", cron=cron
    )
    schedule = ScheduledLoopSchedule(
        interval_seconds=original.interval_seconds, cron=original.cron
    )
    wire_schedule = {"intervalSeconds": original.interval_seconds, "cron": cron}
    params = {
        "sessionId": session.session_id,
        "loopId": original.id,
        "prompt": "edited",
        "schedule": wire_schedule,
        "expectedPrompt": "original",
        "expectedSchedule": wire_schedule,
    }
    response = await backend_contract_connection.client.request("loops/update", params)
    updated = type(original).model_validate(response["loop"])
    assert updated.prompt == "edited"
    assert updated.model_dump(exclude={"prompt"}) == original.model_dump(
        exclude={"prompt"}
    )
    assert (
        await backend_contract_connection.client.request("loops/update", params)
        == response
    )
    with pytest.raises(AppServerResponseError) as exc_info:
        await backend_contract_connection.client.request(
            "loops/update", {**params, "prompt": "stale edit"}
        )
    assert exc_info.value.error.code is ProtocolErrorCode.CONFLICT
    assert await loops.list() == [updated]
    assert await loops.update(
        original.id,
        "resource edit",
        schedule=schedule,
        expected_prompt="edited",
        expected_schedule=schedule,
    ) == (original.model_copy(update={"prompt": "resource edit"}))


@pytest.mark.both_paths
@pytest.mark.asyncio
async def test_loop_update_rpc_refuses_an_edit_whose_schedule_changed_since_opened(
    backend_contract_connection: BackendContractConnection,
    backend_contract_session: AppServerSession,
) -> None:
    """*Prepare*: A loop every 10 minutes, rescheduled hourly elsewhere.
    *Do*: Save a prompt edit opened on the 10-minute schedule, keeping it.
    *Assert*: The stale base is a conflict and the hourly loop is unchanged.
    """
    # Prepare
    loops = backend_contract_session.resources.loops
    original = await loops.create("10m", "original")
    opened = {"intervalSeconds": 600, "cron": None}
    hourly = await loops.update(
        original.id,
        "original",
        schedule=ScheduledLoopSchedule(interval_seconds=3600, cron=None),
        expected_prompt="original",
        expected_schedule=ScheduledLoopSchedule(interval_seconds=600, cron=None),
    )

    # Do
    with pytest.raises(AppServerResponseError) as exc_info:
        await backend_contract_connection.client.request(
            "loops/update",
            {
                "sessionId": backend_contract_session.session_id,
                "loopId": original.id,
                "prompt": "edited",
                "schedule": opened,
                "expectedPrompt": "original",
                "expectedSchedule": opened,
            },
        )

    # Assert
    assert exc_info.value.error.code is ProtocolErrorCode.CONFLICT
    assert await loops.list() == [hourly]


@pytest.mark.both_paths
@pytest.mark.asyncio
@pytest.mark.parametrize(
    "changes",
    [
        {"prompt": "  "},
        {"prompt": "/command"},
        {"interval": "5s"},
        {"cron": "0 0 31 2 *"},
        {"loopId": "missing"},
        {"sessionId": "another-session"},
    ],
)
async def test_loop_update_rpc_rejects_invalid_edits_without_mutating(
    backend_contract_connection: BackendContractConnection,
    backend_contract_session: AppServerSession,
    changes: dict[str, str],
) -> None:
    """Prompt editing neither changes schedules nor reaches another session."""
    session = backend_contract_session
    loop = await session.resources.loops.create("10m", "original")
    with pytest.raises(AppServerResponseError) as exc_info:
        await backend_contract_connection.client.request(
            "loops/update",
            {
                "sessionId": session.session_id,
                "loopId": loop.id,
                "prompt": "edited",
                "expectedPrompt": "original",
                **changes,
            },
        )
    assert exc_info.value.error.code in {
        ProtocolErrorCode.INVALID_PARAMS,
        ProtocolErrorCode.NOT_FOUND,
    }
    assert await session.resources.loops.list() == [loop]


@pytest.mark.both_paths
@pytest.mark.asyncio
async def test_a_loop_pauses_and_resumes_over_rpc(
    backend_contract_connection: BackendContractConnection,
    backend_contract_session: AppServerSession,
) -> None:
    """*Prepare*: A session with one 10m loop.
    *Do*: Pause it, try to run it, then resume it.
    *Assert*: The list shows it paused, run is refused, and resuming schedules
    its next run 10m from now.
    """
    # Prepare
    session = backend_contract_session
    client = backend_contract_connection.client
    loop = await session.resources.loops.create("10m", "watch the job")
    params = {"sessionId": session.session_id, "loopId": loop.id}

    # Do
    paused = await client.request("loops/pause", params)
    listed = await session.resources.loops.list()
    with pytest.raises(AppServerResponseError) as refused:
        await client.request("loops/run", params)
    before_resume = time.time()
    resumed = await client.request("loops/resume", params)

    # Assert
    assert paused["loop"]["paused"] is True
    assert [item.paused for item in listed] == [True]
    assert refused.value.error.code is ProtocolErrorCode.INVALID_PARAMS
    assert resumed["loop"]["paused"] is False
    assert resumed["loop"]["nextFireAt"] >= before_resume + 600
    assert [item.paused for item in await session.resources.loops.list()] == [False]


@pytest.mark.both_paths
@pytest.mark.asyncio
@pytest.mark.parametrize("method", ["loops/update", "loops/delete", "loops/run"])
async def test_a_loop_removed_meanwhile_is_not_found(
    backend_contract_connection: BackendContractConnection,
    backend_contract_session: AppServerSession,
    method: str,
) -> None:
    """*Prepare*: A loop an editor opened, then deleted elsewhere.
    *Do*: Save, delete or run it by its id.
    *Assert*: The app server answers not_found, not invalid params.
    """
    session = backend_contract_session
    loop = await session.resources.loops.create("10m", "original")
    await session.resources.loops.delete(loop.id)
    opened = {"intervalSeconds": 600, "cron": None}
    params: dict[str, object] = {"sessionId": session.session_id, "loopId": loop.id}
    if method == "loops/update":
        params |= {
            "prompt": "edited",
            "schedule": opened,
            "expectedPrompt": "original",
            "expectedSchedule": opened,
        }

    with pytest.raises(AppServerResponseError) as exc_info:
        await backend_contract_connection.client.request(method, params)

    assert exc_info.value.error.code is ProtocolErrorCode.NOT_FOUND
    # Tells a missing loop from a missing session, which is not_found too.
    assert isinstance(exc_info.value.error.data, dict)
    assert exc_info.value.error.data.get("harnessCode") == "loop_not_found"
    assert await session.resources.loops.list() == []


@pytest.mark.both_paths
@pytest.mark.asyncio
@pytest.mark.parametrize(
    "schedule",
    [
        {"interval": "29s"},
        {"interval": "30.5s"},
        {"interval": True},
        {"interval": "60s", "cron": "0 9 * * *"},
        {"cron": " "},
        {"cron": "0 0 31 2 *"},
        {"schedule": {"intervalSeconds": 29, "cron": None}},
    ],
)
async def test_loop_update_rejects_invalid_schedule_atomically(
    backend_contract_connection: BackendContractConnection,
    backend_contract_session: AppServerSession,
    schedule: dict[str, object],
) -> None:
    """Invalid recurrences reject the entire prompt and schedule edit."""
    session = backend_contract_session
    original = await session.resources.loops.create("10m", "original")
    with pytest.raises(AppServerResponseError) as exc_info:
        await backend_contract_connection.client.request(
            "loops/update",
            {
                "sessionId": session.session_id,
                "loopId": original.id,
                "prompt": "edited",
                **schedule,
            },
        )
    assert exc_info.value.error.code is ProtocolErrorCode.INVALID_PARAMS
    assert await session.resources.loops.list() == [original]


@pytest.mark.both_paths
@pytest.mark.asyncio
async def test_session_state_and_catalogue_report_active_loops(
    backend_contract_mistral_api: respx.Route,
    backend_contract_mistral_response: Callable[[str], httpx.Response],
    backend_contract_persistent_connection: BackendContractConnection,
    process_services: ProcessServices,
) -> None:
    """*Prepare*: A persisted session with one scheduled loop.
    *Do*: Read its state while live, then list sessions from a passive Host.
    *Assert*: The live state and the catalogue row both report the loop with
    its recurrence and next fire time.
    """
    # Prepare
    backend_contract_mistral_api.mock(
        return_value=backend_contract_mistral_response("stored")
    )
    session = await backend_contract_persistent_connection.host.open_session()
    try:
        loop = await session.resources.loops.create("30s", "check the build")
        _ = [event async for event in session.act("persist the session")]

        # Do
        session_id = session.session_id
        live_state = SessionReadResponse.model_validate(
            await backend_contract_persistent_connection.client.request(
                "session/read", SessionReadParams(session_id=session_id)
            )
        ).state
    finally:
        await session.close()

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
    assert len(live_state.session.loops) == 1
    reported = live_state.session.loops[0]
    assert reported.id == loop.id
    assert reported.prompt == "check the build"
    assert reported.interval_seconds == 30
    assert reported.cron is None
    assert reported.next_fire_at > 0

    catalogue_row = next(item for item in listed if item.id == session_id)
    assert catalogue_row.loops == [reported]


@pytest.mark.asyncio
async def test_loop_resource_returns_typed_validation_errors(
    backend_contract_session: AppServerSession,
) -> None:
    """*Prepare*: An attached session accepting loop resource requests.
    *Do*: Create a loop with an invalid interval.
    *Assert*: Both backends return the public invalid-params error.
    """
    # Prepare / Do
    with pytest.raises(AppServerResponseError) as exc_info:
        await backend_contract_session.resources.loops.create("invalid", "prompt")

    # Assert
    assert exc_info.value.error.code is ProtocolErrorCode.INVALID_PARAMS
    assert "Invalid interval" in exc_info.value.error.message


@pytest.mark.asyncio
async def test_loop_resource_creates_a_cron_schedule(
    backend_contract_session: AppServerSession,
) -> None:
    """*Prepare*: An attached session with no scheduled loops.
    *Do*: Create a loop from a five-field cron expression.
    *Assert*: The loop keeps the cron, has no interval, and runs in the future.
    """
    # Prepare / Do
    loop = await backend_contract_session.resources.loops.create(
        None, "Weekday review\nReview CI.", cron="0 9 * * 1-5"
    )

    # Assert
    assert loop.cron == "0 9 * * 1-5"
    assert loop.interval_seconds is None
    assert loop.next_fire_at > time.time()
    assert await backend_contract_session.resources.loops.list() == [loop]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("cron", "message"),
    [
        ("every morning", "Cron must be a standard 5-field expression."),
        ("0 0 31 2 *", "Invalid cron expression `0 0 31 2 *`"),
    ],
)
async def test_loop_resource_refuses_an_invalid_cron_readably(
    backend_contract_session: AppServerSession, cron: str, message: str
) -> None:
    """*Prepare*: An attached session accepting loop resource requests.
    *Do*: Create a loop from an invalid or impossible cron expression.
    *Assert*: The request fails with a readable invalid-params message, creating nothing.
    """
    # Prepare / Do
    with pytest.raises(AppServerResponseError) as exc_info:
        await backend_contract_session.resources.loops.create(None, "prompt", cron=cron)

    # Assert
    assert exc_info.value.error.code is ProtocolErrorCode.INVALID_PARAMS
    assert exc_info.value.error.message.startswith(message)
    assert "validation error" not in exc_info.value.error.message
    assert await backend_contract_session.resources.loops.list() == []


@pytest.mark.both_paths
@pytest.mark.asyncio
async def test_loop_mutations_reach_the_subscribed_session_state(
    backend_contract_session: AppServerSession,
) -> None:
    """*Prepare*: An attached session subscribed to its events.
    *Do*: Create a loop and delete it, then create two and clear them.
    *Assert*: The client's session state follows each change without a re-read.
    """
    session = backend_contract_session
    loops = session.resources.loops

    async def reported(count: int) -> None:
        while len(session.state.session.loops) != count:
            await asyncio.sleep(0.01)

    # Prepare
    events = asyncio.create_task(anext(session.events()))
    try:
        # Do / Assert
        loop = await loops.create("10m", "Build watch\nCheck the build.")
        await asyncio.wait_for(reported(1), timeout=5)
        assert session.state.session.loops == [loop]
        ten_minutes = ScheduledLoopSchedule(interval_seconds=600, cron=None)
        updated = await loops.update(
            loop.id,
            "Updated watch\nCheck the tests.",
            schedule=ten_minutes,
            expected_prompt="Build watch\nCheck the build.",
            expected_schedule=ten_minutes,
        )
        async with asyncio.timeout(5):
            while session.state.session.loops != [updated]:
                await asyncio.sleep(0.01)
        await loops.delete(loop.id)
        await asyncio.wait_for(reported(0), timeout=5)
        await loops.create("10m", "Build watch\nCheck the build.")
        await loops.create("1h", "Review\nReview the PRs.")
        await asyncio.wait_for(reported(2), timeout=5)
        assert await loops.clear() == 2
        await asyncio.wait_for(reported(0), timeout=5)
    finally:
        events.cancel()


@pytest.mark.both_paths
@pytest.mark.asyncio
async def test_the_subscribed_session_state_keeps_its_capabilities_through_updates(
    backend_contract_mistral_api: respx.Route,
    backend_contract_mistral_response: Callable[[str], httpx.Response],
    backend_contract_session: AppServerSession,
) -> None:
    """*Prepare*: An attached session subscribed to its events.
    *Do*: Run a turn, then create a loop.
    *Assert*: Every state update still carries the session's capabilities.
    """
    # Prepare
    backend_contract_mistral_api.mock(
        side_effect=lambda _request: backend_contract_mistral_response("Done")
    )
    session = backend_contract_session
    events = asyncio.create_task(anext(session.events()))
    try:
        # Do
        async for _ in session.act("hi"):
            pass
        await session.resources.loops.create("10m", "Build watch")
        async with asyncio.timeout(5):
            while not session.state.session.loops:
                await asyncio.sleep(0.01)

        # Assert
        assert session.state.session.capabilities == LOCAL_SESSION_CAPABILITIES
    finally:
        events.cancel()


@pytest.mark.both_paths
@pytest.mark.asyncio
async def test_loop_schedule_survives_resume_from_a_new_host(
    backend_contract_mistral_api: respx.Route,
    backend_contract_mistral_response: Callable[[str], httpx.Response],
    backend_contract_persistent_connection: BackendContractConnection,
    process_services: ProcessServices,
) -> None:
    """*Prepare*: A persisted session with one scheduled loop, then a fresh backend Host.
    *Do*: Resume the session and list its loops.
    *Assert*: The same schedule is restored for both session implementations.
    """
    # Prepare
    backend_contract_mistral_api.mock(
        return_value=backend_contract_mistral_response("stored")
    )
    session = await backend_contract_persistent_connection.host.open_session()
    loop = await session.resources.loops.create("30s", "persist me")
    _ = [event async for event in session.act("persist the session")]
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
        restored = await resumed.resources.loops.list()
    finally:
        await resumed.close()

    # Assert
    assert restored == [loop]


@pytest.mark.both_paths
@pytest.mark.asyncio
async def test_a_loop_keeps_a_session_closed_before_its_first_prompt(
    backend_contract_persistent_connection: BackendContractConnection,
    process_services: ProcessServices,
) -> None:
    """*Prepare*: A new persisted session that has sent no prompt.
    *Do*: Create a loop, close the session, then resume it from a new Host.
    *Assert*: The session resumes with its loop and host card, without a model turn.
    """
    # Prepare
    session = await backend_contract_persistent_connection.host.open_session()
    session_id = session.session_id

    # Do
    loop = await session.resources.loops.create(
        None, "Daily review\nReview CI.", cron="0 9 * * *"
    )
    await session.close()
    resumed_connection = await connect_backend_contract_host(
        session_options=SessionOptions(),
        capabilities=ClientCapabilities(),
        process_services=process_services,
    )
    try:
        listed = await resumed_connection.host.list_sessions()
        resumed = await resumed_connection.host.resume_session(session_id)
        try:
            restored = await resumed.resources.loops.list()
            history = resumed.history
            assert resumed.state.latest_turn is None
        finally:
            await resumed.close()
    finally:
        await resumed_connection.host.close()

    # Assert
    assert session_id in {item.id for item in listed}
    assert restored == [loop]
    [card] = history
    assert isinstance(card, PublicEffectEntry)
    assert card.turn_id is None
    assert card.tool_call_id is None
    assert card.detail.tool_name == "vibe.cron"
    assert isinstance(card.state, CompletedEffectState)
    assert loop.id in card.state.output_text


@pytest.mark.one_path
@pytest.mark.asyncio
async def test_clear_history_starts_without_the_cleared_sessions_loops(
    backend_contract_mistral_api: respx.Route,
    backend_contract_mistral_response: Callable[[str], httpx.Response],
    backend_contract_persistent_connection: BackendContractConnection,
    process_services: ProcessServices,
) -> None:
    """*Prepare*: A persisted session with one scheduled loop.
    *Do*: Clear its history, then resume the cleared session from a new Host.
    *Assert*: The replacement session has no loops, and the cleared session
    still has its own.
    """
    # Prepare
    backend_contract_mistral_api.mock(
        return_value=backend_contract_mistral_response("stored")
    )
    session = await backend_contract_persistent_connection.host.open_session()
    try:
        loop = await session.resources.loops.create("30s", "leave me behind")
        _ = [event async for event in session.act("persist the session")]
        cleared_session_id = session.session_id

        # Do
        await session.clear_history()
        after_clear = await session.resources.loops.list()
    finally:
        await session.close()
    resumed_connection = await connect_backend_contract_host(
        session_options=SessionOptions(),
        capabilities=ClientCapabilities(),
        process_services=process_services,
    )
    resumed = await resumed_connection.host.resume_session(cleared_session_id)
    try:
        restored = await resumed.resources.loops.list()
    finally:
        await resumed.close()

    # Assert
    assert after_clear == []
    assert restored == [loop]


@pytest.mark.both_paths
@pytest.mark.asyncio
async def test_fork_preserves_loop_schedules(
    backend_contract_mistral_api: respx.Route,
    backend_contract_mistral_response: Callable[[str], httpx.Response],
    backend_contract_persistent_session: AppServerSession,
) -> None:
    """*Prepare*: A persisted session with one scheduled loop.
    *Do*: Fork and attach to a copy of that session.
    *Assert*: The fork has the same loop schedule.
    """
    # Prepare
    backend_contract_mistral_api.mock(
        return_value=backend_contract_mistral_response("stored")
    )
    loop = await backend_contract_persistent_session.resources.loops.create(
        "30s", "keep me"
    )
    _ = [event async for event in backend_contract_persistent_session.act("persist")]

    # Do
    fork = await backend_contract_persistent_session.resources.sessions.fork()
    after_fork = await backend_contract_persistent_session.resources.loops.list()

    # Assert
    assert fork.source_session_id != fork.state.session.id
    assert after_fork == [loop]


@pytest.mark.both_paths
@pytest.mark.asyncio
async def test_unified_due_loop_runs_as_an_unsolicited_turn(
    backend_contract_mistral_api: respx.Route,
    backend_contract_mistral_response: Callable[[str], httpx.Response],
    backend_contract_persistent_connection: BackendContractConnection,
    tmp_path: Path,
    process_services: ProcessServices,
) -> None:
    """*Prepare*: A persisted Unified session whose loop is already due.
    *Do*: Resume it and wait for the background scheduler.
    *Assert*: The turn runs, the notice follows its user message, and the loop advances.
    """
    # Prepare
    session = await backend_contract_persistent_connection.host.open_session()
    loop = await session.resources.loops.create("30s", "scheduled prompt")
    await session.inject_user_context("persist the session", as_message=True)
    session_id = session.session_id
    await session.close()
    schedule_path = _mark_unified_loop_due(tmp_path, session_id)
    backend_contract_mistral_api.mock(
        return_value=backend_contract_mistral_response("scheduled response")
    )
    resumed_connection = await connect_backend_contract_host(
        session_options=SessionOptions(),
        capabilities=ClientCapabilities(),
        process_services=process_services,
    )

    # Do
    resumed = await resumed_connection.host.resume_session(session_id)
    try:
        async with asyncio.timeout(3):
            while (
                resumed.state.latest_turn is None
                or resumed.state.latest_turn.status != "completed"
            ):
                await asyncio.sleep(0.01)
        loops = await resumed.resources.loops.list()
    finally:
        await resumed.close()

    # Assert
    entries = resumed.history
    user_index = next(
        index
        for index, entry in enumerate(entries)
        if isinstance(entry, PublicMessageEntry) and entry.text == "scheduled prompt"
    )
    notice = entries[user_index + 1]
    assert isinstance(notice, PublicNoticeEntry)
    assert notice.message == f"Loop `{loop.id}` fired"
    assert isinstance(notice.detail, ScheduledLoopFiredNoticeDetail)
    assert notice.detail.loop_id == loop.id
    assert loops[0].next_fire_at > time.time()
    assert (
        json.loads(schedule_path.read_text(encoding="utf-8"))["loops"][0][
            "next_fire_at"
        ]
        > time.time()
    )


@pytest.mark.both_paths
@pytest.mark.asyncio
async def test_unified_fired_loop_prompt_keeps_its_marker_across_fork(
    backend_contract_mistral_api: respx.Route,
    backend_contract_mistral_response: Callable[[str], httpx.Response],
    backend_contract_persistent_connection: BackendContractConnection,
    tmp_path: Path,
    process_services: ProcessServices,
) -> None:
    """*Prepare*: A resumed Unified session whose due loop has fired.
    *Do*: Fork the session, then fork that fork.
    *Assert*: Both forked prompts still carry the fired-loop display marker.
    """
    # Prepare
    session = await backend_contract_persistent_connection.host.open_session()
    loop = await session.resources.loops.create("30s", "scheduled prompt")
    await session.inject_user_context("persist the session", as_message=True)
    session_id = session.session_id
    await session.close()
    _mark_unified_loop_due(tmp_path, session_id)
    backend_contract_mistral_api.mock(
        return_value=backend_contract_mistral_response("scheduled response")
    )
    resumed_connection = await connect_backend_contract_host(
        session_options=SessionOptions(),
        capabilities=ClientCapabilities(),
        process_services=process_services,
    )
    resumed = await resumed_connection.host.resume_session(session_id)

    # Do
    try:
        async with asyncio.timeout(3):
            while (
                resumed.state.latest_turn is None
                or resumed.state.latest_turn.status != "completed"
            ):
                await asyncio.sleep(0.01)
        fork = await resumed.resources.sessions.fork()
        nested = await resumed.resources.sessions.fork()
    finally:
        await resumed.close()

    # Assert
    assert nested.source_session_id == fork.state.session.id
    for forked in (fork, nested):
        prompts = [
            entry
            for entry in forked.state.history or []
            if isinstance(entry, PublicMessageEntry)
            and entry.text == "scheduled prompt"
        ]
        assert len(prompts) == 1
        display = prompts[0].user_display_content
        assert display is not None
        [marker] = display.content
        assert marker["type"] == "vibe.scheduled_loop"
        assert marker["loopId"] == loop.id
        assert isinstance(marker["firedAt"], int)


@pytest.mark.both_paths
@pytest.mark.asyncio
async def test_unified_fork_during_a_fired_loop_copies_the_session_before_it(
    backend_contract_mistral_api: respx.Route,
    backend_contract_gated_mistral_response: Callable[..., httpx.Response],
    backend_contract_persistent_connection: BackendContractConnection,
    tmp_path: Path,
    process_services: ProcessServices,
) -> None:
    """*Prepare*: A resumed Unified session whose due loop turn is still running.
    *Do*: Fork the session without an entry.
    *Assert*: The fork stops before the loop turn.
    """
    # Prepare
    session = await backend_contract_persistent_connection.host.open_session()
    await session.resources.loops.create("30s", "scheduled prompt")
    await session.inject_user_context("persist the session", as_message=True)
    session_id = session.session_id
    await session.close()
    _mark_unified_loop_due(tmp_path, session_id)
    started, release = asyncio.Event(), asyncio.Event()
    backend_contract_mistral_api.mock(
        return_value=backend_contract_gated_mistral_response(
            "scheduled response", started=started, release=release
        )
    )
    resumed_connection = await connect_backend_contract_host(
        session_options=SessionOptions(),
        capabilities=ClientCapabilities(),
        process_services=process_services,
    )
    resumed = await resumed_connection.host.resume_session(session_id)

    # Do
    try:
        await asyncio.wait_for(started.wait(), timeout=3)
        fork = await resumed.resources.sessions.fork(attach=False)
    finally:
        release.set()
        await resumed.close()

    # Assert
    copied = [
        entry.text
        for entry in fork.state.history or []
        if isinstance(entry, PublicMessageEntry)
    ]
    assert copied == ["persist the session"]


@pytest.mark.both_paths
@pytest.mark.asyncio
async def test_headless_unified_resume_does_not_fire_due_loops(
    backend_contract_mistral_api: respx.Route,
    backend_contract_persistent_connection: BackendContractConnection,
    tmp_path: Path,
    process_services: ProcessServices,
) -> None:
    """*Prepare*: A persisted Unified session with an overdue loop.
    *Do*: Resume the session in headless mode and allow scheduler time to elapse.
    *Assert*: No model request or scheduled turn is started.
    """
    # Prepare
    session = await backend_contract_persistent_connection.host.open_session()
    await session.resources.loops.create("30s", "must not run")
    await session.inject_user_context("persist the session", as_message=True)
    session_id = session.session_id
    await session.close()
    _mark_unified_loop_due(tmp_path, session_id)
    resumed_connection = await connect_backend_contract_host(
        session_options=SessionOptions(headless=True),
        capabilities=ClientCapabilities(),
        process_services=process_services,
    )

    # Do
    resumed = await resumed_connection.host.resume_session(session_id)
    try:
        await asyncio.sleep(0.15)
    finally:
        await resumed.close()

    # Assert
    assert backend_contract_mistral_api.call_count == 0
    assert resumed.state.latest_turn is None
    assert all(
        not isinstance(entry, PublicMessageEntry) or entry.text != "must not run"
        for entry in resumed.history
    )


def _mark_unified_loop_due(tmp_path: Path, session_id: str) -> Path:
    path = tmp_path / "sessions" / "unified" / session_id / "scheduled-loops.json"
    payload = json.loads(path.read_text(encoding="utf-8"))
    payload["loops"][0]["next_fire_at"] = time.time() - 1
    path.write_text(json.dumps(payload), encoding="utf-8")
    return path
