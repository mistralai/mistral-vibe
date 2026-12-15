"""Every turn of one owner the app server runs or will run, read and stopped
as one: the sessions its clients hold open, the sessions a closed chat left
running (parked), and the left turns the server carries on (``_left_turns``).
The process asked answers for the others sharing its store too, which each
answer for their own (``_turns_in_flight_peers``).

A client asks before it lets the app server exit, so it never decides from
its own view of which sessions run. The same peer channel also carries the
reads of the owner's open callbacks (``session/pendingCallbacks/read``), the
answers to them (``session/pendingCallback/answer``), and the changes of the
owner's session states (``session/states/changed``), which each process tells
its own listening connections.
"""

from __future__ import annotations

import asyncio
from collections.abc import (
    AsyncIterator,
    Awaitable,
    Callable,
    Iterable,
    Iterator,
    Mapping,
)
from dataclasses import dataclass
import logging
from typing import TYPE_CHECKING, Literal, assert_never

from vibe.app_server._left_turns import LeftTurnsRead, LeftTurnsStopped
from vibe.app_server._parked_sessions import interrupt_running_turn
from vibe.app_server._pending_callbacks import (
    answer_pending_callback,
    read_pending_callbacks,
)
from vibe.app_server._session_backend_port import (
    SessionBackend,
    SessionBackendExtension,
    SessionBackendTurnFacts,
    SessionBackendTurnWork,
    TurnFacts,
    own_turn_status,
    strongest_turn_status,
)
from vibe.app_server._session_states import SessionStatesWatch
from vibe.app_server._turns_in_flight_peers import SessionStatesChangeHeard
from vibe.app_server.protocol import (
    LeftTurnsStatus,
    PendingCallbackAnswerParams,
    PendingCallbackAnswerResponse,
    PendingCallbacksReadResponse,
    SessionReadParams,
    StoppedTurnInFlightEntry,
    TurnInFlightEntry,
    TurnInFlightState,
    TurnsInFlightInterruptResponse,
    TurnsInFlightReadResponse,
)

if TYPE_CHECKING:
    from vibe.app_server._left_turns import LeftTurns, LeftTurnState, Owner
    from vibe.app_server._open_sessions import OpenSessions, OwnedChannel, ParkedSession
    from vibe.app_server._session_hosts import SessionHosts
    from vibe.app_server._settled_callbacks import SettledCallbacksStore
    from vibe.app_server._turns_in_flight_peers import AnswerHere, Method
    from vibe.app_server.models import PublicSessionState

logger = logging.getLogger(__name__)

_STOP_REASON = "Stopped before Vibe quit"

type _Holder = Literal["client", "server"]
# What a held root session's own turn and its subagents' do now.
type HeldTurnState = Literal["running", "waiting_for_user", "subagent_running"]
type _Outcome = Literal["interrupted", "already_ended", "still_running", "failed"]


@dataclass(frozen=True, slots=True)
class _Held:
    root: SessionBackend
    holder: _Holder


@dataclass(frozen=True, slots=True)
class _InFlight:
    state: HeldTurnState
    title: str | None


@dataclass(frozen=True, slots=True)
class OpenRoot:
    """A root session the process holds open."""

    session_id: str
    root: SessionBackend
    holder: _Holder
    # None when no client holds it, or its client has no account.
    owner: Owner | None


@dataclass(frozen=True, slots=True)
class ProcessView:
    """The channels of the process, the sessions a closed channel left
    running, and where to claim them; a process that serves one channel has
    no parked session and no ``sessions``.
    """

    channels: Iterable[OwnedChannel]
    parked: Mapping[str, ParkedSession]
    sessions: OpenSessions | None
    # Title, else preview, of stored sessions no channel holds, by id.
    stored_titles: Callable[[list[str]], Awaitable[dict[str, str | None]]]


def open_roots(
    channels: Iterable[OwnedChannel], parked: Mapping[str, ParkedSession]
) -> Iterator[OpenRoot]:
    """Each root session the process holds: through a client's channel first,
    then as a closed chat left it parked. A session may come more than once.
    """
    for channel in channels:
        root = channel.held_root()
        if root is not None:
            yield OpenRoot(root.session_id, root, "client", channel.holding_owner())
    for session_id, parked_session in parked.items():
        root = parked_session.root()
        if root is not None:
            yield OpenRoot(session_id, root, "server", parked_session.owner())


def _holders(view: ProcessView) -> Iterator[tuple[str, Owner, _Held]]:
    """Each session the process holds, with an owner that holds it."""
    for found in open_roots(view.channels, view.parked):
        if found.owner is not None:
            yield found.session_id, found.owner, _Held(found.root, found.holder)


def _held_by(owner: Owner, view: ProcessView) -> dict[str, _Held]:
    """The owner's sessions its clients hold, then those a closed chat left
    parked, by session id.
    """
    held: dict[str, _Held] = {}
    for session_id, holder, how in _holders(view):
        if holder == owner:
            held.setdefault(session_id, how)
    return held


def holding_owners(sessions: OpenSessions, session_id: str) -> set[Owner] | None:
    """The owners that hold ``session_id``, as ``held_roots`` counts them;
    None when no channel ever registered with the process (one that serves a
    single channel), which then cannot say.
    """
    if not sessions.tracks_channels:
        return None
    view = process_view(sessions, _untitled)
    return {owner for held, owner, _ in _holders(view) if held == session_id}


def held_roots(owner: Owner, view: ProcessView) -> dict[str, SessionBackend]:
    """The root of each of the owner's sessions the process holds, by id."""
    return {session_id: held.root for session_id, held in _held_by(owner, view).items()}


async def _in_flight(root: SessionBackend) -> _InFlight | None:
    """What the root session's turn does now; None when nothing of it runs.

    Desktop asks every few seconds for every held session: a backend that
    tracks its turn in memory answers without reading the session.
    """
    facts = root.turn_facts() if isinstance(root, SessionBackendTurnFacts) else None
    return _in_flight_of(facts if facts is not None else await _read_facts(root))


def _in_flight_of(facts: TurnFacts) -> _InFlight | None:
    state = held_turn_state(facts)
    return None if state is None else _InFlight(state, facts.title)


def held_turn_state(facts: TurnFacts) -> HeldTurnState | None:
    """What the root session's turn does now; None when nothing of it runs.
    Waiting for the user while it or a subagent waits for an answer, even
    while the session itself runs (as it does while it calls the subagent),
    else running while it runs or has a turn queued, else
    ``subagent_running`` while a subagent runs.
    """
    if not facts.is_root:
        return None
    if "waiting_for_user" in {facts.status, facts.subagent_status}:
        return "waiting_for_user"
    if facts.status == "running" or facts.has_turn_work:
        return "running"
    if facts.subagent_status == "running":
        return "subagent_running"
    return None


async def _read_facts(root: SessionBackend) -> TurnFacts:
    state = (
        await root.read(
            SessionReadParams(session_id=root.session_id, history=None, turns=None)
        )
    ).state
    return facts_of_read(root, state)


def facts_of_read(root: SessionBackend, state: PublicSessionState) -> TurnFacts:
    """The facts of ``root``'s turn, from a read of it without its history."""
    session = state.session
    return TurnFacts(
        is_root=session.parent_session_id is None,
        title=session.title or session.preview or None,
        status=own_turn_status(session.status),
        has_turn_work=isinstance(root, SessionBackendTurnWork) and root.has_turn_work,
        subagent_status=strongest_turn_status(
            own_turn_status(child.status) for child in state.child_sessions
        ),
    )


async def _read_in_flight(root: SessionBackend) -> _InFlight | None:
    try:
        return await _in_flight(root)
    except Exception:
        logger.warning("Could not read session %s", root.session_id, exc_info=True)
        return None


_IN_FLIGHT_LEFT_STATES: dict[LeftTurnState, TurnInFlightState] = {
    "waiting_for_lender": "waiting_for_lender",
    "queued": "queued",
    "resuming": "resuming",
    "running": "running",
}


async def _stored_titles(
    view: ProcessView, session_ids: list[str]
) -> dict[str, str | None]:
    if not session_ids:
        return {}
    try:
        return await view.stored_titles(session_ids)
    except Exception:
        logger.warning("Could not read the titles of left turns", exc_info=True)
        return {}


@dataclass(frozen=True, slots=True)
class _Found:
    session_id: str
    holder: _Holder
    state: TurnInFlightState
    # None for a left turn no channel of the process holds.
    in_flight: _InFlight | None


def _left_in_flight(left: LeftTurnsRead) -> list[tuple[str, TurnInFlightState]]:
    # A failed resume left its turn as it was: nothing of it runs.
    return [
        (turn.session_id, state)
        for turn in left.turns
        if (state := _IN_FLIGHT_LEFT_STATES.get(turn.state)) is not None
    ]


async def _found_in_flight(
    owner: Owner, view: ProcessView, left: LeftTurnsRead
) -> AsyncIterator[_Found]:
    """What ``session/turnsInFlight/read`` lists, one session at a time."""
    held = _held_by(owner, view)
    for session_id, state in _left_in_flight(left):
        found = held.pop(session_id, None)
        in_flight = None if found is None else await _read_in_flight(found.root)
        yield _Found(session_id, "server", state, in_flight)
    for session_id, found in held.items():
        in_flight = await _read_in_flight(found.root)
        if in_flight is not None:
            yield _Found(session_id, found.holder, in_flight.state, in_flight)


async def read_turns_in_flight(
    owner: Owner, view: ProcessView, left: LeftTurnsRead
) -> list[TurnInFlightEntry]:
    # Also for held ones: a held turn whose read fails still has its title.
    stored = await _stored_titles(
        view, [session_id for session_id, _ in _left_in_flight(left)]
    )
    return [
        TurnInFlightEntry(
            session_id=found.session_id,
            title=stored.get(found.session_id)
            if found.in_flight is None
            else found.in_flight.title,
            holder=found.holder,
            state=found.state,
        )
        async for found in _found_in_flight(owner, view, left)
    ]


async def _stop(root: SessionBackend) -> _Outcome:
    try:
        if await _in_flight(root) is None:
            return "already_ended"
    except Exception:
        # Unread is not ended: the stop still goes out.
        logger.warning("Could not read session %s", root.session_id, exc_info=True)
    try:
        await interrupt_running_turn(root)
        if isinstance(root, SessionBackendExtension):
            await root.dispatch_extension(
                "session/subagents/interrupt",
                {"sessionId": root.session_id, "reason": _STOP_REASON},
            )
        after = await _in_flight(root)
    except Exception:
        logger.warning("Could not stop session %s", root.session_id, exc_info=True)
        return "failed"
    return "interrupted" if after is None else "still_running"


async def _stop_parked(sessions: OpenSessions, session_id: str) -> _Outcome | None:
    """Stops a parked session under the process's resume claim, so no chat
    attaches to it meanwhile; None when it is no longer parked by then.
    """
    claim = await sessions.begin_resume(session_id)
    try:
        parked = sessions.parked(session_id)
        root = None if parked is None else parked.root()
        if root is None:
            return None
        return await _stop(root)
    finally:
        sessions.end_resume(session_id, claim)


async def interrupt_turns_in_flight(
    owner: Owner, view: ProcessView, answered: set[str], *, only: set[str] | None = None
) -> list[StoppedTurnInFlightEntry]:
    """Stop, all at once, the owner's sessions its clients hold or a closed
    chat left parked, except those ``answered`` elsewhere (the left turns);
    with ``only``, just those.
    """
    targets = [
        (session_id, held)
        for session_id, held in _held_by(owner, view).items()
        if session_id not in answered and (only is None or session_id in only)
    ]

    async def stop(session_id: str, held: _Held) -> StoppedTurnInFlightEntry | None:
        if held.holder == "client" or view.sessions is None:
            outcome: _Outcome | None = await _stop(held.root)
        else:
            outcome = await _stop_parked(view.sessions, session_id)
            # No longer parked: a chat may have taken it in the meantime.
            taken = _held_by(owner, view).get(session_id) if outcome is None else None
            if taken is not None and taken.holder == "client":
                held = taken
                outcome = await _stop(taken.root)
        if outcome is None:
            return None
        return StoppedTurnInFlightEntry(
            session_id=session_id, holder=held.holder, outcome=outcome
        )

    stopped = await asyncio.gather(*(stop(*target) for target in targets))
    return [entry for entry in stopped if entry is not None]


async def read_process(
    owner: Owner, view: ProcessView, left_turns: LeftTurns | None
) -> TurnsInFlightReadResponse:
    """What this process runs of ``owner``'s turns; ``left_turns`` only for an
    owner with an account.
    """
    left = (
        LeftTurnsRead(status="not_resuming", turns=[])
        if left_turns is None
        else await left_turns.read(owner)
    )
    return TurnsInFlightReadResponse(
        status=left.status, sessions=await read_turns_in_flight(owner, view, left)
    )


async def interrupt_process(
    owner: Owner, view: ProcessView, left_turns: LeftTurns | None
) -> TurnsInFlightInterruptResponse:
    if left_turns is None:
        left_stopped = LeftTurnsStopped(status="not_resuming", turns=[])
        held = await interrupt_turns_in_flight(owner, view, set())
    else:
        listed = {turn.session_id for turn in (await left_turns.read(owner)).turns}
        left_stopped, held = await asyncio.gather(
            left_turns.interrupt(owner), interrupt_turns_in_flight(owner, view, listed)
        )
    # A chat opened the left turn since: it is stopped as the chat's.
    taken = {
        turn.session_id
        for turn in left_stopped.turns
        if turn.outcome == "taken_by_client"
    }
    # Taken after the first pass looked: stop those it missed.
    missed = taken - {entry.session_id for entry in held}
    if missed:
        held += await interrupt_turns_in_flight(owner, view, set(), only=missed)
    # The process that runs a turn elsewhere answers for it.
    stopped = [
        StoppedTurnInFlightEntry(
            session_id=turn.session_id, holder="server", outcome=turn.outcome
        )
        for turn in left_stopped.turns
        if turn.session_id not in taken and turn.outcome != "running_elsewhere"
    ]
    return TurnsInFlightInterruptResponse(
        status=left_stopped.status, sessions=stopped + held
    )


def process_view(
    sessions: OpenSessions,
    stored_titles: Callable[[list[str]], Awaitable[dict[str, str | None]]],
) -> ProcessView:
    return ProcessView(
        channels=sessions.channels(),
        parked=sessions.parked_sessions(),
        sessions=sessions,
        stored_titles=stored_titles,
    )


def peer_answerer(
    sessions: OpenSessions,
    left_turns: LeftTurns,
    hosts: SessionHosts,
    watch: SessionStatesWatch,
    settled: SettledCallbacksStore | None,
) -> AnswerHere:
    """How a multiplexed process answers its peers for one owner: a change
    heard is told here only, one made here is told here and relayed.
    """
    return answer_for_process(
        sessions,
        left_turns,
        hosts,
        watch.tell_here,
        settled,
        lambda owner, session_id: watch.tell(owner, session_id, settled_changed=True),
    )


def answer_for_process(
    sessions: OpenSessions,
    left_turns: LeftTurns,
    hosts: SessionHosts,
    states_changed: Callable[[Owner, str | None, bool], None],
    settled_callbacks: SettledCallbacksStore | None = None,
    settled_filed: Callable[[Owner, str], None] | None = None,
) -> AnswerHere:
    """How a multiplexed process answers its peers for one owner. The
    process asked names what no channel here holds, from the same store.
    Under ``OpenSessions.enforce_ownership``, another process writes to no
    session here, nor reads its open callbacks: it holds none of them.
    """

    async def answer(
        owner: Owner,
        account: bool,
        method: Method,
        callback_answer: PendingCallbackAnswerParams | None,
        session_id: str | None = None,
        settled_changed: bool = False,
    ) -> (
        TurnsInFlightReadResponse
        | TurnsInFlightInterruptResponse
        | PendingCallbacksReadResponse
        | PendingCallbackAnswerResponse
        | SessionStatesChangeHeard
    ):
        view = process_view(sessions, _untitled)
        left = left_turns if account else None
        # What a write from another process may reach.
        writable = _unheld_view(sessions) if sessions.enforces_ownership else view
        match method:
            case "read":
                return await read_process(owner, view, left)
            case "interrupt":
                return await interrupt_process(
                    owner, writable, None if sessions.enforces_ownership else left
                )
            case "pending_callbacks":
                return await read_pending_callbacks(held_roots(owner, writable), hosts)
            case "pending_callback_answer":
                if callback_answer is None:
                    return PendingCallbackAnswerResponse(
                        answered=False, reason="session_not_here"
                    )
                answer = await answer_pending_callback(
                    held_roots(owner, writable),
                    hosts,
                    callback_answer,
                    settled=settled_callbacks,
                    owner=owner,
                )
                if answer.answered and settled_filed is not None:
                    settled_filed(owner, callback_answer.session_id)
                return answer
            case "states_changed":
                states_changed(owner, session_id, settled_changed)
                return SessionStatesChangeHeard()
            case _:
                assert_never(method)

    return answer


def _unheld_view(sessions: OpenSessions) -> ProcessView:
    """None of the process's sessions: what another process may write to on
    the shared server.
    """
    return ProcessView(
        channels=(), parked={}, sessions=sessions, stored_titles=_untitled
    )


# The statuses of the process that holds the owner's left-turns claim.
_CLAIM_HOLDER_STATUSES: set[LeftTurnsStatus] = {
    "listing",
    "listed",
    "listing_failed",
    "listing_timed_out",
}


def merged_status(
    own: LeftTurnsStatus, others: Iterable[LeftTurnsStatus]
) -> LeftTurnsStatus:
    """While another process resumes the owner's left turns, its status."""
    if own == "resumed_elsewhere":
        for status in others:
            if status in _CLAIM_HOLDER_STATUSES:
                return status
    return own


async def _untitled(_session_ids: list[str]) -> dict[str, str | None]:
    return {}


async def merged_read(
    own: TurnsInFlightReadResponse,
    others: list[TurnsInFlightReadResponse],
    view: ProcessView,
) -> TurnsInFlightReadResponse:
    """``own`` and ``others`` as one; ``view`` names the untitled sessions."""
    sessions = _once([own.sessions, *(other.sessions for other in others)])
    untitled = [entry.session_id for entry in sessions if entry.title is None]
    stored = await _stored_titles(view, untitled)
    return TurnsInFlightReadResponse(
        status=merged_status(own.status, (other.status for other in others)),
        sessions=[
            entry.model_copy(update={"title": stored.get(entry.session_id)})
            if entry.title is None
            else entry
            for entry in sessions
        ],
    )


def merged_stop(
    own: TurnsInFlightInterruptResponse, others: list[TurnsInFlightInterruptResponse]
) -> TurnsInFlightInterruptResponse:
    return TurnsInFlightInterruptResponse(
        status=merged_status(own.status, (other.status for other in others)),
        sessions=_once([own.sessions, *(other.sessions for other in others)]),
    )


def _once[T: TurnInFlightEntry | StoppedTurnInFlightEntry](
    answers: list[list[T]],
) -> list[T]:
    # A session runs in one process; one a process gave up meanwhile may show
    # in two answers.
    seen: set[str] = set()
    merged: list[T] = []
    for entry in (entry for answer in answers for entry in answer):
        if entry.session_id not in seen:
            seen.add(entry.session_id)
            merged.append(entry)
    return merged


__all__ = [
    "HeldTurnState",
    "OpenRoot",
    "ProcessView",
    "answer_for_process",
    "facts_of_read",
    "held_roots",
    "held_turn_state",
    "holding_owners",
    "interrupt_process",
    "interrupt_turns_in_flight",
    "merged_read",
    "merged_stop",
    "open_roots",
    "peer_answerer",
    "process_view",
    "read_process",
    "read_turns_in_flight",
]
