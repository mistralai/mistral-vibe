"""The owner-wide notice that one of its root sessions' state changed
(``session/states/changed``): its status, or the callbacks open in it. A
client that declared ``sessionStates`` reads again what it shows of them.

Each followed session's last state is kept, and only a change is told: the
messages a turn streams change neither. A change is told to this process's
listening connections of the session's owner, and relayed to the other
multiplexed processes, which tell theirs and pass nothing on.
"""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
import logging
from typing import Protocol, runtime_checkable
import weakref

from vibe.app_server._left_turns import Owner
from vibe.app_server._pending_callbacks import (
    is_settled_callback,
    listed_session,
    settled_entry,
)
from vibe.app_server._session_follower import (
    FollowedSessionState,
    SessionFollower,
    SessionFollowerConsumer,
)
from vibe.app_server._session_hosts import SessionHosts
from vibe.app_server._settled_callbacks import SettledCallbacksStore
from vibe.app_server.models import (
    PublicCallbackEntry,
    PublicHistoryEntry,
    PublicSession,
    PublicSessionState,
)

logger = logging.getLogger(__name__)
_RECORDED_CALLBACKS_CAP = 200


@runtime_checkable
class FollowedBackend(Protocol):
    @property
    def session_follower(self) -> SessionFollower: ...


def followed_state(state: PublicSessionState) -> FollowedSessionState:
    """The status and open callbacks of a session read."""
    return FollowedSessionState(
        status=state.session.status.type,
        open_callback_ids=frozenset(
            callback.callback_id
            for callback in state.active_callbacks
            if callback.session_id == state.session.id
        ),
    )


type ReadSession = Callable[[], Awaitable[PublicSession | None]]


class _States(SessionFollowerConsumer):
    def __init__(
        self,
        changed: Callable[[_States], None],
        settled: Callable[[_States, PublicCallbackEntry], None],
        session_id: str,
        owner: Owner,
        last: FollowedSessionState,
        session: PublicSession | None = None,
        read_session: ReadSession | None = None,
    ) -> None:
        self._changed = changed
        self._settled = settled
        self.session_id = session_id
        self.owner = owner
        self._last = last
        self.session = session
        self.read_session = read_session
        # Deduplicate callback_settled and entry_reported for the same resolution.
        self._recorded: dict[str, str] = {}
        # A change no owner held the session to hear: told once it is held.
        self.missed = False
        self.discarded = False
        self._hydrations: set[asyncio.Future[PublicSession | None]] = set()

    async def hydrate(self) -> PublicSession | None:
        """The session as freshly read, or None once it is discarded."""
        if self.read_session is None or self.discarded:
            return None
        read = asyncio.ensure_future(self.read_session())
        self._hydrations.add(read)
        try:
            return await read
        except asyncio.CancelledError:
            task = asyncio.current_task()
            if self.discarded and (task is None or not task.cancelling()):
                return None
            raise
        finally:
            self._hydrations.discard(read)

    def discard(self) -> None:
        self.discarded = True
        for read in tuple(self._hydrations):
            read.cancel()

    def state_updated(self, state: FollowedSessionState) -> None:
        if state != self._last:
            self._last = state
            self._changed(self)

    def _record_once(self, callback: PublicCallbackEntry) -> None:
        status = callback.state.status
        previous = self._recorded.get(callback.callback_id)
        if previous in {"answered", status}:
            return
        self._recorded[callback.callback_id] = status
        if len(self._recorded) > _RECORDED_CALLBACKS_CAP:
            del self._recorded[next(iter(self._recorded))]
        self._settled(self, callback)

    def callback_settled(self, callback: PublicCallbackEntry) -> None:
        if is_settled_callback(callback, self.session_id):
            self._record_once(callback)

    def entry_reported(self, entry: PublicHistoryEntry) -> None:
        if isinstance(entry, PublicCallbackEntry) and is_settled_callback(
            entry, self.session_id
        ):
            self._record_once(entry)


class SessionStatesWatch:
    """The process's followed root sessions' states, told to the listeners of
    each session's owner when they change. A session's owners are those whose
    channels hold it, or who left it running, as the open callbacks' list
    counts them: after an account switch, an owner that let it go hears no
    more of it.
    """

    def __init__(self) -> None:
        self._holders: Callable[[str], set[Owner] | None] = lambda _session_id: None
        self._relay: Callable[[Owner, str, bool], None] | None = None
        self._on_listening: Callable[[bool], None] | None = None
        self._settled_store: SettledCallbacksStore | None = None
        self._hosts: SessionHosts | None = None
        self._listeners: list[tuple[Owner, Callable[[str | None], None], bool]] = []
        self._followed: weakref.WeakKeyDictionary[SessionFollower, _States] = (
            weakref.WeakKeyDictionary()
        )

    def record_settled_to(
        self, store: SettledCallbacksStore, hosts: SessionHosts
    ) -> None:
        self._settled_store = store
        self._hosts = hosts

    def on_listening_changed(self, callback: Callable[[bool], None]) -> None:
        """Called when this watch transitions between zero and any listeners."""
        self._on_listening = callback
        if self._listeners:
            callback(True)

    def listen(
        self,
        owner: Owner,
        listener: Callable[[str | None], None],
        *,
        settled: bool = False,
    ) -> Callable[[], None]:
        """Tell ``listener`` of each change of ``owner``'s sessions; one
        ``settled`` listener, of each change of their settled callbacks only.
        """
        was_empty = not self._listeners
        entry = (owner, listener, settled)
        self._listeners.append(entry)
        if was_empty and self._on_listening is not None:
            self._on_listening(True)

        def stop() -> None:
            if entry in self._listeners:
                self._listeners.remove(entry)
                if not self._listeners and self._on_listening is not None:
                    self._on_listening(False)

        return stop

    def owned_by(self, holders: Callable[[str], set[Owner] | None]) -> None:
        """Ask ``holders`` for the owners that hold a session when it changes:
        none, nobody is told. Only when it cannot say (None: the process
        tracks no channels) is the follower's owner told.
        """
        self._holders = holders

    def relay_to(self, relay: Callable[[Owner, str, bool], None]) -> None:
        """Also tell ``relay`` of each change here: the other processes."""
        self._relay = relay

    def tell_here(
        self, owner: Owner, session_id: str | None = None, settled_changed: bool = False
    ) -> None:
        """Tell this process's listeners of ``owner`` of a change; those for
        settled callbacks hear only one that ``settled_changed``.
        """
        for listener_owner, listener, settled in tuple(self._listeners):
            if listener_owner != owner or (settled and not settled_changed):
                continue
            try:
                listener(session_id)
            except Exception:
                logger.exception("A session states listener failed")

    def follow(
        self,
        follower: SessionFollower,
        state: FollowedSessionState,
        owner: Owner,
        *,
        session: PublicSession | None = None,
        read_session: ReadSession | None = None,
    ) -> None:
        """Hear the states ``follower`` reports until its session closes, once
        however many connections open it; ``owner``, the latest to open it,
        is told when the process cannot say who holds it. ``state`` is the
        session's as it was read; a newly followed session that opened already
        running or blocked notifies at once, since listings settled it to idle
        while no process held it.
        """
        states = self._followed.get(follower)
        if states is not None:
            states.owner = owner
            if session is not None:
                states.session = session
            if read_session is not None:
                states.read_session = read_session
            self.held_again(states.session_id)
            return
        states = _States(
            self._changed,
            self._settled,
            follower.session_id,
            owner,
            state,
            session=session,
            read_session=read_session,
        )
        self._followed[follower] = states
        follower.add_consumer(states)
        if state.status in {"running", "blocked"} or bool(state.open_callback_ids):
            self._changed(states)

    def discard(self, session_id: str) -> None:
        """Stop what is in flight for a deleted session and file nothing more."""
        for states in tuple(self._followed.values()):
            if states.session_id == session_id:
                states.discard()

    def held_again(self, session_id: str) -> None:
        """Tell the owners that now hold ``session_id`` of a change made while
        none did, as when a closing channel let it go before parking it.
        """
        for states in tuple(self._followed.values()):
            if states.session_id == session_id and states.missed:
                states.missed = False
                self._changed(states)

    def let_go(self, session_id: str) -> None:
        """Tell the owner whose channel followed ``session_id`` last of a
        change made while none held it, as the session closes unheld: a
        closing channel had nothing to park.
        """
        for states in tuple(self._followed.values()):
            if states.session_id == session_id and states.missed:
                states.missed = False
                self._tell(states.owner, states.session_id)

    def _changed(self, states: _States) -> None:
        holders = self._holders(states.session_id)
        owners = {states.owner} if holders is None else holders
        states.missed = not owners
        for owner in owners:
            self._tell(owner, states.session_id)

    def _settled(self, states: _States, callback: PublicCallbackEntry) -> None:
        store = self._settled_store
        hosts = self._hosts
        if store is None or hosts is None or states.discarded:
            return
        holders = self._holders(states.session_id)
        owners = {states.owner} if holders is None or not holders else holders
        session = states.session
        if session is not None and (session.title or states.read_session is None):
            if not listed_session(session, hosts):
                return
            entry = settled_entry(session, callback)
            for owner in owners:
                store.enqueue(
                    owner,
                    entry,
                    on_persisted=lambda o=owner, sid=states.session_id: self._tell(
                        o, sid, settled_changed=True
                    ),
                )
            return
        store.track(
            self._persist_settled(states, callback, owners, store, hosts), owners=owners
        )

    async def _persist_settled(
        self,
        states: _States,
        callback: PublicCallbackEntry,
        owners: set[Owner],
        store: SettledCallbacksStore,
        hosts: SessionHosts,
    ) -> None:
        session = states.session
        if (session is None or not session.title) and states.read_session is not None:
            try:
                fresh = await states.hydrate()
            except Exception:
                fresh = None
            if fresh is not None and fresh.id == states.session_id:
                states.session = fresh
                session = fresh
        if states.discarded or session is None or not listed_session(session, hosts):
            return
        entry = settled_entry(session, callback)
        for owner in owners:
            store.enqueue(
                owner,
                entry,
                on_persisted=lambda o=owner, sid=states.session_id: self._tell(
                    o, sid, settled_changed=True
                ),
            )

    def tell(
        self, owner: Owner, session_id: str, *, settled_changed: bool = False
    ) -> None:
        self._tell(owner, session_id, settled_changed=settled_changed)

    def tell_all(
        self,
        session_id: str,
        *,
        extra_owner: Owner | None = None,
        settled_changed: bool = False,
    ) -> None:
        owners = {listener_owner for listener_owner, _, _ in self._listeners}
        for states in self._followed.values():
            owners.add(states.owner)
        if extra_owner is not None:
            owners.add(extra_owner)
        for owner in owners:
            self._tell(owner, session_id, settled_changed)

    def _tell(
        self, owner: Owner, session_id: str, settled_changed: bool = False
    ) -> None:
        self.tell_here(owner, session_id, settled_changed=settled_changed)
        if self._relay is not None:
            self._relay(owner, session_id, settled_changed)


__all__ = ["FollowedBackend", "SessionStatesWatch", "followed_state"]
