"""Turns an earlier process left mid-flight, carried on by the server itself.

A client opts in at ``initialize`` (``capabilities.resumeLeftTurns``). Once,
per owner, the process lists the sessions that owner left mid-turn and resumes
each on a channel of its own that no client holds: the channel closes as soon
as the resume is answered, so the running session is parked (see
``_parked_sessions``) and carries on, borrowing its account's sign-in from a
live channel. A client that opens the session later attaches to it.

The owner's idle sessions with scheduled loops are reopened the same way, under
the same claim and limit, and stay parked while they have loops: their loops
go on firing. They are no left turns, so reads and stops leave them out. Each
session has one entry, whichever listing found it; a loop reopen asks, as it
starts, whether the session now has a turn to carry on.
"""

from __future__ import annotations

import asyncio
from collections import Counter
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager, suppress
from dataclasses import dataclass, field, replace
import heapq
import itertools
import logging
import time
from typing import TYPE_CHECKING, Any, Literal, Protocol, runtime_checkable

from vibe.app_server._connection_protocol import (
    ClientAccount,
    ClientInfo,
    InitializeParams,
)
from vibe.app_server._dispatch import RequestFailure
from vibe.app_server._platform_credential_lenders import (
    AccountKey,
    LenderAvailability,
    PlatformCredentialLenders,
)
from vibe.app_server._session_backend_port import SESSION_NOT_FOUND
from vibe.app_server.client import AppServerClient
from vibe.app_server.protocol import (
    AppServerResponseError,
    ProtocolErrorCode,
    ServerRequest,
    SessionListParams,
    SessionListResponse,
    SessionResumeParams,
)
from vibe.app_server.transport import JsonRpcTransport, memory_transport_pair

if TYPE_CHECKING:
    from vibe.app_server._open_sessions import OpenSessions

logger = logging.getLogger(__name__)

_CONCURRENCY = 3
# How long the process's own open of a session may hold its resume claim, and
# so how long a client resume waits behind it: a resume or a peer request's
# open that takes longer is given up. Its channel then closes, which parks the
# session if its turn runs (it then reads as running), else it reads as
# failed. Past the `send_to_session` tool's own wait (180 s), which gives up
# first and keeps the send for its retry.
RESUME_TIMEOUT_S = 210.0
# After a failed sweep of the session leases, as a lease watch retries.
_WATCH_RETRY_S = 2.0
# How often a process without the owner's claim tries to take it.
_CLAIM_RETRY_S = 2.0
# How long a first listing waits for its ``ready`` (see ``resume_once``).
LISTING_GRACE_S = 5.0
STARTUP_GRACE_S = 3.0
LAUNCH_STAGGER_S = 1.0
_TURN_PRIORITY = 0
_LOOP_PRIORITY = 1
# How long a report of loop reopens waits for their overdue loops to fire, and
# how often it checks.
_OVERDUE_WAIT_S = 300.0
_OVERDUE_POLL_S = 2.0

type Owner = tuple[str, str, str, str]
# What a resume does with the turn a stopped process left in the session:
# ``interrupt`` ends it as interrupted, nothing running;
# ``interrupt_unrecoverable`` leaves that to the server, which carries on a
# turn under its recovery cap and ends any other.
type LeftTurnAction = Literal["carry_on", "interrupt", "interrupt_unrecoverable"]
# Resumes one session on a channel of its own, its left turn as asked.
type ResumeOne = Callable[[str, LeftTurnAction], Awaitable[None]]
type ListLeft = Callable[[], Awaitable[list[str]]]
# ``turns``: the sessions left mid-turn; ``loops``: the idle ones with
# scheduled loops.
type LeftKind = Literal["turns", "loops"]
# A session's stored loops: each one's next run, by loop id, in epoch seconds.
type LoopsOf = Callable[[str], Awaitable[dict[str, float]]]


class LenderOf(Protocol):
    def availability(self) -> LenderAvailability: ...

    def changed(self) -> asyncio.Future[None]: ...


class SignsInItself:
    def availability(self) -> LenderAvailability:
        return "durable"

    def changed(self) -> asyncio.Future[None]:
        return asyncio.get_running_loop().create_future()


@dataclass(frozen=True, slots=True)
class AccountLender:
    """Whether the process has a lender for ``account`` that outlives a chat."""

    lenders: PlatformCredentialLenders
    account: AccountKey

    def availability(self) -> LenderAvailability:
        return self.lenders.availability(self.account)

    def changed(self) -> asyncio.Future[None]:
        return self.lenders.changed(self.account)


# Opens a channel no client holds, initialized as ``InitializeParams`` says,
# resumes the session there (``interruptLeftTurn`` as asked), and closes the
# channel once that is answered.
type OpenLeftTurnChannel = Callable[
    [InitializeParams, str, LeftTurnAction], Awaitable[None]
]
# Opens a channel no client holds, initialized as ``InitializeParams`` says,
# and lists there the sessions of that kind its owner left.
type ListOnOwnChannel = Callable[[InitializeParams, LeftKind], Awaitable[list[str]]]
# Opens a channel no client holds, initialized as ``InitializeParams`` says,
# resumes the session there, makes one request about it, and closes the
# channel: a session still running is parked. Answers that request's result.
type RequestOnOwnChannel = Callable[
    [InitializeParams, str, str, dict[str, Any]], Awaitable[dict[str, Any]]
]

# ``not_resuming``: nothing resumes this owner's left turns in this process;
# ``resumed_elsewhere``: another process holds the owner's claim and resumes
# them.
LeftTurnsStatus = Literal[
    "not_resuming",
    "listing",
    "listed",
    "listing_failed",
    "listing_timed_out",
    "resumed_elsewhere",
]
# ``waiting_for_lender``: no process-lifetime channel lends its account a
# sign-in yet, so it would run without one; ``running_elsewhere``: another
# process holds the session open.
LeftTurnState = Literal[
    "waiting_for_lender", "queued", "resuming", "running", "failed", "running_elsewhere"
]
LeftTurnOutcome = Literal[
    "interrupted",
    "ended_before_running",
    "still_running",
    "taken_by_client",
    "already_ended",
    "failed",
    "running_elsewhere",
]


type ResumeClaim = asyncio.Future[None]
# ``taken``: a client holds the session open, so the process left it alone;
# ``adopted``: it already runs with no client, so the process carries it on;
# ``ended``: its turn ended before the process got to it; ``busy``: another
# process holds it open.
type _Resumed = Literal["resumed", "adopted", "failed", "taken", "ended", "busy"]


class Parked(Protocol):
    def runs_turn(self) -> bool:
        """A turn runs, rather than only its scheduled loops keeping it open."""
        ...


@runtime_checkable
class EndsLeftTurns(Protocol):
    def ended_left_turn(self) -> bool:
        """Its resume ended the turn a stopped process left."""
        ...


# How a loop session's reopen ended. ``reopened``: open, idle, for its loops;
# ``carried_on_turn``/``ended_turn``: it held a left turn, carried on, or ended
# past its recovery cap; ``already_open``: the process held it open already;
# ``stopped``: a stop came first.
type LoopReopenOutcome = Literal[
    "reopened",
    "carried_on_turn",
    "ended_turn",
    "already_open",
    "deleted",
    "running_elsewhere",
    "stopped",
    "failed",
]


@dataclass(frozen=True, slots=True)
class LoopReopenReport:
    """One listing's loop reopens, counted by how each ended: the listing at
    the owner's first opt-in after a restart, or, with ``is_takeover``, once
    another process let the owner's claim go. ``unsettled``: given way to a
    later listing. ``overdue``: sessions this listing reopened idle, with a
    loop due as they reopened, unless a delete took those loops first;
    ``overdue_fired``: of those, the ones whose due loops all fired before the
    wait was up (``is_timed_out``). ``duration_ms``: until every reopen
    settled.
    """

    is_takeover: bool
    session_count: int
    reopened_count: int
    carried_on_turn_count: int
    ended_turn_count: int
    already_open_count: int
    deleted_count: int
    running_elsewhere_count: int
    stopped_count: int
    failed_count: int
    unsettled_count: int
    overdue_count: int
    overdue_fired_count: int
    is_timed_out: bool
    duration_ms: int

    @property
    def status(self) -> Literal["success", "error"]:
        return "error" if self.failed_count else "success"

    def properties(self) -> dict[str, object]:
        """The event's properties: one object holds the outcome counts, to
        stay under the event's property cap.
        """
        return {
            "status": self.status,
            "is_takeover": self.is_takeover,
            "session_count": self.session_count,
            "outcome_counts": {
                "reopened": self.reopened_count,
                "carried_on_turn": self.carried_on_turn_count,
                "ended_turn": self.ended_turn_count,
                "already_open": self.already_open_count,
                "deleted": self.deleted_count,
                "running_elsewhere": self.running_elsewhere_count,
                "stopped": self.stopped_count,
                "failed": self.failed_count,
                "unsettled": self.unsettled_count,
            },
            "overdue_count": self.overdue_count,
            "overdue_fired_count": self.overdue_fired_count,
            "is_timed_out": self.is_timed_out,
            "duration_ms": self.duration_ms,
        }


type ReportLoopReopens = Callable[[LoopReopenReport], Awaitable[None]]


@dataclass(frozen=True, slots=True)
class LoopReopenReporting:
    """Where a listing reports its loop reopens, how it reads a session's
    stored loops, and whether it took the owner's claim over.
    """

    report: ReportLoopReopens
    loops_of: LoopsOf | None = None
    is_takeover: bool = False


@dataclass
class _LoopReopens:
    started_at: float = field(default_factory=time.monotonic)
    outcomes: dict[str, LoopReopenOutcome] = field(default_factory=dict)
    # By session: its loops due as its reopen started, and when that was.
    overdue: dict[str, tuple[frozenset[str], float]] = field(default_factory=dict)


class ProcessSessions(Protocol):
    def parked(self, session_id: str) -> Parked | None: ...

    def held_open(self, session_id: str) -> bool: ...

    def resuming(self, session_id: str) -> bool: ...

    async def begin_resume(self, session_id: str) -> ResumeClaim: ...

    def end_resume(self, session_id: str, claim: ResumeClaim) -> None: ...


class OwnerClaim(Protocol):
    """Which process resumes an owner's left turns, among those sharing the
    store (see ``_left_turns_claim``).
    """

    async def acquire(self) -> bool: ...

    async def publish(self, session_ids: list[str]) -> None: ...

    async def running_elsewhere(self) -> set[str]: ...

    async def release(self) -> None: ...

    async def until_free(self, session_id: str) -> None:
        """Until no other process holds ``session_id`` open."""
        ...


class AloneInTheStore:
    """No other process to share the owner with: a session it cannot open is
    held elsewhere, as its resume said.
    """

    async def acquire(self) -> bool:
        return True

    async def publish(self, session_ids: list[str]) -> None:
        return None

    async def running_elsewhere(self) -> set[str]:
        return set()

    async def release(self) -> None:
        return None

    async def until_free(self, session_id: str) -> None:
        await asyncio.get_running_loop().create_future()


@dataclass(frozen=True, slots=True)
class LeftTurn:
    session_id: str
    state: LeftTurnState


@dataclass(frozen=True, slots=True)
class LeftTurnsRead:
    status: LeftTurnsStatus
    turns: list[LeftTurn]


@dataclass(frozen=True, slots=True)
class LeftTurnsStopped:
    status: LeftTurnsStatus
    turns: list[StoppedLeftTurn]


@dataclass(frozen=True, slots=True)
class StoppedLeftTurn:
    session_id: str
    outcome: LeftTurnOutcome


def owner_key(client: ClientInfo, account: ClientAccount) -> Owner:
    return (
        client.entrypoint,
        account.organization_id,
        account.workspace_id,
        account.user_id,
    )


@dataclass
class _Entry:
    # ``loop``: reopened for its scheduled loops, no left turn of the owner's.
    kind: Literal["turn", "loop"] = "turn"
    order: int = 0
    state: Literal[
        "waiting_for_lender",
        "queued",
        "resuming",
        "resumed",
        "ended",
        "failed",
        "running_elsewhere",
    ] = "queued"
    task: asyncio.Task[None] | None = None
    # While another process runs it: resumes it once that one lets it go.
    watch: asyncio.Task[None] | None = None


@dataclass
class _OwnerTurns:
    resume: ResumeOne
    sessions: ProcessSessions
    lender: LenderOf
    claim: OwnerClaim
    listed: asyncio.Event = field(default_factory=asyncio.Event)
    listing_failed: bool = False
    # Another process held the owner's claim when this one tried.
    elsewhere: bool = False
    # Taken by this process's listing, until its turns have settled.
    claimed: bool = False
    published: tuple[str, ...] | None = None
    retry: asyncio.Task[None] | None = None
    refresh: asyncio.Task[None] | None = None
    publishing: asyncio.Lock = field(default_factory=asyncio.Lock)
    # By session: its left turn, or its reopen for its scheduled loops.
    entries: dict[str, _Entry] = field(default_factory=dict)
    loop_reopens: LoopReopenReporting | None = None
    is_takeover: bool = False
    stop: asyncio.Event = field(default_factory=asyncio.Event)
    lock: asyncio.Lock = field(default_factory=asyncio.Lock)


async def resume_on_own_channel(
    serve: Callable[[JsonRpcTransport, str], Awaitable[None]],
    params: InitializeParams,
    session_id: str,
    left_turn: LeftTurnAction,
) -> None:
    """Resume ``session_id`` on a channel no client holds, then close it: a
    session still running is parked for the clients of the process.
    ``serve`` serves that channel as the process's own resume of the session.
    """
    client_side, server_side = memory_transport_pair()

    async def peer() -> None:
        await serve(server_side, session_id)

    client = AppServerClient(client_side, run_peer=peer)
    answering = asyncio.create_task(_answer_server_requests(client))
    try:
        await client.request("initialize", params)
        await client.notify("initialized", {})
        await client.request(
            "session/resume",
            SessionResumeParams(
                session_id=session_id,
                interrupt_left_turn=left_turn == "interrupt",
                interrupt_unrecoverable_left_turn=left_turn
                == "interrupt_unrecoverable",
            ),
        )
    finally:
        answering.cancel()
        await client.close()


async def request_on_own_channel(
    serve: Callable[[JsonRpcTransport, str], Awaitable[None]],
    params: InitializeParams,
    session_id: str,
    method: str,
    request_params: dict[str, Any],
) -> dict[str, Any]:
    """As ``resume_on_own_channel``, with one request about the session once it
    is open. A refused request raises ``RequestFailure``.
    """
    client_side, server_side = memory_transport_pair()

    async def peer() -> None:
        await serve(server_side, session_id)

    client = AppServerClient(client_side, run_peer=peer)
    answering = asyncio.create_task(_answer_server_requests(client))
    try:
        await client.request("initialize", params)
        await client.notify("initialized", {})
        try:
            await client.request(
                "session/resume", SessionResumeParams(session_id=session_id)
            )
            return await client.request(method, request_params)
        except AppServerResponseError as exc:
            raise RequestFailure(
                exc.error.code, exc.error.message, exc.error.data
            ) from exc
    finally:
        answering.cancel()
        await client.close()


async def list_on_own_channel(
    serve: Callable[[JsonRpcTransport], Awaitable[None]],
    params: InitializeParams,
    kind: LeftKind = "turns",
) -> list[str]:
    """The sessions of ``kind`` ``params``'s owner left, listed on a channel no
    client holds: no client's channel, which may close meanwhile, is needed.
    """
    client_side, server_side = memory_transport_pair()

    async def peer() -> None:
        await serve(server_side)

    client = AppServerClient(client_side, run_peer=peer)
    answering = asyncio.create_task(_answer_server_requests(client))
    try:
        await client.request("initialize", params)
        await client.notify("initialized", {})
        listed: list[str] = []
        cursor: str | None = None
        while True:
            # Archived left turns too, as clients resumed them before; an
            # archived session's loops no longer fire.
            page = SessionListResponse.model_validate(
                await client.request(
                    "session/list",
                    SessionListParams(
                        interrupted=kind == "turns",
                        scheduled_loops=kind == "loops",
                        include_archived=kind == "turns",
                        limit=100,
                        cursor=cursor,
                    ),
                )
            )
            listed.extend(item.id for item in page.items)
            cursor = page.next_cursor
            if cursor is None:
                return listed
    finally:
        answering.cancel()
        await client.close()


async def _answer_server_requests(client: AppServerClient) -> None:
    """No one answers a callback here: it stays open for a client that
    attaches. A credential is borrowed from another channel instead.
    """
    async for message in client.incoming():
        if (
            isinstance(message, ServerRequest)
            and message.method == "platformCredentials/resolve"
        ):
            await client.respond(
                message.id, {"status": "unavailable", "reason": "transient"}
            )


def _noop() -> None:
    pass


class _ResumeSlots:
    """Bounded, priority-ordered launch gate for background resumes.

    Waiters wake in ``(priority, order)`` order — cut turns before idle loop
    reopens, each newest first — spaced by ``stagger_s`` unless bypassed.
    """

    def __init__(self, limit: int, stagger_s: Callable[[], float]) -> None:
        self._limit = max(1, limit)
        self._stagger_s = stagger_s
        self._in_use = 0
        self._last_launch: float | None = None
        self._seq = itertools.count()
        self._waiters: list[
            tuple[
                int,
                int,
                int,
                asyncio.Future[Callable[[], None]],
                Callable[[], bool] | None,
            ]
        ] = []
        self._dispatch_handle: asyncio.Handle | None = None
        self._stagger_handle: asyncio.TimerHandle | None = None

    @asynccontextmanager
    async def acquire(
        self,
        *,
        priority: int,
        order: int,
        bypass_stagger: Callable[[], bool] | None = None,
    ) -> AsyncIterator[Callable[[], None]]:
        loop = asyncio.get_running_loop()
        waiter: asyncio.Future[Callable[[], None]] = loop.create_future()
        heapq.heappush(
            self._waiters, (priority, order, next(self._seq), waiter, bypass_stagger)
        )
        self._schedule_dispatch(loop)
        try:
            skip_stagger = await waiter
        except BaseException:
            if waiter.done() and not waiter.cancelled():
                waiter.result()()
                self._release()
            raise
        try:
            yield skip_stagger
        finally:
            self._release()

    def wake_now(self) -> None:
        if self._stagger_handle is not None:
            self._stagger_handle.cancel()
            self._stagger_handle = None
        if not self._waiters:
            return
        with suppress(RuntimeError):
            self._schedule_dispatch(asyncio.get_running_loop())

    def close(self) -> None:
        if self._dispatch_handle is not None:
            self._dispatch_handle.cancel()
            self._dispatch_handle = None
        if self._stagger_handle is not None:
            self._stagger_handle.cancel()
            self._stagger_handle = None

    def _release(self) -> None:
        self._in_use -= 1
        if self._waiters:
            with suppress(RuntimeError):
                self._schedule_dispatch(asyncio.get_running_loop())

    def _schedule_dispatch(self, loop: asyncio.AbstractEventLoop) -> None:
        if self._dispatch_handle is None:
            self._dispatch_handle = loop.call_soon(self._dispatch)

    def _dispatch(self) -> None:
        self._dispatch_handle = None
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return
        stagger = max(0.0, self._stagger_s())
        while self._in_use < self._limit and self._waiters:
            self._drop_done()
            if not self._waiters:
                return
            remaining = self._stagger_remaining(loop, stagger)
            if remaining > 0:
                if not self._wake_bypassed():
                    self._schedule_stagger(loop, remaining)
                    return
                continue
            _priority, _order, _seq, waiter, bypass = heapq.heappop(self._waiters)
            self._in_use += 1
            if bypass is not None and bypass():
                waiter.set_result(_noop)
            else:
                waiter.set_result(self._stamp_launch(loop))

    def _stamp_launch(self, loop: asyncio.AbstractEventLoop) -> Callable[[], None]:
        previous = self._last_launch
        launched_at = loop.time()
        self._last_launch = launched_at

        def skip_stagger() -> None:
            if self._last_launch == launched_at:
                self._last_launch = previous
                self.wake_now()

        return skip_stagger

    def _drop_done(self) -> None:
        while self._waiters and self._waiters[0][3].done():
            heapq.heappop(self._waiters)

    def _stagger_remaining(
        self, loop: asyncio.AbstractEventLoop, stagger: float
    ) -> float:
        if stagger <= 0 or self._last_launch is None:
            return 0.0
        return self._last_launch + stagger - loop.time()

    def _wake_bypassed(self) -> bool:
        index = min(
            (
                i
                for i, item in enumerate(self._waiters)
                if not item[3].done() and item[4] is not None and item[4]()
            ),
            key=lambda i: self._waiters[i][:3],
            default=None,
        )
        if index is None:
            return False
        waiter = self._waiters.pop(index)[3]
        heapq.heapify(self._waiters)
        self._in_use += 1
        waiter.set_result(_noop)
        return True

    def _schedule_stagger(self, loop: asyncio.AbstractEventLoop, delay: float) -> None:
        if self._stagger_handle is not None:
            self._stagger_handle.cancel()
        self._stagger_handle = loop.call_later(delay, self._on_stagger)

    def _on_stagger(self) -> None:
        self._stagger_handle = None
        self._dispatch()


class LeftTurns:
    """Per owner: the sessions still to resume, being resumed, and resumed."""

    def __init__(
        self,
        *,
        concurrency: int | None = None,
        startup_grace_s: float | None = None,
        launch_stagger_s: float | None = None,
    ) -> None:
        self._owners: dict[Owner, _OwnerTurns] = {}
        self._tasks: set[asyncio.Task[None]] = set()
        self._startup_grace_s = startup_grace_s
        self._launch_stagger_s = launch_stagger_s
        limit = _CONCURRENCY if concurrency is None else concurrency
        self._slots = _ResumeSlots(limit, self._stagger_s)

    def _grace_s(self) -> float:
        return (
            STARTUP_GRACE_S if self._startup_grace_s is None else self._startup_grace_s
        )

    def _stagger_s(self) -> float:
        return (
            LAUNCH_STAGGER_S
            if self._launch_stagger_s is None
            else self._launch_stagger_s
        )

    def resume_once(
        self,
        owner: Owner,
        list_left: ListLeft,
        resume: ResumeOne,
        sessions: ProcessSessions,
        lender: LenderOf,
        claim: OwnerClaim | None = None,
        ready: asyncio.Event | None = None,
        list_loops: ListLeft | None = None,
        loop_reopens: LoopReopenReporting | None = None,
    ) -> None:
        """Resume ``owner``'s left turns, and reopen its sessions with loops
        ``list_loops`` lists, unless this process already does or another
        process holds the owner's ``claim``. The listing first waits, at most
        ``LISTING_GRACE_S``, for ``ready``: the opting-in client's first
        listing of its sessions, which the listing's store loads would
        otherwise slow. Once a listing's loop reopens have settled, and their
        overdue loops fired, it reports them as ``loop_reopens`` says.
        """
        self._resume_once(
            owner,
            list_left,
            resume,
            sessions,
            lender,
            claim=claim,
            ready=ready,
            list_loops=list_loops,
            loop_reopens=loop_reopens,
            is_takeover=False,
        )

    def _resume_once(
        self,
        owner: Owner,
        list_left: ListLeft,
        resume: ResumeOne,
        sessions: ProcessSessions,
        lender: LenderOf,
        *,
        claim: OwnerClaim | None,
        ready: asyncio.Event | None,
        list_loops: ListLeft | None,
        loop_reopens: LoopReopenReporting | None,
        is_takeover: bool,
    ) -> None:
        current = self._owners.get(owner)
        if current is not None and (not current.listed.is_set() or current.claimed):
            return
        if current is not None and current.retry is not None:
            current.retry.cancel()
        turns = _OwnerTurns(
            resume=resume,
            sessions=sessions,
            lender=lender,
            claim=AloneInTheStore() if claim is None else claim,
            loop_reopens=loop_reopens,
            is_takeover=is_takeover,
        )
        if current is not None and current.listing_failed:
            # A stop asked of the failed listing holds for this one too.
            turns.stop = current.stop
        if current is not None and not current.elsewhere:
            # Sessions this process still carries on stay its own to read and
            # stop; a loop reopen not started yet gives way to this listing.
            given_way = {
                session_id: entry.task
                for session_id, entry in current.entries.items()
                if entry.kind == "loop"
                and entry.state in {"waiting_for_lender", "queued"}
                and entry.task is not None
            }
            for task in given_way.values():
                task.cancel()
            turns.entries = {
                session_id: entry
                for session_id, entry in current.entries.items()
                if session_id not in given_way
                and (
                    sessions.parked(session_id) is not None
                    or sessions.held_open(session_id)
                )
            }
        self._owners[owner] = turns
        self._spawn(self._list(owner, turns, list_left, ready, list_loops))

    async def read(self, owner: Owner) -> LeftTurnsRead:
        turns = self._owners.get(owner)
        if turns is None:
            return LeftTurnsRead(status="not_resuming", turns=[])
        if turns.elsewhere:
            return LeftTurnsRead(
                status="resumed_elsewhere",
                turns=[
                    LeftTurn(session_id, "running_elsewhere")
                    for session_id in await self._running_elsewhere(turns)
                ],
            )
        listed: list[LeftTurn] = []
        sessions = turns.sessions
        for session_id, entry in _left_turns_of(turns):
            # Outside its own resume, a turn reads as who holds it now.
            if entry.state not in {"resuming", "ended"} and _runs_parked(
                sessions, session_id
            ):
                listed.append(LeftTurn(session_id, "running"))
                continue
            match entry.state:
                case (
                    "waiting_for_lender" | "queued" | "failed" | "running_elsewhere"
                ) if not sessions.held_open(session_id):
                    listed.append(LeftTurn(session_id, entry.state))
                # While its claim is held, only the process's own resume holds
                # the session; after, an open one is a client's.
                case "resuming" if sessions.resuming(
                    session_id
                ) or not sessions.held_open(session_id):
                    listed.append(LeftTurn(session_id, entry.state))
                case _:
                    pass
        return LeftTurnsRead(status=_status(turns), turns=listed)

    async def _running_elsewhere(self, turns: _OwnerTurns) -> list[str]:
        """Of the turns the claim's holder resumes, the ones a process holds
        open.
        """
        try:
            held = await turns.claim.running_elsewhere()
        except Exception:
            logger.warning("Could not read which sessions run elsewhere", exc_info=True)
            return []
        sessions = turns.sessions
        return sorted(
            session_id
            for session_id in held
            if sessions.parked(session_id) is None
            and not sessions.held_open(session_id)
        )

    async def interrupt(self, owner: Owner) -> LeftTurnsStopped:
        """End ``owner``'s left turns: a queued one as interrupted without
        running it, one running with no client by interrupting it. Each is
        answered once; a turn still running after its interrupt stays listed.
        A turn another process runs is left to that process.
        """
        turns = self._owners.get(owner)
        if turns is None:
            return LeftTurnsStopped(status="not_resuming", turns=[])
        async with turns.lock:
            turns.stop.set()
            self._slots.wake_now()
            try:
                await asyncio.wait_for(turns.listed.wait(), RESUME_TIMEOUT_S)
            except TimeoutError:
                return LeftTurnsStopped(status="listing_timed_out", turns=[])
            if turns.elsewhere:
                return LeftTurnsStopped(
                    status="resumed_elsewhere",
                    turns=[
                        StoppedLeftTurn(session_id, "running_elsewhere")
                        for session_id in await self._running_elsewhere(turns)
                    ],
                )
            if pending := _resuming(turns):
                await asyncio.wait(pending)
            stopped: list[StoppedLeftTurn] = []
            for session_id, entry in list(_left_turns_of(turns)):
                outcome = await self._stop(turns, session_id, entry)
                if outcome == "running_elsewhere":
                    self._run_elsewhere(turns, session_id, entry)
                stopped.append(StoppedLeftTurn(session_id, outcome))
                if outcome not in {"still_running", "running_elsewhere"}:
                    del turns.entries[session_id]
                    if entry.watch is not None:
                        entry.watch.cancel()
            await self._settled(turns)
            return LeftTurnsStopped(status=_status(turns), turns=stopped)

    async def _stop(
        self, turns: _OwnerTurns, session_id: str, entry: _Entry
    ) -> LeftTurnOutcome:
        sessions = turns.sessions
        match entry.state:
            case "ended":
                return "ended_before_running"
            case "resumed":
                return await self._interrupt_resumed(turns, session_id, entry)
            case _ if _runs_parked(sessions, session_id) or sessions.held_open(
                session_id
            ):
                # A chat took it since its resume failed: as read reports it.
                return await self._interrupt_resumed(turns, session_id, entry)
            case "running_elsewhere":
                return "running_elsewhere"
            case _:
                return "failed"

    async def _interrupt_resumed(
        self, turns: _OwnerTurns, session_id: str, entry: _Entry
    ) -> LeftTurnOutcome:
        sessions = turns.sessions
        if not _runs_parked(sessions, session_id):
            # Parked for its loops, its own host still holds it open.
            if sessions.parked(session_id) is None and sessions.held_open(session_id):
                return "taken_by_client"
            return "already_ended"
        resumed = await self._resume(
            turns, session_id, left_turn="interrupt", adopt=False
        )
        if resumed in {"taken", "ended"}:
            return "taken_by_client" if resumed == "taken" else "already_ended"
        if _runs_parked(sessions, session_id):
            return "still_running"
        return _STOPPED_BY.get(resumed, "interrupted")

    async def _wait_startup_grace(
        self, turns: _OwnerTurns, ready: asyncio.Event | None
    ) -> None:
        ready_fired = False
        if ready is not None:
            if ready.is_set():
                ready_fired = True
            else:
                with suppress(TimeoutError):
                    await asyncio.wait_for(ready.wait(), LISTING_GRACE_S)
                    ready_fired = True
        grace = self._grace_s()
        if (
            not turns.is_takeover
            and (ready is None or ready_fired)
            and grace > 0
            and not turns.stop.is_set()
        ):
            with suppress(TimeoutError):
                await asyncio.wait_for(turns.stop.wait(), grace)

    async def _list(
        self,
        owner: Owner,
        turns: _OwnerTurns,
        list_left: ListLeft,
        ready: asyncio.Event | None,
        list_loops: ListLeft | None = None,
    ) -> None:
        looping: list[str] = []
        await self._wait_startup_grace(turns, ready)
        try:
            claimed = await turns.claim.acquire()
            if claimed:
                # Both before any resume starts: the claim is let go once
                # nothing waits, and loop sessions not queued yet would not
                # count.
                session_ids, looping = await asyncio.gather(
                    asyncio.wait_for(list_left(), RESUME_TIMEOUT_S),
                    _listed_loops(list_loops),
                )
            else:
                session_ids = []
        except Exception:
            logger.warning("Could not list the turns left mid-flight", exc_info=True)
            # The next channel of the owner lists again, here or elsewhere.
            await self._release(turns)
            turns.listing_failed = True
            turns.listed.set()
            return
        if not claimed:
            logger.info("Another process resumes the turns this owner left")
            turns.elsewhere = True
            turns.listed.set()
            turns.retry = self._spawn(
                self._take_over(owner, turns, list_left, list_loops)
            )
            return
        turns.claimed = True
        session_ids = [
            session_id for session_id in session_ids if session_id not in turns.entries
        ]
        if session_ids:
            logger.info("Resuming sessions left mid-turn: %s", ", ".join(session_ids))
        for order, session_id in enumerate(session_ids):
            entry = _Entry(order=order)
            turns.entries[session_id] = entry
            entry.task = self._spawn(self._resume_entry(turns, session_id, entry))
        reopens = _LoopReopens()
        reopening: list[asyncio.Task[None]] = []
        for order, session_id in enumerate(looping):
            if session_id in turns.entries:
                continue
            entry = _Entry(kind="loop", order=order)
            turns.entries[session_id] = entry
            entry.task = self._spawn(
                self._reopen_entry(turns, session_id, entry, reopens)
            )
            reopening.append(entry.task)
        if reopening and turns.loop_reopens is not None:
            self._spawn(
                self._report_loop_reopens(turns.loop_reopens, reopens, reopening)
            )
        turns.listed.set()
        await self._settled(turns)
        if turns.claimed:
            turns.refresh = self._spawn(self._refresh(turns))

    async def _refresh(self, turns: _OwnerTurns) -> None:
        # A parked turn ends on its own: what is published follows it.
        while turns.claimed:
            await asyncio.sleep(_CLAIM_RETRY_S)
            await self._settled(turns)

    async def _take_over(
        self,
        owner: Owner,
        turns: _OwnerTurns,
        list_left: ListLeft,
        list_loops: ListLeft | None,
    ) -> None:
        """Once the holder lets the owner's claim go, list and resume here."""
        try:
            while True:
                await asyncio.sleep(_CLAIM_RETRY_S)
                try:
                    if await turns.claim.acquire():
                        break
                except Exception:
                    logger.warning("Could not take a left-turns claim", exc_info=True)
        except asyncio.CancelledError:
            # Superseded or closing: a claim it took meanwhile is let go.
            await asyncio.shield(self._release(turns))
            raise
        if self._owners.get(owner) is not turns:
            await self._release(turns)
            return
        turns.retry = None
        self._resume_once(
            owner,
            list_left,
            turns.resume,
            turns.sessions,
            turns.lender,
            claim=turns.claim,
            ready=None,
            list_loops=list_loops,
            loop_reopens=(
                None
                if turns.loop_reopens is None
                else replace(turns.loop_reopens, is_takeover=True)
            ),
            is_takeover=True,
        )

    async def _settled(self, turns: _OwnerTurns) -> None:
        """Publish the turns this process runs; once none is still being
        resumed or waited on, let the owner's claim go so the next opt-in, here
        or in another process, lists again.
        """
        async with turns.publishing:
            await self._publish_or_release(turns)

    async def _publish_or_release(self, turns: _OwnerTurns) -> None:
        if not turns.claimed:
            return
        sessions = turns.sessions
        running = tuple(
            sorted(
                session_id
                for session_id, entry in _left_turns_of(turns)
                if entry.state == "resuming"
                or (entry.state == "resumed" and _runs_parked(sessions, session_id))
            )
        )
        unsettled = any(
            entry.state in {"waiting_for_lender", "queued", "resuming"}
            or (entry.state == "running_elsewhere" and entry.watch is not None)
            for _session_id, entry in _left_turns_of(turns)
        ) or any(
            # A loop reopen waiting for a lender leaves the claim to others: a
            # second process reopening the same session finds it busy.
            entry.kind == "loop" and entry.state in {"queued", "resuming"}
            for entry in turns.entries.values()
        )
        published = () if not unsettled else running
        if published != turns.published:
            try:
                await turns.claim.publish(list(published))
                turns.published = published
            except Exception:
                logger.warning(
                    "Could not publish the left turns resumed", exc_info=True
                )
        if not unsettled:
            turns.claimed = False
            turns.published = None
            if (
                turns.refresh is not None
                and turns.refresh is not asyncio.current_task()
            ):
                turns.refresh.cancel()
            await self._release(turns)

    @asynccontextmanager
    async def _acquire_slot(
        self, turns: _OwnerTurns, *, priority: int, order: int
    ) -> AsyncIterator[Callable[[], None]]:
        watching = True
        changed: asyncio.Future[None] | None = None

        def watch() -> None:
            nonlocal changed
            if not watching:
                return
            changed = turns.lender.changed()
            changed.add_done_callback(on_change)

        def on_change(done: asyncio.Future[None]) -> None:
            if done.cancelled() or not watching:
                return
            if turns.lender.availability() != "durable":
                self._slots.wake_now()
            watch()

        watch()
        try:
            async with self._slots.acquire(
                priority=priority,
                order=order,
                bypass_stagger=lambda: (
                    turns.stop.is_set() or turns.lender.availability() != "durable"
                ),
            ) as skip_stagger:
                watching = False
                if changed is not None:
                    changed.cancel()
                yield skip_stagger
        finally:
            watching = False
            if changed is not None:
                changed.cancel()

    async def _resume_entry(
        self, turns: _OwnerTurns, session_id: str, entry: _Entry
    ) -> None:
        while True:
            await self._wait_for_lender(turns, entry)
            entry.state = "queued"
            async with self._acquire_slot(
                turns, priority=_TURN_PRIORITY, order=entry.order
            ) as skip_stagger:
                # The lender may have left while this waited for a slot.
                if not turns.stop.is_set() and turns.lender.availability() != (
                    "durable"
                ):
                    skip_stagger()
                    continue
                await self._resume_held(turns, session_id, entry, skip_stagger)
                await self._settled(turns)
                return

    async def _reopen_entry(
        self, turns: _OwnerTurns, session_id: str, entry: _Entry, reopens: _LoopReopens
    ) -> None:
        """Reopen an idle session for its scheduled loops, unless a stop was
        asked meanwhile. Busy, another process opened it and fires them.
        """
        while True:
            # Waiting, it no longer counts towards the owner's claim: settle,
            # so the claim goes once nothing else holds it.
            await self._wait_for_lender(
                turns, entry, on_wait=lambda: self._settled(turns)
            )
            entry.state = "queued"
            async with self._acquire_slot(
                turns, priority=_LOOP_PRIORITY, order=entry.order
            ) as skip_stagger:
                if turns.stop.is_set():
                    entry.state = "ended"
                    reopens.outcomes[session_id] = "stopped"
                elif turns.lender.availability() != "durable":
                    skip_stagger()
                    continue
                else:
                    entry.state = "resuming"
                    await self._settled(turns)
                    await self._reopen(turns, session_id, entry, reopens, skip_stagger)
                await self._settled(turns)
                return

    async def _reopen(
        self,
        turns: _OwnerTurns,
        session_id: str,
        entry: _Entry,
        reopens: _LoopReopens,
        on_skipped: Callable[[], None] | None = None,
    ) -> None:
        """The server decides as it opens the session: a turn left in it under
        its recovery cap is carried on, and reads and stops as a left turn;
        any other ends.
        """
        await self._note_overdue(turns, session_id, reopens)
        resumed = await self._resume(
            turns,
            session_id,
            left_turn="interrupt_unrecoverable",
            adopt=True,
            on_skipped=on_skipped,
        )
        reopens.outcomes[session_id] = _reopen_outcome(
            turns.sessions, session_id, resumed
        )
        match resumed:
            case "failed":
                entry.state = "failed"
            case "busy" | "ended":
                entry.state = "ended"
            case _:
                entry.state = "resumed"

    async def _note_overdue(
        self, turns: _OwnerTurns, session_id: str, reopens: _LoopReopens
    ) -> None:
        if turns.loop_reopens is None or turns.loop_reopens.loops_of is None:
            return
        now = time.time()
        try:
            loops = await turns.loop_reopens.loops_of(session_id)
        except Exception:
            logger.warning("Could not read a loop session's loops", exc_info=True)
            return
        due = frozenset(loop for loop, next_at in loops.items() if next_at <= now)
        if due:
            reopens.overdue[session_id] = (due, now)

    async def _report_loop_reopens(
        self,
        reporting: LoopReopenReporting,
        reopens: _LoopReopens,
        reopening: list[asyncio.Task[None]],
    ) -> None:
        await asyncio.wait(reopening)
        duration_ms = int((time.monotonic() - reopens.started_at) * 1000)
        # Only sessions this reopen left idle: a turn, carried on or already
        # running where the process held it open, holds its loops back however
        # long it runs.
        overdue = {
            session_id: due
            for session_id, due in reopens.overdue.items()
            if reopens.outcomes.get(session_id) in {"reopened", "ended_turn"}
        }
        fired, gone, timed_out = await _overdue_fired(reporting.loops_of, overdue)
        counts = Counter(reopens.outcomes.values())
        done = LoopReopenReport(
            is_takeover=reporting.is_takeover,
            session_count=len(reopening),
            reopened_count=counts["reopened"],
            carried_on_turn_count=counts["carried_on_turn"],
            ended_turn_count=counts["ended_turn"],
            already_open_count=counts["already_open"],
            deleted_count=counts["deleted"],
            running_elsewhere_count=counts["running_elsewhere"],
            stopped_count=counts["stopped"],
            failed_count=counts["failed"],
            unsettled_count=len(reopening) - len(reopens.outcomes),
            overdue_count=len(overdue) - gone,
            overdue_fired_count=fired,
            is_timed_out=timed_out,
            duration_ms=duration_ms,
        )
        try:
            await reporting.report(done)
        except Exception:
            logger.warning("Could not report the loop sessions reopened", exc_info=True)

    async def _resume_held(
        self,
        turns: _OwnerTurns,
        session_id: str,
        entry: _Entry,
        on_skipped: Callable[[], None] | None = None,
    ) -> None:
        left_turn: LeftTurnAction = "interrupt" if turns.stop.is_set() else "carry_on"
        entry.state = "resuming"
        await self._settled(turns)
        match await self._resume(
            turns, session_id, left_turn=left_turn, adopt=True, on_skipped=on_skipped
        ):
            case "resumed":
                # An interrupted turn can run on, parked as its channel closed.
                ended = left_turn == "interrupt" and not _runs_parked(
                    turns.sessions, session_id
                )
                entry.state = "ended" if ended else "resumed"
            case "adopted" | "taken":
                # Read and stop go by who holds it when they are asked.
                entry.state = "resumed"
            case "failed":
                # A resume cut after its turn started left it parked, or a
                # client opened it meanwhile: read and stop go by who holds it.
                sessions = turns.sessions
                held = sessions.parked(session_id) is not None or sessions.held_open(
                    session_id
                )
                entry.state = "resumed" if held else "failed"
            case "busy":
                self._run_elsewhere(turns, session_id, entry)
            case "ended":
                # A delete took it first: no left turn any longer.
                if turns.entries.get(session_id) is entry:
                    del turns.entries[session_id]

    async def _resume(
        self,
        turns: _OwnerTurns,
        session_id: str,
        *,
        left_turn: LeftTurnAction,
        adopt: bool,
        on_skipped: Callable[[], None] | None = None,
    ) -> _Resumed:
        sessions = turns.sessions
        # One deadline for the claim and the resume: a client resume waiting
        # behind it waits as long, in all.
        deadline = asyncio.get_running_loop().time() + RESUME_TIMEOUT_S
        try:
            async with asyncio.timeout_at(deadline):
                claim = await sessions.begin_resume(session_id)
        except TimeoutError:
            logger.warning("Session %s left mid-turn stayed busy", session_id)
            return "failed"
        # A client may have opened it while this waited for the claim. A
        # parked session's own host still holds it open.
        parked = sessions.parked(session_id) is not None
        outcome: _Resumed | None = None
        if not parked and sessions.held_open(session_id):
            outcome = "taken"
        elif parked and adopt:
            outcome = "adopted"
        elif not parked and not adopt:
            outcome = "ended"
        if outcome is not None:
            sessions.end_resume(session_id, claim)
            if on_skipped is not None:
                on_skipped()
            return outcome
        try:
            async with asyncio.timeout_at(deadline):
                await turns.resume(session_id, left_turn)
        except AppServerResponseError as exc:
            return _refused(session_id, exc)
        except Exception:
            logger.warning(
                "Could not resume session %s left mid-turn", session_id, exc_info=True
            )
            return "failed"
        finally:
            sessions.end_resume(session_id, claim)
        return "resumed"

    def _run_elsewhere(
        self, turns: _OwnerTurns, session_id: str, entry: _Entry
    ) -> None:
        entry.state = "running_elsewhere"
        if entry.watch is None or entry.watch.done():
            entry.watch = self._spawn(self._resume_when_free(turns, session_id, entry))

    async def _resume_when_free(
        self, turns: _OwnerTurns, session_id: str, entry: _Entry
    ) -> None:
        """Once the other process lets the session go, its turn is left again:
        resume it, or end it if a stop was asked meanwhile.
        """
        failing = False
        while entry.state == "running_elsewhere":
            try:
                await turns.claim.until_free(session_id)
            except Exception:
                if not failing:
                    logger.warning(
                        "Could not watch session %s run elsewhere",
                        session_id,
                        exc_info=True,
                    )
                failing = True
                await asyncio.sleep(_WATCH_RETRY_S)
                continue
            # Not inside a stop: it answers the turn as it finds it, and a
            # stop after waits for this resume.
            async with turns.lock:
                if turns.entries.get(session_id) is not entry:
                    return
                entry.state = "queued"
                entry.task = self._spawn(self._resume_entry(turns, session_id, entry))
            # Busy again, it reads as running elsewhere, and this watches on.
            await asyncio.shield(entry.task)

    async def _wait_for_lender(
        self,
        turns: _OwnerTurns,
        entry: _Entry,
        on_wait: Callable[[], Awaitable[None]] | None = None,
    ) -> None:
        if turns.stop.is_set():
            return
        stopped = asyncio.ensure_future(turns.stop.wait())
        try:
            while not turns.stop.is_set():
                # Taken before the check, so no change between them is lost.
                changed = turns.lender.changed()
                if turns.lender.availability() == "durable":
                    changed.cancel()
                    return
                if entry.state != "waiting_for_lender":
                    entry.state = "waiting_for_lender"
                    if on_wait is not None:
                        await on_wait()
                try:
                    await asyncio.wait(
                        {changed, stopped}, return_when=asyncio.FIRST_COMPLETED
                    )
                finally:
                    changed.cancel()
        finally:
            stopped.cancel()

    def _spawn(self, work: Awaitable[None]) -> asyncio.Task[None]:
        task = asyncio.ensure_future(work)
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)
        return task

    async def stop_resuming(self) -> None:
        self._slots.close()
        for task in tuple(self._tasks):
            task.cancel()
        await asyncio.gather(*self._tasks, return_exceptions=True)

    async def close(self) -> None:
        await self.stop_resuming()
        for turns in self._owners.values():
            await self._release(turns)

    async def _release(self, turns: _OwnerTurns) -> None:
        try:
            await turns.claim.release()
        except Exception:
            logger.warning("Could not release a left-turns claim", exc_info=True)


async def _overdue_fired(
    loops_of: LoopsOf | None, overdue: dict[str, tuple[frozenset[str], float]]
) -> tuple[int, int, bool]:
    """Of the sessions with loops due at their reopen: how many saw them all
    fire, a fire moving its next run past that reopen; how many lost them all
    to a delete, theirs or the session's, before; and whether the wait gave up.
    """
    if loops_of is None or not overdue:
        return 0, 0, False
    waiting = dict(overdue)
    fired = gone = 0
    failing = False
    deadline = time.monotonic() + _OVERDUE_WAIT_S
    while True:
        for session_id, (due, at) in list(waiting.items()):
            try:
                loops = await loops_of(session_id)
            except Exception:
                if not failing:
                    logger.warning(
                        "Could not read a loop session's loops", exc_info=True
                    )
                failing = True
                continue
            left = [loop for loop in due if loop in loops]
            if all(loops[loop] > at for loop in left):
                if left:
                    fired += 1
                else:
                    gone += 1
                del waiting[session_id]
        if not waiting:
            return fired, gone, False
        if time.monotonic() >= deadline:
            return fired, gone, True
        await asyncio.sleep(_OVERDUE_POLL_S)


# A reopen adopts a session it finds open, so ``_resume`` answers ``ended``
# only for a session deleted first.
_REOPEN_ENDED_BY: dict[_Resumed, LoopReopenOutcome] = {
    "failed": "failed",
    "busy": "running_elsewhere",
    "ended": "deleted",
    "adopted": "already_open",
    "taken": "already_open",
}


def _reopen_outcome(
    sessions: ProcessSessions, session_id: str, resumed: _Resumed
) -> LoopReopenOutcome:
    if resumed != "resumed":
        return _REOPEN_ENDED_BY[resumed]
    if _runs_parked(sessions, session_id):
        return "carried_on_turn"
    parked = sessions.parked(session_id)
    if isinstance(parked, EndsLeftTurns) and parked.ended_left_turn():
        return "ended_turn"
    return "reopened"


_STOPPED_BY: dict[_Resumed, LeftTurnOutcome] = {
    "failed": "failed",
    "busy": "running_elsewhere",
}


def _refused(session_id: str, exc: AppServerResponseError) -> _Resumed:
    data = exc.error.data
    if (
        exc.error.code == ProtocolErrorCode.NOT_FOUND
        and isinstance(data, dict)
        and data.get("harnessCode") == SESSION_NOT_FOUND
    ):
        # A delete took it first.
        logger.info("Session %s left to resume is gone", session_id)
        return "ended"
    if _is_busy(exc):
        logger.info("Session %s left mid-turn runs elsewhere", session_id)
        return "busy"
    logger.warning(
        "Could not resume session %s left mid-turn", session_id, exc_info=exc
    )
    return "failed"


def _is_busy(exc: AppServerResponseError) -> bool:
    data = exc.error.data
    return (
        exc.error.code == ProtocolErrorCode.CONFLICT
        and isinstance(data, dict)
        and data.get("harnessCode") == "session_busy"
    )


async def _listed_loops(list_loops: ListLeft | None) -> list[str]:
    """Best effort: a failed listing leaves the loops to the next restart and
    the left turns unaffected.
    """
    if list_loops is None:
        return []
    try:
        return await asyncio.wait_for(list_loops(), RESUME_TIMEOUT_S)
    except Exception:
        logger.warning(
            "Could not list the sessions with scheduled loops", exc_info=True
        )
        return []


def _runs_parked(sessions: ProcessSessions, session_id: str) -> bool:
    parked = sessions.parked(session_id)
    return parked is not None and parked.runs_turn()


def _resuming(turns: _OwnerTurns) -> list[asyncio.Task[None]]:
    """The tasks a stop waits for: left turns, and loop reopens deciding
    whether they carry one on.
    """
    return [
        entry.task
        for entry in turns.entries.values()
        if entry.task is not None
        and not entry.task.done()
        and (entry.kind == "turn" or entry.state == "resuming")
    ]


def _left_turns_of(turns: _OwnerTurns) -> list[tuple[str, _Entry]]:
    """The left turns, and the loop reopens whose session still runs the turn
    its resume carried on.
    """
    return [
        (session_id, entry)
        for session_id, entry in turns.entries.items()
        if entry.kind == "turn"
        or (entry.state == "resumed" and _runs_parked(turns.sessions, session_id))
    ]


def _status(turns: _OwnerTurns) -> LeftTurnsStatus:
    if not turns.listed.is_set():
        return "listing"
    if turns.elsewhere:
        return "resumed_elsewhere"
    return "listing_failed" if turns.listing_failed else "listed"


async def close_left_turns_first(
    left_turns: LeftTurns, open_sessions: OpenSessions
) -> None:
    """A resume cut by the exit parks its session as its channel closes: stop
    parked sessions only after that. The owner's claim goes last: until those
    sessions stop, another process taking it would find them busy.
    """
    await left_turns.stop_resuming()
    await open_sessions.close()
    await left_turns.close()


__all__ = [
    "LAUNCH_STAGGER_S",
    "LISTING_GRACE_S",
    "RESUME_TIMEOUT_S",
    "STARTUP_GRACE_S",
    "AccountLender",
    "AloneInTheStore",
    "EndsLeftTurns",
    "LeftKind",
    "LeftTurn",
    "LeftTurnAction",
    "LeftTurnOutcome",
    "LeftTurnState",
    "LeftTurns",
    "LeftTurnsRead",
    "LeftTurnsStatus",
    "LeftTurnsStopped",
    "LenderOf",
    "ListOnOwnChannel",
    "LoopReopenOutcome",
    "LoopReopenReport",
    "LoopReopenReporting",
    "LoopsOf",
    "OpenLeftTurnChannel",
    "Owner",
    "OwnerClaim",
    "Parked",
    "ProcessSessions",
    "ReportLoopReopens",
    "RequestOnOwnChannel",
    "ResumeClaim",
    "ResumeOne",
    "SignsInItself",
    "StoppedLeftTurn",
    "close_left_turns_first",
    "list_on_own_channel",
    "owner_key",
    "request_on_own_channel",
    "resume_on_own_channel",
]
