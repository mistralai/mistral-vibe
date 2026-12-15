"""Follow one open root Session, whether or not a client is subscribed.

A Session's adapter owns one ``SessionFollower`` from its open to its close.
It hears every update of the root Session (not its subagents) once, however
many clients follow the Session, and none, and reports it to the consumers
registered on it:

- each history entry when it first appears, and once more when it completes
  if it was still in progress then;
- each Turn end, once;
- a history reset, when entries were removed (an in-place rewind).

A consumer is called synchronously, in the order updates arrive, and must not
block: it updates its own state, and starts a task of its own for slow work.
A consumer that raises is logged and skipped; the follower and the Session's
event stream go on. The follower never keeps the Session open or busy.
"""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable, Iterable, Iterator, Mapping, Sequence
import contextlib
from dataclasses import dataclass, field
import logging
from pathlib import Path
from typing import Any, Final, Protocol, cast

from pydantic import TypeAdapter, ValidationError

from mistralai_vibe_local_harness.session_protocol import (
    JsonObject,
    PublicTurn as HarnessPublicTurn,
    SessionReadParams as HarnessSessionReadParams,
    SessionReadResult,
)
from mistralai_vibe_local_harness.vibe._history import (
    EntrySkeleton,
    HistoryEntries,
    StoredHistoryChunk,
    chunks_by_digest,
    entry_ids,
    history_skeletons,
    history_window,
    rebuilt_history,
    same_chunks,
    turn_start,
)
from vibe.app_server._session_projection import interrupted_by_user
from vibe.app_server._unified_history_projection import (
    project_history_entry,
    project_raw_history_entry,
)
from vibe.app_server.models import (
    OpenCallbackState,
    PublicCallbackEntry,
    PublicHistoryEntry,
    PublicTurn,
)

logger = logging.getLogger(__name__)


@dataclass(frozen=True, slots=True)
class EndedTurn:
    """A root Turn that ended."""

    turn_id: str
    turn: PublicTurn | None
    """The Turn in its final status. None when its final status was never
    published: on the direct path, a queued Turn can start in the same update
    that ends the one before it. The Session API path always has it."""
    stopped_by_user: bool = False


@dataclass(frozen=True, slots=True)
class FollowedProcess:
    process_id: str
    command: str
    status: str
    exit_code: int | None


@dataclass(frozen=True, slots=True)
class FollowedSessionState:
    """What a root Session's state says of whether it needs its user."""

    # The status's type: ``idle``, ``running``, ``blocked``, ``failed`` or
    # ``archived``.
    status: str
    # The root Session's own open callbacks, waiting on an answer: not its
    # subagents'.
    open_callback_ids: frozenset[str]
    # Not compared: a process changing is no change of whether the session
    # needs its user.
    processes: tuple[FollowedProcess, ...] = field(default=(), compare=False)


class SessionFollowerConsumer:
    """What a consumer of a ``SessionFollower`` hears. Override what you need.

    Every method is called synchronously and must not block or await.
    """

    def entry_reported(self, entry: PublicHistoryEntry) -> None:
        """A root history entry appeared, or completed.

        An entry is reported when it first appears, whatever its
        ``generation_status``, and once more when it reaches ``completed`` if
        it was still ``in_progress`` then. Updates in between (streamed text,
        a running tool's output) are not reported. A completed assistant
        message is a ``PublicMessageEntry`` with ``role == "assistant"``; a
        completed tool call is a ``PublicEffectEntry`` whose ``state`` carries
        its output; a compaction is a ``PublicCheckpointEntry`` with
        ``kind == "compaction"``.

        Entries already in the history when the Session opened, or when the
        consumer registered, are not reported: read them yourself, and tell
        entries apart by ID, as an entry can be both in that read and reported.
        The follower starts in the background: the entries of a Turn that
        started or ended between the open and its first read are reported
        then, so a consumer can hear an entry it read already.
        The same holds around a history reset: an entry the rewind itself added
        can be reported just before or just after it.
        """

    def turn_ended(self, ended: EndedTurn) -> None:
        """A root Turn ended: it reached a final status, or a newer Turn
        replaced it while it was still in progress. Reported once per Turn.

        After a start that had to be retried, the latest Turn is reported
        even if it ended before the Session opened: the follower cannot tell
        it from one that ended while it could not follow.
        """

    def callback_opened(self, callback: PublicCallbackEntry) -> None:
        """An approval or a question of the root Session opened: it waits on
        the user. Reported once per callback; one already open when the
        follower started is not, until a callback catch-up finds it.
        """

    def callback_resolved(self, callback_id: str) -> None:
        """A root callback reported opened closed: answered, cancelled, or its
        Turn ended. Reported once, only for a callback reported opened.
        """

    def callback_settled(self, callback: PublicCallbackEntry) -> None:
        """A root callback reached a terminal state (answered, cancelled, or
        expired), whether or not it was previously reported opened.
        """

    def history_reset(self) -> None:
        """Root history entries were removed (an in-place rewind), or the
        follower could not follow every update and read the Session again.

        Entries reported before may be gone, and some may have changed without
        being reported. Read the history again to recount; entries reported
        from now on are new or completed after the reset.
        """

    def state_updated(self, state: FollowedSessionState) -> None:
        """The root Session's state was updated. Reported on every update,
        changed or not: compare with the last one to tell a change.
        """


@dataclass(frozen=True, slots=True)
class SessionAtOpen:
    """What the adapter saw of the Session as it opened, before any client
    could act on it.
    """

    ended_turn_id: str | None
    """The latest Turn, if it had ended then; None when it was in progress or
    the Session had none."""


class SessionFollowerFeed(Protocol):
    """Where a follower hears the root Session's updates: one per runtime path."""

    async def start(self, follower: SessionFollower) -> None:
        """Take the Session's current state as the baseline, then follow it."""
        ...

    async def history_rewound(self) -> None:
        """The adapter rewound the Session in place."""
        ...

    async def close(self) -> None:
        """Stop following. Never raises."""
        ...


class SessionFollower:
    """Reports the updates of one open root Session to its consumers."""

    def __init__(self, session_id: str) -> None:
        self.session_id = session_id
        self._consumers: list[SessionFollowerConsumer] = []
        self._feed: SessionFollowerFeed | None = None
        self._starting: asyncio.Task[None] | None = None
        self._retrying_start = False
        self._at_open: SessionAtOpen | None = None
        # Whether the feed has started, and whether a rewind landed before.
        self._started = False
        self._rewound_before_start = False
        self._resets_reported = 0
        self._rewinds: set[asyncio.Task[None]] = set()
        self._closed = False
        # The latest Turn ends reported, so a Turn is reported once.
        self._ended_turns: dict[str, None] = {}
        # The root callbacks reported opened and not yet resolved.
        self._opened_callbacks: dict[str, None] = {}
        # Every close seen, reported or not: a replayed open, or a catch-up
        # whose read predates the close, does not report it opened again.
        self._closed_callbacks: dict[str, None] = {}

    def add_consumer(self, consumer: SessionFollowerConsumer) -> Callable[[], None]:
        """Register ``consumer`` for the updates from now on.

        Returns the function that unregisters it; calling it twice is harmless.
        """
        self._consumers.append(consumer)

        def remove() -> None:
            if consumer in self._consumers:
                self._consumers.remove(consumer)

        return remove

    def start(
        self, feed: SessionFollowerFeed, *, at_open: SessionAtOpen | None = None
    ) -> asyncio.Future[None]:
        """Follow the Session through ``feed``, once, in the background.

        The Session's open does not wait for the feed's first read. The result
        resolves once that first attempt is over, whether it succeeded or not;
        only tests wait for it.

        ``at_open`` tells what the Session looked like as it opened. The
        latest Turn the first read finds, if it is not the one that had ended
        at open, started or ended after the open, before the read: its entries
        so far and, once it ended, its end are reported. Without ``at_open``,
        the first read stands for the Session at open. A rewind that lands
        before the feed has started is followed once it has: consumers get a
        history reset, and the latest Turn the read finds is not reported.

        A failed start is tried again in the background, with growing waits,
        until it succeeds or the follower closes. Once a retry succeeds,
        consumers get a history reset: the history may have changed meanwhile,
        a rewind included, without them hearing of it.
        """
        loop = asyncio.get_running_loop()
        first_attempt: asyncio.Future[None] = loop.create_future()
        if self._feed is not None or self._closed:
            first_attempt.set_result(None)
            return first_attempt
        self._feed = feed
        self._at_open = at_open
        task = asyncio.create_task(
            self._start(feed, first_attempt),
            name=f"vibe-session-follower-start-{self.session_id}",
        )
        self._starting = task
        task.add_done_callback(lambda _task: _settle(first_attempt))
        return first_attempt

    async def _start(
        self, feed: SessionFollowerFeed, first_attempt: asyncio.Future[None]
    ) -> None:
        try:
            await feed.start(self)
        except Exception:
            logger.warning(
                "The Session follower could not start; retrying",
                extra={"session_id": self.session_id},
                exc_info=True,
            )
        else:
            await self._started_with(feed)
            return
        finally:
            _settle(first_attempt)
        await self._start_again(feed)

    async def _start_again(self, feed: SessionFollowerFeed) -> None:
        self._retrying_start = True
        delay = _START_RETRY_SECONDS
        while not self._closed:
            await asyncio.sleep(delay)
            delay = min(delay * 2, _START_RETRY_MAX_SECONDS)
            try:
                await feed.start(self)
            except Exception:
                continue
            await self._started_with(feed)
            return

    async def _started_with(self, feed: SessionFollowerFeed) -> None:
        """The feed started: catch up with what happened while it was starting.

        A rewind that landed meanwhile was not followed: the feed's read may
        predate it. The feed follows it now, and consumers get a history
        reset, once. After a retried start, they get one too: the history may
        have changed while the follower could not follow.
        """
        self._started = True
        if self._closed:
            return
        resets = self._resets_reported
        if self._rewound_before_start:
            await self._follow_rewind(feed)
        elif not self._retrying_start:
            return
        if not self._closed and self._resets_reported == resets:
            self.report_history_reset()

    def history_rewound(self) -> asyncio.Future[None]:
        """Tell the feed that the adapter rewound the Session in place.

        Call it as soon as the rewind lands. The follower owns what follows,
        from this call on: cancelling the caller, such as the client request
        that rewound, does not stop it; only ``close`` does. The caller need
        not wait: awaiting the result waits until the follower follows the
        rewound Session, which only tests need.
        """
        feed = self._feed
        if feed is None or self._closed or not self._started:
            if feed is not None and not self._closed:
                # A feed still starting follows the rewind once it has started.
                self._rewound_before_start = True
            done: asyncio.Future[None] = asyncio.get_running_loop().create_future()
            done.set_result(None)
            return done
        task = asyncio.create_task(
            self._follow_rewind(feed),
            name=f"vibe-session-follower-rewind-{self.session_id}",
        )
        self._rewinds.add(task)
        task.add_done_callback(self._rewinds.discard)
        return asyncio.shield(task)

    async def _follow_rewind(self, feed: SessionFollowerFeed) -> None:
        try:
            await feed.history_rewound()
        except asyncio.CancelledError:
            # Only ``close`` cancels it: whoever waits on the rewind sees it end.
            if not self._closed:
                raise
        except Exception:
            logger.exception(
                "The Session follower could not follow a rewind",
                extra={"session_id": self.session_id},
            )

    async def close(self) -> None:
        self._closed = True
        self._consumers.clear()
        starting, self._starting = self._starting, None
        tasks = [*self._rewinds, *([starting] if starting is not None else [])]
        for task in tasks:
            task.cancel()
        for task in tasks:
            with contextlib.suppress(BaseException):
                await task
        feed, self._feed = self._feed, None
        if feed is not None:
            await feed.close()

    def report_entries(self, entries: Iterable[PublicHistoryEntry]) -> None:
        """For feeds: entries that appeared, or completed."""
        for entry in entries:
            for consumer in tuple(self._consumers):
                try:
                    consumer.entry_reported(entry)
                except Exception:
                    logger.exception(
                        "A Session follower consumer failed on an entry",
                        extra={"session_id": self.session_id},
                    )

    def turn_end_reported(self, turn_id: str) -> bool:
        """For feeds: whether this Turn's end was already reported or seen."""
        return turn_id in self._ended_turns

    def mark_turn_ended(self, turn_id: str) -> None:
        """For feeds: a Turn whose end must not be reported."""
        self._ended_turns[turn_id] = None
        while len(self._ended_turns) > _REMEMBERED_TURN_ENDS:
            del self._ended_turns[next(iter(self._ended_turns))]

    def reports_baseline_turn(self, turn_id: str) -> bool:
        """For feeds: whether the latest Turn the feed's first read found is
        reported, its entries so far and its end once it ended.

        At the first start, a Turn other than the one that had ended at open
        started or ended after the open, before the read. At a retry, the
        latest Turn may have ended while the follower could not follow: it is
        reported, once. Otherwise the Turn had ended before the Session opened:
        its end is not reported.
        """
        if self._rewound_before_start:
            # The read shows the history the rewind left: its latest Turn
            # ended before the open. Consumers recount on the history reset.
            return False
        if self._retrying_start:
            return True
        at_open = self._at_open
        return at_open is not None and turn_id != at_open.ended_turn_id

    def baseline_turn_ended(self, ended: EndedTurn) -> None:
        """For feeds: the latest Turn had ended when the feed started.

        Reported once if ``reports_baseline_turn`` says so; otherwise only
        remembered, so a later update showing it does not report it.
        """
        if self.reports_baseline_turn(ended.turn_id):
            self.report_turn_end(ended)
        else:
            self.mark_turn_ended(ended.turn_id)

    def report_turn_end(self, ended: EndedTurn) -> None:
        """For feeds: a Turn ended. A Turn already reported is not reported again."""
        if self.turn_end_reported(ended.turn_id):
            return
        self.mark_turn_ended(ended.turn_id)
        for consumer in tuple(self._consumers):
            try:
                consumer.turn_ended(ended)
            except Exception:
                logger.exception(
                    "A Session follower consumer failed on a Turn end",
                    extra={"session_id": self.session_id},
                )

    def report_state(self, state: FollowedSessionState) -> None:
        """For feeds: the root Session's state was updated."""
        for consumer in tuple(self._consumers):
            try:
                consumer.state_updated(state)
            except Exception:
                logger.exception(
                    "A Session follower consumer failed on a state update",
                    extra={"session_id": self.session_id},
                )

    def report_callback_opened(self, raw: object, roots: Sequence[Path]) -> None:
        """For feeds: a root callback, in the Runtime's shape, opened."""
        if not isinstance(raw, Mapping) or raw.get("sessionId") != self.session_id:
            return
        callback_id = raw.get("callbackId")
        # One already reported, or closed: a replayed open reports nothing.
        if (
            not isinstance(callback_id, str)
            or callback_id in self._opened_callbacks
            or callback_id in self._closed_callbacks
        ):
            return
        try:
            callback = project_history_entry(raw, roots)
        except Exception:
            logger.warning(
                "The Session follower could not read a callback",
                extra={"session_id": self.session_id},
                exc_info=True,
            )
            return
        if not isinstance(callback, PublicCallbackEntry):
            return
        self._report_opened(callback)

    def report_callback_resolved(self, raw: object, roots: Sequence[Path] = ()) -> None:
        """For feeds: a root callback, in the Runtime's shape, closed."""
        if not isinstance(raw, Mapping) or raw.get("sessionId") != self.session_id:
            return
        callback_id = raw.get("callbackId")
        if not isinstance(callback_id, str):
            return
        if callback_id in self._opened_callbacks:
            self._report_closed(callback_id)
        else:
            _remember(self._closed_callbacks, callback_id)
        try:
            callback = project_history_entry(raw, roots)
        except Exception:
            logger.warning(
                "The Session follower could not read a settled callback",
                extra={"session_id": self.session_id},
                exc_info=True,
            )
            return
        if not isinstance(callback, PublicCallbackEntry) or isinstance(
            callback.state, OpenCallbackState
        ):
            return
        for consumer in tuple(self._consumers):
            try:
                consumer.callback_settled(callback)
            except Exception:
                logger.exception(
                    "A Session follower consumer failed on a settled callback",
                    extra={"session_id": self.session_id},
                )

    async def catch_up_callbacks(
        self, read_open: Callable[[], Awaitable[Sequence[PublicCallbackEntry]]]
    ) -> list[PublicCallbackEntry]:
        """Report the opens and closes of root callbacks the feed may have
        missed, from ``read_open``, a read of those open now: after a history
        reset, or as a session opens. One open and never reported opened is
        reported opened; one reported opened and no longer open is reported
        closed. One the feed reports opened while the read is in flight may
        not show in it, and one it reports closed meanwhile may still show:
        both stay as the feed reported them. Raises what ``read_open`` raises.

        Returns the root callbacks the read found that are open as far as the
        follower knows now, reported before or just now: a consumer that
        joined after one was reported can catch up on it.
        """
        known = list(self._opened_callbacks)
        open_now = [
            callback
            for callback in await read_open()
            if callback.session_id == self.session_id
        ]
        if self._closed:
            return []
        open_ids = {callback.callback_id for callback in open_now}
        for callback_id in known:
            if callback_id not in open_ids and callback_id in self._opened_callbacks:
                self._report_closed(callback_id)
        for callback in open_now:
            if (
                callback.callback_id not in self._opened_callbacks
                and callback.callback_id not in self._closed_callbacks
            ):
                self._report_opened(callback)
        return [
            callback
            for callback in open_now
            if callback.callback_id in self._opened_callbacks
        ]

    def _report_opened(self, callback: PublicCallbackEntry) -> None:
        _remember(self._opened_callbacks, callback.callback_id)
        for consumer in tuple(self._consumers):
            try:
                consumer.callback_opened(callback)
            except Exception:
                logger.exception(
                    "A Session follower consumer failed on a callback",
                    extra={"session_id": self.session_id},
                )

    def _report_closed(self, callback_id: str) -> None:
        del self._opened_callbacks[callback_id]
        _remember(self._closed_callbacks, callback_id)
        for consumer in tuple(self._consumers):
            try:
                consumer.callback_resolved(callback_id)
            except Exception:
                logger.exception(
                    "A Session follower consumer failed on a closed callback",
                    extra={"session_id": self.session_id},
                )

    def report_history_reset(self) -> None:
        """For feeds: entries were removed."""
        self._resets_reported += 1
        for consumer in tuple(self._consumers):
            try:
                consumer.history_reset()
            except Exception:
                logger.exception(
                    "A Session follower consumer failed on a history reset",
                    extra={"session_id": self.session_id},
                )


def _remember(callbacks: dict[str, None], callback_id: str) -> None:
    """Remember a callback, forgetting the oldest beyond the cap."""
    callbacks[callback_id] = None
    while len(callbacks) > _REMEMBERED_CALLBACKS:
        del callbacks[next(iter(callbacks))]


class EntryLedger:
    """Which entries a feed has seen, and whether each was completed.

    Keyed by whatever ID the feed reads: a raw Runtime entry's or a public one's.
    """

    def __init__(self) -> None:
        self._completed: dict[str, bool] = {}

    def reset(self, entries: Iterable[tuple[str, bool]]) -> None:
        self._completed = dict(entries)

    def keep(self, entry_ids: Iterable[str | None]) -> None:
        """Forget the entries that are gone."""
        kept = set(entry_ids)
        self._completed = {
            entry_id: completed
            for entry_id, completed in self._completed.items()
            if entry_id in kept
        }

    def absorb(self, other: EntryLedger) -> None:
        """Also hold what ``other`` recorded, completed if either says so."""
        for entry_id, completed in other._completed.items():
            self._completed[entry_id] = completed or self._completed.get(
                entry_id, False
            )

    def changed(self, entry_id: str, *, completed: bool) -> bool:
        """Record the entry; whether it is new or newly completed.

        A completion stays recorded: a stream that replays the entry's earlier,
        in-progress update does not make its completion new again.
        """
        previous = self._completed.get(entry_id)
        self._completed[entry_id] = completed or bool(previous)
        return previous is None or (completed and not previous)


class _ObservedSession(Protocol):
    """What the direct feed needs of the Runtime session."""

    @property
    def session_id(self) -> str: ...

    async def read(self, params: HarnessSessionReadParams) -> SessionReadResult: ...

    def observe_events(
        self,
        observer_id: str,
        observer: Callable[[JsonObject], None],
        *,
        places_notices: bool = True,
    ) -> object: ...

    def stop_observing_events(self, observer_id: str) -> None: ...


_OBSERVER_ID: Final = "vibe-session-follower"
_FULL_HISTORY: Final = 1_000_000
_HARNESS_TURN: Final = TypeAdapter(HarnessPublicTurn)


class RuntimeSessionFeed:
    """The direct path: the Runtime session's own events, through an observer.

    Each root update carries the whole state. An entry is projected only when it
    is new or newly completed; one whose object did not change is skipped. The
    observer runs inside the Runtime's publish, so it never raises.
    """

    def __init__(
        self,
        session: _ObservedSession,
        *,
        display_roots: Callable[[], Sequence[Path]],
        public_turn: Callable[[object], PublicTurn],
        rewrite_resolved_callback: Callable[[object], object] | None = None,
    ) -> None:
        self._session = session
        self._display_roots = display_roots
        self._public_turn = public_turn
        self._rewrite_resolved_callback = rewrite_resolved_callback
        self._follower: SessionFollower | None = None
        # The root's raw entries as last published, and which were completed.
        self._raw_prefix: tuple[StoredHistoryChunk, ...] = ()
        self._raw_entries: list[JsonObject] = []
        self._chunks: dict[str, StoredHistoryChunk] = {}
        self._ledger = EntryLedger()
        self._latest_turn_id: str | None = None
        self._latest_turn_in_progress = False
        self._closed = False

    async def start(self, follower: SessionFollower) -> None:
        session_id = self._session.session_id
        read = await self._session.read(
            HarnessSessionReadParams(session_id=session_id, history_limit=_FULL_HISTORY)
        )
        state = read.snapshot.state
        self._raw_prefix, self._raw_entries = _split(state.history.entries)
        self._chunks = chunks_by_digest(state.history.entries)
        self._ledger.reset(
            (entry_id, status == "completed")
            for entry_id, *_, status in history_skeletons(state.history.entries)
            if entry_id is not None
        )
        if self._closed:
            return
        latest = state.latest_turn
        if latest is not None:
            self._latest_turn_id = latest.id
            self._latest_turn_in_progress = latest.status == "in_progress"
            if follower.reports_baseline_turn(latest.id):
                self._report_turn_entries(follower, state.history.entries, latest.id)
            if not self._latest_turn_in_progress:
                follower.baseline_turn_ended(
                    ended_turn(
                        latest.id,
                        latest.model_dump(mode="json", by_alias=True),
                        self._public_turn,
                    )
                )
        self._follower = follower
        follower.report_state(
            _own_state(
                state.session.status.type,
                state.active_callbacks,
                session_id,
                processes=_raw_processes([
                    process.model_dump(mode="json", by_alias=True)
                    for process in state.background_processes
                ]),
            )
        )
        # It shows nothing to anyone, so held notices wait for a client.
        self._session.observe_events(_OBSERVER_ID, self._observe, places_notices=False)

    def _report_turn_entries(
        self, follower: SessionFollower, raw_entries: Sequence[JsonObject], turn_id: str
    ) -> None:
        roots = self._display_roots()
        for raw in _turn_entries(raw_entries, turn_id):
            follower.report_entries(
                project_raw_history_entry(raw, roots, session_id=follower.session_id)
            )

    async def history_rewound(self) -> None:
        """Nothing to do: the update that removes entries says so."""

    async def close(self) -> None:
        self._closed = True
        self._follower = None
        with contextlib.suppress(Exception):
            self._session.stop_observing_events(_OBSERVER_ID)

    def _observe(self, event: JsonObject) -> None:
        follower = self._follower
        if follower is not None and event.get("type") == "callback_requested":
            follower.report_callback_opened(
                event.get("callback"), self._display_roots()
            )
            return
        if follower is not None and event.get("type") == "callback_resolved":
            raw_callback = event.get("callback")
            if self._rewrite_resolved_callback is not None:
                raw_callback = self._rewrite_resolved_callback(raw_callback)
            follower.report_callback_resolved(raw_callback, self._display_roots())
            return
        if follower is None or event.get("type") != "session_state_updated":
            return
        if event.get("sessionId") not in {None, follower.session_id}:
            return
        try:
            self._update(follower, event.get("state"), event.get("storedHistory"))
        except Exception:
            logger.exception(
                "The Session follower could not read an update",
                extra={"session_id": follower.session_id},
            )

    def _update(self, follower: SessionFollower, state: object, stored: object) -> None:
        if not isinstance(state, Mapping):
            return
        state = cast(Mapping[str, Any], state)
        history = state.get("history")
        raw_entries = history.get("entries") if isinstance(history, Mapping) else None
        reset = False
        if isinstance(raw_entries, list):
            page = cast(list[JsonObject], raw_entries)
            whole = rebuilt_history(page, stored, self._chunks)
            try:
                if whole is None:
                    # Chunks a reload sealed anew: entries only moved into
                    # them, so the page's are all that can have changed.
                    reset = self._update_entries(
                        follower, HistoryEntries(self._raw_prefix, page), removals=False
                    )
                else:
                    self._chunks = chunks_by_digest(whole)
                    reset = self._update_entries(follower, whole)
            except Exception:
                logger.exception(
                    "The Session follower could not read an update's history",
                    extra={"session_id": follower.session_id},
                )
        self._update_turn(follower, state.get("latestTurn"), reset=reset)
        followed = _followed_state(state, follower.session_id)
        if followed is not None:
            follower.report_state(followed)

    def _update_entries(
        self,
        follower: SessionFollower,
        history: Sequence[JsonObject],
        *,
        removals: bool = True,
    ) -> bool:
        """Report the entries this update added or completed; whether it
        removed entries.

        The Runtime replaces an entry instead of changing it, so an entry still
        the same object is skipped without being read. Entries are only ever
        appended, except when history is rewritten: then every entry in memory
        is read. A lazily loaded history's prefix stays on disk: its entries
        were settled when it was stored, so only their ids and status count.
        Without ``removals``, no entry is taken for removed.
        """
        previous_prefix, previous = self._raw_prefix, self._raw_entries
        prefix, raw_entries = _split(history)
        self._raw_prefix, self._raw_entries = prefix, raw_entries
        appended = (
            same_chunks(prefix, previous_prefix)
            and len(raw_entries) >= len(previous)
            and all(
                raw is old or _entry_id(raw) == _entry_id(old)
                for raw, old in zip(raw_entries, previous, strict=False)
            )
        )
        reset = False
        if not appended and removals:
            current = entry_ids(history)
            self._ledger.keep(current)
            # Streamed text a retry dropped is not history: only a completed
            # entry gone means entries were removed.
            reset = any(
                _completed(old) and _entry_id(old) not in current for old in previous
            ) or any(
                status == "completed" and entry_id not in current
                for entry_id, *_, status in _skeletons(previous_prefix)
            )
            if reset:
                follower.report_history_reset()
        changed: list[Mapping[str, Any]] = []
        for position, raw in enumerate(raw_entries):
            if appended and position < len(previous) and raw is previous[position]:
                continue
            entry_id = _entry_id(raw)
            if entry_id is None:
                continue
            if self._ledger.changed(entry_id, completed=_completed(raw)):
                changed.append(cast(Mapping[str, Any], raw))
        roots = self._display_roots()
        for raw in changed:
            follower.report_entries(
                project_raw_history_entry(raw, roots, session_id=follower.session_id)
            )
        return reset

    def _update_turn(
        self, follower: SessionFollower, raw_turn: object, *, reset: bool
    ) -> None:
        turn = (
            cast(Mapping[str, Any], raw_turn) if isinstance(raw_turn, Mapping) else None
        )
        if turn is not None and turn.get("sessionId") != follower.session_id:
            turn = None
        turn_id = turn.get("id") if turn is not None else None
        turn_id = turn_id if isinstance(turn_id, str) else None
        in_progress = turn is not None and turn.get("status") == "in_progress"
        previous_id = self._latest_turn_id
        if (
            previous_id is not None
            and self._latest_turn_in_progress
            and turn_id != previous_id
        ):
            # A queued Turn can start in the update that ends the one before:
            # the ended Turn's final state is never published.
            follower.report_turn_end(EndedTurn(turn_id=previous_id, turn=None))
        self._latest_turn_id = turn_id
        self._latest_turn_in_progress = in_progress
        if turn is None or turn_id is None or in_progress:
            return
        if reset:
            # A rewind can leave an older Turn, long ended, as the latest.
            follower.mark_turn_ended(turn_id)
            return
        if follower.turn_end_reported(turn_id):
            return
        follower.report_turn_end(ended_turn(turn_id, turn, self._public_turn))


def ended_turn(
    turn_id: str, raw: object, public_turn: Callable[[object], PublicTurn]
) -> EndedTurn:
    """From a Runtime-format Turn; with no Turn, logged, when it cannot be read."""
    try:
        turn = _HARNESS_TURN.validate_python(raw)
        return EndedTurn(
            turn_id=turn_id,
            turn=public_turn(turn),
            stopped_by_user=interrupted_by_user(turn),
        )
    except (ValidationError, ValueError):
        logger.warning(
            "The Session follower could not read an ended Turn", exc_info=True
        )
        return EndedTurn(turn_id=turn_id, turn=None)


def _followed_state(
    state: Mapping[str, Any], session_id: str
) -> FollowedSessionState | None:
    """The status and own open callbacks of a state in the Runtime's shape."""
    session = state.get("session")
    status = session.get("status") if isinstance(session, Mapping) else None
    status_type = status.get("type") if isinstance(status, Mapping) else None
    if not isinstance(status_type, str):
        return None
    callbacks = state.get("activeCallbacks")
    processes = state.get("backgroundProcesses")
    return _own_state(
        status_type,
        callbacks if isinstance(callbacks, list) else [],
        session_id,
        processes=_raw_processes(processes if isinstance(processes, list) else []),
    )


def _raw_processes(processes: Sequence[object]) -> tuple[FollowedProcess, ...]:
    return tuple(
        FollowedProcess(
            process_id=process_id,
            command=command,
            status=status,
            exit_code=exit_code if isinstance(exit_code, int) else None,
        )
        for process in processes
        if isinstance(process, Mapping)
        and isinstance(process_id := process.get("processId"), str)
        and isinstance(command := process.get("command"), str)
        and isinstance(status := process.get("status"), str)
        and (
            (exit_code := process.get("exitCode")) is None or isinstance(exit_code, int)
        )
    )


def _own_state(
    status_type: str,
    callbacks: Sequence[object],
    session_id: str,
    *,
    processes: tuple[FollowedProcess, ...] = (),
) -> FollowedSessionState:
    return FollowedSessionState(
        status=status_type,
        open_callback_ids=frozenset(
            callback_id
            for callback in callbacks
            if isinstance(callback, Mapping)
            # One that names no session is the root's, as on the Session API
            # path.
            and callback.get("sessionId") in {None, session_id}
            and isinstance(callback_id := callback.get("callbackId"), str)
        ),
        processes=processes,
    )


_REMEMBERED_TURN_ENDS: Final = 256
_REMEMBERED_CALLBACKS: Final = 256
_START_RETRY_SECONDS: Final = 1.0
_START_RETRY_MAX_SECONDS: Final = 60.0


def _settle(future: asyncio.Future[None]) -> None:
    if not future.done():
        future.set_result(None)


def _split(
    entries: Sequence[JsonObject],
) -> tuple[tuple[StoredHistoryChunk, ...], list[JsonObject]]:
    if isinstance(entries, HistoryEntries):
        return entries.prefix, entries.tail
    return (), list(entries)


def _skeletons(prefix: tuple[StoredHistoryChunk, ...]) -> Iterator[EntrySkeleton]:
    for chunk in prefix:
        yield from chunk.skeleton


def _turn_entries(entries: Sequence[JsonObject], turn_id: str) -> Iterator[JsonObject]:
    """The entries of ``turn_id``, reading only the stored chunks that hold them."""
    start = turn_start(entries, turn_id)
    if start is None:
        return
    for raw in history_window(entries, len(entries) - start):
        if isinstance(raw, Mapping) and raw.get("turnId") == turn_id:
            yield raw


def _entry_id(raw: object) -> str | None:
    entry_id = (
        cast(Mapping[str, Any], raw).get("id") if isinstance(raw, Mapping) else None
    )
    return entry_id if isinstance(entry_id, str) else None


def _completed(raw: object) -> bool:
    return (
        isinstance(raw, Mapping)
        and cast(Mapping[str, Any], raw).get("generationStatus") == "completed"
    )


__all__ = [
    "EndedTurn",
    "EntryLedger",
    "FollowedSessionState",
    "RuntimeSessionFeed",
    "SessionAtOpen",
    "SessionFollower",
    "SessionFollowerConsumer",
    "SessionFollowerFeed",
    "ended_turn",
]
