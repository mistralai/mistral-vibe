from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable, Coroutine, Mapping
from typing import Any, Literal

import pytest

from vibe.app_server._context_turn import ContextTurnStartParams
from vibe.app_server._process_wake import ProcessEnd, ProcessEndWake, process_end_line
from vibe.app_server._session_follower import (
    EndedTurn,
    FollowedProcess,
    FollowedSessionState,
)
from vibe.app_server._untyped_prompts import SUBSCRIPTION_EVENT_DISPLAY_BLOCK
from vibe.app_server._wake_entry import WakeEntry
from vibe.app_server.models import (
    CancelledEffectState,
    CompletedEffectState,
    EffectCallDisplay,
    EffectResultDisplay,
    EffectState,
    GenericEffectDetail,
    PublicEffectEntry,
    PublicEntryGenerationStatus,
    PublicMessageEntry,
    PublicTurnQueue,
    RunningEffectState,
    TextContentBlock,
)
from vibe.app_server.protocol import TurnStartParams
from vibe.core.subscriptions.guards import MAX_WAKE_TURNS


class _Session:
    def __init__(self) -> None:
        self.history: list[dict[str, object]] = []
        self.user_work_waiting = False
        self.turn_running = False
        self.available = True
        self.subscribed = True
        self.turns: list[TurnStartParams] = []
        self.notices: list[str] = []
        self.tasks: list[asyncio.Task[None]] = []

    async def prepare(self) -> None:
        return None

    async def start(
        self, params: TurnStartParams
    ) -> Callable[[], Awaitable[None]] | None:
        if self.user_work_waiting or self.turn_running:
            return None
        self.turns.append(params)
        self.wake_turn(f"wake-{len(self.turns)}")
        return _nothing

    async def recent_user_messages(
        self, window: int
    ) -> tuple[list[Mapping[str, object]], bool]:
        return list[Mapping[str, object]](self.history[-window:]), len(
            self.history
        ) > window

    def user_turn(self) -> str:
        turn_id = f"user-{len(self.history)}"
        self.history.append({
            "id": turn_id,
            "type": "message",
            "role": "user",
            "source": "turn_start",
            "turnId": turn_id,
        })
        return turn_id

    def wake_turn(self, turn_id: str) -> None:
        self.history.append({
            "id": f"context-{turn_id}",
            "type": "message",
            "role": "user",
            "source": "harness",
            "turnId": turn_id,
            "userDisplayContent": {
                "content": [{"type": SUBSCRIPTION_EVENT_DISPLAY_BLOCK}]
            },
        })

    def spawn(self, work: Coroutine[object, object, None]) -> None:
        self.tasks.append(asyncio.ensure_future(work))

    async def settle(self) -> None:
        while self.tasks:
            await self.tasks.pop(0)


async def _nothing() -> None:
    return None


def _wired(session: _Session) -> tuple[WakeEntry, ProcessEndWake]:
    entry = WakeEntry(
        prepare=session.prepare,
        start=session.start,
        recent_user_messages=session.recent_user_messages,
    )
    wake = ProcessEndWake(
        session_id="s1",
        entry=entry,
        available=lambda: session.available,
        notice=session.notices.append,
        subscribed=lambda: session.subscribed,
        spawn=session.spawn,
    )
    return entry, wake


def _state(
    *processes: tuple[str, str, int | None],
    status: str = "idle",
    command: str = "sleep 20 && false",
) -> FollowedSessionState:
    return FollowedSessionState(
        status=status,
        open_callback_ids=frozenset(),
        processes=tuple(
            FollowedProcess(
                process_id=process_id,
                command=command,
                status=process_status,
                exit_code=exit_code,
            )
            for process_id, process_status, exit_code in processes
        ),
    )


def _user_message(turn_id: str) -> PublicMessageEntry:
    return PublicMessageEntry(
        id=f"entry-{turn_id}",
        session_id="s1",
        turn_id=turn_id,
        created_at=1,
        updated_at=1,
        generation_status=PublicEntryGenerationStatus.COMPLETED,
        role="user",
        source="turn_start",
        content=[TextContentBlock(text="hi")],
    )


def _assistant_message(
    generation_status: PublicEntryGenerationStatus,
) -> PublicMessageEntry:
    return PublicMessageEntry(
        id=f"assistant-{generation_status}",
        session_id="s1",
        turn_id="user-0",
        created_at=1,
        updated_at=1,
        generation_status=generation_status,
        role="assistant",
        content=[TextContentBlock(text="Started it.")],
    )


def _tool_call(
    state: EffectState,
    generation_status: PublicEntryGenerationStatus = (
        PublicEntryGenerationStatus.COMPLETED
    ),
) -> PublicEffectEntry:
    return PublicEffectEntry(
        id="effect-1",
        session_id="s1",
        turn_id="user-0",
        created_at=1,
        updated_at=1,
        generation_status=generation_status,
        title="Read a file",
        detail=GenericEffectDetail(
            tool_name="read_file",
            display=EffectCallDisplay(summary="read", status_text="reading"),
        ),
        state=state,
    )


async def _end_p1(
    session: _Session, wake: ProcessEndWake, *, status: str = "idle"
) -> None:
    await _end(session, wake, "p1", status=status)


async def _end(
    session: _Session,
    wake: ProcessEndWake,
    process_id: str,
    *,
    status: str = "idle",
    exit_code: int = 1,
    command: str = "sleep 20 && false",
) -> None:
    wake.state_updated(
        _state((process_id, "running", None), status=status, command=command)
    )
    ended = "completed" if exit_code == 0 else "failed"
    wake.state_updated(
        _state((process_id, ended, exit_code), status=status, command=command)
    )
    await session.settle()


def _text(turn: Any) -> str:
    return turn.message[0].text


@pytest.mark.asyncio
async def test_a_process_that_fails_while_idle_wakes_the_session_once() -> None:
    # Arrange
    session = _Session()
    session.user_turn()
    _, wake = _wired(session)

    # Act
    await _end_p1(session, wake)
    wake.state_updated(_state(("p1", "failed", 1)))
    await session.settle()

    # Assert
    [turn] = session.turns
    assert isinstance(turn, ContextTurnStartParams)
    assert _text(turn) == "sleep 20 && false failed, exit code 1 (process p1)"
    assert turn.user_display_content is not None
    assert turn.user_display_content.content == [
        {
            "type": SUBSCRIPTION_EVENT_DISPLAY_BLOCK,
            "externalKey": "process:p1",
            "eventKind": "ended",
            "processes": [
                {
                    "processId": "p1",
                    "command": "sleep 20 && false",
                    "status": "failed",
                    "exitCode": 1,
                }
            ],
        }
    ]


@pytest.mark.asyncio
async def test_a_process_that_ends_as_a_turn_finishes_wakes_once_the_turn_ends() -> (
    None
):
    # Arrange
    session = _Session()
    session.user_turn()
    _, wake = _wired(session)
    wake.entry_reported(_assistant_message(PublicEntryGenerationStatus.IN_PROGRESS))

    # Act
    await _end_p1(session, wake, status="running")
    wake.entry_reported(_assistant_message(PublicEntryGenerationStatus.COMPLETED))
    during_turn = list(session.turns)
    wake.turn_ended(EndedTurn(turn_id="user-0", turn=None))
    await session.settle()

    # Assert
    assert during_turn == []
    assert [_text(turn) for turn in session.turns] == [
        "sleep 20 && false failed, exit code 1 (process p1)"
    ]


@pytest.mark.parametrize(
    "carrier",
    [
        _assistant_message(PublicEntryGenerationStatus.IN_PROGRESS),
        _tool_call(
            CompletedEffectState(
                display=EffectResultDisplay(success=True, message="done")
            )
        ),
    ],
    ids=["model-output", "tool-result"],
)
@pytest.mark.asyncio
async def test_a_process_end_the_running_turn_carries_wakes_nothing(
    carrier: PublicMessageEntry | PublicEffectEntry,
) -> None:
    # Arrange
    session = _Session()
    session.user_turn()
    _, wake = _wired(session)

    # Act
    await _end_p1(session, wake, status="running")
    wake.entry_reported(carrier)
    wake.turn_ended(EndedTurn(turn_id="user-0", turn=None))
    await session.settle()

    # Assert
    assert session.turns == []


@pytest.mark.asyncio
async def test_a_cancelled_tool_call_does_not_carry_a_process_end() -> None:
    # Arrange
    session = _Session()
    session.user_turn()
    _, wake = _wired(session)

    # Act
    await _end_p1(session, wake, status="running")
    wake.entry_reported(
        _tool_call(RunningEffectState(), PublicEntryGenerationStatus.IN_PROGRESS)
    )
    wake.entry_reported(_tool_call(CancelledEffectState(reason="turn failed")))
    wake.turn_ended(EndedTurn(turn_id="user-0", turn=None))
    await session.settle()

    # Assert
    assert len(session.turns) == 1


@pytest.mark.asyncio
async def test_a_user_message_during_the_turn_carries_a_process_end() -> None:
    # Arrange
    session = _Session()
    session.user_turn()
    _, wake = _wired(session)

    # Act
    await _end_p1(session, wake, status="running")
    wake.entry_reported(_user_message("user-0"))
    wake.turn_ended(EndedTurn(turn_id="user-0", turn=None))
    await session.settle()

    # Assert
    assert session.turns == []


@pytest.mark.asyncio
async def test_a_stopped_or_orphaned_process_wakes_nothing() -> None:
    # Arrange
    session = _Session()
    session.user_turn()
    _, wake = _wired(session)

    # Act
    wake.state_updated(_state(("p1", "running", None), ("p2", "running", None)))
    wake.state_updated(_state(("p1", "stopped", None), ("p2", "orphaned", None)))
    await session.settle()

    # Assert
    assert session.turns == []


@pytest.mark.asyncio
async def test_a_process_running_when_the_session_opened_counts_once_it_ends() -> None:
    # Arrange
    session = _Session()
    session.user_turn()
    _, wake = _wired(session)

    # Act
    wake.state_updated(_state(("p1", "failed", 1)))
    await session.settle()

    # Assert
    assert session.turns == []


@pytest.mark.asyncio
async def test_a_turn_started_after_the_end_drops_it() -> None:
    # Arrange
    session = _Session()
    session.user_turn()
    session.user_work_waiting = True
    _, wake = _wired(session)
    await _end_p1(session, wake)

    # Act
    wake.entry_reported(_user_message("user-queued"))
    session.user_work_waiting = False
    wake.turn_ended(EndedTurn(turn_id="user-queued", turn=None))
    await session.settle()

    # Assert
    assert session.turns == []


@pytest.mark.asyncio
async def test_an_end_a_turn_overtakes_before_delivery_waits_for_that_turn() -> None:
    # Arrange
    session = _Session()
    session.user_turn()
    session.user_work_waiting = True
    _, wake = _wired(session)
    await _end_p1(session, wake)

    # Act
    session.user_work_waiting = False
    wake.state_updated(_state(("p1", "failed", 1), status="running"))
    wake.queue_published(PublicTurnQueue())
    await session.settle()
    while_running = list(session.turns)
    wake.turn_ended(EndedTurn(turn_id="user-0", turn=None))
    wake.state_updated(_state(("p1", "failed", 1)))
    await session.settle()

    # Assert
    assert while_running == []
    assert [_text(turn) for turn in session.turns] == [
        "sleep 20 && false failed, exit code 1 (process p1)"
    ]


@pytest.mark.asyncio
async def test_an_end_the_overtaking_turn_carries_wakes_nothing() -> None:
    # Arrange
    session = _Session()
    session.user_turn()
    session.user_work_waiting = True
    _, wake = _wired(session)
    await _end_p1(session, wake)

    # Act
    session.user_work_waiting = False
    wake.state_updated(_state(("p1", "failed", 1), status="running"))
    wake.queue_published(PublicTurnQueue())
    await session.settle()
    wake.entry_reported(_assistant_message(PublicEntryGenerationStatus.IN_PROGRESS))
    wake.turn_ended(EndedTurn(turn_id="user-0", turn=None))
    await session.settle()

    # Assert
    assert session.turns == []


@pytest.mark.asyncio
async def test_a_refused_start_is_tried_again_when_the_queue_drains() -> None:
    # Arrange
    session = _Session()
    session.user_turn()
    session.user_work_waiting = True
    _, wake = _wired(session)
    await _end_p1(session, wake)
    refused = list(session.turns)

    # Act
    session.user_work_waiting = False
    wake.queue_published(PublicTurnQueue())
    await session.settle()

    # Assert
    assert refused == []
    assert [_text(turn) for turn in session.turns] == [
        "sleep 20 && false failed, exit code 1 (process p1)"
    ]


@pytest.mark.asyncio
async def test_a_refused_start_is_tried_again_when_a_turn_ends() -> None:
    # Arrange
    session = _Session()
    session.user_turn()
    session.user_work_waiting = True
    _, wake = _wired(session)
    await _end_p1(session, wake)

    # Act
    session.user_work_waiting = False
    wake.turn_ended(EndedTurn(turn_id="other", turn=None))
    await session.settle()

    # Assert
    assert len(session.turns) == 1


@pytest.mark.asyncio
async def test_a_turn_the_user_stopped_holds_the_wake_until_they_write() -> None:
    # Arrange
    session = _Session()
    user_turn = session.user_turn()
    entry, wake = _wired(session)
    entry.turn_ended(EndedTurn(turn_id=user_turn, turn=None, stopped_by_user=True))

    # Act
    await _end_p1(session, wake)
    held = list(session.turns)
    wake.entry_reported(_user_message(session.user_turn()))
    wake.state_updated(_state(("p1", "failed", 1), ("p2", "running", None)))
    wake.state_updated(_state(("p1", "failed", 1), ("p2", "completed", 0)))
    await session.settle()

    # Assert
    assert held == []
    assert session.notices == [
        "sleep 20 && false failed, exit code 1 (process p1)\n"
        "The agent was not woken to report this: you stopped a turn since your"
        " last message. Send a message to continue."
    ]
    assert [_text(turn) for turn in session.turns] == [
        "sleep 20 && false completed, exit code 0 (process p2)"
    ]


@pytest.mark.asyncio
async def test_held_wakes_no_client_saw_reach_the_next_one_as_one_short_notice() -> (
    None
):
    # Arrange
    session = _Session()
    session.subscribed = False
    user_turn = session.user_turn()
    entry, wake = _wired(session)
    entry.turn_ended(EndedTurn(turn_id=user_turn, turn=None, stopped_by_user=True))

    # Act
    for index in range(1, 23):
        await _end(session, wake, f"p{index}")
    held = list(session.notices)
    wake.client_subscribed()
    wake.client_subscribed()

    # Assert
    assert held == []
    assert session.notices == [
        "2 earlier process ends are not shown.\n"
        + "".join(
            f"sleep 20 && false failed, exit code 1 (process p{index})\n"
            for index in range(3, 23)
        )
        + "The agent was not woken to report this: you stopped a turn since your"
        " last message. Send a message to continue."
    ]


@pytest.mark.asyncio
async def test_the_wake_turns_auto_fix_ran_count_toward_the_same_ceiling() -> None:
    # Arrange
    session = _Session()
    session.user_turn()
    for turn in range(MAX_WAKE_TURNS):
        session.wake_turn(f"auto-fix-{turn}")
    _, wake = _wired(session)

    # Act
    await _end_p1(session, wake)

    # Assert
    assert session.turns == []
    assert session.notices == [
        "sleep 20 && false failed, exit code 1 (process p1)\n"
        "The agent was not woken to report this: it already woke 20 times since"
        " your last message. Send a message to continue."
    ]


@pytest.mark.asyncio
async def test_the_same_command_failing_in_two_wake_turns_in_a_row_holds_the_third() -> (
    None
):
    # Arrange
    session = _Session()
    session.user_turn()
    _, wake = _wired(session)

    # Act
    for process_id in ("p1", "p2", "p3"):
        await _end(session, wake, process_id)
    woken = [_text(turn) for turn in session.turns]
    wake.entry_reported(_user_message(session.user_turn()))
    await _end(session, wake, "p4")

    # Assert
    assert woken == [
        "sleep 20 && false failed, exit code 1 (process p1)",
        "sleep 20 && false failed, exit code 1 (process p2)",
    ]
    assert session.notices == [
        "sleep 20 && false failed, exit code 1 (process p3)\n"
        "The agent was not woken to report this: it already reported this command"
        " failing 2 times in a row. Send a message to continue."
    ]
    assert _text(session.turns[-1]) == (
        "sleep 20 && false failed, exit code 1 (process p4)"
    )


@pytest.mark.asyncio
async def test_a_command_that_succeeds_in_between_keeps_waking() -> None:
    # Arrange
    session = _Session()
    session.user_turn()
    _, wake = _wired(session)

    # Act
    await _end(session, wake, "p1")
    await _end(session, wake, "p2", exit_code=0)
    await _end(session, wake, "p3")
    await _end(session, wake, "p4")

    # Assert
    assert len(session.turns) == 4
    assert session.notices == []


@pytest.mark.asyncio
async def test_a_success_after_the_cap_still_wakes_and_resets_the_count() -> None:
    # Arrange
    session = _Session()
    session.user_turn()
    _, wake = _wired(session)

    # Act
    await _end(session, wake, "p1")
    await _end(session, wake, "p2")
    await _end(session, wake, "p3", exit_code=0)
    await _end(session, wake, "p4")

    # Assert
    assert [_text(turn) for turn in session.turns] == [
        "sleep 20 && false failed, exit code 1 (process p1)",
        "sleep 20 && false failed, exit code 1 (process p2)",
        "sleep 20 && false completed, exit code 0 (process p3)",
        "sleep 20 && false failed, exit code 1 (process p4)",
    ]
    assert session.notices == []


@pytest.mark.asyncio
async def test_two_commands_failing_in_turn_each_hold_after_their_own_cap() -> None:
    # Arrange
    session = _Session()
    session.user_turn()
    _, wake = _wired(session)

    # Act
    for process_id, command in (
        ("p1", "pnpm test"),
        ("p2", "pnpm lint"),
        ("p3", "pnpm test"),
        ("p4", "pnpm lint"),
        ("p5", "pnpm test"),
        ("p6", "pnpm lint"),
    ):
        await _end(session, wake, process_id, command=command)

    # Assert
    assert [_text(turn) for turn in session.turns] == [
        "pnpm test failed, exit code 1 (process p1)",
        "pnpm lint failed, exit code 1 (process p2)",
        "pnpm test failed, exit code 1 (process p3)",
        "pnpm lint failed, exit code 1 (process p4)",
    ]
    assert session.notices == [
        f"pnpm {command} failed, exit code 1 (process {process_id})\n"
        "The agent was not woken to report this: it already reported this command"
        " failing 2 times in a row. Send a message to continue."
        for process_id, command in (("p5", "test"), ("p6", "lint"))
    ]


@pytest.mark.asyncio
async def test_a_flag_turned_off_drops_what_is_pending() -> None:
    # Arrange
    session = _Session()
    session.user_turn()
    session.user_work_waiting = True
    _, wake = _wired(session)
    await _end_p1(session, wake)

    # Act
    session.available = False
    session.user_work_waiting = False
    wake.queue_published(PublicTurnQueue())
    await session.settle()
    session.available = True
    wake.queue_published(PublicTurnQueue())
    await session.settle()

    # Assert
    assert session.turns == []


@pytest.mark.asyncio
async def test_processes_ending_together_wake_one_turn() -> None:
    # Arrange
    session = _Session()
    session.user_turn()
    _, wake = _wired(session)

    # Act
    wake.state_updated(_state(("p1", "running", None), ("p2", "running", None)))
    wake.state_updated(_state(("p1", "failed", 1), ("p2", "completed", 0)))
    await session.settle()

    # Assert
    [turn] = session.turns
    assert [_text(turn)] == [
        "sleep 20 && false failed, exit code 1 (process p1)\n"
        "sleep 20 && false completed, exit code 0 (process p2)"
    ]
    assert turn.user_display_content is not None
    assert turn.user_display_content.content == [
        {
            "type": SUBSCRIPTION_EVENT_DISPLAY_BLOCK,
            "externalKey": "process:p1",
            "eventKind": "ended",
            "processes": [
                {
                    "processId": "p1",
                    "command": "sleep 20 && false",
                    "status": "failed",
                    "exitCode": 1,
                },
                {
                    "processId": "p2",
                    "command": "sleep 20 && false",
                    "status": "completed",
                    "exitCode": 0,
                },
            ],
        }
    ]


def test_turn_display_content_caps_long_multiline_command() -> None:
    session = _Session()
    _, wake = _wired(session)
    long_line = "x" * 200
    turn = wake.turn(
        "processes",
        [
            ProcessEnd(
                process_id="p1",
                command=f"{long_line}\necho second line",
                status="completed",
                exit_code=0,
            )
        ],
    )

    assert turn.user_display_content is not None
    [marker] = turn.user_display_content.content
    processes = marker["processes"]
    assert isinstance(processes, list)
    assert len(processes) == 1
    entry = processes[0]
    assert isinstance(entry, dict)
    command = entry["command"]
    assert isinstance(command, str)
    assert len(command) == 120
    assert command.endswith("…")
    assert "\n" not in command


@pytest.mark.parametrize(
    ("status", "exit_code", "line"),
    [
        ("completed", 0, "pnpm test completed, exit code 0 (process p1)"),
        ("completed", 1, "pnpm test failed, exit code 1 (process p1)"),
        ("failed", None, "pnpm test failed (process p1)"),
    ],
)
def test_the_line_says_a_non_zero_exit_failed(
    status: Literal["completed", "failed"], exit_code: int | None, line: str
) -> None:
    end = ProcessEnd(
        process_id="p1", command="pnpm test\n", status=status, exit_code=exit_code
    )

    assert process_end_line(end) == line
