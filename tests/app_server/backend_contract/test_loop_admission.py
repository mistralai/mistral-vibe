from __future__ import annotations

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from vibe.app_server._input_report import InputReport
from vibe.app_server._session_backend_port import SessionBackendError
from vibe.app_server._unified_harness_backend_adapter import (
    UnifiedHarnessBackendAdapter,
)
from vibe.app_server._unified_scheduled_loops import ScheduledPrompt
from vibe.app_server.models import TextContentBlock
from vibe.app_server.protocol import (
    ProtocolErrorCode,
    ScheduledLoopSchedule,
    TurnStartParams,
)
from vibe.app_server.session import AppServerSession


def _loop_turn_started() -> SimpleNamespace:
    """What a local Session's ``start_scheduled_turn`` answers."""
    turn = SimpleNamespace(id="turn-loop", session_id="s", started_at=0)
    return SimpleNamespace(
        response=SimpleNamespace(turn=turn),
        after_response=None,
        on_response_abandoned=None,
    )


@pytest.mark.both_paths
@pytest.mark.asyncio
@pytest.mark.parametrize(
    "postpone", [False, True], ids=["prompt-edit", "schedule-edit"]
)
async def test_loop_edit_during_preparation_invalidates_detached_due_prompt(
    backend_contract_session: AppServerSession,
    opened_backends: list[UnifiedHarnessBackendAdapter],
    monkeypatch: pytest.MonkeyPatch,
    postpone: bool,
) -> None:
    backend = opened_backends[0]
    store = backend.cron_scheduler()
    await store.replace([
        ScheduledPrompt(
            id="loop",
            prompt="old prompt",
            interval_seconds=30,
            created_at=0,
            next_fire_at=0,
        )
    ])
    scheduled = await store.due()
    assert scheduled is not None
    entered, release = asyncio.Event(), asyncio.Event()
    prepare = backend._prepared_turn_params

    async def paused_prepare(
        params: TurnStartParams, *, inject_skill: bool
    ) -> tuple[TurnStartParams, InputReport]:
        prepared = await prepare(params, inject_skill=inject_skill)
        entered.set()
        await release.wait()
        return prepared

    started = AsyncMock(return_value=_loop_turn_started())
    monkeypatch.setattr(backend, "_prepared_turn_params", paused_prepare)
    monkeypatch.setattr(backend._session, "start_scheduled_turn", started)
    firing = asyncio.create_task(backend._start_scheduled_loop(scheduled))
    try:
        await asyncio.wait_for(entered.wait(), timeout=5)
        updated = await backend_contract_session.resources.loops.update(
            scheduled.id,
            "new prompt",
            schedule=ScheduledLoopSchedule(
                interval_seconds=3600 if postpone else 30, cron=None
            ),
            expected_prompt="old prompt",
            expected_schedule=ScheduledLoopSchedule(interval_seconds=30, cron=None),
        )
        release.set()
        with pytest.raises(SessionBackendError) as stale:
            await asyncio.wait_for(firing, timeout=5)
        assert stale.value.code is ProtocolErrorCode.CONFLICT
        started.assert_not_awaited()
        assert (await store.list())[0].prompt == "new prompt"
        assert (await store.list())[0].next_fire_at == updated.next_fire_at
        current = await store.due()
        if postpone:
            assert current is None
        else:
            assert current is not None
            await backend._start_scheduled_loop(current)
            started.assert_awaited_once()
            assert started.call_args.args[0].message[0].text == "new prompt"
    finally:
        release.set()
        if not firing.done():
            firing.cancel()
        await asyncio.gather(firing, return_exceptions=True)


@pytest.mark.both_paths
@pytest.mark.asyncio
async def test_child_loop_edit_while_waiting_for_dispatch_keeps_new_deadline(
    backend_contract_session: AppServerSession,
    opened_backends: list[UnifiedHarnessBackendAdapter],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    backend = opened_backends[0]
    store = await backend._child_loops("child")
    await store.replace([
        ScheduledPrompt(
            id="child-loop",
            prompt="old child prompt",
            interval_seconds=30,
            created_at=0,
            next_fire_at=0,
        )
    ])
    started = AsyncMock(return_value=SimpleNamespace(outcome="started", error=None))
    with monkeypatch.context() as scoped:
        scoped.setattr(
            backend,
            "_messageable_child",
            lambda _id: SimpleNamespace(agent_name="child"),
        )
        scoped.setattr(backend, "_host", SimpleNamespace(message_idle_child=started))
        await backend._archive_gate.acquire()
        firing = asyncio.create_task(backend._fire_due_child_loops())
        try:
            await asyncio.sleep(0)
            updated = await store.update(
                "child-loop",
                "new child prompt",
                schedule=ScheduledLoopSchedule(interval_seconds=3600, cron=None),
            )
            backend._archive_gate.release()
            await asyncio.wait_for(firing, timeout=5)
            started.assert_not_awaited()
            assert await store.list() == [updated]
            assert await store.due() is None
        finally:
            if backend._archive_gate.locked():
                backend._archive_gate.release()
            if not firing.done():
                firing.cancel()
            await asyncio.gather(firing, return_exceptions=True)


@pytest.mark.both_paths
@pytest.mark.asyncio
async def test_loop_edit_while_waiting_out_a_fork_starts_no_turn_with_the_old_prompt(
    backend_contract_session: AppServerSession,
    opened_backends: list[UnifiedHarnessBackendAdapter],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """*Prepare*: A due loop whose turn start waits out a fork or a move.
    *Do*: Edit only its prompt meanwhile, then let the fork end.
    *Assert*: No turn starts with the old prompt; the fire conflicts, leaving
    the edited loop due.
    """
    # Prepare
    backend = opened_backends[0]
    store = backend.cron_scheduler()
    await store.replace([
        ScheduledPrompt(
            id="loop",
            prompt="old prompt",
            interval_seconds=30,
            created_at=0,
            next_fire_at=0,
        )
    ])
    scheduled = await store.due()
    assert scheduled is not None
    started = AsyncMock(return_value=_loop_turn_started())
    monkeypatch.setattr(backend._session, "start_scheduled_turn", started)
    forking, fork_done = asyncio.Event(), asyncio.Event()

    async def fork() -> None:
        async with backend._turn_starts.hold():
            forking.set()
            await fork_done.wait()

    holding = asyncio.create_task(fork())
    await asyncio.wait_for(forking.wait(), timeout=5)
    firing = asyncio.create_task(backend._start_scheduled_loop(scheduled))
    try:
        # Do
        await asyncio.sleep(0.05)
        assert not firing.done()
        await store.update(scheduled.id, "new prompt", expected_prompt="old prompt")
        fork_done.set()

        # Assert
        with pytest.raises(SessionBackendError) as stale:
            await asyncio.wait_for(firing, timeout=5)
        assert stale.value.code is ProtocolErrorCode.CONFLICT
        started.assert_not_awaited()
        current = await store.due()
        assert current is not None
        assert current.prompt == "new prompt"
    finally:
        fork_done.set()
        for task in (firing, holding):
            if not task.done():
                task.cancel()
        await asyncio.gather(firing, holding, return_exceptions=True)


@pytest.mark.both_paths
@pytest.mark.asyncio
async def test_child_loop_edit_while_waiting_out_a_fork_sends_no_old_prompt(
    backend_contract_session: AppServerSession,
    opened_backends: list[UnifiedHarnessBackendAdapter],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """*Prepare*: A subagent's due loop whose message waits out a fork of its root.
    *Do*: Edit only its prompt meanwhile, then let the fork end.
    *Assert*: The old prompt is never sent, and the edited loop stays due.
    """
    # Prepare
    backend = opened_backends[0]
    store = await backend._child_loops("child")
    await store.replace([
        ScheduledPrompt(
            id="child-loop",
            prompt="old child prompt",
            interval_seconds=30,
            created_at=0,
            next_fire_at=0,
        )
    ])
    started = AsyncMock(return_value=SimpleNamespace(outcome="started", error=None))
    forking, fork_done = asyncio.Event(), asyncio.Event()

    async def fork() -> None:
        async with backend._turn_starts.hold():
            forking.set()
            await fork_done.wait()

    with monkeypatch.context() as scoped:
        scoped.setattr(
            backend,
            "_messageable_child",
            lambda _id: SimpleNamespace(agent_name="child"),
        )
        scoped.setattr(backend, "_host", SimpleNamespace(message_idle_child=started))
        holding = asyncio.create_task(fork())
        await asyncio.wait_for(forking.wait(), timeout=5)
        firing = asyncio.create_task(backend._fire_due_child_loops())
        try:
            # Do
            await asyncio.sleep(0.05)
            assert not firing.done()
            await store.update(
                "child-loop", "new child prompt", expected_prompt="old child prompt"
            )
            fork_done.set()
            await asyncio.wait_for(firing, timeout=5)

            # Assert
            started.assert_not_awaited()
            current = await store.due()
            assert current is not None
            assert current.prompt == "new child prompt"
        finally:
            fork_done.set()
            for task in (firing, holding):
                if not task.done():
                    task.cancel()
            await asyncio.gather(firing, holding, return_exceptions=True)


@pytest.mark.both_paths
@pytest.mark.asyncio
async def test_the_runner_fires_a_loop_edited_during_preparation_with_its_new_prompt(
    backend_contract_session: AppServerSession,
    opened_backends: list[UnifiedHarnessBackendAdapter],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """*Prepare*: The loop runner, about to fire a due loop.
    *Do*: Edit only the loop's prompt while its turn is being prepared.
    *Assert*: The runner drops the old occurrence without a failure notice and
    without advancing the loop, then fires the new prompt at once.
    """
    # Prepare
    backend = opened_backends[0]
    if backend._scheduled_loops_task is not None:
        backend._scheduled_loops_task.cancel()
        await asyncio.gather(backend._scheduled_loops_task, return_exceptions=True)
    store = backend.cron_scheduler()
    await store.replace([
        ScheduledPrompt(
            id="loop",
            prompt="old prompt",
            interval_seconds=30,
            created_at=0,
            next_fire_at=0,
        )
    ])
    entered, release = asyncio.Event(), asyncio.Event()
    prepare = backend._prepared_turn_params

    async def paused_prepare(
        params: TurnStartParams, *, inject_skill: bool
    ) -> tuple[TurnStartParams, InputReport]:
        prepared = await prepare(params, inject_skill=inject_skill)
        if not entered.is_set():
            entered.set()
            await release.wait()
        return prepared

    fired = asyncio.Event()
    prompts: list[str] = []

    async def start_scheduled_turn(
        params: TurnStartParams, *_: object, **__: object
    ) -> SimpleNamespace:
        [block] = params.message
        assert isinstance(block, TextContentBlock)
        prompts.append(block.text)
        fired.set()
        return _loop_turn_started()

    notices: list[str] = []
    monkeypatch.setattr(backend, "_prepared_turn_params", paused_prepare)
    monkeypatch.setattr(backend._session, "start_scheduled_turn", start_scheduled_turn)
    monkeypatch.setattr(
        backend, "_publish_notice", lambda message, **_: notices.append(message)
    )
    runner = asyncio.create_task(backend._run_scheduled_loops())
    try:
        # Do
        await asyncio.wait_for(entered.wait(), timeout=5)
        await store.update("loop", "new prompt", expected_prompt="old prompt")
        release.set()

        # Assert
        await asyncio.wait_for(fired.wait(), timeout=5)
        assert prompts == ["new prompt"]
        assert not [notice for notice in notices if "Scheduled loop" in notice]
    finally:
        release.set()
        runner.cancel()
        await asyncio.gather(runner, return_exceptions=True)


@pytest.mark.both_paths
@pytest.mark.asyncio
async def test_the_runner_keeps_a_run_requested_while_an_occurrence_starts(
    backend_contract_session: AppServerSession,
    opened_backends: list[UnifiedHarnessBackendAdapter],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """*Prepare*: An hourly loop whose due occurrence the runner is starting.
    *Do*: Ask it to run now before the runner reschedules the occurrence.
    *Assert*: The occurrence does not push the requested run back an hour:
    the runner fires the loop again at once.
    """
    # Prepare
    backend = opened_backends[0]
    store = backend.cron_scheduler()
    await store.replace([
        ScheduledPrompt(
            id="loop",
            prompt="check CI",
            interval_seconds=3600,
            created_at=0,
            next_fire_at=0,
        )
    ])
    starting, release = asyncio.Event(), asyncio.Event()
    turns: list[str] = []

    async def start_scheduled_turn(
        _params: TurnStartParams, loop_id: str, **_: object
    ) -> SimpleNamespace:
        turns.append(loop_id)
        if len(turns) == 1:
            starting.set()
            await release.wait()
        return _loop_turn_started()

    monkeypatch.setattr(backend._session, "start_scheduled_turn", start_scheduled_turn)
    firing = asyncio.create_task(backend.fire_due_scheduled_loop())
    try:
        await asyncio.wait_for(starting.wait(), timeout=5)

        # Do
        requested = await store.run_now("loop")
        release.set()
        await asyncio.wait_for(firing, timeout=5)

        # Assert
        assert await store.list() == [requested]
        assert await backend.fire_due_scheduled_loop()
        assert turns == ["loop", "loop"]
    finally:
        release.set()
        if not firing.done():
            firing.cancel()
        await asyncio.gather(firing, return_exceptions=True)


@pytest.mark.both_paths
@pytest.mark.asyncio
async def test_a_due_loop_waits_for_a_manual_shell_command_started_while_it_prepares(
    backend_contract_session: AppServerSession,
    opened_backends: list[UnifiedHarnessBackendAdapter],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """*Prepare*: A due loop; a `!` command starts while its turn prepares.
    *Do*: Fire it, then fire it again once the command ended.
    *Assert*: The first fire conflicts without starting a turn and leaves the
    loop due; the second starts its turn.
    """
    # Prepare
    backend = opened_backends[0]
    store = backend.cron_scheduler()
    await store.replace([
        ScheduledPrompt(
            id="loop", prompt="check", interval_seconds=30, created_at=0, next_fire_at=0
        )
    ])
    scheduled = await store.due()
    assert scheduled is not None
    prepare = backend._prepared_turn_params

    async def shell_starts(
        params: TurnStartParams, *, inject_skill: bool
    ) -> tuple[TurnStartParams, InputReport]:
        backend._running_shells = 1
        return await prepare(params, inject_skill=inject_skill)

    started = AsyncMock(return_value=_loop_turn_started())
    monkeypatch.setattr(backend, "_prepared_turn_params", shell_starts)
    monkeypatch.setattr(backend._session, "start_scheduled_turn", started)

    # Do
    with pytest.raises(SessionBackendError) as held:
        await backend._start_scheduled_loop(scheduled)
    started_during = started.await_count
    current = await store.due()
    backend._running_shells = 0
    monkeypatch.setattr(backend, "_prepared_turn_params", prepare)
    assert current is not None
    await backend._start_scheduled_loop(current)

    # Assert
    assert held.value.code is ProtocolErrorCode.CONFLICT
    assert started_during == 0
    started.assert_awaited_once()
