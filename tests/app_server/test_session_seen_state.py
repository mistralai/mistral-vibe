from __future__ import annotations

from datetime import UTC, datetime
from typing import Literal

import pytest

from vibe.app_server._session_seen_state import (
    SessionSeenState,
    should_mark_session_unseen,
)
from vibe.app_server.models import (
    BlockedSessionStatus,
    FailedSessionStatus,
    HookNoticeDetail,
    HookScope,
    IdleSessionStatus,
    PublicEntryGenerationStatus,
    PublicHistoryEntry,
    PublicMessageEntry,
    PublicNoticeEntry,
    PublicSession,
    PublicSessionState,
    PublicTurn,
    PublicTurnStatus,
    RunningSessionStatus,
    TextContentBlock,
    WaitingForInputNoticeDetail,
)
from vibe.core.types import SessionMetadata


def _state(
    *,
    status: IdleSessionStatus
    | RunningSessionStatus
    | BlockedSessionStatus
    | FailedSessionStatus,
    turn_status: PublicTurnStatus | None,
    turn_id: str = "turn-1",
    updated_at: int = 1,
    skip_reason: str | None = None,
    history: list[PublicHistoryEntry] | None = None,
) -> PublicSessionState:
    return PublicSessionState(
        event_id=0,
        session=PublicSession(
            id="session-1", status=status, created_at=0, updated_at=updated_at
        ),
        turns=(
            [
                PublicTurn(
                    id=turn_id,
                    session_id="session-1",
                    status=turn_status,
                    started_at=0,
                    completed_at=(
                        updated_at
                        if turn_status is not PublicTurnStatus.IN_PROGRESS
                        else None
                    ),
                    skip_reason=skip_reason,
                )
            ]
            if turn_status is not None
            else []
        ),
        history=history,
    )


def _hook_line(turn_id: str) -> PublicNoticeEntry:
    return PublicNoticeEntry(
        id=f"hook-{turn_id}",
        session_id="session-1",
        turn_id=turn_id,
        created_at=1,
        updated_at=1,
        generation_status=PublicEntryGenerationStatus.COMPLETED,
        level="error",
        message="Blocked by policy",
        detail=HookNoticeDetail(
            kind="hook_completed",
            scope=HookScope.PRE_AGENT,
            hook_name="policy",
            content="Blocked by policy",
        ),
    )


def _waiting_line(turn_id: str) -> PublicNoticeEntry:
    return PublicNoticeEntry(
        id=f"waiting-{turn_id}",
        session_id="session-1",
        turn_id=turn_id,
        created_at=1,
        updated_at=1,
        generation_status=PublicEntryGenerationStatus.COMPLETED,
        level="info",
        message="Waiting for input",
        detail=WaitingForInputNoticeDetail(task_id="task-1"),
    )


def _message(
    entry_id: str, role: Literal["system", "user", "assistant"], turn_id: str
) -> PublicMessageEntry:
    return PublicMessageEntry(
        id=entry_id,
        session_id="session-1",
        turn_id=turn_id,
        created_at=1,
        updated_at=1,
        generation_status=PublicEntryGenerationStatus.COMPLETED,
        role=role,
        content=[TextContentBlock(text="Done.")],
    )


def _answer(turn_id: str) -> PublicMessageEntry:
    return _message(f"answer-{turn_id}", "assistant", turn_id)


@pytest.mark.parametrize(
    "current",
    [
        _state(
            status=BlockedSessionStatus(
                active_turn_id="turn-1", callback_id="callback-1", reason="approval"
            ),
            turn_status=PublicTurnStatus.IN_PROGRESS,
            updated_at=2,
        ),
        _state(
            status=IdleSessionStatus(),
            turn_status=PublicTurnStatus.COMPLETED,
            updated_at=2,
        ),
        _state(
            status=FailedSessionStatus(message="failed"),
            turn_status=PublicTurnStatus.FAILED,
            updated_at=2,
        ),
    ],
)
def test_terminal_or_blocking_transitions_mark_a_session_unseen(
    current: PublicSessionState,
) -> None:
    previous = _state(
        status=RunningSessionStatus(active_turn_id="turn-1"),
        turn_status=PublicTurnStatus.IN_PROGRESS,
    )

    assert should_mark_session_unseen(previous, current)


@pytest.mark.parametrize(
    "current",
    [
        _state(
            status=RunningSessionStatus(active_turn_id="turn-1"),
            turn_status=PublicTurnStatus.IN_PROGRESS,
            updated_at=2,
        ),
        _state(
            status=IdleSessionStatus(),
            turn_status=PublicTurnStatus.INTERRUPTED,
            updated_at=2,
        ),
    ],
)
def test_streaming_and_user_interruption_do_not_mark_a_session_unseen(
    current: PublicSessionState,
) -> None:
    previous = _state(
        status=RunningSessionStatus(active_turn_id="turn-1"),
        turn_status=PublicTurnStatus.IN_PROGRESS,
    )

    assert not should_mark_session_unseen(previous, current)


def test_a_queued_turn_does_not_hide_the_completed_turn() -> None:
    previous = _state(
        status=RunningSessionStatus(active_turn_id="turn-1"),
        turn_status=PublicTurnStatus.IN_PROGRESS,
    )
    current = _state(
        status=RunningSessionStatus(active_turn_id="turn-2"),
        turn_id="turn-2",
        turn_status=PublicTurnStatus.IN_PROGRESS,
        updated_at=2,
    )

    assert should_mark_session_unseen(previous, current)


@pytest.mark.parametrize(
    "history",
    [
        [],
        [_hook_line("turn-1")],
        [_message("input-1", "user", "turn-1"), _hook_line("turn-1")],
        [_message("system-1", "system", "turn-1"), _waiting_line("turn-1")],
        [_answer("turn-0"), _hook_line("turn-1")],
    ],
)
def test_a_turn_a_hook_skipped_before_any_agent_activity_leaves_a_session_seen(
    history: list[PublicHistoryEntry],
) -> None:
    """*Prepare*: A running turn, and a hook that skips it with only notices and
        messages that are not the assistant's.
    *Do*: Decide on the transition to the completed, skipped turn.
    *Assert*: The session is not marked unseen: nothing new happened.
    """
    # Prepare
    previous = _state(
        status=RunningSessionStatus(active_turn_id="turn-1"),
        turn_status=PublicTurnStatus.IN_PROGRESS,
    )
    current = _state(
        status=IdleSessionStatus(),
        turn_status=PublicTurnStatus.COMPLETED,
        updated_at=2,
        skip_reason="Blocked by policy",
        history=history,
    )

    # Do / Assert
    assert not should_mark_session_unseen(previous, current)


@pytest.mark.parametrize(
    ("skip_reason", "history"),
    [
        ("Budget reached", [_answer("turn-1"), _hook_line("turn-1")]),
        ("Blocked by policy", None),
        (None, []),
    ],
)
def test_a_turn_with_agent_activity_or_unknown_history_marks_a_session_unseen(
    skip_reason: str | None, history: list[PublicHistoryEntry] | None
) -> None:
    """*Prepare*: A turn a hook stopped after an answer, one skipped with no
        history to read, and a plain completed turn.
    *Do*: Decide on the transition to the completed turn.
    *Assert*: The session is marked unseen.
    """
    # Prepare
    previous = _state(
        status=RunningSessionStatus(active_turn_id="turn-1"),
        turn_status=PublicTurnStatus.IN_PROGRESS,
    )
    current = _state(
        status=IdleSessionStatus(),
        turn_status=PublicTurnStatus.COMPLETED,
        updated_at=2,
        skip_reason=skip_reason,
        history=history,
    )

    # Do / Assert
    assert should_mark_session_unseen(previous, current)


@pytest.mark.parametrize(
    ("history", "unseen"),
    [
        ([_hook_line("turn-1")], True),
        ([_message("input-1", "user", "turn-1"), _hook_line("turn-1")], False),
        ([_answer("turn-0"), _hook_line("turn-1")], False),
    ],
)
def test_a_skipped_turn_counts_as_an_answer_unless_the_window_reaches_its_start(
    history: list[PublicHistoryEntry], unseen: bool
) -> None:
    """*Prepare*: A skipped turn read through a history window with older
        entries left out: its hook line alone, with its input, or with an
        earlier turn's answer.
    *Do*: Decide on the transition to the completed, skipped turn.
    *Assert*: Only a window that reaches the turn's start leaves it seen.
    """
    # Prepare
    previous = _state(
        status=RunningSessionStatus(active_turn_id="turn-1"),
        turn_status=PublicTurnStatus.IN_PROGRESS,
    )
    skipped = _state(
        status=IdleSessionStatus(),
        turn_status=PublicTurnStatus.COMPLETED,
        updated_at=2,
        skip_reason="Blocked by policy",
        history=history,
    )
    current = skipped.model_copy(
        update={
            "history_before_cursor": "older",
            "turns": [
                turn.model_copy(update={"input_entry_id": "input-1"})
                for turn in skipped.turns or []
            ],
        }
    )

    # Do / Assert
    assert should_mark_session_unseen(previous, current) is unseen


def test_a_new_blocking_callback_marks_a_blocked_session_unseen_again() -> None:
    previous = _state(
        status=BlockedSessionStatus(
            active_turn_id="turn-1", callback_id="callback-1", reason="approval"
        ),
        turn_status=PublicTurnStatus.IN_PROGRESS,
    )
    current = _state(
        status=BlockedSessionStatus(
            active_turn_id="turn-1", callback_id="callback-2", reason="user_input"
        ),
        turn_status=PublicTurnStatus.IN_PROGRESS,
        updated_at=2,
    )

    assert should_mark_session_unseen(previous, current)


def test_repeated_terminal_state_does_not_mark_a_session_unseen_again() -> None:
    state = _state(status=IdleSessionStatus(), turn_status=PublicTurnStatus.COMPLETED)

    assert not should_mark_session_unseen(state, state)


def test_metadata_before_unseen_tracking_defaults_to_seen() -> None:
    metadata = SessionMetadata.model_validate({
        "session_id": "session-1",
        "start_time": "2026-01-01T00:00:00Z",
        "end_time": "2026-01-01T00:01:00Z",
        "git_commit": None,
        "git_branch": None,
        "environment": {},
        "username": "test",
    })

    assert metadata.unseen_at is None
    assert metadata.seen_at is None
    assert not SessionSeenState.from_metadata(metadata).is_unseen


def test_unseen_state_is_derived_from_metadata_timestamps() -> None:
    metadata = SessionMetadata(
        session_id="session-1",
        start_time="2026-01-01T00:00:00Z",
        end_time="2026-01-01T00:01:00Z",
        git_commit=None,
        git_branch=None,
        environment={},
        username="test",
        unseen_at="2026-01-01T00:03:00Z",
        seen_at="2026-01-01T00:02:00Z",
    )

    seen_state = SessionSeenState.from_metadata(metadata)

    assert seen_state.is_unseen
    assert not seen_state.mark_seen(datetime(2026, 1, 1, 0, 4, tzinfo=UTC)).is_unseen


def test_a_seen_session_can_be_marked_unseen_again() -> None:
    seen_state = SessionSeenState(
        unseen_at="2026-01-01T00:01:00Z", seen_at="2026-01-01T00:02:00Z"
    )

    assert not seen_state.is_unseen
    assert seen_state.mark_unseen(datetime(2026, 1, 1, 0, 3, tzinfo=UTC)).is_unseen


def test_marking_unseen_in_the_millisecond_it_was_seen_still_marks_it_unseen() -> None:
    at = datetime(2026, 1, 1, 0, 2, tzinfo=UTC)

    state = SessionSeenState(unseen_at=None, seen_at=None).mark_seen(at)

    assert state.mark_unseen(at).is_unseen


def test_marking_seen_before_the_unseen_mark_on_a_skewed_clock_still_marks_it_seen() -> (
    None
):
    state = SessionSeenState(unseen_at="2026-01-01T00:02:00Z", seen_at=None)

    assert not state.mark_seen(datetime(2026, 1, 1, 0, 1, tzinfo=UTC)).is_unseen
