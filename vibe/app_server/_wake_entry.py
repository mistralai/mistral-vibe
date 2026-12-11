"""Where sources that wake an idle session hand their events over: how many
go in one turn, and the order that makes delivery at-least-once (the turn
starts first, the source records delivery next).

Whether a source may wake the session is its own policy: the entry only
counts the wake turns since the user last wrote. PR auto-fix is the only
source for now.
"""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass
from typing import Literal, Protocol

from vibe.app_server._untyped_prompts import (
    NOT_TYPED_BY_USER,
    SUBSCRIPTION_EVENT_DISPLAY_BLOCK,
)
from vibe.app_server.protocol import TurnStartParams

__all__ = ["DeliveryMode", "WakeEntry", "WakeSource", "wake_turns_since_user"]

DeliveryMode = Literal["wake"]

# The history read to find the user's last message, doubled until it is found.
_SCAN_FIRST_WINDOW = 200
# Past this, the user's last message counts as out of reach.
_SCAN_CAP = 3200
# What one wake turn reads at most; the events past it wait for the next turn.
_MAX_TURN_EVENTS = 20
_MAX_TURN_CHARS = 40_000


class WakeSource[EventT](Protocol):
    # What may wake the session now: empty when nothing is new, or when the
    # source's own policy holds its events back.
    async def pending(self, key: str) -> Sequence[EventT]: ...

    # Asked after the wait for the session to take a turn: the source's state
    # can change during it.
    async def ready(self, key: str, batch: Sequence[EventT]) -> bool: ...

    def message(self, event: EventT) -> str: ...

    def turn(self, key: str, batch: Sequence[EventT]) -> TurnStartParams: ...

    def started(self, key: str, batch: Sequence[EventT]) -> None: ...

    async def delivered(self, key: str, batch: Sequence[EventT]) -> None: ...


class WakeEntry:
    def __init__(
        self,
        *,
        prepare: Callable[[], Awaitable[None]],
        start: Callable[
            [TurnStartParams], Awaitable[Callable[[], Awaitable[None]] | None]
        ],
        recent_user_messages: Callable[
            [int], Awaitable[tuple[list[Mapping[str, object]], bool]]
        ],
    ) -> None:
        self._prepare = prepare
        self._start = start
        self._recent_user_messages = recent_user_messages
        # Where the last scan ended, so the next reads only what came since.
        self._scan: _WakeScan | None = None

    async def notify[EventT](
        self, source: WakeSource[EventT], key: str, mode: DeliveryMode
    ) -> bool:
        """Deliver what ``source`` has pending for ``key``; returns whether it
        had any. Callers hold the source's lock: from the read to the delivery
        record, nothing else changes the source's state.
        """
        events = await source.pending(key)
        if not events:
            return False
        await self._deliver(source, key, _turn_batch(events, source.message))
        return True

    async def _deliver[EventT](
        self, source: WakeSource[EventT], key: str, batch: Sequence[EventT]
    ) -> None:
        await self._prepare()
        if not await source.ready(key, batch):
            return
        finish = await self._start(source.turn(key, batch))
        if finish is None:
            return
        source.started(key, batch)
        try:
            await finish()
        except asyncio.CancelledError:
            # Abandoned: the events start a turn again later.
            raise
        except Exception:
            # The turn runs even when its session failed to save.
            await asyncio.shield(source.delivered(key, batch))
            raise
        await asyncio.shield(source.delivered(key, batch))

    async def wake_turns(self) -> int | None:
        """The wake turns since the user last wrote; ``None`` when no message
        of the user's is in reach.
        """
        window = _SCAN_FIRST_WINDOW
        while True:
            entries, has_older = await self._recent_user_messages(window)
            scan = _continued_scan(entries, self._scan)
            if scan is None:
                turns, found_user = wake_turns_since_user(entries)
                if not found_user and has_older and window < _SCAN_CAP:
                    window *= 2
                    continue
                scan = _WakeScan(
                    _newest_id(entries), None if not found_user and has_older else turns
                )
            self._scan = scan
            return scan.turns


def wake_turns_since_user(entries: Sequence[Mapping[str, object]]) -> tuple[int, bool]:
    """How many turns auto-fix started after the user last wrote to the
    session, and whether that message is among ``entries``.

    A prompt a scheduled loop fired, or a message another session sent, is not
    the user writing.
    """
    woken: set[str] = set()
    for entry in reversed(entries):
        is_user_message = entry.get("type") == "message" and entry.get("role") == "user"
        if not is_user_message:
            continue
        if entry.get("source") in {"turn_start", "turn_steer"}:
            if not _display_markers(entry) & NOT_TYPED_BY_USER:
                return len(woken), True
            continue
        turn_id = entry.get("turnId")
        if isinstance(turn_id, str) and SUBSCRIPTION_EVENT_DISPLAY_BLOCK in (
            _display_markers(entry)
        ):
            woken.add(turn_id)
    return len(woken), False


@dataclass(frozen=True, slots=True)
class _WakeScan:
    newest_id: object
    # None: no message of the user's was in reach.
    turns: int | None


def _newest_id(entries: Sequence[Mapping[str, object]]) -> object:
    return entries[-1].get("id") if entries else None


def _continued_scan(
    entries: Sequence[Mapping[str, object]], previous: _WakeScan | None
) -> _WakeScan | None:
    """The count since the user last wrote, from the entries newer than where
    ``previous`` ended; ``None`` when that point is not among ``entries`` (a
    first scan, or a rewind dropped it).
    """
    if previous is None or previous.newest_id is None:
        return None
    ids = [entry.get("id") for entry in entries]
    if previous.newest_id not in ids:
        return None
    newer = entries[ids.index(previous.newest_id) + 1 :]
    turns, found_user = wake_turns_since_user(newer)
    if found_user:
        return _WakeScan(_newest_id(entries), turns)
    if previous.turns is None:
        return _WakeScan(_newest_id(entries), None)
    return _WakeScan(_newest_id(entries), previous.turns + turns)


def _display_markers(entry: Mapping[str, object]) -> set[object]:
    display = entry.get("userDisplayContent")
    if not isinstance(display, Mapping):
        return set()
    content = display.get("content")
    if not isinstance(content, list):
        return set()
    return {part.get("type") for part in content if isinstance(part, Mapping)}


def _turn_batch[EventT](
    events: Sequence[EventT], message: Callable[[EventT], str]
) -> list[EventT]:
    batch: list[EventT] = []
    size = 0
    for event in events:
        length = len(message(event))
        if batch and (
            len(batch) >= _MAX_TURN_EVENTS or size + length > _MAX_TURN_CHARS
        ):
            break
        batch.append(event)
        size += length
    return batch
