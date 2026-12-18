"""Wait for, stop and read a root Session's subagents through the Session API.

``SessionApiSubagents`` serves ``session/subagents/wait`` and
``session/subagents/interrupt``, and the status column of
``session/subagents/read``, for a Session on the Session API path, and that
read's list, statuses, usage and spawns for a target Session, from Session API
procedures only: ``app_server/subagents/list`` names the subagents,
``app_server/session/read`` gives each one's active Turn with the bookmark of
that read, ``app_server/session/events/read`` follows a subagent until its Turn
ends, and ``app_server/session/turn/interrupt`` stops it. None of them needs the
runtime to keep a list of running subagents.

Vibe keeps one level of subagents, so the root's direct subagents are all of
them. A subagent the runtime holds but has not loaded runs no Turn and is not
listed: a subagent reserved but not started yet is not waited for.
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncGenerator, AsyncIterator, Awaitable, Sequence
from contextlib import aclosing
from dataclasses import dataclass
import logging
from typing import Protocol, cast

from mistralai_vibe_local_harness.session_api.app_server.session import (
    UnsupportedSessionProcedureError,
)
from mistralai_vibe_local_harness.session_api.app_server.session.models import (
    CancelledTermination,
    ClientTransportStreamItem,
    CompletedTermination,
    Event,
    EventBatch,
    FailedTermination,
    ListPageRequest,
    PageRequest,
    SessionModel,
    SessionTerminatedEvent,
    ToolCallHistoryEntry,
    ToolResultHistoryEntry,
    TransportStreamEnded,
    TurnTerminatedEvent,
)
from mistralai_vibe_local_harness.session_api.app_server.session.procedures import (
    EventsReadParams,
    SessionReadParams,
    SessionReadResponse,
    SubagentSession,
    SubagentsListParams,
    SubagentsListResponse,
    TurnInterruptParams,
    TurnInterruptResponse,
)
from mistralai_vibe_local_harness.vibe import HarnessStaleTurnError
from vibe.app_server._client_provided_tools import ClientToolCaller
from vibe.app_server._session_api_commands import RefusalTranslation
from vibe.app_server._session_api_projection import SPAWN_TOOL
from vibe.app_server.protocol import (
    SessionSubagentsInterruptResponse,
    SessionSubagentsWaitResponse,
    SubagentInterruptOutcome,
    SubagentInterruptResult,
    SubagentRef,
    SubagentRunStatus,
    SubagentUsage,
)

logger = logging.getLogger(__name__)

STREAM_RETRY_SECONDS = 0.1
"""How long a wait pauses before it lists again a subagent it cannot follow."""

_LATEST_TURN = PageRequest(limit=1, direction="backward")
_ALL_HISTORY = PageRequest(limit=1_000_000, direction="forward")

RELIST_SECONDS = 5.0
"""How long a wait follows the Turns it found before it lists the subagents again.

A subagent unloaded or closed mid-Turn may never publish its end; listing again
finds it gone.
"""


class SubagentsTransport(Protocol):
    """The slice of a Session API transport that subagent waits and stops use."""

    async def request[ResultT: SessionModel](
        self, method: str, params: SessionModel, result_type: type[ResultT]
    ) -> ResultT: ...

    def read_events(
        self, params: EventsReadParams
    ) -> AsyncIterator[ClientTransportStreamItem]: ...


@dataclass(frozen=True, slots=True)
class _UnreadSubagent:
    """A listed subagent whose Session could not be read: it may be running."""

    session_id: str
    name: str
    agent_type: str | None
    error: str

    def ref(self) -> SubagentRef:
        return SubagentRef(
            session_id=self.session_id, name=self.name, agent_type=self.agent_type
        )


@dataclass(frozen=True, slots=True)
class _RunningSubagent:
    """A subagent with a Turn running at the read that found it."""

    session_id: str
    name: str
    agent_type: str | None
    turn_id: str
    read_event_id: str

    def ref(self) -> SubagentRef:
        return SubagentRef(
            session_id=self.session_id, name=self.name, agent_type=self.agent_type
        )


@dataclass(frozen=True, slots=True)
class SubagentReading:
    """One listed subagent as the Session API reads it, for ``session/subagents/read``.

    ``status`` is unknown and ``usage`` None when its read failed or ran out of
    time. ``spawn_entry_id`` and ``spawn_call_id`` name the root's
    ``agents.spawn`` call that started it, None when the root's history does
    not hold it or was not read in time.
    """

    session_id: str
    name: str
    agent_type: str | None
    status: SubagentRunStatus
    usage: SubagentUsage | None
    spawn_entry_id: str | None
    spawn_call_id: str | None


class SessionApiSubagents:
    """The waits, stops and reads of one root Session's subagents."""

    def __init__(
        self,
        transport: SubagentsTransport,
        root_session_id: str,
        *,
        refusals: RefusalTranslation,
    ) -> None:
        self._transport = transport
        self._root_id = root_session_id
        self._refusals = refusals
        # Last read error logged per subagent, so a persistent failure is
        # warned once per distinct error across retries and wait slices.
        self._logged_read_errors: dict[str, str] = {}
        # Last list error logged, so repeated list failures during a wait do
        # not flood the logs.
        self._logged_list_error: str | None = None

    async def wait(self, timeout_ms: int) -> SessionSubagentsWaitResponse:
        """Wait up to ``timeout_ms`` until no subagent has a Turn running.

        Starts no Turn of the root's: a subagent's late result stays queued for
        it. Each round follows every running Turn to its end for up to
        ``RELIST_SECONDS`` and retries only unread subagents on an exponential
        backoff up to ``RELIST_SECONDS``, then lists the subagents again so a
        Turn started meanwhile is waited for too. A subagent that cannot be
        read, or a failed ``subagents/list``, counts as not yet settled and is
        retried with backoff until the deadline. ``running`` names the
        subagents found running by the last successful listing when the time
        ran out.
        """
        found: list[_RunningSubagent | _UnreadSubagent] = []
        unread_delays: dict[str, float] = {}
        list_delay = STREAM_RETRY_SECONDS
        try:
            async with asyncio.timeout(timeout_ms / 1000):
                while True:
                    try:
                        current = await self._running()
                    except Exception as exc:
                        self._record_list_error(exc)
                        await asyncio.sleep(list_delay)
                        list_delay = min(list_delay * 2, RELIST_SECONDS)
                        continue
                    self._logged_list_error = None
                    list_delay = STREAM_RETRY_SECONDS
                    found = current
                    if not found:
                        return SessionSubagentsWaitResponse(settled=True)
                    await self._until_ended(found, unread_delays)
        except TimeoutError:
            return SessionSubagentsWaitResponse(
                settled=False, running=[subagent.ref() for subagent in found]
            )

    async def interrupt(self, reason: str) -> SessionSubagentsInterruptResponse:
        """Interrupt the running Turn of each subagent, with ``reason``.

        One result per subagent found running, in name order; a subagent that
        cannot be read is reported failed, as it may still run. Does not wait
        for the subagents to settle.
        """
        found = await self._running()
        results = await asyncio.gather(
            *(self._interrupt(subagent, reason) for subagent in found)
        )
        return SessionSubagentsInterruptResponse(results=list(results))

    async def statuses(self) -> dict[str, SubagentRunStatus]:
        """Each listed subagent's status, by Session ID, as its Session reads.

        Running while a Turn is active, closed once its Session ended, else how
        its last Turn ended. A subagent that cannot be read, or that has run no
        Turn yet, is left out.
        """
        listed = await self._list()
        reads = await asyncio.gather(
            *(self._read(item.session.id, turns=_LATEST_TURN) for item in listed),
            return_exceptions=True,
        )
        statuses: dict[str, SubagentRunStatus] = {}
        for item, read in zip(listed, reads, strict=True):
            if isinstance(read, BaseException):
                if not isinstance(read, Exception):
                    raise read
                logger.warning(
                    "Could not read subagent Session %s", item.session.id, exc_info=read
                )
                continue
            status = _status(read)
            if status is not None:
                statuses[item.session.id] = status
        return statuses

    async def readings(self, deadline: float) -> list[SubagentReading]:
        """Each listed subagent in spawn order, with its status, usage and spawn.

        The listing must finish by ``deadline``, an event-loop time, or this
        raises ``TimeoutError``. Each subagent's read, and the root's read for
        the spawns, are given up at ``deadline``: the subagent is still listed.
        A subagent's spawn is the root's latest successful ``agents.spawn`` call
        with its name started before it: a spawn result names no Session.
        """
        async with asyncio.timeout_at(deadline):
            listed = await self._list()
        listed.sort(key=lambda item: (item.session.created_at, item.session.id))
        spawns = asyncio.ensure_future(
            _by(deadline, self._spawns(), f"the spawns of Session {self._root_id}")
        )
        reads = await asyncio.gather(
            *(
                _by(
                    deadline,
                    self._read(item.session.id, turns=_LATEST_TURN),
                    f"subagent Session {item.session.id}",
                )
                for item in listed
            )
        )
        calls = await spawns
        readings: list[SubagentReading] = []
        for item, read in zip(listed, reads, strict=True):
            spawn = next(
                (
                    call
                    for call in reversed(calls or [])
                    if _spawned_name(call) == item.name
                    and call.created_at <= item.session.created_at
                ),
                None,
            )
            readings.append(
                SubagentReading(
                    session_id=item.session.id,
                    name=item.name,
                    agent_type=item.config_name,
                    status=_reading_status(
                        item, read, spawned=None if calls is None else spawn is not None
                    ),
                    usage=_usage(read),
                    spawn_entry_id=spawn.id if spawn is not None else None,
                    spawn_call_id=spawn.tool_call_id if spawn is not None else None,
                )
            )
        return readings

    async def _spawns(self) -> list[ToolCallHistoryEntry]:
        """The root's ``agents.spawn`` calls that did not fail, in history order."""
        read = await self._transport.request(
            "app_server/session/read",
            SessionReadParams(session_id=self._root_id, history=_ALL_HISTORY),
            SessionReadResponse,
        )
        entries = read.state.history.items if read.state.history is not None else []
        failed = {
            entry.tool_call_id
            for entry in entries
            if isinstance(entry, ToolResultHistoryEntry) and entry.error is not None
        }
        return [
            entry
            for entry in entries
            if isinstance(entry, ToolCallHistoryEntry)
            and entry.name == SPAWN_TOOL
            and entry.tool_call_id not in failed
        ]

    async def _interrupt(
        self, subagent: _RunningSubagent | _UnreadSubagent, reason: str
    ) -> SubagentInterruptResult:
        """Interrupt ``subagent``'s Turn, or the Turn it started since it was read.

        A subagent whose Turn ended before the interrupt is read again: one that
        started another Turn meanwhile gets that one interrupted, once; one that
        is idle is reported not running.
        """
        if isinstance(subagent, _UnreadSubagent):
            return _result(
                subagent, SubagentInterruptOutcome.FAILED, error=subagent.error
            )
        try:
            if await self._interrupt_turn(
                subagent.session_id, subagent.turn_id, reason
            ):
                return _result(subagent, SubagentInterruptOutcome.INTERRUPTED)
            turn_id = (await self._read(subagent.session_id)).state.active_turn_id
            if turn_id is not None and await self._interrupt_turn(
                subagent.session_id, turn_id, reason
            ):
                return _result(subagent, SubagentInterruptOutcome.INTERRUPTED)
        except Exception as exc:
            logger.warning(
                "Could not interrupt subagent %s", subagent.name, exc_info=True
            )
            return _result(
                subagent,
                SubagentInterruptOutcome.FAILED,
                error=f"{type(exc).__name__}: {exc}",
            )
        return _result(subagent, SubagentInterruptOutcome.NOT_RUNNING)

    async def _interrupt_turn(self, session_id: str, turn_id: str, reason: str) -> bool:
        """Interrupt ``turn_id``; False when it is no longer the active Turn."""
        try:
            async with self._refusals(_no_active_turn):
                await self._transport.request(
                    "app_server/session/turn/interrupt",
                    TurnInterruptParams(
                        session_id=session_id, expected_turn_id=turn_id, reason=reason
                    ),
                    TurnInterruptResponse,
                )
        except HarnessStaleTurnError:
            return False
        return True

    async def _running(self) -> list[_RunningSubagent | _UnreadSubagent]:
        """The subagents with a Turn running, or that could not be read, in name
        order.
        """
        listed = [
            item for item in await self._list() if item.session.status != "terminated"
        ]
        reads = await asyncio.gather(
            *(self._read(item.session.id) for item in listed), return_exceptions=True
        )
        found: list[_RunningSubagent | _UnreadSubagent] = []
        for item, read in zip(listed, reads, strict=True):
            if isinstance(read, BaseException):
                if not isinstance(read, Exception):
                    raise read
                if isinstance(read, UnsupportedSessionProcedureError):
                    # The local transport refuses a subagent it has not loaded,
                    # or that left the tree: it runs no Turn. Another runtime's
                    # refusal is not recognised here and counts as unread, so
                    # a wait never settles early on it.
                    self._logged_read_errors.pop(item.session.id, None)
                    continue
                error = self._record_read_error(item.session.id, read)
                found.append(
                    _UnreadSubagent(
                        session_id=item.session.id,
                        name=item.name,
                        agent_type=item.config_name,
                        error=error,
                    )
                )
                continue
            self._logged_read_errors.pop(item.session.id, None)
            turn_id = read.state.active_turn_id
            if turn_id is not None:
                found.append(
                    _RunningSubagent(
                        session_id=item.session.id,
                        name=item.name,
                        agent_type=item.config_name,
                        turn_id=turn_id,
                        read_event_id=read.last_event_id,
                    )
                )
        active_ids = {item.session.id for item in listed}
        for session_id in list(self._logged_read_errors):
            if session_id not in active_ids:
                self._logged_read_errors.pop(session_id, None)
        return sorted(found, key=lambda subagent: subagent.name)

    def _record_read_error(self, session_id: str, exc: Exception) -> str:
        """Format a subagent read error and warn once per distinct error."""
        error = f"{type(exc).__name__}: {exc}"
        if self._logged_read_errors.get(session_id) != error:
            self._logged_read_errors[session_id] = error
            logger.warning(
                "Could not read subagent Session %s", session_id, exc_info=exc
            )
        return error

    def _record_list_error(self, exc: Exception) -> None:
        """Warn once per distinct ``subagents/list`` failure during ``wait``."""
        error = f"{type(exc).__name__}: {exc}"
        if self._logged_list_error != error:
            self._logged_list_error = error
            logger.warning(
                "Could not list subagents of Session %s", self._root_id, exc_info=exc
            )

    async def client_tool_caller(self, session_id: str) -> ClientToolCaller:
        """Name ``session_id``, the root or one of its subagents, as the caller
        of a client tool, as the local runtime's Host names it: the name and
        agent type the root's listing gives a subagent.
        """
        if session_id == self._root_id:
            return ClientToolCaller(session_id=session_id, root_session_id=session_id)
        listed = next(
            (item for item in await self._list() if item.session.id == session_id), None
        )
        return ClientToolCaller(
            session_id=session_id,
            root_session_id=self._root_id,
            parent_session_id=self._root_id,
            name=listed.name if listed is not None else None,
            agent_type=listed.config_name if listed is not None else None,
        )

    async def _list(self) -> list[SubagentSession]:
        items: list[SubagentSession] = []
        cursor: str | None = None
        while True:
            page = await self._transport.request(
                "app_server/subagents/list",
                SubagentsListParams(
                    parent_session_id=self._root_id, page=ListPageRequest(cursor=cursor)
                ),
                SubagentsListResponse,
            )
            items.extend(page.items)
            cursor = page.next_cursor
            if cursor is None:
                return items

    async def _read(
        self, session_id: str, *, turns: PageRequest | None = None
    ) -> SessionReadResponse:
        return await self._transport.request(
            "app_server/session/read",
            SessionReadParams(session_id=session_id, turns=turns),
            SessionReadResponse,
        )

    async def _until_ended(
        self,
        found: Sequence[_RunningSubagent | _UnreadSubagent],
        unread_delays: dict[str, float],
    ) -> None:
        """Return once each running Turn of ``found`` ended and each unread
        subagent became readable and settled, or after ``RELIST_SECONDS``.

        Running subagents keep their ``events/read`` streams open for the whole
        ``RELIST_SECONDS`` window. Unread subagents are retried on their own
        with exponential backoff starting at ``STREAM_RETRY_SECONDS`` up to
        ``RELIST_SECONDS``, so one persistent read failure never tears down
        running streams or turns ``wait`` into a busy relist loop.
        """
        running = [sub for sub in found if isinstance(sub, _RunningSubagent)]
        unread = [sub for sub in found if isinstance(sub, _UnreadSubagent)]
        unread_ids = {sub.session_id for sub in unread}
        for session_id in list(unread_delays):
            if session_id not in unread_ids:
                unread_delays.pop(session_id, None)
        try:
            async with asyncio.timeout(RELIST_SECONDS):
                ended = await asyncio.gather(
                    *(self._turn_ended(s) for s in running),
                    *(self._unread_ended(s, unread_delays) for s in unread),
                )
        except TimeoutError:
            return
        if not all(ended):
            await asyncio.sleep(STREAM_RETRY_SECONDS)

    async def _unread_ended(
        self, subagent: _UnreadSubagent, unread_delays: dict[str, float]
    ) -> bool:
        """Retry reading ``subagent`` with backoff until it settles or becomes
        followable, without disturbing other subagents' streams.
        """
        delay = unread_delays.get(subagent.session_id, STREAM_RETRY_SECONDS)
        while True:
            await asyncio.sleep(delay)
            delay = min(delay * 2, RELIST_SECONDS)
            unread_delays[subagent.session_id] = delay
            try:
                read = await self._read(subagent.session_id)
            except UnsupportedSessionProcedureError:
                self._logged_read_errors.pop(subagent.session_id, None)
                unread_delays.pop(subagent.session_id, None)
                return True
            except Exception as exc:
                self._record_read_error(subagent.session_id, exc)
                continue
            self._logged_read_errors.pop(subagent.session_id, None)
            unread_delays.pop(subagent.session_id, None)
            if read.state.session.status == "terminated":
                return True
            turn_id = read.state.active_turn_id
            if turn_id is None:
                return True
            return await self._turn_ended(
                _RunningSubagent(
                    session_id=subagent.session_id,
                    name=subagent.name,
                    agent_type=subagent.agent_type,
                    turn_id=turn_id,
                    read_event_id=read.last_event_id,
                )
            )

    async def _turn_ended(self, subagent: _RunningSubagent) -> bool:
        """Follow ``subagent`` from its read until its Turn or Session ends.

        False when the stream ended first.
        """
        stream = cast(
            AsyncGenerator[ClientTransportStreamItem],
            self._transport.read_events(
                EventsReadParams(
                    session_id=subagent.session_id,
                    after_event_id=subagent.read_event_id,
                )
            ),
        )
        try:
            async with aclosing(stream):
                async for item in stream:
                    if isinstance(item, TransportStreamEnded):
                        return False
                    if any(_ends(event, subagent.turn_id) for event in _events(item)):
                        return True
        except Exception:
            # As a stream that ends early: the next listing reads it again.
            logger.warning(
                "Lost the event stream of subagent Session %s",
                subagent.session_id,
                exc_info=True,
            )
        return False


def _events(item: ClientTransportStreamItem) -> Sequence[Event]:
    if isinstance(item, EventBatch):
        return item.events
    if isinstance(item, Event):
        return (item,)
    return ()


def _ends(event: Event, turn_id: str) -> bool:
    payload = event.payload
    if isinstance(payload, SessionTerminatedEvent):
        return True
    return isinstance(payload, TurnTerminatedEvent) and payload.turn.id == turn_id


def _status(read: SessionReadResponse) -> SubagentRunStatus | None:
    state = read.state
    if state.session.status == "terminated":
        return SubagentRunStatus.CLOSED
    if state.active_turn_id is not None:
        return SubagentRunStatus.RUNNING
    latest = state.turns.items[0] if state.turns and state.turns.items else None
    match latest.termination if latest is not None else None:
        case CompletedTermination():
            return SubagentRunStatus.IDLE
        case CancelledTermination():
            return SubagentRunStatus.INTERRUPTED
        case FailedTermination():
            return SubagentRunStatus.FAILED
        case _:
            return None


def _reading_status(
    item: SubagentSession, read: SessionReadResponse | None, *, spawned: bool | None
) -> SubagentRunStatus:
    """``spawned`` says whether a spawn call that did not fail started it, None
    when the root's history was not read.
    """
    if item.session.status == "terminated":
        return SubagentRunStatus.CLOSED
    if read is None:
        return SubagentRunStatus.UNKNOWN
    status = _status(read)
    if status is not None:
        return status
    # No Turn yet: its first Turn is about to start, unless its spawn failed
    # once the Session existed (its first message refused), as a local
    # subagent whose creation failed.
    return SubagentRunStatus.FAILED if spawned is False else SubagentRunStatus.RUNNING


def _usage(read: SessionReadResponse | None) -> SubagentUsage | None:
    usage = read.state.usage if read is not None else None
    if usage is None:
        return None
    return SubagentUsage(
        input_tokens=usage.input_tokens,
        output_tokens=usage.output_tokens,
        cached_input_tokens=usage.cached_input_tokens,
        total_tokens=usage.input_tokens + usage.output_tokens,
    )


def _spawned_name(call: ToolCallHistoryEntry) -> str | None:
    arguments = call.arguments
    name = arguments.get("name") if isinstance(arguments, dict) else None
    return name if isinstance(name, str) else None


async def _by[T](deadline: float, read: Awaitable[T], what: str) -> T | None:
    """``read``'s result, or None when it fails or does not finish by ``deadline``."""
    try:
        async with asyncio.timeout_at(deadline):
            return await read
    except TimeoutError:
        logger.warning("Gave up reading %s: out of time", what)
    except Exception:
        logger.warning("Could not read %s", what, exc_info=True)
    return None


def _result(
    subagent: _RunningSubagent | _UnreadSubagent,
    outcome: SubagentInterruptOutcome,
    *,
    error: str | None = None,
) -> SubagentInterruptResult:
    return SubagentInterruptResult(
        session_id=subagent.session_id, name=subagent.name, outcome=outcome, error=error
    )


async def _no_active_turn() -> str | None:
    # A refused interrupt is read again by the caller, not named in its error.
    return None


__all__ = [
    "RELIST_SECONDS",
    "STREAM_RETRY_SECONDS",
    "SessionApiSubagents",
    "SubagentReading",
    "SubagentsTransport",
]
