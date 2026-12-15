from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable, Mapping, Sequence
from typing import Any

import pytest

from vibe.app_server._context_turn import ContextTurnStartParams
from vibe.app_server._session_follower import EndedTurn
from vibe.app_server._untyped_prompts import SUBSCRIPTION_EVENT_DISPLAY_BLOCK
from vibe.app_server._wake_entry import WakeEntry
from vibe.app_server.models import TextContentBlock
from vibe.app_server.protocol import TurnStartParams
from vibe.user_content import UserDisplayContent


class _FakeSource:
    def __init__(self, *events: str) -> None:
        self.events = list(events)
        self.stale: set[str] = set()
        self.ready_after_wait = True
        self.log: list[str] = []
        self.delivered_batches: list[list[str]] = []

    async def pending(self, key: str) -> list[str]:
        self.log.append("pending")
        return [
            event
            for event in self.events
            if event not in self.stale and event not in self._delivered()
        ]

    async def ready(self, key: str, batch: Sequence[str]) -> bool:
        self.log.append("ready")
        return self.ready_after_wait

    def message(self, event: str) -> str:
        return event

    def turn(self, key: str, batch: Sequence[str]) -> TurnStartParams:
        return ContextTurnStartParams(
            session_id="s1",
            message=[TextContentBlock(text="\n\n".join(batch))],
            user_display_content=UserDisplayContent(
                version="1",
                host="vibe",
                content=[
                    {"type": SUBSCRIPTION_EVENT_DISPLAY_BLOCK, "externalKey": key}
                ],
            ),
        )

    def started(self, key: str, batch: Sequence[str]) -> None:
        self.log.append("started")

    async def delivered(self, key: str, batch: Sequence[str]) -> None:
        self.log.append("delivered")
        self.delivered_batches.append(list(batch))

    def _delivered(self) -> set[str]:
        return {event for batch in self.delivered_batches for event in batch}


class _FakeSession:
    def __init__(self) -> None:
        self.history: list[dict[str, object]] = []
        self.user_work_waiting = False
        self.prepared = 0
        self.turns: list[TurnStartParams] = []
        self.finish: Callable[[], Awaitable[None]] = _nothing

    async def prepare(self) -> None:
        self.prepared += 1

    async def start(
        self, params: TurnStartParams
    ) -> Callable[[], Awaitable[None]] | None:
        if self.user_work_waiting:
            return None
        self.turns.append(params)
        self.wake_turn(f"wake-{len(self.turns)}")
        return self.finish

    async def recent_user_messages(
        self, window: int
    ) -> tuple[list[Mapping[str, object]], bool]:
        return list[Mapping[str, object]](self.history[-window:]), len(
            self.history
        ) > window

    def user_turn(self) -> None:
        self.history.append({
            "id": f"user-{len(self.history)}",
            "type": "message",
            "role": "user",
            "source": "turn_start",
            "turnId": f"user-{len(self.history)}",
        })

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


async def _nothing() -> None:
    return None


def _entry(session: _FakeSession) -> WakeEntry:
    return WakeEntry(
        prepare=session.prepare,
        start=session.start,
        recent_user_messages=session.recent_user_messages,
    )


def _texts(turns: Sequence[Any]) -> list[str]:
    return [turn.message[0].text for turn in turns]


@pytest.mark.asyncio
async def test_an_idle_session_takes_the_pending_events_in_one_context_turn() -> None:
    # Arrange
    session = _FakeSession()
    session.user_turn()
    source = _FakeSource("check failed", "review comment")

    # Act
    had_events = await _entry(session).notify(source, "pr-1", "wake")

    # Assert
    assert had_events is True
    assert _texts(session.turns) == ["check failed\n\nreview comment"]
    assert isinstance(session.turns[0], ContextTurnStartParams)
    assert session.turns[0].as_context is True
    assert source.delivered_batches == [["check failed", "review comment"]]
    assert source.log == ["pending", "ready", "started", "delivered"]


@pytest.mark.asyncio
async def test_nothing_pending_starts_nothing() -> None:
    # Arrange
    session = _FakeSession()
    source = _FakeSource()

    # Act
    had_events = await _entry(session).notify(source, "pr-1", "wake")

    # Assert
    assert had_events is False
    assert session.prepared == 0
    assert session.turns == []


@pytest.mark.asyncio
async def test_events_wait_while_user_work_is_waiting() -> None:
    # Arrange
    session = _FakeSession()
    session.user_turn()
    session.user_work_waiting = True
    source = _FakeSource("check failed")
    entry = _entry(session)

    # Act
    await entry.notify(source, "pr-1", "wake")
    delivered_while_busy = list(source.delivered_batches)
    session.user_work_waiting = False
    await entry.notify(source, "pr-1", "wake")

    # Assert
    assert delivered_while_busy == []
    assert _texts(session.turns) == ["check failed"]
    assert source.delivered_batches == [["check failed"]]


@pytest.mark.asyncio
async def test_the_entry_holds_nothing_back_however_many_wake_turns_ran() -> None:
    # Arrange
    session = _FakeSession()
    session.user_turn()
    for turn in range(50):
        session.wake_turn(f"earlier-{turn}")
    source = _FakeSource("check failed")

    # Act
    await _entry(session).notify(source, "pr-1", "wake")

    # Assert
    assert source.delivered_batches == [["check failed"]]


@pytest.mark.asyncio
async def test_wake_turns_count_the_turns_since_the_user_last_wrote() -> None:
    # Arrange
    session = _FakeSession()
    entry = _entry(session)
    session.user_turn()
    session.wake_turn("w1")
    session.wake_turn("w2")

    # Act
    woken = await entry.wake_turns()
    session.user_turn()
    after_the_user = await entry.wake_turns()
    session.wake_turn("w3")
    continued = await entry.wake_turns()

    # Assert
    assert (woken, after_the_user, continued) == (2, 0, 1)


@pytest.mark.asyncio
async def test_no_message_of_the_user_in_reach_counts_no_wake_turns() -> None:
    # Arrange
    session = _FakeSession()
    for index in range(3300):
        session.history.append({"id": f"other-{index}", "type": "message"})
    entry = _entry(session)

    # Act
    first = await entry.wake_turns()
    session.wake_turn("w1")
    continued = await entry.wake_turns()

    # Assert
    assert (first, continued) == (None, None)


@pytest.mark.asyncio
async def test_delivery_is_recorded_only_once_the_turn_started() -> None:
    # Arrange
    session = _FakeSession()
    session.user_turn()
    source = _FakeSource("check failed")
    recorded_before_finish: list[list[str]] = []

    async def finish() -> None:
        recorded_before_finish.extend(source.delivered_batches)

    session.finish = finish

    # Act
    await _entry(session).notify(source, "pr-1", "wake")

    # Assert
    assert recorded_before_finish == []
    assert source.delivered_batches == [["check failed"]]


@pytest.mark.asyncio
async def test_an_abandoned_turn_records_nothing() -> None:
    # Arrange
    session = _FakeSession()
    session.user_turn()
    source = _FakeSource("check failed")

    async def abandoned() -> None:
        raise asyncio.CancelledError

    session.finish = abandoned

    # Act
    with pytest.raises(asyncio.CancelledError):
        await _entry(session).notify(source, "pr-1", "wake")

    # Assert
    assert source.delivered_batches == []


@pytest.mark.asyncio
async def test_a_turn_whose_save_failed_still_counts_as_delivered() -> None:
    # Arrange
    session = _FakeSession()
    session.user_turn()
    source = _FakeSource("check failed")

    async def failed_save() -> None:
        raise RuntimeError("save failed")

    session.finish = failed_save

    # Act
    with pytest.raises(RuntimeError):
        await _entry(session).notify(source, "pr-1", "wake")

    # Assert
    assert source.delivered_batches == [["check failed"]]


@pytest.mark.asyncio
async def test_a_source_not_ready_after_the_wait_starts_no_turn() -> None:
    # Arrange
    session = _FakeSession()
    session.user_turn()
    source = _FakeSource("check failed")
    source.ready_after_wait = False

    # Act
    await _entry(session).notify(source, "pr-1", "wake")

    # Assert
    assert session.prepared == 1
    assert session.turns == []
    assert source.delivered_batches == []


@pytest.mark.asyncio
async def test_an_event_gone_stale_while_waiting_is_not_delivered() -> None:
    # Arrange
    session = _FakeSession()
    session.user_turn()
    session.user_work_waiting = True
    source = _FakeSource("check A failed", "check B failed")
    entry = _entry(session)
    await entry.notify(source, "pr-1", "wake")

    # Act
    source.stale.add("check A failed")
    session.user_work_waiting = False
    await entry.notify(source, "pr-1", "wake")

    # Assert
    assert _texts(session.turns) == ["check B failed"]
    assert source.delivered_batches == [["check B failed"]]


@pytest.mark.asyncio
async def test_a_turn_reads_at_most_twenty_events() -> None:
    # Arrange
    session = _FakeSession()
    session.user_turn()
    source = _FakeSource(*(f"event {index}" for index in range(25)))
    entry = _entry(session)

    # Act
    await entry.notify(source, "pr-1", "wake")
    session.user_turn()
    await entry.notify(source, "pr-1", "wake")

    # Assert
    assert [len(batch) for batch in source.delivered_batches] == [20, 5]


@pytest.mark.asyncio
async def test_a_turn_reads_at_most_forty_thousand_characters() -> None:
    # Arrange
    session = _FakeSession()
    session.user_turn()
    source = _FakeSource("a" * 30_000, "b" * 15_000)

    # Act
    await _entry(session).notify(source, "pr-1", "wake")

    # Assert
    assert source.delivered_batches == [["a" * 30_000]]


def _stopped(turn_id: str) -> EndedTurn:
    return EndedTurn(turn_id=turn_id, turn=None, stopped_by_user=True)


@pytest.mark.asyncio
async def test_a_turn_the_user_stopped_counts_until_they_write() -> None:
    # Arrange
    session = _FakeSession()
    session.user_turn()
    entry = _entry(session)
    entry.turn_ended(_stopped("user-0"))

    # Act
    while_stopped = await entry.stopped_since_user()
    session.user_turn()
    after_writing = await entry.stopped_since_user()

    # Assert
    assert (while_stopped, after_writing) == (True, False)


@pytest.mark.asyncio
async def test_a_stopped_wake_turn_counts_as_stopped() -> None:
    # Arrange
    session = _FakeSession()
    session.user_turn()
    entry = _entry(session)
    await entry.notify(_FakeSource("check failed"), "pr-1", "wake")

    # Act
    entry.turn_ended(_stopped("wake-1"))

    # Assert
    assert await entry.stopped_since_user() is True


@pytest.mark.asyncio
async def test_the_entry_leaves_the_stop_rule_to_its_sources() -> None:
    # Arrange
    session = _FakeSession()
    session.user_turn()
    entry = _entry(session)
    entry.turn_ended(_stopped("user-0"))

    # Act
    await entry.notify(_FakeSource("check failed"), "pr-1", "wake")

    # Assert
    assert _texts(session.turns) == ["check failed"]


@pytest.mark.asyncio
async def test_a_turn_stopped_before_the_user_last_wrote_holds_nothing() -> None:
    # Arrange
    session = _FakeSession()
    session.user_turn()
    entry = _entry(session)
    entry.turn_ended(_stopped("user-0"))
    session.user_turn()

    # Act
    stopped = await entry.stopped_since_user()
    await entry.notify(_FakeSource("check failed"), "pr-1", "wake")

    # Assert
    assert stopped is False
    assert _texts(session.turns) == ["check failed"]


@pytest.mark.asyncio
async def test_an_interrupt_the_user_did_not_ask_for_holds_nothing() -> None:
    # Arrange
    session = _FakeSession()
    session.user_turn()
    entry = _entry(session)
    entry.turn_ended(EndedTurn(turn_id="user-0", turn=None))

    # Act
    await entry.notify(_FakeSource("check failed"), "pr-1", "wake")

    # Assert
    assert _texts(session.turns) == ["check failed"]
