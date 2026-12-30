from __future__ import annotations

import asyncio
from collections.abc import Callable
from dataclasses import dataclass, field

import pytest

from vibe.app_server._prompt_queue import (
    InMemoryQueueDocument,
    PromptQueue,
    QueuedItem,
    QueueSnapshot,
    QueueState,
    StartedTurn,
    TurnStartRefused,
    TurnStartSource,
    _driver,
)
from vibe.app_server._prompt_queue._state import SteerReceipt
from vibe.app_server._session_backend_port import SessionBackendError
from vibe.app_server._session_follower import EndedTurn
from vibe.app_server.models import (
    CompletedEffectState,
    EffectCallDisplay,
    EffectResultDisplay,
    GenericEffectDetail,
    PublicEffectEntry,
    PublicEntryGenerationStatus,
    PublicHistoryEntry,
    PublicTurn,
    PublicTurnQueue,
    PublicTurnStatus,
    RunningEffectState,
    SessionTextContentBlock,
    TurnContextInputEntry,
    TurnInputEntry,
    TurnUserInputEntry,
)
from vibe.app_server.protocol import ProtocolErrorCode


@dataclass
class _Runtime:
    """A runtime that runs one Turn at a time, ended by the test."""

    active: str | None = None
    compacting_now: bool = False
    shell_now: bool = False
    started: list[tuple[str, str]] = field(default_factory=list)
    started_items: list[QueuedItem] = field(default_factory=list)
    steered: list[tuple[str, str, str]] = field(default_factory=list)
    contexts: list[str] = field(default_factory=list)
    taken_entries: set[str] = field(default_factory=set)
    taken_steers: set[tuple[str, str]] = field(default_factory=set)
    refuse_next_start: bool = False
    fail_next_start: Exception | None = None
    started_event: asyncio.Event = field(default_factory=asyncio.Event)

    def active_turn_id(self) -> str | None:
        return self.active

    def compacting(self) -> bool:
        return self.compacting_now

    def running_shell(self) -> bool:
        return self.shell_now

    async def start_queued_turn(self, item: QueuedItem, key: str) -> StartedTurn:
        if self.refuse_next_start:
            self.refuse_next_start = False
            raise TurnStartRefused
        if self.fail_next_start is not None:
            error, self.fail_next_start = self.fail_next_start, None
            raise error
        turn_id = f"turn-{len(self.started) + 1}"
        self.started.append((_text(item), key))
        self.started_items.append(item)
        self.active = turn_id
        entry = item.user_entry
        if entry is not None and entry.entry_id is not None:
            self.taken_entries.add(entry.entry_id)
        self.started_event.set()
        return StartedTurn(turn_id=turn_id)

    async def send_queued_context(self, entries: tuple[TurnInputEntry, ...]) -> None:
        self.contexts.append(
            ",".join(
                block.text
                for entry in entries
                for block in entry.content
                if isinstance(block, SessionTextContentBlock)
            )
        )

    async def steer_queued_turn(
        self, item: QueuedItem, *, expected_turn_id: str, key: str
    ) -> None:
        # Like the harness: a key it holds, reused with another Turn.
        if any(k == key and t != expected_turn_id for _, t, k in self.steered):
            raise SessionBackendError(ProtocolErrorCode.CONFLICT, "key reused")
        self.steered.append((_text(item), expected_turn_id, key))

    async def was_taken(self, entry_id: str, queue_item_id: str) -> bool:
        return entry_id in self.taken_entries

    async def steer_taken(self, entry_id: str, turn_id: str) -> bool:
        return (entry_id, turn_id) in self.taken_steers


@dataclass
class _Host:
    published: list[PublicTurnQueue] = field(default_factory=list)
    settle_error: Exception | None = None
    steers_landed: int = 0
    order: list[str] = field(default_factory=list)
    running_entries: list[PublicHistoryEntry] = field(default_factory=list)

    async def settle_before_queued_turn(self, item: QueuedItem) -> None:
        self.order.append("settle")
        if self.settle_error is not None:
            raise self.settle_error

    async def flush_client_events(self) -> None:
        self.order.append("flush")

    async def running_turn_entries(self) -> list[PublicHistoryEntry]:
        return list(self.running_entries)

    async def publish(self, queue: PublicTurnQueue) -> None:
        self.order.append("publish")
        self.published.append(queue)

    def queued_steer_landed(self) -> None:
        self.steers_landed += 1


class _FailingDocument(InMemoryQueueDocument):
    def __init__(self) -> None:
        super().__init__()
        self.fail = False

    def save(self, snapshot: QueueSnapshot) -> None:
        if self.fail:
            raise OSError("disk full")
        super().save(snapshot)


def _user(text: str, entry_id: str | None = None) -> list[TurnInputEntry]:
    return [
        TurnUserInputEntry(
            entry_id=entry_id, content=[SessionTextContentBlock(text=text)]
        )
    ]


def _text(item: QueuedItem) -> str:
    entry = item.user_entry
    assert entry is not None
    block = entry.content[0]
    assert isinstance(block, SessionTextContentBlock)
    return block.text


def _ids() -> Callable[[], str]:
    counter = iter(range(1, 1000))
    return lambda: f"q{next(counter)}"


def _queue(
    runtime: _Runtime, host: _Host, document: InMemoryQueueDocument | None = None
) -> PromptQueue:
    return PromptQueue(
        "session-1",
        runtime=runtime,
        host=host,
        document=document or InMemoryQueueDocument(),
        state=QueueState(new_id=_ids()),
        clock_ms=lambda: 1,
    )


async def _enqueue(queue: PromptQueue, text: str, key: str | None = None) -> str:
    entries = _user(text)
    item_id, _waits, changed = await queue.enqueue(
        entries, idempotency_key=key, request=entries
    )
    if changed:
        queue.after_change()
    return item_id


async def _settle(queue: PromptQueue) -> None:
    for _ in range(20):
        await asyncio.sleep(0)
    task = queue._drain_task
    if task is not None:
        await task


def _end(queue: PromptQueue, runtime: _Runtime, status: PublicTurnStatus) -> None:
    turn_id = runtime.active
    assert turn_id is not None
    runtime.active = None
    queue.turn_ended(
        EndedTurn(
            turn_id=turn_id,
            turn=PublicTurn(
                id=turn_id, session_id="session-1", status=status, started_at=0
            ),
        )
    )


@pytest.mark.asyncio
async def test_prompts_run_one_per_completed_turn_in_fifo_order() -> None:
    """*Prepare*: A Turn runs.
    *Do*: Queue B then C, and complete each Turn in turn.
    *Assert*: B, then C start, one per completed Turn, never merged.
    """
    # Prepare
    runtime, host = _Runtime(active="turn-a"), _Host()
    queue = _queue(runtime, host)

    # Do
    await _enqueue(queue, "B")
    await _enqueue(queue, "C")
    await _settle(queue)
    started_while_busy = list(runtime.started)
    _end(queue, runtime, PublicTurnStatus.COMPLETED)
    await _settle(queue)
    after_first = [text for text, _key in runtime.started]
    _end(queue, runtime, PublicTurnStatus.COMPLETED)
    await _settle(queue)

    # Assert
    assert started_while_busy == []
    assert after_first == ["B"]
    assert [text for text, _key in runtime.started] == ["B", "C"]
    assert [key for _text, key in runtime.started] == ["queue-q1", "queue-q2"]
    assert queue.state.public.items == []


@pytest.mark.asyncio
async def test_an_idle_session_starts_an_enqueued_prompt_at_once() -> None:
    """*Prepare*: An idle Session.
    *Do*: Queue a prompt.
    *Assert*: It starts, and the client's entry ID names its history entry.
    """
    # Prepare
    runtime, host = _Runtime(), _Host()
    queue = _queue(runtime, host)
    entries = _user("hello", entry_id="client-1")

    # Do
    item_id, waits, _changed = await queue.enqueue(
        entries, idempotency_key="k", request=entries
    )
    queue.after_change()
    await _settle(queue)

    # Assert
    assert waits is False
    assert runtime.started == [("hello", f"queue-{item_id}")]
    assert queue.queue_item_for("turn-1", "client-1") == item_id


@pytest.mark.parametrize(
    "status", [PublicTurnStatus.FAILED, PublicTurnStatus.INTERRUPTED]
)
@pytest.mark.asyncio
async def test_a_failed_or_interrupted_turn_pauses_the_queue(
    status: PublicTurnStatus,
) -> None:
    """*Prepare*: A Turn runs with B queued.
    *Do*: End the Turn with ``status``, then resume.
    *Assert*: Nothing starts until the client resumes; then B starts.
    """
    # Prepare
    runtime, host = _Runtime(active="turn-a"), _Host()
    queue = _queue(runtime, host)
    await _enqueue(queue, "B")

    # Do
    _end(queue, runtime, status)
    await _settle(queue)
    paused = queue.state.paused
    started_before_resume = list(runtime.started)
    await queue.resume()
    queue.after_change()
    await _settle(queue)

    # Assert
    assert paused is True
    assert started_before_resume == []
    assert [text for text, _key in runtime.started] == ["B"]


@pytest.mark.asyncio
async def test_a_turn_end_is_acted_on_once() -> None:
    """*Prepare*: Two prompts queued behind a Turn.
    *Do*: Report the same Turn end twice.
    *Assert*: Only one prompt starts.
    """
    # Prepare
    runtime, host = _Runtime(active="turn-a"), _Host()
    queue = _queue(runtime, host)
    await _enqueue(queue, "B")
    await _enqueue(queue, "C")
    ended = EndedTurn(
        turn_id="turn-a",
        turn=PublicTurn(
            id="turn-a",
            session_id="session-1",
            status=PublicTurnStatus.COMPLETED,
            started_at=0,
        ),
    )

    # Do
    runtime.active = None
    queue.turn_ended(ended)
    await _settle(queue)
    queue.turn_ended(ended)
    await _settle(queue)

    # Assert
    assert [text for text, _key in runtime.started] == ["B"]


@pytest.mark.asyncio
async def test_a_history_reset_starts_nothing() -> None:
    """*Prepare*: A paused queue with an item.
    *Do*: Report a history reset (a rewind).
    *Assert*: Nothing starts and the queue stays paused.
    """
    # Prepare
    runtime, host = _Runtime(active="turn-a"), _Host()
    queue = _queue(runtime, host)
    await _enqueue(queue, "B")
    _end(queue, runtime, PublicTurnStatus.INTERRUPTED)
    await _settle(queue)

    # Do
    queue.history_reset()
    await _settle(queue)

    # Assert
    assert runtime.started == []
    assert queue.state.paused is True


@pytest.mark.asyncio
async def test_the_queue_update_goes_out_after_the_turn_end_and_before_the_start() -> (
    None
):
    """*Prepare*: A Turn runs with B queued.
    *Do*: Complete the Turn.
    *Assert*: The drain waits for clients to see the Turn end, settles the
    configuration, publishes the queue without B, then starts B.
    """
    # Prepare
    runtime, host = _Runtime(active="turn-a"), _Host()
    queue = _queue(runtime, host)
    await _enqueue(queue, "B")
    await _settle(queue)
    host.order.clear()

    # Do
    _end(queue, runtime, PublicTurnStatus.COMPLETED)
    await _settle(queue)

    # Assert
    assert host.order == ["flush", "settle", "publish"]
    assert host.published[-1].items == []
    assert runtime.started == [("B", "queue-q1")]


@pytest.mark.asyncio
async def test_a_refused_settle_pauses_the_queue_and_starts_nothing() -> None:
    """*Prepare*: B queued; the model became locked during the Turn.
    *Do*: Complete the Turn.
    *Assert*: B is not started and the queue is paused, B still first.
    """
    # Prepare
    runtime, host = _Runtime(active="turn-a"), _Host()
    host.settle_error = SessionBackendError(ProtocolErrorCode.FORBIDDEN, "locked")
    queue = _queue(runtime, host)
    await _enqueue(queue, "B")

    # Do
    _end(queue, runtime, PublicTurnStatus.COMPLETED)
    await _settle(queue)

    # Assert
    assert runtime.started == []
    assert queue.state.paused is True
    assert [item.id for item in queue.state.public.items] == ["q1"]


@pytest.fixture(autouse=True)
def _fast_retries(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(_driver, "_RETRY_SECONDS", 0.001)
    monkeypatch.setattr(_driver, "_RETRY_MAX_SECONDS", 0.001)


@pytest.mark.asyncio
async def test_a_start_another_turn_won_puts_the_item_back_unpaused() -> None:
    """*Prepare*: B queued; the runtime refuses the next start (a Turn won,
    or a move held the Session).
    *Do*: Complete the Turn.
    *Assert*: B is back at the front, not paused, and the queue tries again
    on its own with B's next attempt key: no other Turn end may come.
    """
    # Prepare
    runtime, host = _Runtime(active="turn-a"), _Host()
    runtime.refuse_next_start = True
    queue = _queue(runtime, host)
    await _enqueue(queue, "B")

    # Do
    _end(queue, runtime, PublicTurnStatus.COMPLETED)
    await _settle(queue)

    # Assert
    assert queue.state.paused is False
    assert runtime.started == [("B", "queue-q1:2")]


@pytest.mark.asyncio
async def test_a_start_whose_outcome_is_unknown_is_settled_from_the_runtime() -> None:
    """*Prepare*: B queued; the start fails after the runtime took it.
    *Do*: Complete the Turn.
    *Assert*: B is retired, not queued again.
    """
    # Prepare
    runtime, host = _Runtime(active="turn-a"), _Host()
    entries = _user("B", entry_id="client-b")
    queue = _queue(runtime, host)
    await queue.enqueue(entries, idempotency_key=None, request=entries)
    runtime.fail_next_start = RuntimeError("connection lost")
    runtime.taken_entries.add("client-b")

    # Do
    _end(queue, runtime, PublicTurnStatus.COMPLETED)
    await _settle(queue)

    # Assert
    assert queue.state.public.items == []
    assert queue.state.promotion is None


@pytest.mark.asyncio
async def test_a_failed_promotion_whose_check_keeps_failing_recovers_or_pauses() -> (
    None
):
    """*Prepare*: B queued behind a Turn; the start fails unexpectedly, and
    checking whether the runtime took it fails twice then succeeds (or fails
    every time).
    *Do*: Complete the Turn in both cases.
    *Assert*: In the first case the queue retries ``was_taken`` while the
    promotion is still in flight and settles it once the check succeeds. In the
    second case, after exhausting retries, the item is requeued paused so the
    queue is never stuck with a dangling promotion.
    """
    # Case 1: was_taken fails twice, then reports taken=False -> requeued paused.
    runtime, host = _Runtime(active="turn-a"), _Host()
    entries = _user("B", entry_id="client-b")
    queue = _queue(runtime, host)
    await queue.enqueue(entries, idempotency_key=None, request=entries)
    runtime.fail_next_start = RuntimeError("connection dropped")
    checks = 0

    async def flaky_was_taken(entry_id: str, queue_item_id: str) -> bool:
        nonlocal checks
        checks += 1
        if checks <= 2:
            raise RuntimeError("runtime unreachable")
        return False

    runtime.was_taken = flaky_was_taken  # type: ignore[method-assign]

    _end(queue, runtime, PublicTurnStatus.COMPLETED)
    await _settle(queue)

    assert checks == 3
    assert queue.state.promotion is None
    assert queue.state.paused is True
    assert [item.id for item in queue.state.items] == ["q1"]
    assert queue.holds_turn_work is False

    # Case 2: was_taken keeps raising -> after bounded retries, requeued paused.
    runtime2, host2 = _Runtime(active="turn-a"), _Host()
    entries2 = _user("C", entry_id="client-c")
    queue2 = _queue(runtime2, host2)
    await queue2.enqueue(entries2, idempotency_key=None, request=entries2)
    runtime2.fail_next_start = RuntimeError("connection dropped")
    always_checks = 0

    async def broken_was_taken(entry_id: str, queue_item_id: str) -> bool:
        nonlocal always_checks
        always_checks += 1
        raise RuntimeError("runtime unreachable")

    runtime2.was_taken = broken_was_taken  # type: ignore[method-assign]

    _end(queue2, runtime2, PublicTurnStatus.COMPLETED)
    await _settle(queue2)

    assert always_checks >= 2
    assert queue2.state.promotion is None
    assert queue2.state.paused is True
    assert [item.id for item in queue2.state.items] == ["q1"]
    assert queue2.holds_turn_work is False


@pytest.mark.asyncio
async def test_a_turn_that_ends_before_promotion_finishes_still_drains_the_next_item() -> (
    None
):
    """*Prepare*: B and C queued behind a Turn; B's Turn completes after the
    runtime accepts its start, while ``_promote_head`` is still finishing up.
    *Do*: Complete the first Turn; let B's Turn end inside ``start_queued_turn``
    before ``_promote_head`` returns.
    *Assert*: C starts instead of staying stuck in the queue.
    """
    runtime, host = _Runtime(active="turn-a"), _Host()
    queue = _queue(runtime, host)
    await _enqueue(queue, "B")
    await _enqueue(queue, "C")
    base_start = runtime.start_queued_turn

    async def fast_completing_start(item: QueuedItem, key: str) -> StartedTurn:
        started = await base_start(item, key)
        if _text(item) == "B":
            # Simulate B's Turn ending while _promote_head is still awaiting
            # post-start work (metadata persistence / lock + save).
            _end(queue, runtime, PublicTurnStatus.COMPLETED)
        return started

    runtime.start_queued_turn = fast_completing_start  # type: ignore[method-assign]

    _end(queue, runtime, PublicTurnStatus.COMPLETED)
    await _settle(queue)

    assert [text for text, _key in runtime.started] == ["B", "C"]
    assert queue.state.public.items == []


@pytest.mark.asyncio
async def test_a_fast_failing_turn_does_not_drain_the_next_item_before_pause() -> None:
    """*Prepare*: B and C queued behind a Turn; B's Turn ends right after the
    runtime accepts its start (clearing ``active_turn_id``), before the
    follower delivers ``turn_ended(FAILED)``.
    *Do*: Complete the first Turn; clear ``runtime.active`` inside
    ``start_queued_turn`` without firing ``turn_ended`` yet, then deliver
    ``turn_ended(FAILED)``.
    *Assert*: C does not start while the queue waits for ``turn_ended``; once
    the failure arrives, the queue pauses with C still waiting.
    """
    runtime, host = _Runtime(active="turn-a"), _Host()
    queue = _queue(runtime, host)
    await _enqueue(queue, "B")
    await _enqueue(queue, "C")
    base_start = runtime.start_queued_turn
    failed_turn_id: str | None = None

    async def fast_failing_start(item: QueuedItem, key: str) -> StartedTurn:
        nonlocal failed_turn_id
        started = await base_start(item, key)
        if _text(item) == "B":
            # Runtime cleared active_turn_id as soon as the Turn failed,
            # before the follower reports turn_ended(FAILED).
            failed_turn_id = started.turn_id
            runtime.active = None
        return started

    runtime.start_queued_turn = fast_failing_start  # type: ignore[method-assign]

    _end(queue, runtime, PublicTurnStatus.COMPLETED)
    await _settle(queue)

    # C must NOT have started before turn_ended(FAILED) arrives.
    assert [text for text, _key in runtime.started] == ["B"]
    assert [item.id for item in queue.state.public.items] == ["q2"]

    assert failed_turn_id is not None
    queue.turn_ended(
        EndedTurn(
            turn_id=failed_turn_id,
            turn=PublicTurn(
                id=failed_turn_id,
                session_id="session-1",
                status=PublicTurnStatus.FAILED,
                started_at=0,
            ),
        )
    )
    await _settle(queue)

    assert [text for text, _key in runtime.started] == ["B"]
    assert queue.state.paused is True
    assert [item.id for item in queue.state.public.items] == ["q2"]


@pytest.mark.asyncio
async def test_a_concurrent_enqueue_during_fast_failure_does_not_bypass_pause() -> None:
    """*Prepare*: B and C queued behind a Turn; B fails right after the runtime
    accepts it (clearing ``active_turn_id``) before ``turn_ended(FAILED)``
    arrives, and a concurrent ``enqueue`` calls ``schedule_drain`` in that
    window.
    *Do*: Enqueue D while B's promotion is finishing (setting
    ``_drain_requested``), then deliver ``turn_ended(FAILED)`` for B.
    *Assert*: Neither C nor D starts ahead of the pause; once
    ``turn_ended(FAILED)`` arrives, the queue pauses with C and D still queued.
    """
    runtime, host = _Runtime(active="turn-a"), _Host()
    queue = _queue(runtime, host)
    await _enqueue(queue, "B")
    await _enqueue(queue, "C")
    base_start = runtime.start_queued_turn
    failed_turn_id: str | None = None

    async def fast_failing_start_with_enqueue(
        item: QueuedItem, key: str
    ) -> StartedTurn:
        nonlocal failed_turn_id
        started = await base_start(item, key)
        if _text(item) == "B":
            failed_turn_id = started.turn_id
            runtime.active = None
            # Concurrent enqueue calls schedule_drain() while _drain is still
            # inside _promote_head, setting _drain_requested = True.
            await _enqueue(queue, "D")
            queue.schedule_drain()
        return started

    runtime.start_queued_turn = fast_failing_start_with_enqueue  # type: ignore[method-assign]

    _end(queue, runtime, PublicTurnStatus.COMPLETED)
    await _settle(queue)

    assert [text for text, _key in runtime.started] == ["B"]
    assert [item.id for item in queue.state.public.items] == ["q2", "q3"]

    assert failed_turn_id is not None
    queue.turn_ended(
        EndedTurn(
            turn_id=failed_turn_id,
            turn=PublicTurn(
                id=failed_turn_id,
                session_id="session-1",
                status=PublicTurnStatus.FAILED,
                started_at=0,
            ),
        )
    )
    await _settle(queue)

    assert [text for text, _key in runtime.started] == ["B"]
    assert queue.state.paused is True
    assert [item.id for item in queue.state.public.items] == ["q2", "q3"]


@pytest.mark.asyncio
async def test_enqueue_reports_waits_while_prior_promoted_turn_end_is_pending() -> None:
    """*Prepare*: A sole queued item finishes promotion and its Turn clears
    ``active_turn_id`` before ``turn_ended`` arrives.
    *Do*: Enqueue a follow-up prompt in that window.
    *Assert*: ``enqueue`` reports ``waits=True`` because ``_drain`` holds it
    until ``turn_ended`` settles the prior Turn.
    """
    runtime, host = _Runtime(), _Host()
    queue = _queue(runtime, host)
    base_start = runtime.start_queued_turn

    async def fast_clearing_start(item: QueuedItem, key: str) -> StartedTurn:
        started = await base_start(item, key)
        if _text(item) == "A":
            runtime.active = None
        return started

    runtime.start_queued_turn = fast_clearing_start  # type: ignore[method-assign]

    first_entries = _user("A")
    _, waits_first, changed_first = await queue.enqueue(
        first_entries, idempotency_key=None, request=first_entries
    )
    assert changed_first is True
    queue.after_change()
    await _settle(queue)

    assert waits_first is False
    assert queue.state.holds_items is False
    assert runtime.active is None

    second_entries = _user("B")
    _, waits_second, _ = await queue.enqueue(
        second_entries, idempotency_key=None, request=second_entries
    )
    assert waits_second is True


@pytest.mark.asyncio
async def test_other_turn_starts_are_refused_while_prompts_wait() -> None:
    """*Prepare*: A paused queue holding an item.
    *Do*: Check a client start, then the queue's own start.
    *Assert*: The client start is refused with ``turn_queue_pending``.
    """
    # Prepare
    runtime, host = _Runtime(active="turn-a"), _Host()
    queue = _queue(runtime, host)
    await _enqueue(queue, "B")
    _end(queue, runtime, PublicTurnStatus.INTERRUPTED)
    await _settle(queue)

    # Do
    with pytest.raises(SessionBackendError) as refused:
        queue.check_turn_start("client")
    queue.check_turn_start("queue")

    # Assert
    assert refused.value.code is ProtocolErrorCode.CONFLICT
    assert refused.value.data == {"harnessCode": "turn_queue_pending"}


async def _paused_with(queue: PromptQueue, runtime: _Runtime, text: str) -> None:
    runtime.active = "turn-a"
    await _enqueue(queue, text)
    _end(queue, runtime, PublicTurnStatus.INTERRUPTED)
    await _settle(queue)


def _admit(queue: PromptQueue) -> int:
    admission = queue.check_turn_start("client", injected=True)
    assert admission is not None
    return admission


def _start_ahead(queue: PromptQueue, runtime: _Runtime) -> None:
    with queue.starting_ahead(_admit(queue)) as ahead:
        runtime.active = "turn-retry"
        ahead.started("turn-retry")


@pytest.mark.asyncio
async def test_an_injected_client_start_runs_ahead_of_a_paused_queue() -> None:
    """*Prepare*: A paused queue holding B.
    *Do*: Start an injected client Turn (``/retry``), then complete it.
    *Assert*: The Turn is admitted; once it completes, the queue resumes and
    B starts.
    """
    # Prepare
    runtime, host = _Runtime(), _Host()
    queue = _queue(runtime, host)
    await _paused_with(queue, runtime, "B")

    # Do
    _start_ahead(queue, runtime)
    await _settle(queue)
    started_while_running = list(runtime.started)
    _end(queue, runtime, PublicTurnStatus.COMPLETED)
    await _settle(queue)

    # Assert
    assert started_while_running == []
    assert queue.state.paused is False
    assert [text for text, _key in runtime.started] == ["B"]


@pytest.mark.asyncio
async def test_only_an_injected_client_start_runs_ahead_of_a_paused_queue() -> None:
    """*Prepare*: A paused queue, then a running queue, each holding B.
    *Do*: Check injected starts from other sources and from a client on the
    running queue.
    *Assert*: Each is refused with ``turn_queue_pending``.
    """
    # Prepare
    runtime, host = _Runtime(), _Host()
    queue = _queue(runtime, host)
    await _paused_with(queue, runtime, "B")
    running_runtime = _Runtime(active="turn-a")
    running = _queue(running_runtime, _Host())
    await _enqueue(running, "B")

    # Do
    starts: list[tuple[PromptQueue, TurnStartSource]] = [
        (queue, "goal"),
        (queue, "scheduled_loop"),
        (running, "client"),
    ]
    refusals: list[object] = []
    for target, source in starts:
        with pytest.raises(SessionBackendError) as refused:
            target.check_turn_start(source, injected=True)
        refusals.append(refused.value.data)

    # Assert
    assert refusals == [{"harnessCode": "turn_queue_pending"}] * 3


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "status", [PublicTurnStatus.FAILED, PublicTurnStatus.INTERRUPTED]
)
async def test_a_turn_ahead_of_the_queue_that_does_not_complete_keeps_it_paused(
    status: PublicTurnStatus,
) -> None:
    """*Prepare*: An injected Turn runs ahead of a paused queue holding B.
    *Do*: End the Turn with ``status``.
    *Assert*: The queue stays paused and B does not start.
    """
    # Prepare
    runtime, host = _Runtime(), _Host()
    queue = _queue(runtime, host)
    await _paused_with(queue, runtime, "B")
    _start_ahead(queue, runtime)

    # Do
    _end(queue, runtime, status)
    await _settle(queue)

    # Assert
    assert queue.state.paused is True
    assert runtime.started == []


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("status", "starts_b"),
    [(PublicTurnStatus.FAILED, True), (PublicTurnStatus.INTERRUPTED, False)],
)
async def test_a_resume_while_a_turn_runs_ahead_outlives_its_failure_not_an_interrupt(
    status: PublicTurnStatus, starts_b: bool
) -> None:
    """*Prepare*: An injected Turn runs ahead of a paused queue holding B.
    *Do*: Resume the queue, then end the Turn with ``status``.
    *Assert*: A failure leaves the queue resumed and B starts; an interrupt
    pauses it again.
    """
    # Prepare
    runtime, host = _Runtime(), _Host()
    queue = _queue(runtime, host)
    await _paused_with(queue, runtime, "B")
    _start_ahead(queue, runtime)

    # Do
    await queue.resume()
    queue.after_change()
    await _settle(queue)
    started_while_running = list(runtime.started)
    _end(queue, runtime, status)
    await _settle(queue)

    # Assert
    assert started_while_running == []
    assert queue.state.paused is not starts_b
    assert [text for text, _key in runtime.started] == (["B"] if starts_b else [])


@pytest.mark.asyncio
async def test_a_resume_while_a_turn_ahead_is_starting_outlives_its_failure() -> None:
    """*Prepare*: A paused queue holding B, and an injected Turn admitted
    ahead of it whose start has not returned yet.
    *Do*: Resume the queue, let the start return, then fail the Turn.
    *Assert*: The queue stays resumed and B starts.
    """
    # Prepare
    runtime, host = _Runtime(), _Host()
    queue = _queue(runtime, host)
    await _paused_with(queue, runtime, "B")

    # Do
    with queue.starting_ahead(_admit(queue)) as ahead:
        await queue.resume()
        runtime.active = "turn-retry"
        ahead.started("turn-retry")
    _end(queue, runtime, PublicTurnStatus.FAILED)
    await _settle(queue)

    # Assert
    assert queue.state.paused is False
    assert [text for text, _key in runtime.started] == ["B"]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("status", "resumed", "starts_b"),
    [
        (PublicTurnStatus.COMPLETED, False, True),
        (PublicTurnStatus.FAILED, False, False),
        (PublicTurnStatus.FAILED, True, True),
        (PublicTurnStatus.INTERRUPTED, True, False),
    ],
)
async def test_a_turn_ahead_that_ends_before_its_start_returns_settles_the_queue(
    status: PublicTurnStatus, resumed: bool, starts_b: bool
) -> None:
    """*Prepare*: A paused queue holding B, and an injected Turn admitted
    ahead of it, resumed meanwhile or not.
    *Do*: Report the Turn ended with ``status``, then let its start return.
    *Assert*: As when the end comes last: a completed Turn or a resumed failed
    one starts B; otherwise the queue stays paused.
    """
    # Prepare
    runtime, host = _Runtime(), _Host()
    queue = _queue(runtime, host)
    await _paused_with(queue, runtime, "B")

    # Do
    with queue.starting_ahead(_admit(queue)) as ahead:
        if resumed:
            await queue.resume()
        runtime.active = "turn-retry"
        _end(queue, runtime, status)
        await _settle(queue)
        ahead.started("turn-retry")
    await _settle(queue)

    # Assert
    assert queue.state.paused is not starts_b
    assert [text for text, _key in runtime.started] == (["B"] if starts_b else [])


@pytest.mark.asyncio
async def test_a_resume_while_a_start_ahead_runs_starts_nothing_before_its_turn_ends() -> (
    None
):
    """*Prepare*: A paused queue holding B, and an injected start admitted
    ahead of it, still running: the runtime has no active Turn yet.
    *Do*: Resume the queue, let the start return, then interrupt the Turn.
    *Assert*: B never starts and the queue is paused again.
    """
    # Prepare
    runtime, host = _Runtime(), _Host()
    queue = _queue(runtime, host)
    await _paused_with(queue, runtime, "B")

    # Do
    with queue.starting_ahead(_admit(queue)) as ahead:
        await queue.resume()
        queue.after_change()
        await _settle(queue)
        started_while_starting = list(runtime.started)
        runtime.active = "turn-retry"
        ahead.started("turn-retry")
    _end(queue, runtime, PublicTurnStatus.INTERRUPTED)
    await _settle(queue)

    # Assert
    assert started_while_starting == []
    assert runtime.started == []
    assert queue.state.paused is True


@pytest.mark.asyncio
async def test_a_failed_start_ahead_lets_a_queue_resumed_meanwhile_start() -> None:
    """*Prepare*: A paused queue holding B, and an injected start admitted
    ahead of it.
    *Do*: Resume the queue, then fail the start.
    *Assert*: B starts once the start has failed.
    """
    # Prepare
    runtime, host = _Runtime(), _Host()
    queue = _queue(runtime, host)
    await _paused_with(queue, runtime, "B")

    # Do
    with pytest.raises(RuntimeError), queue.starting_ahead(_admit(queue)):
        await queue.resume()
        queue.after_change()
        await _settle(queue)
        raise RuntimeError("refused")
    await _settle(queue)

    # Assert
    assert [text for text, _key in runtime.started] == ["B"]


@pytest.mark.asyncio
@pytest.mark.parametrize("resumed", [False, True])
async def test_an_abandoned_start_ahead_stops_holding_the_queue(resumed: bool) -> None:
    """*Prepare*: A paused queue holding B, and an injected Turn admitted
    ahead of it, resumed meanwhile or not.
    *Do*: Abandon the start's response: the Turn never runs.
    *Assert*: A resumed queue starts B; a paused one stays paused.
    """
    # Prepare
    runtime, host = _Runtime(), _Host()
    queue = _queue(runtime, host)
    await _paused_with(queue, runtime, "B")
    with queue.starting_ahead(_admit(queue)) as ahead:
        ahead.started("turn-retry")
    if resumed:
        await queue.resume()
        queue.after_change()
    await _settle(queue)
    started_before = list(runtime.started)
    then_ran: list[bool] = []
    abandon = ahead.abandoned("turn-retry", lambda: then_ran.append(True))
    assert abandon is not None

    # Do
    abandon()
    await _settle(queue)

    # Assert
    assert started_before == []
    assert then_ran == [True]
    assert [text for text, _key in runtime.started] == (["B"] if resumed else [])


@pytest.mark.asyncio
async def test_a_lost_reply_the_runtime_does_not_drop_keeps_the_turn_ahead() -> None:
    """*Prepare*: An injected Turn runs ahead of a paused queue holding B,
    from a runtime with no hook for a lost reply: the Turn runs anyway.
    *Do*: Resume the queue, then complete the Turn.
    *Assert*: The lost reply wraps nothing; B starts only once the Turn ends.
    """
    # Prepare
    runtime, host = _Runtime(), _Host()
    queue = _queue(runtime, host)
    await _paused_with(queue, runtime, "B")
    with queue.starting_ahead(_admit(queue)) as ahead:
        ahead.started("turn-retry")

    # Do
    lost_reply = ahead.abandoned("turn-retry", None)
    await queue.resume()
    queue.after_change()
    await _settle(queue)
    started_while_running = list(runtime.started)
    runtime.active = "turn-retry"
    _end(queue, runtime, PublicTurnStatus.COMPLETED)
    await _settle(queue)

    # Assert
    assert lost_reply is None
    assert started_while_running == []
    assert [text for text, _key in runtime.started] == ["B"]


@pytest.mark.asyncio
async def test_a_history_reset_releases_a_turn_ahead_whose_end_is_never_reported() -> (
    None
):
    """*Prepare*: An injected Turn ran ahead of a paused queue holding B, and
    ended in an update that reset the history, so its end is never reported.
    *Do*: Report the history reset, then resume the queue.
    *Assert*: B starts.
    """
    # Prepare
    runtime, host = _Runtime(), _Host()
    queue = _queue(runtime, host)
    await _paused_with(queue, runtime, "B")
    _start_ahead(queue, runtime)
    runtime.active = None

    # Do
    queue.history_reset()
    await queue.resume()
    queue.after_change()
    await _settle(queue)

    # Assert
    assert [text for text, _key in runtime.started] == ["B"]


@pytest.mark.asyncio
async def test_a_history_reset_keeps_a_turn_ahead_that_still_runs() -> None:
    """*Prepare*: An injected Turn runs ahead of a paused queue holding B.
    *Do*: Report a history reset while it runs (a stream recovery), then
    complete the Turn.
    *Assert*: The queue resumes and B starts.
    """
    # Prepare
    runtime, host = _Runtime(), _Host()
    queue = _queue(runtime, host)
    await _paused_with(queue, runtime, "B")
    _start_ahead(queue, runtime)

    # Do
    queue.history_reset()
    await _settle(queue)
    _end(queue, runtime, PublicTurnStatus.COMPLETED)
    await _settle(queue)

    # Assert
    assert queue.state.paused is False
    assert [text for text, _key in runtime.started] == ["B"]


@pytest.mark.asyncio
async def test_a_prompt_queued_during_a_compaction_waits_for_its_end() -> None:
    """*Prepare*: A manual compaction runs, nothing queued.
    *Do*: Queue a prompt, then end the compaction, which wakes the queue.
    *Assert*: It is accepted as waiting and starts only once the compaction ends.
    """
    # Prepare
    runtime, host = _Runtime(compacting_now=True), _Host()
    queue = _queue(runtime, host)
    entries = _user("B")

    # Do
    _item_id, waits, changed = await queue.enqueue(
        entries, idempotency_key=None, request=entries
    )
    queue.after_change()
    await _settle(queue)
    started_during = list(runtime.started)
    runtime.compacting_now = False
    queue.schedule_drain()
    await _settle(queue)

    # Assert
    assert waits and changed
    assert started_during == []
    assert runtime.started == [("B", "queue-q1")]


@pytest.mark.asyncio
async def test_a_prompt_queued_during_a_manual_shell_command_waits_for_its_end() -> (
    None
):
    """*Prepare*: A manual `!` command runs, nothing queued.
    *Do*: Queue a prompt, then end the command, which wakes the queue.
    *Assert*: It is accepted as waiting and starts only once the command ends.
    """
    # Prepare
    runtime, host = _Runtime(shell_now=True), _Host()
    queue = _queue(runtime, host)
    entries = _user("B")

    # Do
    _item_id, waits, changed = await queue.enqueue(
        entries, idempotency_key=None, request=entries
    )
    queue.after_change()
    await _settle(queue)
    started_during = list(runtime.started)
    runtime.shell_now = False
    queue.schedule_drain()
    await _settle(queue)

    # Assert
    assert waits and changed
    assert started_during == []
    assert runtime.started == [("B", "queue-q1")]


@pytest.mark.asyncio
async def test_a_manual_shell_command_started_while_a_prompt_settles_holds_it() -> None:
    """*Prepare*: B queued behind a Turn; a `!` command starts while B settles.
    *Do*: Complete the Turn, then end the command, which wakes the queue.
    *Assert*: B waits for the command, and starts once it ends.
    """
    # Prepare
    runtime, host = _Runtime(active="turn-a"), _Host()
    queue = _queue(runtime, host)
    await _enqueue(queue, "B")
    settle = host.settle_before_queued_turn

    async def shell_starts(item: QueuedItem) -> None:
        runtime.shell_now = True
        host.settle_before_queued_turn = settle  # type: ignore[method-assign]

    host.settle_before_queued_turn = shell_starts  # type: ignore[method-assign]

    # Do
    _end(queue, runtime, PublicTurnStatus.COMPLETED)
    await _settle(queue)
    started_during = list(runtime.started)
    runtime.shell_now = False
    queue.schedule_drain()
    await _settle(queue)

    # Assert
    assert started_during == []
    assert queue.state.paused is False
    assert [text for text, _key in runtime.started] == ["B"]


@pytest.mark.asyncio
async def test_an_interrupted_manual_shell_command_pauses_the_prompts_behind_it() -> (
    None
):
    """*Prepare*: B queued while a manual `!` command runs.
    *Do*: The user interrupts the command, then resumes the queue.
    *Assert*: B waits, paused, until the resume starts it.
    """
    # Prepare
    runtime, host = _Runtime(shell_now=True), _Host()
    queue = _queue(runtime, host)
    await _enqueue(queue, "B")
    await _settle(queue)

    # Do
    runtime.shell_now = False
    queue.pause_for_user()
    queue.schedule_drain()
    await _settle(queue)
    started_while_paused = list(runtime.started)
    paused = queue.state.paused
    await queue.resume()
    queue.drain_after_change()
    await _settle(queue)

    # Assert
    assert paused
    assert any(published.paused for published in host.published)
    assert started_while_paused == []
    assert runtime.started == [("B", "queue-q1")]


@pytest.mark.asyncio
async def test_prompts_queued_during_a_compaction_can_be_edited_and_removed() -> None:
    """*Prepare*: A manual compaction runs; B and C queued meanwhile.
    *Do*: Edit B, remove C, then end the compaction.
    *Assert*: Both changes land during the compaction; only the edited B starts.
    """
    # Prepare
    runtime, host = _Runtime(compacting_now=True), _Host()
    queue = _queue(runtime, host)
    b = await _enqueue(queue, "B")
    c = await _enqueue(queue, "C")

    # Do
    await queue.start_edit(b, "edit-1")
    edited = _user("B edited")
    await queue.save_edit(b, "edit-1", edited, idempotency_key="s1", request=edited)
    removed = await queue.remove(c)
    queue.after_change()
    await _settle(queue)
    runtime.compacting_now = False
    queue.schedule_drain()
    await _settle(queue)

    # Assert
    assert removed
    assert [text for text, _key in runtime.started] == ["B edited"]


@pytest.mark.asyncio
async def test_a_prompt_waiting_out_a_compaction_starts_once_it_ends() -> None:
    """*Prepare*: B queued behind a Turn; a compaction starts as it ends.
    *Do*: Complete the Turn, then end the compaction, which wakes the queue.
    *Assert*: B starts after the compaction, with no other Turn end.
    """
    # Prepare
    runtime, host = _Runtime(active="turn-a"), _Host()
    queue = _queue(runtime, host)
    await _enqueue(queue, "B")
    runtime.compacting_now = True

    # Do
    _end(queue, runtime, PublicTurnStatus.COMPLETED)
    await _settle(queue)
    started_during = list(runtime.started)
    runtime.compacting_now = False
    queue.schedule_drain()
    await _settle(queue)

    # Assert
    assert started_during == []
    assert runtime.started == [("B", "queue-q1")]


@pytest.mark.asyncio
async def test_a_start_refused_again_and_again_pauses_the_queue() -> None:
    """*Prepare*: B queued; every start is refused.
    *Do*: Complete the Turn.
    *Assert*: The queue stops trying and pauses, B still at the front.
    """
    # Prepare
    runtime, host = _Runtime(active="turn-a"), _Host()
    queue = _queue(runtime, host)
    await _enqueue(queue, "B")

    async def refuse(item: QueuedItem, key: str) -> StartedTurn:
        raise TurnStartRefused

    runtime.start_queued_turn = refuse  # type: ignore[method-assign]

    # Do
    _end(queue, runtime, PublicTurnStatus.COMPLETED)
    await _settle(queue)

    # Assert
    assert queue.state.paused is True
    assert [item.id for item in queue.state.items] == ["q1"]


@pytest.mark.asyncio
async def test_the_queue_holds_at_most_its_limit() -> None:
    """*Prepare*: A queue limited to two items, behind a running Turn.
    *Do*: Queue three prompts.
    *Assert*: The third is refused with the limit in its data.
    """
    # Prepare
    runtime, host = _Runtime(active="turn-a"), _Host()
    queue = PromptQueue(
        "session-1",
        runtime=runtime,
        host=host,
        document=InMemoryQueueDocument(),
        state=QueueState(max_items=2, new_id=_ids()),
    )
    await _enqueue(queue, "A")
    await _enqueue(queue, "B")

    # Do
    with pytest.raises(SessionBackendError) as refused:
        await _enqueue(queue, "C")

    # Assert
    assert refused.value.data == {"maxItems": 2}


@pytest.mark.asyncio
async def test_a_retried_enqueue_returns_the_same_item_and_a_changed_one_conflicts() -> (
    None
):
    """*Prepare*: A prompt queued with an idempotency key.
    *Do*: Send it again, then send other content under the same key.
    *Assert*: The retry gets the same ID; the change conflicts.
    """
    # Prepare
    runtime, host = _Runtime(active="turn-a"), _Host()
    queue = _queue(runtime, host)
    first = await _enqueue(queue, "B", key="k1")

    # Do
    retried = await _enqueue(queue, "B", key="k1")
    with pytest.raises(SessionBackendError) as conflict:
        await _enqueue(queue, "other", key="k1")

    # Assert
    assert retried == first
    assert [item.id for item in queue.state.public.items] == [first]
    assert conflict.value.data == {"idempotencyKey": "k1"}


@pytest.mark.asyncio
async def test_a_failed_write_rejects_the_change_and_keeps_the_queue() -> None:
    """*Prepare*: A queue whose document cannot be written.
    *Do*: Queue a prompt.
    *Assert*: The request fails with ``turn_queue_storage_failed`` and the
    queue is unchanged.
    """
    # Prepare
    runtime, host = _Runtime(active="turn-a"), _Host()
    document = _FailingDocument()
    document.fail = True
    queue = _queue(runtime, host, document)

    # Do
    with pytest.raises(SessionBackendError) as failed:
        await _enqueue(queue, "B")

    # Assert
    assert failed.value.code is ProtocolErrorCode.INTERNAL_ERROR
    assert isinstance(failed.value.data, dict)
    assert failed.value.data["harnessCode"] == "turn_queue_storage_failed"
    assert failed.value.expected is True
    assert queue.state.public.items == []


@pytest.mark.asyncio
async def test_an_edited_head_is_not_started_until_its_edit_ends() -> None:
    """*Prepare*: B and C queued; the client edits B.
    *Do*: Complete the Turn, then save the edit.
    *Assert*: Nothing starts while B is edited; the saved B starts after.
    """
    # Prepare
    runtime, host = _Runtime(active="turn-a"), _Host()
    queue = _queue(runtime, host)
    b = await _enqueue(queue, "B")
    await _enqueue(queue, "C")
    await queue.start_edit(b, "edit-1")

    # Do
    _end(queue, runtime, PublicTurnStatus.COMPLETED)
    await _settle(queue)
    started_while_editing = list(runtime.started)
    edited = _user("B edited")
    await queue.save_edit(b, "edit-1", edited, idempotency_key="s1", request=edited)
    queue.after_change()
    await _settle(queue)

    # Assert
    assert started_while_editing == []
    assert [text for text, _key in runtime.started] == ["B edited"]


@pytest.mark.asyncio
async def test_an_abandoned_edit_pauses_the_queue() -> None:
    """*Prepare*: B queued and edited.
    *Do*: Its client goes away (abandon).
    *Assert*: The edit ends and the queue pauses.
    """
    # Prepare
    runtime, host = _Runtime(active="turn-a"), _Host()
    queue = _queue(runtime, host)
    b = await _enqueue(queue, "B")
    await queue.start_edit(b, "edit-1")

    # Do
    await queue.abandon_active_edit()

    # Assert
    assert queue.state.public.editing is None
    assert queue.state.paused is True


@pytest.mark.asyncio
async def test_a_queued_steer_joins_the_running_turn_once() -> None:
    """*Prepare*: B queued behind a running Turn.
    *Do*: Steer B into the Turn, then retry the same steer.
    *Assert*: B is steered once, leaves the queue, and the retry gets the
    same answer.
    """
    # Prepare
    runtime, host = _Runtime(active="turn-a"), _Host()
    queue = _queue(runtime, host)
    b = await _enqueue(queue, "B")

    # Do
    turn = await queue.steer(b, "turn-a")
    retried = await queue.steer(b, "turn-a")

    # Assert
    assert turn == retried == "turn-a"
    assert runtime.steered == [("B", "turn-a", f"queue-steer:{b}")]
    assert queue.state.public.items == []
    assert host.steers_landed == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("check", ["taken", "not taken", "unknown", "refused"])
async def test_a_failed_steer_is_settled_from_the_runtime(check: str) -> None:
    """*Prepare*: B queued behind a running Turn; the steer fails once: its
    reply is lost after the runtime took it or before, or the runtime refused.
    *Do*: Steer B, then retry the steer.
    *Assert*: B is never steered twice under different keys unless refused: a
    taken steer retires B; one not taken, or that cannot be checked, is
    retried with the same key, so the runtime drops a duplicate; a refused one
    is retried with B's next attempt, without asking the runtime.
    """
    # Prepare
    runtime, host = _Runtime(active="turn-a"), _Host()
    queue = _queue(runtime, host)
    entries = _user("B", entry_id="client-b")
    b, _waits, _changed = await queue.enqueue(
        entries, idempotency_key=None, request=entries
    )
    steer, steer_taken = runtime.steer_queued_turn, runtime.steer_taken
    lost, checks = True, 0

    async def lossy_steer(item: QueuedItem, *, expected_turn_id: str, key: str) -> None:
        nonlocal lost
        if lost and check == "refused":
            lost = False
            raise SessionBackendError(ProtocolErrorCode.STALE_TURN, "stale")
        await steer(item, expected_turn_id=expected_turn_id, key=key)
        if lost:
            lost = False
            if check == "taken":
                runtime.taken_steers.add(("client-b", "turn-a"))
            raise RuntimeError("connection lost")

    async def counted_steer_taken(entry_id: str, turn_id: str) -> bool:
        nonlocal checks
        checks += 1
        if check == "unknown":
            raise RuntimeError("runtime unreachable")
        return await steer_taken(entry_id, turn_id)

    runtime.steer_queued_turn = lossy_steer  # type: ignore[method-assign]
    runtime.steer_taken = counted_steer_taken  # type: ignore[method-assign]

    # Do
    if check == "taken":
        assert await queue.steer(b, "turn-a") == "turn-a"
    else:
        with pytest.raises((RuntimeError, SessionBackendError)):
            await queue.steer(b, "turn-a")
    retried = await queue.steer(b, "turn-a")

    # Assert
    keys = [key for _text, _turn, key in runtime.steered]
    expected = {
        "taken": [f"queue-steer:{b}"],
        "not taken": [f"queue-steer:{b}", f"queue-steer:{b}"],
        "unknown": [f"queue-steer:{b}", f"queue-steer:{b}"],
        "refused": [f"queue-steer:{b}:2"],
    }[check]
    assert keys == expected
    assert checks == (0 if check == "refused" else 1)
    assert retried == "turn-a"
    assert not queue.state.paused
    assert queue.state.items == ()
    assert queue.state.steer is None


@pytest.mark.asyncio
@pytest.mark.parametrize("check", ["taken", "not taken", "unknown"])
async def test_an_unsettled_steer_is_checked_again_before_its_promotion(
    check: str,
) -> None:
    """*Prepare*: B queued behind a running Turn; its steer reply is lost and
    the check of its outcome fails.
    *Do*: End the Turn, so the queue drains, the check now answering.
    *Assert*: B is not promoted if the runtime took it, is promoted if not,
    and the queue pauses if the check fails again.
    """
    # Prepare
    runtime, host = _Runtime(active="turn-a"), _Host()
    queue = _queue(runtime, host)
    entries = _user("B", entry_id="client-b")
    b, _waits, _changed = await queue.enqueue(
        entries, idempotency_key=None, request=entries
    )
    steer, steer_taken = runtime.steer_queued_turn, runtime.steer_taken
    reachable = False

    async def lossy_steer(item: QueuedItem, *, expected_turn_id: str, key: str) -> None:
        await steer(item, expected_turn_id=expected_turn_id, key=key)
        if check == "taken":
            runtime.taken_steers.add(("client-b", "turn-a"))
        raise RuntimeError("connection lost")

    async def flaky_steer_taken(entry_id: str, turn_id: str) -> bool:
        if not reachable:
            raise RuntimeError("runtime unreachable")
        return await steer_taken(entry_id, turn_id)

    runtime.steer_queued_turn = lossy_steer  # type: ignore[method-assign]
    runtime.steer_taken = flaky_steer_taken  # type: ignore[method-assign]
    with pytest.raises(RuntimeError, match="connection lost"):
        await queue.steer(b, "turn-a")

    # Do
    reachable = check != "unknown"
    _end(queue, runtime, PublicTurnStatus.COMPLETED)
    await _settle(queue)

    # Assert
    promoted = [key for _text, key in runtime.started]
    assert promoted == ([f"queue-{b}"] if check == "not taken" else [])
    assert [item.id for item in queue.state.items] == (
        [b] if check == "unknown" else []
    )
    assert queue.state.paused is (check == "unknown")


@pytest.mark.asyncio
async def test_a_drain_waiting_on_a_failing_steer_checks_it_before_promoting() -> None:
    """*Prepare*: B queued behind a running Turn; B's steer, applied but with
    its reply lost, is being checked, and the history does not show it yet.
    *Do*: End the Turn while the check runs, so the drain waits for the lock,
    then let the check answer "not taken"; history then shows B.
    *Assert*: The drain checks B again instead of promoting it: B is retired.
    """
    # Prepare
    runtime, host = _Runtime(active="turn-a"), _Host()
    queue = _queue(runtime, host)
    entries = _user("B", entry_id="client-b")
    b, _waits, _changed = await queue.enqueue(
        entries, idempotency_key=None, request=entries
    )
    steer, steer_taken = runtime.steer_queued_turn, runtime.steer_taken
    checking, answer = asyncio.Event(), asyncio.Event()
    checks = 0

    async def lossy_steer(item: QueuedItem, *, expected_turn_id: str, key: str) -> None:
        await steer(item, expected_turn_id=expected_turn_id, key=key)
        raise RuntimeError("connection lost")

    async def late_steer_taken(entry_id: str, turn_id: str) -> bool:
        nonlocal checks
        checks += 1
        if checks == 1:
            checking.set()
            await answer.wait()
            return False
        runtime.taken_steers.add(("client-b", "turn-a"))
        return await steer_taken(entry_id, turn_id)

    runtime.steer_queued_turn = lossy_steer  # type: ignore[method-assign]
    runtime.steer_taken = late_steer_taken  # type: ignore[method-assign]
    steering = asyncio.create_task(queue.steer(b, "turn-a"))
    await checking.wait()

    # Do
    _end(queue, runtime, PublicTurnStatus.COMPLETED)
    for _ in range(20):
        await asyncio.sleep(0)
    answer.set()
    with pytest.raises(RuntimeError, match="connection lost"):
        await steering
    await _settle(queue)

    # Assert
    assert runtime.started == []
    assert queue.state.items == ()
    assert checks == 2


@pytest.mark.asyncio
async def test_a_hanging_check_of_a_lost_steer_does_not_hold_the_queue(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """*Prepare*: B queued behind a running Turn; its steer reply is lost and
    the check of its outcome never answers.
    *Do*: Steer B.
    *Assert*: The steer fails after the check's timeout and B stays queued,
    released.
    """
    # Prepare
    from vibe.app_server._prompt_queue import _driver

    monkeypatch.setattr(_driver, "_STEER_CHECK_SECONDS", 0.01)
    runtime, host = _Runtime(active="turn-a"), _Host()
    queue = _queue(runtime, host)
    entries = _user("B", entry_id="client-b")
    b, _waits, _changed = await queue.enqueue(
        entries, idempotency_key=None, request=entries
    )

    async def lost_steer(item: QueuedItem, *, expected_turn_id: str, key: str) -> None:
        raise RuntimeError("connection lost")

    async def hanging_steer_taken(entry_id: str, turn_id: str) -> bool:
        await asyncio.Event().wait()
        return False

    runtime.steer_queued_turn = lost_steer  # type: ignore[method-assign]
    runtime.steer_taken = hanging_steer_taken  # type: ignore[method-assign]

    # Do
    with pytest.raises(RuntimeError, match="connection lost"):
        await asyncio.wait_for(queue.steer(b, "turn-a"), 5)

    # Assert
    assert [item.id for item in queue.state.items] == [b]
    assert queue.state.steer is None


@pytest.mark.asyncio
@pytest.mark.parametrize("fails", [False, True])
async def test_a_steer_cancelled_while_its_outcome_is_checked_is_released(
    fails: bool,
) -> None:
    """*Prepare*: B and C queued behind a running Turn; B's steer reply is
    lost and the check of its outcome hangs.
    *Do*: Cancel the steer of B during the check, let the check answer
    "not taken" or fail, then steer C.
    *Assert*: The caller sees its cancellation, B is released, still queued
    and marked, and C steers.
    """
    # Prepare
    runtime, host = _Runtime(active="turn-a"), _Host()
    queue = _queue(runtime, host)
    entries_b, entries_c = _user("B", entry_id="client-b"), _user("C")
    b, _waits, _changed = await queue.enqueue(
        entries_b, idempotency_key=None, request=entries_b
    )
    c, _waits, _changed = await queue.enqueue(
        entries_c, idempotency_key=None, request=entries_c
    )
    steer = runtime.steer_queued_turn
    checking, answer = asyncio.Event(), asyncio.Event()

    async def lossy_steer(item: QueuedItem, *, expected_turn_id: str, key: str) -> None:
        if item.id == b:
            raise RuntimeError("connection lost")
        await steer(item, expected_turn_id=expected_turn_id, key=key)

    async def slow_steer_taken(entry_id: str, turn_id: str) -> bool:
        checking.set()
        await answer.wait()
        if fails:
            raise RuntimeError("runtime unreachable")
        return False

    runtime.steer_queued_turn = lossy_steer  # type: ignore[method-assign]
    runtime.steer_taken = slow_steer_taken  # type: ignore[method-assign]
    steering = asyncio.create_task(queue.steer(b, "turn-a"))
    await checking.wait()

    # Do
    steering.cancel()
    await asyncio.sleep(0)
    answer.set()
    with pytest.raises(asyncio.CancelledError):
        await steering
    assert await queue.steer(c, "turn-a") == "turn-a"

    # Assert
    assert [item.id for item in queue.state.items] == [b]
    assert queue.state.steer is None
    assert queue.state.unsettled_steer(b) is not None


async def _lose_steer(
    queue: PromptQueue,
    runtime: _Runtime,
    queue_item_id: str,
    *,
    taken: bool,
    turn_id: str = "turn-a",
) -> None:
    """Steer ``queue_item_id``; its reply is lost and the check fails."""
    steer, steer_taken = runtime.steer_queued_turn, runtime.steer_taken

    async def lossy_steer(item: QueuedItem, *, expected_turn_id: str, key: str) -> None:
        await steer(item, expected_turn_id=expected_turn_id, key=key)
        entry = item.user_entry
        if taken and entry is not None and entry.entry_id is not None:
            runtime.taken_steers.add((entry.entry_id, expected_turn_id))
        raise RuntimeError("connection lost")

    async def unreachable(entry_id: str, turn_id: str) -> bool:
        raise RuntimeError("runtime unreachable")

    runtime.steer_queued_turn = lossy_steer  # type: ignore[method-assign]
    runtime.steer_taken = unreachable  # type: ignore[method-assign]
    try:
        with pytest.raises(RuntimeError, match="connection lost"):
            await queue.steer(queue_item_id, turn_id)
    finally:
        runtime.steer_queued_turn = steer  # type: ignore[method-assign]
        runtime.steer_taken = steer_taken  # type: ignore[method-assign]


@pytest.mark.asyncio
async def test_a_refused_steer_of_a_marked_item_in_its_turn_keeps_its_key() -> None:
    """*Prepare*: B queued behind Turn A; B's steer reply is lost after the
    runtime took it, and the check fails.
    *Do*: Steer B into Turn A again, refused as stale.
    *Assert*: B keeps its key and its mark: Turn A's history may still lag.
    """
    # Prepare
    runtime, host = _Runtime(active="turn-a"), _Host()
    queue = _queue(runtime, host)
    entries = _user("B", entry_id="client-b")
    b, _waits, _changed = await queue.enqueue(
        entries, idempotency_key=None, request=entries
    )
    await _lose_steer(queue, runtime, b, taken=True)
    steer = runtime.steer_queued_turn

    async def stale_steer(item: QueuedItem, *, expected_turn_id: str, key: str) -> None:
        raise SessionBackendError(ProtocolErrorCode.STALE_TURN, "stale")

    # Do
    runtime.steer_queued_turn = stale_steer  # type: ignore[method-assign]
    with pytest.raises(SessionBackendError, match="stale"):
        await queue.steer(b, "turn-a")
    runtime.steer_queued_turn = steer  # type: ignore[method-assign]

    # Assert
    assert [item.attempt for item in queue.state.items] == [1]
    assert queue.state.unsettled_steer(b) is not None
    assert queue.state.steer is None


@pytest.mark.asyncio
@pytest.mark.parametrize("outcome", ["taken", "not taken", "unknown"])
async def test_a_marked_item_refused_in_a_later_turn_checks_its_earlier_turns(
    outcome: str,
) -> None:
    """*Prepare*: B queued; its steer into Turn A lost its reply (taken or
    not by the runtime) and the check failed; Turn B now runs.
    *Do*: Steer B into Turn B: the runtime refuses its reused key. Then
    steer it again.
    *Assert*: Taken: B is retired and the error says so. Not taken: B gets a
    new key and the retry steers it. Unknown: B keeps its key and mark.
    """
    # Prepare
    runtime, host = _Runtime(active="turn-a"), _Host()
    queue = _queue(runtime, host)
    entries = _user("B", entry_id="client-b")
    b, _waits, _changed = await queue.enqueue(
        entries, idempotency_key=None, request=entries
    )
    await _lose_steer(queue, runtime, b, taken=outcome == "taken")
    runtime.active = "turn-b"
    if outcome == "unknown":

        async def unreachable(entry_id: str, turn_id: str) -> bool:
            raise RuntimeError("runtime unreachable")

        runtime.steer_taken = unreachable  # type: ignore[method-assign]

    # Do
    with pytest.raises(SessionBackendError) as refused:
        await queue.steer(b, "turn-b")
    retried = None
    if outcome == "not taken":
        retried = await queue.steer(b, "turn-b")

    # Assert
    key = f"queue-steer:{b}"
    if outcome == "taken":
        assert "already steered into turn turn-a" in str(refused.value)
        assert queue.state.items == ()
        assert runtime.steered == [("B", "turn-a", key)]
    elif outcome == "not taken":
        assert retried == "turn-b"
        assert queue.state.items == ()
        assert queue.state.unsettled_steer(b) is None
        assert [k for _text, _turn, k in runtime.steered] == [key, f"{key}:2"]
    else:
        assert refused.value.code == ProtocolErrorCode.CONFLICT
        assert [item.attempt for item in queue.state.items] == [1]
        assert queue.state.unsettled_steer(b) is not None


@pytest.mark.asyncio
async def test_a_lost_steer_is_confirmed_live_only_in_the_requested_turn() -> None:
    """*Prepare*: B queued; its steer into Turn A lost its reply after the
    runtime took it, and the check failed; Turn B now runs.
    *Do*: Steer B into Turn B, the reply lost again before the runtime took
    it, then end Turn B.
    *Assert*: The steer into Turn B fails rather than answering Turn A; B
    stays queued until the promotion check retires it.
    """
    # Prepare
    runtime, host = _Runtime(active="turn-a"), _Host()
    queue = _queue(runtime, host)
    entries = _user("B", entry_id="client-b")
    b, _waits, _changed = await queue.enqueue(
        entries, idempotency_key=None, request=entries
    )
    await _lose_steer(queue, runtime, b, taken=True)
    runtime.active = "turn-b"
    steer = runtime.steer_queued_turn

    async def lost_steer(item: QueuedItem, *, expected_turn_id: str, key: str) -> None:
        raise RuntimeError("connection lost")

    # Do
    runtime.steer_queued_turn = lost_steer  # type: ignore[method-assign]
    with pytest.raises(RuntimeError, match="connection lost"):
        await queue.steer(b, "turn-b")
    runtime.steer_queued_turn = steer  # type: ignore[method-assign]
    assert [item.id for item in queue.state.items] == [b]
    _end(queue, runtime, PublicTurnStatus.COMPLETED)
    await _settle(queue)

    # Assert
    assert runtime.started == []
    assert queue.state.items == ()
    assert queue.state.steer_receipt(b) == SteerReceipt(
        queue_item_id=b, turn_id="turn-a"
    )


@pytest.mark.asyncio
async def test_a_lost_steer_is_checked_in_its_own_turn() -> None:
    """*Prepare*: B queued behind Turn A; history already holds B's user entry
    from elsewhere, and B's steer reply is lost before the runtime took it.
    *Do*: End Turn A.
    *Assert*: B is promoted: only a steer of B into Turn A retires it.
    """
    # Prepare
    runtime, host = _Runtime(active="turn-a", taken_entries={"client-b"}), _Host()
    queue = _queue(runtime, host)
    entries = _user("B", entry_id="client-b")
    b, _waits, _changed = await queue.enqueue(
        entries, idempotency_key=None, request=entries
    )
    await _lose_steer(queue, runtime, b, taken=False)

    # Do
    _end(queue, runtime, PublicTurnStatus.COMPLETED)
    await _settle(queue)

    # Assert
    assert [key for _text, key in runtime.started] == [f"queue-{b}"]


@pytest.mark.asyncio
@pytest.mark.parametrize("taken", [True, False])
async def test_a_queue_paused_on_an_unknown_steer_checks_it_on_resume(
    taken: bool,
) -> None:
    """*Prepare*: B queued behind Turn A; B's steer reply is lost, and the
    checks fail until the queue pauses after Turn A.
    *Do*: Resume the queue, the check now answering.
    *Assert*: B is retired if the runtime took it, promoted if not.
    """
    # Prepare
    runtime, host = _Runtime(active="turn-a"), _Host()
    queue = _queue(runtime, host)
    entries = _user("B", entry_id="client-b")
    b, _waits, _changed = await queue.enqueue(
        entries, idempotency_key=None, request=entries
    )
    await _lose_steer(queue, runtime, b, taken=taken)
    steer_taken = runtime.steer_taken

    async def unreachable(entry_id: str, turn_id: str) -> bool:
        raise RuntimeError("runtime unreachable")

    runtime.steer_taken = unreachable  # type: ignore[method-assign]
    _end(queue, runtime, PublicTurnStatus.COMPLETED)
    await _settle(queue)
    assert queue.state.paused
    runtime.steer_taken = steer_taken  # type: ignore[method-assign]

    # Do
    await queue.resume()
    queue.after_change()
    await _settle(queue)

    # Assert
    assert [key for _text, key in runtime.started] == ([] if taken else [f"queue-{b}"])
    assert queue.state.items == ()
    assert queue.state.unsettled_steer(b) is None


@pytest.mark.asyncio
async def test_a_steer_lost_twice_keeps_its_key() -> None:
    """*Prepare*: B queued behind Turn A.
    *Do*: Steer B twice, each reply lost before the runtime took it, then a
    third time.
    *Assert*: Every steer of B uses the same key, so the runtime applies it
    at most once.
    """
    # Prepare
    runtime, host = _Runtime(active="turn-a"), _Host()
    queue = _queue(runtime, host)
    entries = _user("B", entry_id="client-b")
    b, _waits, _changed = await queue.enqueue(
        entries, idempotency_key=None, request=entries
    )

    # Do
    await _lose_steer(queue, runtime, b, taken=False)
    await _lose_steer(queue, runtime, b, taken=False)
    unsettled = queue.state.unsettled_steer(b)
    assert await queue.steer(b, "turn-a") == "turn-a"

    # Assert
    assert [key for _text, _turn, key in runtime.steered] == [f"queue-steer:{b}"] * 3
    assert unsettled is not None
    assert unsettled.steers == (("turn-a", "client-b"),)
    assert queue.state.unsettled_steer(b) is None


@pytest.mark.asyncio
@pytest.mark.parametrize("taken", [True, False])
async def test_an_edit_before_a_lost_steer_settles_keeps_the_steered_entry(
    taken: bool,
) -> None:
    """*Prepare*: B queued behind Turn A; B's steer reply is lost and its
    check fails.
    *Do*: Replace B with B2 under a new entry ID, then end Turn A.
    *Assert*: The check asks for the entry steered as B: if the runtime took
    it, B2 is retired, as the prompt already ran; if not, B2 is promoted.
    """
    # Prepare
    runtime, host = _Runtime(active="turn-a"), _Host()
    queue = _queue(runtime, host)
    entries = _user("B", entry_id="client-b")
    b, _waits, _changed = await queue.enqueue(
        entries, idempotency_key=None, request=entries
    )
    await _lose_steer(queue, runtime, b, taken=taken)

    # Do
    edited = _user("B2", entry_id="client-b2")
    await queue.replace(b, edited, idempotency_key=None, request=edited)
    _end(queue, runtime, PublicTurnStatus.COMPLETED)
    await _settle(queue)

    # Assert
    started = [(text, key) for text, key in runtime.started]
    assert started == ([] if taken else [("B2", f"queue-{b}")])
    assert queue.state.items == ()


@pytest.mark.asyncio
async def test_a_failed_check_of_an_item_removed_meanwhile_does_not_pause() -> None:
    """*Prepare*: B and C queued behind Turn A; B's steer reply is lost and
    its check fails.
    *Do*: End Turn A; while the drain checks B, remove B, then fail the check.
    *Assert*: The queue does not pause: C is promoted.
    """
    # Prepare
    runtime, host = _Runtime(active="turn-a"), _Host()
    queue = _queue(runtime, host)
    entries = _user("B", entry_id="client-b")
    b, _waits, _changed = await queue.enqueue(
        entries, idempotency_key=None, request=entries
    )
    c = await _enqueue(queue, "C")
    await _lose_steer(queue, runtime, b, taken=False)
    checking, answer = asyncio.Event(), asyncio.Event()

    async def failing_check(entry_id: str, turn_id: str) -> bool:
        checking.set()
        await answer.wait()
        raise RuntimeError("runtime unreachable")

    runtime.steer_taken = failing_check  # type: ignore[method-assign]

    # Do
    _end(queue, runtime, PublicTurnStatus.COMPLETED)
    await checking.wait()
    assert await queue.remove(b)
    answer.set()
    await _settle(queue)

    # Assert
    assert not queue.state.paused
    assert [key for _text, key in runtime.started] == [f"queue-{c}"]


@pytest.mark.asyncio
async def test_an_unsettled_steer_survives_a_restore() -> None:
    """*Prepare*: A saved queue holding B, whose steer into Turn A lost its
    reply after the runtime took it.
    *Do*: Restore the queue, then resume it.
    *Assert*: B is retired, not promoted.
    """
    # Prepare
    document = InMemoryQueueDocument()
    first_runtime = _Runtime(active="turn-a")
    first = _queue(first_runtime, _Host(), document)
    entries = _user("B", entry_id="client-b")
    b, _waits, _changed = await first.enqueue(
        entries, idempotency_key=None, request=entries
    )
    await _lose_steer(first, first_runtime, b, taken=True)
    runtime, host = _Runtime(taken_steers={("client-b", "turn-a")}), _Host()

    # Do
    restored = _queue(runtime, host, document)
    await restored.restore()
    await restored.resume()
    restored.after_change()
    await _settle(restored)

    # Assert
    assert runtime.started == []
    assert restored.state.items == ()


@pytest.mark.asyncio
async def test_a_queued_skill_prompt_is_steerable_while_plain_context_is_not() -> None:
    from vibe.app_server._skill_invocation import with_skill_invocation_display
    from vibe.app_server.models import MessageAnnotations

    runtime, host = _Runtime(active="turn-a"), _Host()
    queue = _queue(runtime, host)
    skill_entries: list[TurnInputEntry] = [
        TurnContextInputEntry(
            content=[SessionTextContentBlock(text="skill body")],
            annotations=MessageAnnotations.model_validate({
                "vibe_user_display_content": with_skill_invocation_display(
                    None, ["review"]
                )
            }),
        ),
        TurnUserInputEntry(content=[SessionTextContentBlock(text="/review fix")]),
    ]
    skill_item_id, _, _ = await queue.enqueue(
        skill_entries, idempotency_key=None, request=skill_entries
    )
    plain_ctx_entries: list[TurnInputEntry] = [
        TurnContextInputEntry(content=[SessionTextContentBlock(text="note")]),
        TurnUserInputEntry(content=[SessionTextContentBlock(text="follow up")]),
    ]
    plain_ctx_item_id, _, _ = await queue.enqueue(
        plain_ctx_entries, idempotency_key=None, request=plain_ctx_entries
    )

    turn = await queue.steer(skill_item_id, "turn-a")
    assert turn == "turn-a"
    assert runtime.steered == [
        ("/review fix", "turn-a", f"queue-steer:{skill_item_id}")
    ]

    with pytest.raises(SessionBackendError):
        await queue.steer(plain_ctx_item_id, "turn-a")


@pytest.mark.asyncio
async def test_a_steer_aimed_at_an_ended_turn_is_stale() -> None:
    """*Prepare*: B queued; turn-b runs now.
    *Do*: Steer B into turn-a.
    *Assert*: Refused as stale, naming the running Turn.
    """
    # Prepare
    runtime, host = _Runtime(active="turn-b"), _Host()
    queue = _queue(runtime, host)
    b = await _enqueue(queue, "B")

    # Do
    with pytest.raises(SessionBackendError) as stale:
        await queue.steer(b, "turn-a")

    # Assert
    assert stale.value.code is ProtocolErrorCode.STALE_TURN
    assert stale.value.data == {"activeTurnId": "turn-b"}


@pytest.mark.asyncio
async def test_the_head_prompt_joins_a_turn_that_only_waits() -> None:
    """*Prepare*: B queued behind a Turn.
    *Do*: The Turn's only running tool call is ``wait``.
    *Assert*: B is steered into that Turn.
    """
    # Prepare
    runtime, host = _Runtime(active="turn-a"), _Host()
    queue = _queue(runtime, host)
    b = await _enqueue(queue, "B")

    # Do
    queue.entry_reported(_tool("call-1", "self.wait", running=True))
    await _settle(queue)

    # Assert
    assert runtime.steered == [("B", "turn-a", f"queue-steer:{b}")]


@pytest.mark.asyncio
async def test_a_prompt_queued_while_the_turn_waits_joins_it() -> None:
    """*Prepare*: A Turn whose only running tool call is ``wait``.
    *Do*: Queue B.
    *Assert*: B is steered into that Turn, and clients receive the steered
    history entry before the queue update removes B (and B remains in the
    public queue while that flush runs).
    """
    # Prepare
    runtime, host = _Runtime(active="turn-a"), _Host()
    queue = _queue(runtime, host)
    queue.entry_reported(_tool("call-1", "self.wait", running=True))
    await _settle(queue)
    host.order.clear()
    items_during_flush: list[list[str]] = []

    async def recording_flush() -> None:
        host.order.append("flush")
        items_during_flush.append([item.id for item in queue.state.public.items])

    host.flush_client_events = recording_flush  # type: ignore[method-assign]

    # Do
    b = await _enqueue(queue, "B")
    await _settle(queue)

    # Assert
    assert runtime.steered == [("B", "turn-a", f"queue-steer:{b}")]
    # Publish of the enqueued item precedes the wait-steer's flush then publish.
    assert host.order == ["publish", "flush", "publish"]
    assert items_during_flush == [[b]]
    assert host.published[-1].items == []


@pytest.mark.asyncio
async def test_a_steer_still_retires_and_publishes_when_client_flush_fails() -> None:
    """*Prepare*: B queued behind a running Turn; flushing client events fails.
    *Do*: Steer B into the Turn.
    *Assert*: Because the runtime already applied the steer, B is still retired
    and the updated empty queue is published.
    """
    runtime, host = _Runtime(active="turn-a"), _Host()
    queue = _queue(runtime, host)
    b = await _enqueue(queue, "B")
    await _settle(queue)
    host.order.clear()

    async def failing_flush() -> None:
        host.order.append("flush")
        raise RuntimeError("transient read error")

    host.flush_client_events = failing_flush  # type: ignore[method-assign]

    assert await queue.steer(b, "turn-a") == "turn-a"
    assert queue.state.items == ()
    assert host.order == ["flush", "publish"]
    assert host.published[-1].items == []


@pytest.mark.asyncio
async def test_a_steer_cancelled_during_flush_still_retires_and_publishes_after_flush() -> (
    None
):
    """*Prepare*: B queued behind a running Turn; the client flush blocks once.
    *Do*: Steer B and cancel the caller while the flush runs.
    *Assert*: The caller sees cancellation, B leaves the queue, and the follow-up
    background task flushes again before publishing the empty queue.
    """
    runtime, host = _Runtime(active="turn-a"), _Host()
    queue = _queue(runtime, host)
    b = await _enqueue(queue, "B")
    await _settle(queue)
    host.order.clear()
    flushing = asyncio.Event()
    calls = 0

    async def slow_first_flush() -> None:
        nonlocal calls
        calls += 1
        host.order.append("flush")
        if calls == 1:
            flushing.set()
            await asyncio.Event().wait()

    host.flush_client_events = slow_first_flush  # type: ignore[method-assign]

    call = asyncio.ensure_future(queue.steer(b, "turn-a"))
    await flushing.wait()
    call.cancel()
    with pytest.raises(asyncio.CancelledError):
        await call
    await _settle(queue)

    assert queue.state.items == ()
    assert host.order == ["flush", "flush", "publish"]
    assert host.published[-1].items == []


@pytest.mark.asyncio
async def test_a_concurrent_publish_after_a_cancelled_steer_flushes_first() -> None:
    """*Prepare*: B queued behind a running Turn; B's steer is cancelled while
    the runtime accepts it, and a concurrent publish (e.g. pause) fires before
    the background publish completes its flush.
    *Do*: Trigger ``pause_for_user`` as soon as the steer raises cancellation.
    *Assert*: No queue update is published before a client flush completes.
    """
    runtime, host = _Runtime(active="turn-a"), _Host()
    queue = _queue(runtime, host)
    b = await _enqueue(queue, "B")
    await _settle(queue)
    host.order.clear()
    accepting = asyncio.Event()
    release_steer = asyncio.Event()
    release_flush = asyncio.Event()
    base_steer = runtime.steer_queued_turn

    async def slow_steer(item: QueuedItem, *, expected_turn_id: str, key: str) -> None:
        accepting.set()
        await release_steer.wait()
        await base_steer(item, expected_turn_id=expected_turn_id, key=key)

    async def gated_flush() -> None:
        host.order.append("flush")
        await release_flush.wait()

    runtime.steer_queued_turn = slow_steer  # type: ignore[method-assign]
    host.flush_client_events = gated_flush  # type: ignore[method-assign]

    call = asyncio.ensure_future(queue.steer(b, "turn-a"))
    await accepting.wait()
    call.cancel()
    await asyncio.sleep(0)
    release_steer.set()
    with pytest.raises(asyncio.CancelledError):
        await call

    # Concurrent publish triggered while the background steer flush is still waiting.
    queue.pause_for_user()
    await asyncio.sleep(0)
    assert "publish" not in host.order

    release_flush.set()
    await _settle(queue)
    first_publish = host.order.index("publish")
    assert host.order.index("flush") < first_publish
    assert host.published[-1].items == []


@pytest.mark.asyncio
async def test_a_turn_with_another_tool_running_is_not_steered_into() -> None:
    """*Prepare*: B queued behind a Turn.
    *Do*: The Turn runs ``wait`` and a shell command.
    *Assert*: Nothing is steered.
    """
    # Prepare
    runtime, host = _Runtime(active="turn-a"), _Host()
    queue = _queue(runtime, host)
    await _enqueue(queue, "B")

    # Do
    queue.entry_reported(_tool("call-1", "bash", running=True))
    queue.entry_reported(_tool("call-2", "self.wait", running=True))
    await _settle(queue)

    # Assert
    assert runtime.steered == []


@pytest.mark.asyncio
async def test_a_context_only_item_is_sent_without_starting_a_turn() -> None:
    """*Prepare*: An idle Session.
    *Do*: Queue an item holding only a context entry, then a prompt.
    *Assert*: The context is sent, then the prompt starts.
    """
    # Prepare
    runtime, host = _Runtime(active="turn-a"), _Host()
    queue = _queue(runtime, host)
    context: list[TurnInputEntry] = [
        TurnContextInputEntry(content=[SessionTextContentBlock(text="note")])
    ]
    await queue.enqueue(context, idempotency_key=None, request=context)
    queue.after_change()
    await _enqueue(queue, "B")

    # Do
    _end(queue, runtime, PublicTurnStatus.COMPLETED)
    await _settle(queue)

    # Assert
    assert runtime.contexts == ["note"]
    assert [text for text, _key in runtime.started] == ["B"]


@pytest.mark.asyncio
async def test_a_prompts_context_is_sent_once_when_its_start_is_retried() -> None:
    """*Prepare*: A prompt queued with a context entry; the runtime refuses
    its first start.
    *Do*: Complete the running Turn, so the queue starts it and retries.
    *Assert*: The context reaches the model once, then the prompt starts.
    """
    # Prepare
    runtime, host = _Runtime(active="turn-a"), _Host()
    runtime.refuse_next_start = True
    queue = _queue(runtime, host)
    entries: list[TurnInputEntry] = [
        TurnContextInputEntry(content=[SessionTextContentBlock(text="note")]),
        *_user("B"),
    ]
    await queue.enqueue(entries, idempotency_key=None, request=entries)
    queue.after_change()

    # Do
    _end(queue, runtime, PublicTurnStatus.COMPLETED)
    await _settle(queue)

    # Assert
    assert runtime.contexts == ["note"]
    assert runtime.started == [("B", "queue-q1:2")]


@pytest.mark.asyncio
async def test_plain_context_delivery_preserves_invoked_skill_context_for_turn_start() -> (
    None
):
    """Delivering plain context drops only the plain context, keeping invoked-skill
    context attached to the item for start_queued_turn (even across a retry).
    """
    from vibe.app_server._skill_invocation import with_skill_invocation_display
    from vibe.app_server.models import MessageAnnotations

    runtime, host = _Runtime(active="turn-a"), _Host()
    runtime.refuse_next_start = True
    queue = _queue(runtime, host)
    skill_entry = TurnContextInputEntry(
        content=[SessionTextContentBlock(text="skill body")],
        annotations=MessageAnnotations.model_validate({
            "vibe_user_display_content": with_skill_invocation_display(None, ["demo"])
        }),
    )
    entries: list[TurnInputEntry] = [
        TurnContextInputEntry(content=[SessionTextContentBlock(text="plain note")]),
        skill_entry,
        *_user("/demo run"),
    ]
    await queue.enqueue(entries, idempotency_key=None, request=entries)
    queue.after_change()

    _end(queue, runtime, PublicTurnStatus.COMPLETED)
    await _settle(queue)

    assert runtime.contexts == ["plain note"]
    assert runtime.started == [("/demo run", "queue-q1:2")]
    assert len(runtime.started_items) == 1
    assert runtime.started_items[0].entries[0] == skill_entry


@pytest.mark.asyncio
async def test_clients_see_a_saved_or_cancelled_edit_before_its_response() -> None:
    """*Prepare*: B queued behind a Turn, edited twice in turn.
    *Do*: Save the first edit, then cancel the second.
    *Assert*: Each published the queue before returning, with the edit
    ended, so an editor that loses the response reads the outcome.
    """
    # Prepare
    runtime, host = _Runtime(active="turn-a"), _Host()
    queue = _queue(runtime, host)
    b = await _enqueue(queue, "B")
    await _settle(queue)
    await queue.start_edit(b, "edit-1")

    # Do
    edited = _user("B edited")
    await queue.save_edit(b, "edit-1", edited, idempotency_key="s1", request=edited)
    after_save = host.published[-1]
    await queue.start_edit(b, "edit-2")
    await queue.cancel_edit(b, "edit-2")
    after_cancel = host.published[-1]

    # Assert
    assert after_save.editing is None
    assert [item.id for item in after_save.items] == [b]
    assert after_cancel.editing is None


@pytest.mark.asyncio
async def test_a_retried_save_or_steer_overlapping_the_first_gets_its_answer() -> None:
    """*Prepare*: B and C queued behind a Turn; B edited.
    *Do*: Send each of a save and a steer twice at once, same request.
    *Assert*: Both copies of each get the same answer.
    """
    # Prepare
    runtime, host = _Runtime(active="turn-a"), _Host()
    queue = _queue(runtime, host)
    b = await _enqueue(queue, "B")
    c = await _enqueue(queue, "C")
    await queue.start_edit(b, "edit-1")
    edited = _user("B edited")

    # Do
    saves = await asyncio.gather(
        queue.save_edit(b, "edit-1", edited, idempotency_key="s1", request=edited),
        queue.save_edit(b, "edit-1", edited, idempotency_key="s1", request=edited),
    )
    steers = await asyncio.gather(queue.steer(c, "turn-a"), queue.steer(c, "turn-a"))

    # Assert
    assert [item_id for item_id, _changed in saves] == [b, b]
    assert steers == ["turn-a", "turn-a"]
    assert len(runtime.steered) == 1


@pytest.mark.asyncio
async def test_a_steer_whose_caller_is_cancelled_still_leaves_the_queue() -> None:
    """*Prepare*: B queued behind a Turn; the runtime takes a while to accept
    the steer.
    *Do*: Steer B, and cancel the caller while the runtime accepts it.
    *Assert*: The caller is cancelled, but B is steered once and is not
    back in the queue, so it never runs again.
    """
    # Prepare
    runtime, host = _Runtime(active="turn-a"), _Host()
    queue = _queue(runtime, host)
    b = await _enqueue(queue, "B")
    accepting = asyncio.Event()
    release = asyncio.Event()
    steer = runtime.steer_queued_turn

    async def slow_steer(item: QueuedItem, *, expected_turn_id: str, key: str) -> None:
        accepting.set()
        await release.wait()
        await steer(item, expected_turn_id=expected_turn_id, key=key)

    runtime.steer_queued_turn = slow_steer  # type: ignore[method-assign]

    # Do
    call = asyncio.ensure_future(queue.steer(b, "turn-a"))
    await accepting.wait()
    call.cancel()
    await asyncio.sleep(0)
    release.set()
    with pytest.raises(asyncio.CancelledError):
        await call

    # Assert
    assert len(runtime.steered) == 1
    assert queue.state.items == ()
    assert await queue.steer(b, "turn-a") == "turn-a"


@pytest.mark.asyncio
async def test_an_enqueue_whose_caller_is_cancelled_during_save_still_publishes_and_drains() -> (
    None
):
    """*Prepare*: An idle Session whose queue document save blocks briefly.
    *Do*: Queue a prompt, and cancel the caller while the save runs.
    *Assert*: The caller is cancelled after the save completes, and the saved
    prompt is still published and started instead of sitting stranded.
    """
    runtime, host = _Runtime(), _Host()
    saving = asyncio.Event()
    release = asyncio.Event()
    queue = _queue(runtime, host)
    base_save = queue._save

    async def slow_save() -> None:
        saving.set()
        await release.wait()
        await base_save()

    queue._save = slow_save  # type: ignore[method-assign]
    entries = _user("B")

    call = asyncio.ensure_future(
        queue.enqueue(entries, idempotency_key=None, request=entries)
    )
    await saving.wait()
    call.cancel()
    await asyncio.sleep(0)
    release.set()
    with pytest.raises(asyncio.CancelledError):
        await call
    await _settle(queue)

    assert [text for text, _key in runtime.started] == ["B"]
    assert host.published != []


@pytest.mark.asyncio
async def test_a_prompt_queued_while_the_last_one_is_starting_waits() -> None:
    """*Prepare*: The queue is promoting its last prompt; its Turn does not
    exist yet.
    *Do*: Queue another prompt.
    *Assert*: The enqueue says it waits.
    """
    # Prepare
    runtime, host = _Runtime(), _Host()
    queue = _queue(runtime, host)
    await _enqueue(queue, "B")
    queue.state.begin_promotion()

    # Do
    entries = _user("C")
    _item_id, waits, _changed = await queue.enqueue(
        entries, idempotency_key=None, request=entries
    )

    # Assert
    assert waits is True


@pytest.mark.asyncio
async def test_holds_turn_work_counts_runnable_items_not_a_paused_queue() -> None:
    """*Prepare*: B queued behind a running Turn.
    *Do*: Read the turn work before and after the queue pauses.
    *Assert*: A runnable item is work; a paused queue is not.
    """
    # Prepare
    runtime, host = _Runtime(active="turn-a"), _Host()
    queue = _queue(runtime, host)
    await _enqueue(queue, "B")

    # Do
    runnable = queue.holds_turn_work
    _end(queue, runtime, PublicTurnStatus.FAILED)
    await _settle(queue)
    paused = queue.holds_turn_work

    # Assert
    assert runnable is True
    assert paused is False


@pytest.mark.asyncio
async def test_a_restored_queue_is_paused_and_settles_its_in_flight_item() -> None:
    """*Prepare*: A saved queue whose head was being promoted when the
    process stopped, and the runtime never took it.
    *Do*: Restore the queue.
    *Assert*: The item is back at the front with its next attempt, paused.
    """
    # Prepare
    runtime, host = _Runtime(), _Host()
    document = InMemoryQueueDocument()
    first = _queue(_Runtime(active="turn-a"), _Host(), document)
    entries = _user("B", entry_id="client-b")
    await first.enqueue(entries, idempotency_key=None, request=entries)
    first.state.begin_promotion()
    document.save(first.state.snapshot())

    # Do
    restored = _queue(runtime, host, document)
    await restored.restore()

    # Assert
    assert restored.state.paused is True
    assert [item.attempt for item in restored.state.items] == [2]
    assert restored.state.promotion is None


@pytest.mark.asyncio
async def test_a_restore_retires_an_item_the_runtime_took() -> None:
    """*Prepare*: A saved queue whose head was being promoted, and the
    runtime has its user entry in history.
    *Do*: Restore the queue.
    *Assert*: The item is gone; nothing runs twice.
    """
    # Prepare
    runtime, host = _Runtime(taken_entries={"client-b"}), _Host()
    document = InMemoryQueueDocument()
    first = _queue(_Runtime(active="turn-a"), _Host(), document)
    entries = _user("B", entry_id="client-b")
    await first.enqueue(entries, idempotency_key=None, request=entries)
    first.state.begin_promotion()
    document.save(first.state.snapshot())

    # Do
    restored = _queue(runtime, host, document)
    await restored.restore()

    # Assert
    assert restored.state.items == ()
    assert runtime.started == []


@pytest.mark.asyncio
async def test_live_receipts_and_finished_edits_stay_bounded() -> None:
    """*Prepare*: A long-lived queue running more operations than
    ``RECEIPTS_KEPT_PER_KIND``.
    *Do*: Enqueue, edit-save, cancel-edit, and steer past the cap.
    *Assert*: Live receipt tables and finished edit IDs stay capped at
    ``RECEIPTS_KEPT_PER_KIND``.
    """
    from vibe.app_server._prompt_queue._state import RECEIPTS_KEPT_PER_KIND

    runtime, host = _Runtime(active="turn-a"), _Host()
    queue = _queue(runtime, host)
    total = RECEIPTS_KEPT_PER_KIND + 10

    for idx in range(total):
        item_id = await _enqueue(queue, f"msg-{idx}", key=f"enq-{idx}")
        edit_id = f"edit-{idx}"
        await queue.start_edit(item_id, edit_id)
        edited = _user(f"msg-{idx}-edited")
        await queue.save_edit(
            item_id, edit_id, edited, idempotency_key=f"save-{idx}", request=edited
        )
        await queue.steer(item_id, "turn-a")

    state = queue.state
    assert len(state._enqueue) == RECEIPTS_KEPT_PER_KIND
    assert len(state._edit_save) == RECEIPTS_KEPT_PER_KIND
    assert len(state._steer_receipts) == RECEIPTS_KEPT_PER_KIND
    assert len(state._finished_edit_ids) == RECEIPTS_KEPT_PER_KIND


@pytest.mark.asyncio
async def test_close_cancels_a_queued_start_waiting_before_the_runtime_call() -> None:
    """*Prepare*: An idle Session whose queued start blocks before reaching
    the runtime (e.g. awaiting deferred setup or fetches).
    *Do*: Enqueue a prompt so promotion starts, then close the queue.
    *Assert*: ``close()`` returns promptly instead of hanging on the blocked
    start.
    """
    runtime, host = _Runtime(), _Host()
    started_waiting = asyncio.Event()
    never = asyncio.Event()

    async def blocked_start(item: QueuedItem, key: str) -> StartedTurn:
        started_waiting.set()
        await never.wait()
        return StartedTurn(turn_id="turn-1")

    runtime.start_queued_turn = blocked_start  # type: ignore[method-assign]
    queue = _queue(runtime, host)

    await _enqueue(queue, "B")
    await asyncio.wait_for(started_waiting.wait(), timeout=2)
    await asyncio.wait_for(queue.close(), timeout=2)
    assert queue._drain_task is not None
    assert queue._drain_task.done()


def _tool(entry_id: str, name: str, *, running: bool) -> PublicEffectEntry:
    return PublicEffectEntry(
        id=entry_id,
        session_id="session-1",
        turn_id="turn-a",
        created_at=0,
        updated_at=0,
        generation_status=PublicEntryGenerationStatus.IN_PROGRESS
        if running
        else PublicEntryGenerationStatus.COMPLETED,
        title=name,
        detail=GenericEffectDetail(
            tool_name=name, display=EffectCallDisplay(summary=name, status_text=name)
        ),
        state=RunningEffectState()
        if running
        else CompletedEffectState(
            display=EffectResultDisplay(success=True, message="done")
        ),
    )
