"""What the prompt queue needs from the rest of the app server (ADR 0018).

The adapter implements these. The queue imports nothing from the adapter or a
runtime, so it runs the same on the local runtime and on the target runtime.
"""

from __future__ import annotations

from collections.abc import Awaitable
from dataclasses import dataclass
from typing import Literal, Protocol

from vibe.app_server._prompt_queue._state import QueuedItem, QueueSnapshot
from vibe.app_server.models import PublicHistoryEntry, PublicTurnQueue, TurnInputEntry

type TurnStartSource = Literal["client", "scheduled_loop", "goal", "peer", "queue"]
"""Who starts a Turn. Every source but the queue's own is refused while
prompts wait."""


@dataclass(frozen=True, slots=True)
class StartedTurn:
    turn_id: str


class TurnStartRefused(Exception):
    """Another Turn runs, or started first: the item goes back, nothing ran."""


class QueueDocumentUnreadable(Exception):
    """A saved queue exists but cannot be read; it is kept as it is."""


class QueueDocumentIO(Protocol):
    """Where a Session's queue is saved between runs of the app server.

    ``load`` returns None for a Session with no saved queue. ``save`` with an
    empty snapshot removes what was saved. The queue calls them one at a
    time, in a worker thread when ``blocking`` is set.
    """

    @property
    def blocking(self) -> bool:
        """Whether ``load`` and ``save`` touch the disk."""
        ...

    def load(self) -> QueueSnapshot | None: ...

    def save(self, snapshot: QueueSnapshot) -> None: ...


class QueueRuntime(Protocol):
    """The Turn operations the queue drives, on whichever runtime runs the Session."""

    def active_turn_id(self) -> str | None:
        """The Turn running now, or one reserved to start."""
        ...

    def compacting(self) -> bool:
        """A manual compaction runs: queued prompts wait for its end and steers
        are refused meanwhile.
        """
        ...

    def running_shell(self) -> bool:
        """A user's manual ``!`` command runs: queued prompts wait until its
        output reached the model.
        """
        ...

    async def start_queued_turn(self, item: QueuedItem, key: str) -> StartedTurn:
        """Start ``item``'s user entry as a Turn, through the same path as a
        client ``turn/start``, with ``key`` as its idempotency key. The queue
        sent the item's context before, through ``send_queued_context``.

        Raises ``TurnStartRefused`` when a Turn runs or started first.
        """
        ...

    async def send_queued_context(self, entries: tuple[TurnInputEntry, ...]) -> None:
        """Add context entries to the model's context, starting no Turn.

        Context injection carries no idempotency key yet, so delivery is
        best-effort rather than keyed.
        """
        ...

    async def steer_queued_turn(
        self, item: QueuedItem, *, expected_turn_id: str, key: str
    ) -> None:
        """Add ``item``'s user entry to the running Turn. Raises the stale-turn
        error when ``expected_turn_id`` is no longer the running Turn.
        """
        ...

    async def was_taken(self, entry_id: str, queue_item_id: str) -> bool:
        """Whether the runtime took an item a stopped process left in flight:
        a history entry with ``entry_id``, or a Turn started from the item.
        """
        ...

    async def steer_taken(self, entry_id: str, turn_id: str) -> bool:
        """Whether the runtime added the user entry ``entry_id`` to the Turn
        ``turn_id`` as a steer.
        """
        ...


class QueueHost(Protocol):
    """What the Session around the queue does for it."""

    async def settle_before_queued_turn(self, item: QueuedItem) -> None:
        """Land configuration changed during the last Turn, and pin what the
        queued Turn runs on. Raises when the item must not start now (a
        locked model); the queue then pauses.
        """
        ...

    async def wait_until_clients_saw_turn_end(self) -> None:
        """Until every subscribed client received the events published so far."""
        ...

    async def running_turn_entries(self) -> list[PublicHistoryEntry]:
        """The running Turn's history entries, to know its running tool calls
        when following starts or the history was reset.
        """
        ...

    def publish(self, queue: PublicTurnQueue) -> Awaitable[None]:
        """Send ``turn/queueUpdated`` to clients; awaiting waits until it is sent."""
        ...

    def queued_steer_landed(self) -> None:
        """A queued prompt joined the running Turn: the user wrote to it."""
        ...


__all__ = [
    "QueueDocumentIO",
    "QueueDocumentUnreadable",
    "QueueHost",
    "QueueRuntime",
    "StartedTurn",
    "TurnStartRefused",
    "TurnStartSource",
]
