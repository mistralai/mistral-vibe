"""Bounded per-connection in-memory replay buffer for sequenced session events.

Records post-projection ``EventNotificationParams`` right at ``AppServer``'s
notification boundary so local direct, local Session API, and target runtimes
(plus host ``announce()`` events) share one uniform replay path without
coupling to backend internals.

Retention is strictly bounded by event count per session, total retained bytes
per connection, single-event size, reply byte size, and LRU session count so
unbounded session churn or large inline-image payloads cannot leak memory or
stall transport serialization. Each retained session deque holds a contiguous
range of event IDs; when a caller's ``afterEventId`` falls outside the retained
window (below the floor, past the latest watermark, or across an omitted
oversized/discontinuous event), ``read`` fails closed with ``stale_cursor``
(``data.reason == "event_gap"``) so clients fall back cleanly to
``session/read``.
"""

from __future__ import annotations

from collections import OrderedDict, deque
from dataclasses import dataclass
import json
from typing import Final

from pydantic import JsonValue

from vibe.app_server._dispatch import RequestFailure
from vibe.app_server.protocol import (
    EventBatch,
    EventNotificationParams,
    EventsReadParams,
    ProtocolErrorCode,
    ReplayEvent,
)

DEFAULT_MAX_EVENTS_PER_SESSION: Final[int] = 512
DEFAULT_MAX_SESSIONS: Final[int] = 32
DEFAULT_MAX_TOTAL_BYTES: Final[int] = 8 * 1024 * 1024
DEFAULT_MAX_EVENT_BYTES: Final[int] = 1 * 1024 * 1024
DEFAULT_MAX_REPLY_BYTES: Final[int] = 2 * 1024 * 1024
EVENT_GAP_REASON: Final[str] = "event_gap"
# JSON-RPC response wrapper + EventBatch envelope + trailing newline overhead.
_BATCH_FRAMING_OVERHEAD_BYTES: Final[int] = 256


def event_gap(
    session_id: str, *, after_event_id: int, oldest_event_id: int | None
) -> RequestFailure:
    """Signal that ``after_event_id`` cannot be replayed contiguously."""
    return RequestFailure(
        ProtocolErrorCode.STALE_CURSOR,
        f"Events after {after_event_id} are no longer retained for session {session_id}",
        {
            "reason": EVENT_GAP_REASON,
            "sessionId": session_id,
            "afterEventId": after_event_id,
            "oldestEventId": oldest_event_id,
        },
    )


def _serialized_replay_event(replay_event: ReplayEvent) -> bytes:
    """Encode the event as JSON wire bytes with the same encoder as the transports."""
    dumped = replay_event.model_dump(mode="json", by_alias=True)
    return json.dumps(dumped, separators=(",", ":")).encode()


@dataclass(frozen=True, slots=True)
class _BufferedEvent:
    event_id: int
    method: str
    encoded: bytes

    @property
    def byte_size(self) -> int:
        return len(self.encoded)


@dataclass(slots=True)
class _SessionBuffer:
    root_session_id: str
    events: deque[_BufferedEvent]
    # Snapshot or omission watermark established before the next retained event.
    baseline_event_id: int | None = None
    total_bytes: int = 0

    @property
    def oldest_event_id(self) -> int | None:
        return self.events[0].event_id if self.events else None

    @property
    def latest_event_id(self) -> int | None:
        return self.events[-1].event_id if self.events else self.baseline_event_id


class EventReplayBuffer:
    """Bounded per-session replay ring buffer scoped to one ``AppServer``."""

    def __init__(
        self,
        *,
        max_events_per_session: int = DEFAULT_MAX_EVENTS_PER_SESSION,
        max_sessions: int = DEFAULT_MAX_SESSIONS,
        max_total_bytes: int = DEFAULT_MAX_TOTAL_BYTES,
        max_event_bytes: int = DEFAULT_MAX_EVENT_BYTES,
        max_reply_bytes: int = DEFAULT_MAX_REPLY_BYTES,
    ) -> None:
        if max_events_per_session < 1:
            raise ValueError("max_events_per_session must be >= 1")
        if max_sessions < 1:
            raise ValueError("max_sessions must be >= 1")
        if max_total_bytes < 1 or max_event_bytes < 1 or max_reply_bytes < 1:
            raise ValueError("byte budgets must be >= 1")
        self._max_events_per_session = max_events_per_session
        self._max_sessions = max_sessions
        self._max_total_bytes = max_total_bytes
        self._reply_framing_bytes = (
            _BATCH_FRAMING_OVERHEAD_BYTES
            if max_reply_bytes > _BATCH_FRAMING_OVERHEAD_BYTES
            else 0
        )
        max_reply_event_bytes = max(1, max_reply_bytes - self._reply_framing_bytes)
        self._max_event_bytes = min(
            max_event_bytes, max_total_bytes, max_reply_event_bytes
        )
        self._max_reply_bytes = max_reply_bytes
        self._sessions: OrderedDict[str, _SessionBuffer] = OrderedDict()
        self._total_bytes = 0

    @property
    def total_bytes(self) -> int:
        """Current total retained replay bytes across all sessions."""
        return self._total_bytes

    def register_session(
        self,
        session_id: str,
        *,
        baseline_event_id: int,
        root_session_id: str | None = None,
    ) -> None:
        """Record a session's attach watermark before post-attach events arrive."""
        effective_root = root_session_id or session_id
        bucket = self._sessions.get(session_id)
        if bucket is not None:
            bucket.root_session_id = effective_root
            latest = bucket.latest_event_id
            if latest is None or baseline_event_id > latest:
                # Authoritative snapshot is ahead of our retained tip: drop the
                # uncovered interval and adopt the snapshot watermark.
                self._clear_bucket(bucket)
                bucket.baseline_event_id = baseline_event_id
            self._sessions.move_to_end(session_id)
            return
        self._sessions[session_id] = _SessionBuffer(
            root_session_id=effective_root,
            events=deque(),
            baseline_event_id=baseline_event_id,
        )
        self._evict_excess_sessions(protected_session_id=effective_root)

    def record(
        self,
        method: str,
        params: EventNotificationParams,
        *,
        root_session_id: str | None = None,
    ) -> None:
        """Append a sequenced post-projection notification (``event_id >= 1``)."""
        if params.event_id <= 0:
            return
        session_id = params.session_id
        effective_root = root_session_id or session_id
        bucket = self._sessions.get(session_id)
        if bucket is None:
            bucket = _SessionBuffer(root_session_id=effective_root, events=deque())
            self._sessions[session_id] = bucket
            self._evict_excess_sessions(protected_session_id=effective_root)
            if session_id not in self._sessions:
                return
        else:
            bucket.root_session_id = effective_root
            self._sessions.move_to_end(session_id)

        latest_id = bucket.latest_event_id
        if latest_id is not None and params.event_id <= latest_id:
            return

        wire_params: dict[str, JsonValue] = params.model_dump(
            mode="json", by_alias=True
        )
        replay_event = ReplayEvent(
            event_id=params.event_id,
            session_id=session_id,
            method=method,
            params=wire_params,
        )
        encoded = _serialized_replay_event(replay_event)
        if len(encoded) > self._max_event_bytes:
            # Oversized payload: keep live delivery untouched, clear pre-gap
            # events, and advance the watermark so replay across this omission
            # fails closed with event_gap.
            self._clear_bucket(bucket)
            bucket.baseline_event_id = params.event_id
            return

        if latest_id is not None and params.event_id > latest_id + 1:
            # Discontinuity in the incoming sequence: drop pre-gap events so
            # the retained deque stays strictly contiguous.
            self._clear_bucket(bucket)
            bucket.baseline_event_id = params.event_id - 1

        while len(bucket.events) >= self._max_events_per_session:
            self._pop_oldest(bucket)

        buffered = _BufferedEvent(
            event_id=params.event_id, method=method, encoded=encoded
        )
        bucket.events.append(buffered)
        bucket.total_bytes += buffered.byte_size
        self._total_bytes += buffered.byte_size
        self._evict_excess_bytes(
            protected_session_id=effective_root, active_session_id=session_id
        )

    def discard_root(self, root_session_id: str) -> None:
        """Drop retained events for a session and any children rooted at it."""
        to_remove = [
            sid
            for sid, bucket in self._sessions.items()
            if root_session_id in {sid, bucket.root_session_id}
        ]
        for sid in to_remove:
            self._remove_session(sid)

    def clear(self) -> None:
        """Drop all retained events."""
        self._sessions.clear()
        self._total_bytes = 0

    def read(
        self, params: EventsReadParams, *, attached_root_id: str | None
    ) -> EventBatch:
        """Serve single-session ``events/read`` with strict scoping and gap checks."""
        filters = params.filters
        if filters.root_session_ids:
            raise RequestFailure(
                ProtocolErrorCode.INVALID_PARAMS,
                "filters.rootSessionIds is not supported; pass a single session in "
                "filters.sessionIds or omit it for the attached root",
            )
        if filters.parent_session_ids:
            raise RequestFailure(
                ProtocolErrorCode.INVALID_PARAMS,
                "filters.parentSessionIds is not supported; pass a single session in "
                "filters.sessionIds or omit it for the attached root",
            )
        if len(filters.session_ids) > 1:
            raise RequestFailure(
                ProtocolErrorCode.INVALID_PARAMS,
                "events/read supports at most one session in filters.sessionIds",
            )

        if len(filters.session_ids) == 1:
            target_session_id = filters.session_ids[0]
        elif attached_root_id is None:
            if params.after_event_id is not None:
                raise RequestFailure(
                    ProtocolErrorCode.INVALID_PARAMS,
                    "afterEventId requires an attached session or filters.sessionIds",
                )
            return EventBatch()
        else:
            target_session_id = attached_root_id

        return self._read_single_session(
            target_session_id,
            after_event_id=params.after_event_id,
            batch_size=params.batch_size,
            event_types=set(filters.event_types),
        )

    def _read_single_session(
        self,
        session_id: str,
        *,
        after_event_id: int | None,
        batch_size: int,
        event_types: set[str],
    ) -> EventBatch:
        bucket = self._sessions.get(session_id)
        if bucket is None:
            if after_event_id is not None:
                raise event_gap(
                    session_id, after_event_id=after_event_id, oldest_event_id=None
                )
            return EventBatch()

        oldest = bucket.oldest_event_id
        if after_event_id is not None:
            if oldest is not None:
                latest = bucket.events[-1].event_id
                if after_event_id + 1 < oldest or after_event_id > latest:
                    raise event_gap(
                        session_id,
                        after_event_id=after_event_id,
                        oldest_event_id=oldest,
                    )
            elif (
                bucket.baseline_event_id is None
                or after_event_id != bucket.baseline_event_id
            ):
                raise event_gap(
                    session_id, after_event_id=after_event_id, oldest_event_id=None
                )

        matched: list[_BufferedEvent] = []
        reply_bytes = self._reply_framing_bytes
        has_more = False
        for event in bucket.events:
            if after_event_id is not None and event.event_id <= after_event_id:
                continue
            if not _matches(event, event_types=event_types):
                continue
            next_bytes = reply_bytes + event.byte_size + (1 if matched else 0)
            if len(matched) == batch_size or (
                matched and next_bytes > self._max_reply_bytes
            ):
                has_more = True
                break
            matched.append(event)
            reply_bytes = next_bytes

        return EventBatch(
            events=[
                ReplayEvent.model_validate(json.loads(event.encoded))
                for event in matched
            ],
            oldest_event_id=oldest,
            has_more=has_more,
        )

    def _clear_bucket(self, bucket: _SessionBuffer) -> None:
        self._total_bytes -= bucket.total_bytes
        bucket.total_bytes = 0
        bucket.events.clear()

    def _pop_oldest(self, bucket: _SessionBuffer) -> None:
        evicted = bucket.events.popleft()
        bucket.total_bytes -= evicted.byte_size
        self._total_bytes -= evicted.byte_size
        bucket.baseline_event_id = max(bucket.baseline_event_id or 0, evicted.event_id)

    def _remove_session(self, session_id: str) -> None:
        bucket = self._sessions.pop(session_id, None)
        if bucket is not None:
            self._total_bytes -= bucket.total_bytes

    def _evict_excess_sessions(self, *, protected_session_id: str) -> None:
        while len(self._sessions) > self._max_sessions:
            victim = next(
                (sid for sid in self._sessions if sid != protected_session_id),
                next(iter(self._sessions)),
            )
            self._remove_session(victim)

    def _evict_excess_bytes(
        self, *, protected_session_id: str, active_session_id: str
    ) -> None:
        if self._total_bytes <= self._max_total_bytes:
            return
        # First drop oldest non-protected sessions in LRU order.
        for sid in list(self._sessions):
            if self._total_bytes <= self._max_total_bytes:
                return
            if sid in {protected_session_id, active_session_id}:
                continue
            self._remove_session(sid)
        # Next trim the protected root if it is distinct from the active session.
        if (
            self._total_bytes > self._max_total_bytes
            and protected_session_id != active_session_id
        ):
            protected = self._sessions.get(protected_session_id)
            if protected is not None:
                while protected.events and self._total_bytes > self._max_total_bytes:
                    self._pop_oldest(protected)
        # Finally trim the active session's oldest events, keeping its newest.
        active = self._sessions.get(active_session_id)
        if active is not None:
            while len(active.events) > 1 and self._total_bytes > self._max_total_bytes:
                self._pop_oldest(active)


def _matches(event: _BufferedEvent, *, event_types: set[str]) -> bool:
    return not event_types or event.method in event_types


__all__ = [
    "DEFAULT_MAX_EVENTS_PER_SESSION",
    "DEFAULT_MAX_EVENT_BYTES",
    "DEFAULT_MAX_REPLY_BYTES",
    "DEFAULT_MAX_SESSIONS",
    "DEFAULT_MAX_TOTAL_BYTES",
    "EVENT_GAP_REASON",
    "EventReplayBuffer",
    "event_gap",
]
