"""The owner-wide notice that one of its root sessions' state changed
(``session/states/changed``): its status, or the callbacks open in it. A
client that declared ``sessionStates`` reads again what it shows of them.

Each followed session's last state is kept, and only a change is told: the
messages a turn streams change neither. A change is told to this process's
listening connections of the session's owner, and relayed to the other
multiplexed processes, which tell theirs and pass nothing on.
"""

from __future__ import annotations

from collections.abc import Callable
import logging
from typing import Protocol, runtime_checkable
import weakref

from vibe.app_server._left_turns import Owner
from vibe.app_server._session_follower import (
    FollowedSessionState,
    SessionFollower,
    SessionFollowerConsumer,
)
from vibe.app_server.models import PublicSessionState

logger = logging.getLogger(__name__)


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


class _States(SessionFollowerConsumer):
    def __init__(
        self,
        changed: Callable[[_States], None],
        session_id: str,
        owner: Owner,
        last: FollowedSessionState,
    ) -> None:
        self._changed = changed
        self.session_id = session_id
        self.owner = owner
        self._last = last
        # A change no owner held the session to hear: told once it is held.
        self.missed = False

    def state_updated(self, state: FollowedSessionState) -> None:
        if state != self._last:
            self._last = state
            self._changed(self)


class SessionStatesWatch:
    """The process's followed root sessions' states, told to the listeners of
    each session's owner when they change. A session's owners are those whose
    channels hold it, or who left it running, as the open callbacks' list
    counts them: after an account switch, an owner that let it go hears no
    more of it.
    """

    def __init__(self) -> None:
        self._holders: Callable[[str], set[Owner] | None] = lambda _session_id: None
        self._relay: Callable[[Owner, str], None] | None = None
        self._on_listening: Callable[[bool], None] | None = None
        self._listeners: list[tuple[Owner, Callable[[str | None], None]]] = []
        self._followed: weakref.WeakKeyDictionary[SessionFollower, _States] = (
            weakref.WeakKeyDictionary()
        )

    def on_listening_changed(self, callback: Callable[[bool], None]) -> None:
        """Called when this watch transitions between zero and any listeners."""
        self._on_listening = callback
        if self._listeners:
            callback(True)

    def listen(
        self, owner: Owner, listener: Callable[[str | None], None]
    ) -> Callable[[], None]:
        was_empty = not self._listeners
        entry = (owner, listener)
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

    def relay_to(self, relay: Callable[[Owner, str], None]) -> None:
        """Also tell ``relay`` of each change here: the other processes."""
        self._relay = relay

    def tell_here(self, owner: Owner, session_id: str | None = None) -> None:
        """Tell this process's listeners of ``owner`` of a change."""
        for listener_owner, listener in tuple(self._listeners):
            if listener_owner != owner:
                continue
            try:
                listener(session_id)
            except Exception:
                logger.exception("A session states listener failed")

    def follow(
        self, follower: SessionFollower, state: FollowedSessionState, owner: Owner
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
            self.held_again(states.session_id)
            return
        states = _States(self._changed, follower.session_id, owner, state)
        self._followed[follower] = states
        follower.add_consumer(states)
        if state.status in {"running", "blocked"} or bool(state.open_callback_ids):
            self._changed(states)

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

    def _tell(self, owner: Owner, session_id: str) -> None:
        self.tell_here(owner, session_id)
        if self._relay is not None:
            self._relay(owner, session_id)


__all__ = ["FollowedBackend", "SessionStatesWatch", "followed_state"]
