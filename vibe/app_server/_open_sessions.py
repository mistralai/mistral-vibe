"""The sessions every channel of this process has open.

A multiplexed app server opens each session on its own channel, with its own
session Host. Requests targeting a session another channel holds — whether
client RPCs or peer-tool calls — go through ``answer_held`` to the channel
holding it, parked ones included. A setting written without a session reaches
the open ones through ``reload_config_files``.
A session whose channel closed mid-turn, or that the server reopened for its
scheduled loops, is parked here, still running, until a channel resumes it or
nothing keeps it running.

Titles are per process too: one title lock per session, and the open session
that generates its titles, so a rename from any channel stops that session's
titler and writes under the same lock.

On the shared app server, only the channel holding a session writes to it
(``enforce_ownership``, ``_session_ownership``): another channel, or another
process asking through ``answer_held``, is refused, and so is a second open of
a session a channel holds, before it reaches the store.
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Callable, Iterator, Sequence
import contextlib
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
import functools
import logging
from typing import TYPE_CHECKING, Any, Literal, Protocol, runtime_checkable

from vibe.app_server._session_ownership import (
    HolderLabel,
    SessionHolder,
    held_by_another_connection,
    is_write,
    no_holder,
)
from vibe.app_server._stored_session_changes import StoredSessionChanges

if TYPE_CHECKING:
    from vibe.app_server._cut_sessions import CutSessions
    from vibe.app_server._dispatch import RequestFailure
    from vibe.app_server._session_backend_port import SessionBackend
    from vibe.app_server._unified_permissions import SavedGrant


class OpenSessionHost(Protocol):
    async def reload_config_files(self) -> None:
        """Have every open session re-read the config files."""
        ...

    async def config_rules_revoked(self, rules: Sequence[SavedGrant]) -> None:
        """Have every open session re-read the config files, and forget the
        calls its answers that saved one of ``rules`` remembered.
        """
        ...

    def open_selection(self, session_id: str) -> tuple[str, str] | None:
        """The agent and policy the session runs now; None when this Host does
        not hold it open.
        """
        ...

    def open_session_ids(self) -> dict[str, str]:
        """By each id a session this Host holds open has had, its id now: a
        ``/clear`` gives it a new one.
        """
        ...


logger = logging.getLogger(__name__)

_PARK_POLL_S = 0.5
# How long the exit waits for parked-session stops already under way.
_STOPPING_GRACE_S = 30.0


@runtime_checkable
class ExperimentsRefreshHost(Protocol):
    """Optional host fan-out for GrowthBook experiment refresh on auth changes."""

    def refresh_experiments_for_auth_change(self) -> None: ...


@runtime_checkable
class HoldingChannel(Protocol):
    async def answer_held(
        self,
        session_id: str,
        method: str,
        params: dict[str, Any],
        *,
        owner: tuple[str, str, str, str] | None = None,
    ) -> dict[str, Any] | None:
        """``method`` answered as this channel's client asking it would be;
        None when the channel does not hold the session.
        """
        ...


class OwnedChannel(Protocol):
    def holding_owner(self) -> tuple[str, str, str, str] | None:
        """The owner of the client that holds this channel; None for a
        channel no client holds, or one with no account.
        """
        ...

    def held_root(self) -> SessionBackend | None: ...


class ParkedSession(Protocol):
    def keeps_running(self) -> bool:
        """Whether a turn or scheduled loops still need the session open."""
        ...

    def runs_turn(self) -> bool: ...

    async def stop(self) -> None: ...

    def owner(self) -> tuple[str, str, str, str] | None:
        """The owner of the client that left it running; None without one."""
        ...

    def root(self) -> SessionBackend | None: ...


class TitleOwner(Protocol):
    """The open session that generates a session's titles."""

    def stop_titler(self) -> None:
        """Generate no more titles for the session; a call still running
        drops its result.
        """
        ...

    async def record_title_source(self, source: Literal["auto", "manual"]) -> None:
        """Record in the session's metadata who chose its current title.

        Called until the session's last metadata write at close, which keeps it.
        """
        ...


@dataclass(slots=True)
class _TitleLock:
    lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    # Holders and waiters: the lock is dropped once none is left.
    users: int = 0


class OpenSessions:  # noqa: PLR0904 - the process's one registry of open and parked sessions
    def __init__(self) -> None:
        self._hosts: list[OpenSessionHost] = []
        self._title_locks: dict[str, _TitleLock] = {}
        self._title_owners: dict[str, TitleOwner] = {}
        self._parked: dict[str, ParkedSession] = {}
        self._watchers: set[asyncio.Task[None]] = set()
        # By parked session, the watcher that stops it once idle.
        self._watching: dict[str, tuple[ParkedSession, asyncio.Task[None]]] = {}
        self._stopping: set[asyncio.Task[None]] = set()
        self._settling: dict[str, asyncio.Future[None]] = {}
        self._closing: dict[str, asyncio.Future[None]] = {}
        self._resumes: dict[str, asyncio.Future[None]] = {}
        self._answering: dict[str, int] = {}
        self._channels: list[OwnedChannel] = []
        # Whether a channel ever registered: only a multiplexed process's do.
        self.tracks_channels = False
        self.stored_changes = StoredSessionChanges()
        # The sessions channels opened (started, resumed, forked, attached),
        # for the shared server's exit report.
        self.sessions_opened = 0
        self._opened_listeners: list[Callable[[], None]] = []
        self._hold_listeners: list[Callable[[str], None]] = []
        self._released_listeners: list[Callable[[], None]] = []
        self._ownership = False
        self.cuts: CutSessions | None = None

    def enforce_ownership(self) -> None:
        """Only a session's holder channel writes to it from now on: the
        shared app server's rule (``_session_ownership``).
        """
        self._ownership = True

    @property
    def enforces_ownership(self) -> bool:
        return self._ownership

    async def ownership_refusal(
        self, session_id: str, *, asker: object | None = None, taking_back: bool = False
    ) -> RequestFailure | None:
        """Why ``asker`` may not write to the session, under
        ``enforce_ownership``; None when it may: it holds the session, or the
        process does not have it open. ``taking_back``: a resume that takes a
        background session back may, the attach checking the rest.
        """
        if not self._ownership:
            return None
        while (holder := self._holder_other_than(session_id, asker)) is not None:
            # The first label runs ``ps``, which can take a while: the holder
            # may have let the session go meanwhile, so look again after it.
            label = await holder.holder_label()
            if holder is not self._holder_other_than(session_id, asker):
                continue
            if label is None:
                return no_holder(session_id)
            return held_by_another_connection(session_id, label)
        if self._parked_key(session_id) is not None and not (
            taking_back and session_id in self._parked
        ):
            return no_holder(session_id)
        return None

    async def holder_label(
        self, session_id: str, *, asker: object
    ) -> HolderLabel | None:
        """The client of the channel other than ``asker`` holding the session,
        under ``enforce_ownership``; None when no other client holds it.
        """
        if not self._ownership:
            return None
        while (holder := self._holder_other_than(session_id, asker)) is not None:
            label = await holder.holder_label()
            if holder is self._holder_other_than(session_id, asker):
                return label
        return None

    def note_hold_changed(self, session_id: str) -> None:
        """A channel took or let go of the session."""
        for listener in tuple(self._hold_listeners):
            listener(session_id)

    def on_hold_changed(self, listener: Callable[[str], None]) -> Callable[[], None]:
        """Call ``listener`` with each session a channel takes or lets go of,
        until the returned callable is called.
        """
        self._hold_listeners.append(listener)

        def remove() -> None:
            if listener in self._hold_listeners:
                self._hold_listeners.remove(listener)

        return remove

    def _holder_other_than(
        self, session_id: str, asker: object | None
    ) -> SessionHolder | None:
        for channel in tuple(self._channels):
            if channel is asker or not isinstance(channel, SessionHolder):
                continue
            if channel.holds_session(session_id):
                return channel
        return None

    def register(self, host: OpenSessionHost) -> None:
        if host not in self._hosts:
            self._hosts.append(host)

    def unregister(self, host: OpenSessionHost) -> None:
        if host in self._hosts:
            self._hosts.remove(host)

    def has_host(self, host: object) -> bool:
        return host in self._hosts

    def note_opened(self) -> None:
        """A channel opened a session."""
        self.sessions_opened += 1
        for listener in tuple(self._opened_listeners):
            listener()

    def on_opened(self, listener: Callable[[], None]) -> None:
        self._opened_listeners.append(listener)

    def on_released(self, listener: Callable[[], None]) -> Callable[[], None]:
        """Call ``listener`` each time a channel closes or a parked session
        stops, until the returned callable is called.
        """
        self._released_listeners.append(listener)

        def remove() -> None:
            if listener in self._released_listeners:
                self._released_listeners.remove(listener)

        return remove

    def _note_released(self) -> None:
        for listener in tuple(self._released_listeners):
            listener()

    def add_channel(self, channel: OwnedChannel) -> None:
        """A channel's server, so the owner's turns in flight are found on
        every channel of the process (``_turns_in_flight``).
        """
        self.tracks_channels = True
        if channel not in self._channels:
            self._channels.append(channel)

    def remove_channel(self, channel: OwnedChannel) -> None:
        if channel in self._channels:
            self._channels.remove(channel)
            self._note_released()

    def channels(self) -> tuple[OwnedChannel, ...]:
        return tuple(self._channels)

    def parked_sessions(self) -> dict[str, ParkedSession]:
        return dict(self._parked)

    async def answer_held(
        self,
        session_id: str,
        method: str,
        params: dict[str, Any],
        *,
        claimed: asyncio.Future[None] | None = None,
        owner: tuple[str, str, str, str] | None = None,
    ) -> dict[str, Any] | None:
        """Answered by the channel that holds the session, a parked one too,
        once an attach, a stop or the process's own open under way has
        settled, except the open whose ``claimed`` asks; None when no channel
        of the process holds it. Under ``enforce_ownership``, a write is
        refused: none comes from its holder this way. It is refused once the
        waits are over, as the session is held then, not as it was asked.
        """
        refuses_writes = self._ownership and is_write(method, params)
        while True:
            while True:
                settling_as = next(
                    (
                        key
                        for key in (session_id, self._parked_key(session_id))
                        if key is not None and self.settling(key)
                    ),
                    None,
                )
                closing = self._closing.get(session_id)
                claim = self._resumes.get(session_id)
                if claim is not None and claim is not claimed:
                    await asyncio.shield(claim)
                elif settling_as is not None:
                    await self.wait_stopped(settling_as)
                elif closing is not None:
                    await asyncio.shield(closing)
                else:
                    break
            if refuses_writes:
                refusal = await self.ownership_refusal(session_id)
                if refusal is not None:
                    raise refusal
            parked_as = self._parked_key(session_id)
            holders: list[object] = [
                None if parked_as is None else self._parked.get(parked_as),
                *self._channels,
            ]
            # A parked session is not stopped under a request it answers, such as
            # a message whose turn has not started yet.
            answering = parked_as or session_id
            self._answering[answering] = self._answering.get(answering, 0) + 1
            try:
                for holder in holders:
                    if not isinstance(holder, HoldingChannel):
                        continue
                    answered = await holder.answer_held(
                        session_id, method, params, owner=owner
                    )
                    if answered is not None:
                        return answered
            finally:
                left = self._answering[answering] - 1
                if left:
                    self._answering[answering] = left
                else:
                    del self._answering[answering]
            if not self._in_transition(session_id, claimed=claimed):
                return None

    def _in_transition(
        self, session_id: str, *, claimed: asyncio.Future[None] | None = None
    ) -> bool:
        claim = self._resumes.get(session_id)
        if claim is not None and claim is not claimed:
            return True
        if session_id in self._closing:
            return True
        return any(
            key is not None and self.settling(key)
            for key in (session_id, self._parked_key(session_id))
        )

    def _parked_key(self, session_id: str) -> str | None:
        """The id the session was parked under: a compaction since may have
        given its root another.
        """
        if session_id in self._parked:
            return session_id
        for key, parked in self._parked.items():
            root = parked.root()
            if root is not None and root.session_id == session_id:
                return key
        return None

    async def reload_config_files(self) -> None:
        """Every open session re-reads the config files, so a setting written
        without a session takes effect in the sessions already open.
        """
        for host in tuple(self._hosts):
            await host.reload_config_files()

    async def config_rules_revoked(self, rules: Sequence[SavedGrant]) -> None:
        """Every open session stops allowing ``rules``, revoked from the config
        files: it re-reads them, and forgets the calls its own answers that
        saved one remembered.
        """
        for host in tuple(self._hosts):
            await host.config_rules_revoked(rules)

    def refresh_experiments_for_auth_change(self) -> None:
        """Every open session across every channel re-checks its principal
        and refreshes experiments if its active credential changed.
        """
        for host in tuple(self._hosts):
            if isinstance(host, ExperimentsRefreshHost):
                host.refresh_experiments_for_auth_change()

    @asynccontextmanager
    async def title_lock(self, session_id: str) -> AsyncIterator[None]:
        """Hold the session's title lock across both steps of a title write:
        the runtime's, then the session's metadata.

        A lock lives while it is held or awaited, or while an open session
        owns the session's titles, so a long-running process keeps none for
        the sessions it is done with.
        """
        entry = self._title_locks.setdefault(session_id, _TitleLock())
        entry.users += 1
        try:
            async with entry.lock:
                yield
        finally:
            entry.users -= 1
            self._drop_idle_title_lock(session_id)

    def own_titles(self, session_id: str, owner: TitleOwner) -> Callable[[], None]:
        """Register ``owner`` as the session's titler; returns its release."""
        self._title_owners[session_id] = owner

        def release() -> None:
            if self._title_owners.get(session_id) is owner:
                del self._title_owners[session_id]
            self._drop_idle_title_lock(session_id)

        return release

    def _drop_idle_title_lock(self, session_id: str) -> None:
        entry = self._title_locks.get(session_id)
        if entry is None or entry.users or session_id in self._title_owners:
            return
        del self._title_locks[session_id]

    def title_owner(self, session_id: str) -> TitleOwner | None:
        """The open session generating the session's titles, whichever channel."""
        return self._title_owners.get(session_id)

    def selection(self, session_id: str) -> tuple[str, str] | None:
        """The agent and policy an open session runs now, whichever channel
        holds it.
        """
        for host in tuple(self._hosts):
            selection = host.open_selection(session_id)
            if selection is not None:
                return selection
        return None

    def park(self, session_id: str, parked: ParkedSession) -> None:
        """Keep the session running with no channel, until a channel takes it
        or nothing keeps it running.
        """
        self.attached(session_id)
        self._parked[session_id] = parked
        # Parked again before its watcher's next poll (a failed attach): that
        # watcher still watches it.
        watching = self._watching.get(session_id)
        if watching is not None and watching[0] is parked and not watching[1].done():
            return
        watcher = asyncio.create_task(
            self._stop_when_idle(session_id, parked), name="vibe-parked-session"
        )
        self._watching[session_id] = (parked, watcher)
        self._watchers.add(watcher)
        watcher.add_done_callback(self._watchers.discard)
        watcher.add_done_callback(functools.partial(self._watcher_done, session_id))

    def _watcher_done(self, session_id: str, watcher: asyncio.Task[None]) -> None:
        watching = self._watching.get(session_id)
        if watching is not None and watching[1] is watcher:
            del self._watching[session_id]

    async def stop_parked(
        self, session_id: str, *, unless: Callable[[ParkedSession], bool]
    ) -> None:
        """Stop a parked session now, as once nothing keeps it running, unless
        ``unless`` holds for it once a stop or attach under way has settled.
        """
        await self.wait_stopped(session_id)
        parked = self._parked.get(session_id)
        if parked is None or unless(parked):
            return
        self._take_for_stop(session_id)
        # The exit lets the stop finish rather than cancel it midway.
        task = asyncio.create_task(self._stop_taken(session_id, parked))
        self._stopping.add(task)
        task.add_done_callback(self._stopping.discard)
        await asyncio.shield(task)

    def take_parked(self, session_id: str) -> ParkedSession | None:
        """Take the session for an attach: a resume meanwhile waits until
        ``attached`` or ``park`` settles it.
        """
        parked = self._parked.pop(session_id, None)
        if parked is not None:
            self._busy(session_id)
        return parked

    def attached(self, session_id: str) -> None:
        settled = self._settling.pop(session_id, None)
        if settled is not None and not settled.done():
            settled.set_result(None)

    def parked(self, session_id: str) -> ParkedSession | None:
        return self._parked.get(session_id)

    def open_session_ids(self) -> dict[str, str]:
        ids: dict[str, str] = {}
        for host in tuple(self._hosts):
            ids |= host.open_session_ids()
        return ids

    def held_open(self, session_id: str) -> bool:
        return self.selection(session_id) is not None

    async def begin_resume(self, session_id: str) -> asyncio.Future[None]:
        """Claim the session for the process's own resume, once whatever
        settles it is done: a client resume waits until ``end_resume``.
        """
        while (claim := self._resumes.get(session_id)) is not None or (
            session_id in self._settling
        ):
            if claim is not None:
                await asyncio.shield(claim)
            else:
                await self.wait_stopped(session_id)
        claim = asyncio.get_running_loop().create_future()
        self._resumes[session_id] = claim
        return claim

    def end_resume(self, session_id: str, claim: asyncio.Future[None]) -> None:
        if self._resumes.get(session_id) is claim:
            del self._resumes[session_id]
        if not claim.done():
            claim.set_result(None)

    @contextlib.asynccontextmanager
    async def opening(
        self, session_id: str, *, asker: object | None = None
    ) -> AsyncIterator[None]:
        """A client opens the session from the store once whatever settles it
        is done: the process's own resume of it waits, then finds it held.
        Under ``enforce_ownership``, a session a channel holds, or one the
        process runs with no holder, is refused before the store is read, and
        one its holder is closing is opened once the holder let it go.
        """
        while True:
            closing = self._closing.get(session_id) if self._ownership else None
            if session_id in self._settling:
                await self.wait_stopped(session_id)
            elif closing is not None:
                await asyncio.shield(closing)
            else:
                break
        refusal = await self.ownership_refusal(session_id, asker=asker)
        if refusal is not None:
            raise refusal
        mine = asyncio.get_running_loop().create_future()
        self._settling[session_id] = mine
        try:
            yield
        finally:
            if self._settling.get(session_id) is mine:
                del self._settling[session_id]
            if not mine.done():
                mine.set_result(None)

    @contextlib.contextmanager
    def closing(self, session_id: str) -> Iterator[None]:
        """Hold ``answer_held`` while a channel closes ``session_id`` and releases its lease."""
        mine: asyncio.Future[None] | None = None
        if session_id not in self._closing:
            mine = asyncio.get_running_loop().create_future()
            self._closing[session_id] = mine
        try:
            yield
        finally:
            if mine is not None:
                if self._closing.get(session_id) is mine:
                    del self._closing[session_id]
                if not mine.done():
                    mine.set_result(None)

    def resuming(self, session_id: str) -> bool:
        return session_id in self._resumes

    async def wait_resumed(self, session_id: str) -> None:
        claim = self._resumes.get(session_id)
        if claim is not None:
            await asyncio.shield(claim)

    def settling(self, session_id: str) -> bool:
        return session_id in self._settling

    async def wait_settled(self, session_id: str) -> None:
        """Until no open, attach or stop of the session is under way."""
        while session_id in self._settling:
            await self.wait_stopped(session_id)

    async def wait_stopped(self, session_id: str) -> None:
        """Until a parked session being stopped or attached is settled."""
        settling = self._settling.get(session_id)
        if settling is not None:
            await asyncio.shield(settling)

    def _busy(self, session_id: str) -> None:
        if session_id not in self._settling:
            self._settling[session_id] = asyncio.get_running_loop().create_future()

    async def _stop_when_idle(self, session_id: str, parked: ParkedSession) -> None:
        while parked.keeps_running() or session_id in self._answering:
            await asyncio.sleep(_PARK_POLL_S)
            if self._parked.get(session_id) is not parked:
                return
        if self._parked.get(session_id) is not parked:
            return
        # The exit lets a stop under way finish rather than cancel it midway.
        task = asyncio.current_task()
        if task is not None:
            self._watchers.discard(task)
            self._stopping.add(task)
            task.add_done_callback(self._stopping.discard)
        self._take_for_stop(session_id)
        await self._stop_taken(session_id, parked)

    def _take_for_stop(self, session_id: str) -> None:
        del self._parked[session_id]
        self._busy(session_id)

    async def _stop_taken(self, session_id: str, parked: ParkedSession) -> None:
        try:
            if not await _stop(session_id, parked):
                # Kept, so the process exit tries the stop again.
                self._parked[session_id] = parked
            else:
                self._note_released()
        finally:
            self.attached(session_id)

    async def close(self) -> None:
        for watcher in tuple(self._watchers):
            watcher.cancel()
        await asyncio.gather(*self._watchers, return_exceptions=True)
        if self._stopping:
            _done, late = await asyncio.wait(
                tuple(self._stopping), timeout=_STOPPING_GRACE_S
            )
            if late:
                logger.warning("%d parked-session stops outlived the exit", len(late))
                for task in late:
                    task.cancel()
                await asyncio.gather(*late, return_exceptions=True)
        parked = self._parked
        self._parked = {}
        await asyncio.gather(
            *(_stop(session_id, session) for session_id, session in parked.items())
        )


async def _stop(session_id: str, parked: ParkedSession) -> bool:
    try:
        await parked.stop()
    except Exception:
        logger.warning("Could not stop parked session %s", session_id, exc_info=True)
        return False
    return True


__all__ = [
    "ExperimentsRefreshHost",
    "HoldingChannel",
    "OpenSessionHost",
    "OpenSessions",
    "OwnedChannel",
    "ParkedSession",
    "TitleOwner",
]
