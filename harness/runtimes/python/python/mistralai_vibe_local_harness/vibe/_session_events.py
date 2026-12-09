"""Live event delivery for one loaded Harness Session."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Callable
from dataclasses import dataclass, field

from pydantic import JsonValue

from mistralai_vibe_local_harness.session_protocol import JsonObject, PublicSessionState
from mistralai_vibe_local_harness.vibe._history import entry_index, history_copy
from mistralai_vibe_local_harness.vibe._projection import state_updated_event


class SessionEventSubscriptions:
    """Fan out future Session events to each subscription independently."""

    def __init__(self) -> None:
        self._subscribers: set[asyncio.Queue[JsonObject | None]] = set()
        self._closed = False

    def subscribe(self) -> AsyncIterator[JsonObject]:
        queue: asyncio.Queue[JsonObject | None] = asyncio.Queue()
        if self._closed:
            queue.put_nowait(None)
        else:
            self._subscribers.add(queue)
        return self._event_stream(queue)

    def publish(self, event: JsonObject) -> None:
        if self._closed:
            return
        for queue in tuple(self._subscribers):
            queue.put_nowait(event)

    def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        subscribers = tuple(self._subscribers)
        self._subscribers.clear()
        for queue in subscribers:
            queue.put_nowait(None)

    async def _event_stream(
        self, queue: asyncio.Queue[JsonObject | None]
    ) -> AsyncIterator[JsonObject]:
        try:
            while True:
                event = await queue.get()
                if event is None:
                    return
                yield event
        finally:
            self._subscribers.discard(queue)


@dataclass
class CompactionEvents:
    """During manual compaction only updates up to the new checkpoint are visible
    before the reply.
    """

    visible_state: PublicSessionState
    watermark: int
    pending: list[JsonObject] = field(default_factory=list, init=False)
    _started: bool = field(default=False, init=False)

    # A lost reply no longer fences publication. Admission still belongs to the
    # operation until the summary settles; a late writer callback owns neither.
    detached: bool = field(default=False, init=False)
    settled: bool = field(default=False, init=False)

    def hold(
        self,
        event: JsonObject,
        *,
        next_id: Callable[[], int],
        current: Callable[[], PublicSessionState],
    ) -> list[JsonObject]:
        """The events to publish now; the rest waits in ``pending``.

        ``current`` reads the session's state as of ``event``.
        """
        if self._started or event.get("type") != "session_state_updated":
            self.pending.append(event)
            return []
        state = event["state"]
        assert isinstance(state, dict)
        entries = _entries(state)
        checkpoint = self._new_start(entries)
        if checkpoint is None:
            self.pending.append(event)
            return []

        self._started = True
        # Updates from before the start are not this compaction's. They go out
        # first, so clients add entries in the session's order, and the start
        # shows the session as they left it, up to the new checkpoint.
        earlier, self.pending = self.pending, []
        latest = current()
        history = history_copy(latest.history.entries)
        checkpoint_id = checkpoint["id"]
        assert isinstance(checkpoint_id, str)
        index = entry_index(history, checkpoint_id)
        if index is None:
            history.append(checkpoint)
        else:
            del history[index + 1 :]
        self.visible_state = latest.model_copy(
            update={"history": latest.history.model_copy(update={"entries": history})}
        )
        cursor = event["eventId"]
        assert isinstance(cursor, int)
        self.watermark = cursor
        progress = state_updated_event(
            self.visible_state, session_id=latest.session.id, event_id=cursor
        )
        if event != progress:
            self.pending.append({**event, "eventId": next_id()})
        return [*earlier, progress]

    def _new_start(self, entries: list[JsonValue]) -> JsonObject | None:
        for entry in entries:
            if (
                not isinstance(entry, dict)
                or entry.get("type") != "checkpoint"
                or entry.get("kind") != "compaction"
                or entry.get("generationStatus") != "in_progress"
            ):
                continue
            details = entry.get("details")
            if (
                not isinstance(details, dict)
                or details.get("trigger") != "manual"
                or details.get("attempt") != 1
            ):
                continue
            entry_id = entry.get("id")
            if (
                isinstance(entry_id, str)
                and entry_index(self.visible_state.history.entries, entry_id) is None
            ):
                return entry
        return None


def _entries(state: JsonObject) -> list[JsonValue]:
    history = state["history"]
    assert isinstance(history, dict)
    entries = history["entries"]
    assert isinstance(entries, list)
    return entries


__all__ = ["CompactionEvents", "SessionEventSubscriptions"]
