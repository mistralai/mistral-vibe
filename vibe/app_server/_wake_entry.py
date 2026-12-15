"""Where sources that wake an idle session hand their events over: how many
go in one turn, and the order that makes delivery at-least-once (the turn
starts first, the source records delivery next).

Whether a source may wake the session is its own policy: the entry only
counts the wake turns since the user last wrote, and whether they stopped a
turn since. The sources are PR auto-fix and the end of a background process.
"""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass
from typing import Literal, Protocol

from vibe.app_server._session_follower import EndedTurn, SessionFollowerConsumer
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
_REMEMBERED_STOPS = 256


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


class WakeEntry(SessionFollowerConsumer):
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
        self._stopped: dict[str, None] = {}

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

    def turn_ended(self, ended: EndedTurn) -> None:
        if not ended.stopped_by_user:
            return
        self._stopped[ended.turn_id] = None
        while len(self._stopped) > _REMEMBERED_STOPS:
            del self._stopped[next(iter(self._stopped))]

    async def stopped_since_user(self) -> bool:
        if not self._stopped:
            return False
        scan = await self._scan_since_user()
        return any(turn_id in self._stopped for turn_id in scan.turn_ids)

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
        return (await self._scan_since_user()).turns

    async def _scan_since_user(self) -> _WakeScan:
        window = _SCAN_FIRST_WINDOW
        while True:
            entries, has_older = await self._recent_user_messages(window)
            scan = _continued_scan(entries, self._scan)
            if scan is None:
                since = _since_user(entries)
                if not since.found_user and has_older and window < _SCAN_CAP:
                    window *= 2
                    continue
                scan = _WakeScan(
                    _newest_id(entries),
                    None if not since.found_user and has_older else len(since.woken),
                    since.turn_ids,
                )
            self._scan = scan
            return scan


def wake_turns_since_user(entries: Sequence[Mapping[str, object]]) -> tuple[int, bool]:
    """How many wake turns started after the user last wrote to the session,
    and whether that message is among ``entries``.

    A prompt a scheduled loop fired, or a message another session sent, is not
    the user writing.
    """
    since = _since_user(entries)
    return len(since.woken), since.found_user


@dataclass(frozen=True, slots=True)
class _SinceUser:
    woken: frozenset[str]
    turn_ids: frozenset[str]
    found_user: bool


def _since_user(entries: Sequence[Mapping[str, object]]) -> _SinceUser:
    woken: set[str] = set()
    turn_ids: set[str] = set()
    for entry in reversed(entries):
        is_user_message = entry.get("type") == "message" and entry.get("role") == "user"
        if not is_user_message:
            continue
        turn_id = entry.get("turnId")
        if isinstance(turn_id, str):
            turn_ids.add(turn_id)
        if entry.get("source") in {"turn_start", "turn_steer"}:
            if not _display_markers(entry) & NOT_TYPED_BY_USER:
                return _SinceUser(frozenset(woken), frozenset(turn_ids), True)
            continue
        if isinstance(turn_id, str) and SUBSCRIPTION_EVENT_DISPLAY_BLOCK in (
            _display_markers(entry)
        ):
            woken.add(turn_id)
    return _SinceUser(frozenset(woken), frozenset(turn_ids), False)


@dataclass(frozen=True, slots=True)
class _WakeScan:
    newest_id: object
    # None: no message of the user's was in reach.
    turns: int | None
    turn_ids: frozenset[str]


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
    since = _since_user(newer)
    if since.found_user:
        return _WakeScan(_newest_id(entries), len(since.woken), since.turn_ids)
    turn_ids = previous.turn_ids | since.turn_ids
    if previous.turns is None:
        return _WakeScan(_newest_id(entries), None, turn_ids)
    return _WakeScan(_newest_id(entries), previous.turns + len(since.woken), turn_ids)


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
