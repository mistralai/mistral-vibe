"""Waiting for, stopping and reading subagents through Session API procedures only.

The runtime is a Session API transport kept in memory, so a test can force the
races a real runtime only hits by chance: a subagent that starts a Turn while
it is stopped, or once a wait has seen it end. The end-to-end behavior on the
local runtime is in ``test_session_subagents.py``.
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
import itertools
from typing import Any, cast

import pytest

from mistralai_vibe_local_harness.session_api.app_server.session import (
    SessionTurnConflictError,
    UnsupportedSessionProcedureError,
)
from mistralai_vibe_local_harness.session_api.app_server.session.models import (
    CancelledTermination,
    ClientTransportStreamItem,
    CompletedTermination,
    Event,
    EventBatch,
    FailedTermination,
    HistoryEntry,
    Page,
    ProtocolError,
    Session,
    SessionModel,
    SessionState,
    SessionTokenUsage,
    Termination,
    ToolCallHistoryEntry,
    ToolResultHistoryEntry,
    TransportStreamEnded,
    TurnState,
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
from vibe.app_server._session_api_subagents import SessionApiSubagents
from vibe.app_server.protocol import (
    SubagentInterruptOutcome,
    SubagentRunStatus,
    SubagentUsage,
)

_ROOT = "root"


@dataclass
class _Subagent:
    name: str
    turn_id: str | None = None
    last: Termination | None = None
    terminated: bool = False
    created_at: int = 1
    unreadable: bool = False
    usage: SessionTokenUsage | None = None
    events: asyncio.Queue[ClientTransportStreamItem] = field(
        default_factory=asyncio.Queue
    )


class _Runtime:
    """A Session API transport over in-memory subagents of ``root``.

    ``subagents/list`` answers one subagent per page, so every listing pages.
    ``on_interrupt`` runs before each ``turn/interrupt`` is applied.
    """

    def __init__(self) -> None:
        self.subagents: dict[str, _Subagent] = {}
        self.root_history: list[HistoryEntry] = []
        self.root_unreadable = False
        self.interrupts: list[TurnInterruptParams] = []
        self.on_interrupt: Callable[[TurnInterruptParams], Awaitable[None]] | None = (
            None
        )
        self._event_ids = itertools.count()

    def spawn(self, session_id: str, name: str, turn_id: str | None) -> None:
        self.subagents[session_id] = _Subagent(name=name, turn_id=turn_id)

    def end_turn(self, session_id: str, termination: Termination) -> None:
        subagent = self.subagents[session_id]
        turn_id = subagent.turn_id
        assert turn_id is not None
        subagent.turn_id = None
        subagent.last = termination
        subagent.events.put_nowait(
            EventBatch(
                events=[
                    Event(
                        event_id=f"e{next(self._event_ids)}",
                        emitted_at=1,
                        session_id=session_id,
                        payload=TurnTerminatedEvent(
                            turn=TurnState(
                                id=turn_id, status="terminated", termination=termination
                            )
                        ),
                    )
                ]
            )
        )

    async def request[ResultT: SessionModel](
        self, method: str, params: SessionModel, result_type: type[ResultT]
    ) -> ResultT:
        match method:
            case "app_server/subagents/list":
                response: SessionModel = self._list(cast(SubagentsListParams, params))
            case "app_server/session/read":
                response = self._read(cast(SessionReadParams, params))
            case "app_server/session/turn/interrupt":
                response = await self._interrupt(cast(TurnInterruptParams, params))
            case _:
                raise AssertionError(f"unexpected procedure {method}")
        return cast(ResultT, response)

    async def read_events(
        self, params: EventsReadParams
    ) -> AsyncIterator[ClientTransportStreamItem]:
        queue = self.subagents[params.session_id].events
        while True:
            yield await queue.get()

    def _list(self, params: SubagentsListParams) -> SubagentsListResponse:
        ids = list(self.subagents)
        start = 0 if params.page.cursor is None else ids.index(params.page.cursor) + 1
        page = ids[start : start + 1]
        return SubagentsListResponse(
            items=[self._item(session_id) for session_id in page],
            next_cursor=page[-1] if start + 1 < len(ids) else None,
        )

    def _item(self, session_id: str) -> SubagentSession:
        subagent = self.subagents[session_id]
        return SubagentSession(
            session=self._session(session_id),
            name=subagent.name,
            config_name="researcher",
            agent_path=f"/root/{subagent.name}",
        )

    def _session(self, session_id: str) -> Session:
        subagent = self.subagents[session_id]
        return Session(
            id=session_id,
            root_session_id=_ROOT,
            parent_session_id=_ROOT,
            status=(
                "terminated"
                if subagent.terminated
                else "running"
                if subagent.turn_id
                else "waiting"
            ),
            termination=CancelledTermination() if subagent.terminated else None,
            created_at=subagent.created_at,
            updated_at=1,
        )

    def _read(self, params: SessionReadParams) -> SessionReadResponse:
        if params.session_id == _ROOT:
            if self.root_unreadable:
                raise RuntimeError("history unavailable")
            return SessionReadResponse(
                state=SessionState(
                    session=Session(
                        id=_ROOT,
                        root_session_id=_ROOT,
                        status="waiting",
                        created_at=0,
                        updated_at=1,
                    ),
                    history=Page(items=self.root_history),
                ),
                last_event_id="read-root",
            )
        subagent = self.subagents[params.session_id]
        if subagent.unreadable:
            raise RuntimeError("store unavailable")
        last = (
            [TurnState(id="last", status="terminated", termination=subagent.last)]
            if subagent.last is not None
            else []
        )
        return SessionReadResponse(
            state=SessionState(
                session=self._session(params.session_id),
                active_turn_id=subagent.turn_id,
                turns=Page(items=last) if params.turns is not None else None,
                usage=subagent.usage,
            ),
            last_event_id=f"read-{params.session_id}",
        )

    async def _interrupt(self, params: TurnInterruptParams) -> TurnInterruptResponse:
        self.interrupts.append(params)
        if self.on_interrupt is not None:
            await self.on_interrupt(params)
        subagent = self.subagents[params.session_id]
        if subagent.turn_id != params.expected_turn_id:
            raise SessionTurnConflictError("The Turn already ended")
        self.end_turn(params.session_id, CancelledTermination(reason=params.reason))
        return TurnInterruptResponse(last_event_id="interrupted")


@asynccontextmanager
async def _refusals(
    active_turn_id: Callable[[], Awaitable[str | None]],
) -> AsyncIterator[None]:
    try:
        yield
    except SessionTurnConflictError as exc:
        raise HarnessStaleTurnError(await active_turn_id()) from exc


def _subagents(runtime: _Runtime) -> SessionApiSubagents:
    return SessionApiSubagents(runtime, _ROOT, refusals=_refusals)


@pytest.mark.asyncio
async def test_wait_follows_each_running_subagent_until_its_turn_ends() -> None:
    """*Prepare*: Two running subagents and an idle one, listed a page at a time.
    *Do*: Wait, and end both running Turns while it waits.
    *Assert*: The wait settles once both ended.
    """
    # Prepare
    runtime = _Runtime()
    runtime.spawn("a", "analyst", "a:turn:1")
    runtime.spawn("b", "builder", "b:turn:1")
    runtime.spawn("c", "critic", None)
    waiting = asyncio.create_task(_subagents(runtime).wait(10_000))
    await asyncio.sleep(0)

    # Do
    runtime.end_turn("a", CompletedTermination())
    runtime.end_turn("b", CompletedTermination())
    settled = await asyncio.wait_for(waiting, timeout=5)

    # Assert
    assert settled.settled is True
    assert settled.running == []


@pytest.mark.asyncio
async def test_wait_also_waits_for_a_turn_started_after_it_saw_the_first_end() -> None:
    """*Prepare*: A running subagent.
    *Do*: Wait; end its Turn and start another before the wait lists again,
        then end that one too.
    *Assert*: The wait is still waiting after the first end, and settles after
        the second.
    """
    # Prepare
    runtime = _Runtime()
    runtime.spawn("a", "analyst", "a:turn:1")
    waiting = asyncio.create_task(_subagents(runtime).wait(10_000))
    await asyncio.sleep(0)

    # Do
    runtime.end_turn("a", CompletedTermination())
    runtime.subagents["a"].turn_id = "a:turn:2"
    await asyncio.sleep(0.05)
    still_waiting = not waiting.done()
    runtime.end_turn("a", CompletedTermination())
    settled = await asyncio.wait_for(waiting, timeout=5)

    # Assert
    assert still_waiting
    assert settled.settled is True


@pytest.mark.asyncio
async def test_wait_names_the_subagents_still_running_when_time_runs_out() -> None:
    """*Prepare*: A running subagent and an idle one.
    *Do*: Wait briefly.
    *Assert*: The wait did not settle, and names only the running subagent.
    """
    # Prepare
    runtime = _Runtime()
    runtime.spawn("a", "analyst", "a:turn:1")
    runtime.spawn("c", "critic", None)

    # Do
    timed_out = await _subagents(runtime).wait(20)

    # Assert
    assert timed_out.settled is False
    assert [
        (ref.session_id, ref.name, ref.agent_type) for ref in timed_out.running
    ] == [("a", "analyst", "researcher")]


@pytest.mark.asyncio
async def test_wait_retries_a_subagent_whose_stream_ends_before_its_turn() -> None:
    """*Prepare*: A running subagent whose event stream ends at once.
    *Do*: Wait, then end its Turn.
    *Assert*: The wait reads the subagent again and settles.
    """
    # Prepare
    runtime = _Runtime()
    runtime.spawn("a", "analyst", "a:turn:1")
    runtime.subagents["a"].events.put_nowait(TransportStreamEnded(reason="error"))
    waiting = asyncio.create_task(_subagents(runtime).wait(10_000))
    await asyncio.sleep(0.01)

    # Do
    runtime.end_turn("a", CompletedTermination())
    settled = await asyncio.wait_for(waiting, timeout=5)

    # Assert
    assert settled.settled is True


@pytest.mark.asyncio
async def test_wait_retries_a_subagent_whose_stream_fails() -> None:
    """*Prepare*: A running subagent whose event stream raises at once.
    *Do*: Wait, then end its Turn.
    *Assert*: The wait does not fail: it reads the subagent again and settles.
    """
    # Prepare
    runtime = _Runtime()
    runtime.spawn("a", "analyst", "a:turn:1")
    read_events = runtime.read_events
    failed = False

    async def failing_once(params: EventsReadParams) -> AsyncIterator[Any]:
        nonlocal failed
        if not failed:
            failed = True
            raise RuntimeError("stream lost")
        async for item in read_events(params):
            yield item

    runtime.read_events = failing_once  # type: ignore[method-assign]
    waiting = asyncio.create_task(_subagents(runtime).wait(10_000))
    await asyncio.sleep(0.01)

    # Do
    runtime.end_turn("a", CompletedTermination())
    settled = await asyncio.wait_for(waiting, timeout=5)

    # Assert
    assert failed
    assert settled.settled is True


@pytest.mark.asyncio
async def test_interrupt_stops_each_running_turn_with_the_reason() -> None:
    """*Prepare*: Two running subagents and an idle one.
    *Do*: Interrupt the subagents with a reason.
    *Assert*: One result per running subagent, in name order, both interrupted,
        each through ``turn/interrupt`` of its own Turn with the reason.
    """
    # Prepare
    runtime = _Runtime()
    runtime.spawn("b", "builder", "b:turn:1")
    runtime.spawn("a", "analyst", "a:turn:1")
    runtime.spawn("c", "critic", None)

    # Do
    response = await _subagents(runtime).interrupt("time limit reached")

    # Assert
    assert [(r.name, r.outcome, r.error) for r in response.results] == [
        ("analyst", SubagentInterruptOutcome.INTERRUPTED, None),
        ("builder", SubagentInterruptOutcome.INTERRUPTED, None),
    ]
    assert sorted(
        (call.session_id, call.expected_turn_id, call.reason)
        for call in runtime.interrupts
    ) == [
        ("a", "a:turn:1", "time limit reached"),
        ("b", "b:turn:1", "time limit reached"),
    ]


@pytest.mark.asyncio
async def test_interrupt_stops_a_turn_the_subagent_started_while_it_was_stopped() -> (
    None
):
    """*Prepare*: A running subagent that, as its interrupt arrives, has ended
        its Turn and started another.
    *Do*: Interrupt the subagents.
    *Assert*: The new Turn is interrupted, and the subagent is reported
        interrupted.
    """
    # Prepare
    runtime = _Runtime()
    runtime.spawn("a", "analyst", "a:turn:1")

    async def started_another_turn(params: TurnInterruptParams) -> None:
        if params.expected_turn_id == "a:turn:1":
            runtime.end_turn("a", CompletedTermination())
            runtime.subagents["a"].turn_id = "a:turn:2"

    runtime.on_interrupt = started_another_turn

    # Do
    response = await _subagents(runtime).interrupt("stop")

    # Assert
    [result] = response.results
    assert result.outcome is SubagentInterruptOutcome.INTERRUPTED
    assert [call.expected_turn_id for call in runtime.interrupts] == [
        "a:turn:1",
        "a:turn:2",
    ]
    assert runtime.subagents["a"].turn_id is None


@pytest.mark.asyncio
async def test_interrupt_reports_a_subagent_that_ended_first_as_not_running() -> None:
    """*Prepare*: A running subagent whose Turn ends as its interrupt arrives.
    *Do*: Interrupt the subagents.
    *Assert*: It is reported not running, without an error.
    """
    # Prepare
    runtime = _Runtime()
    runtime.spawn("a", "analyst", "a:turn:1")

    async def ended_first(params: TurnInterruptParams) -> None:
        runtime.end_turn("a", CompletedTermination())

    runtime.on_interrupt = ended_first

    # Do
    response = await _subagents(runtime).interrupt("stop")

    # Assert
    [result] = response.results
    assert result.outcome is SubagentInterruptOutcome.NOT_RUNNING
    assert result.error is None


@pytest.mark.asyncio
async def test_a_failed_interrupt_leaves_the_others_interrupted() -> None:
    """*Prepare*: Two running subagents; the first one's interrupt raises.
    *Do*: Interrupt the subagents.
    *Assert*: The first is reported failed with its error, the second
        interrupted.
    """
    # Prepare
    runtime = _Runtime()
    runtime.spawn("a", "analyst", "a:turn:1")
    runtime.spawn("b", "builder", "b:turn:1")

    async def failing_for_the_analyst(params: TurnInterruptParams) -> None:
        if params.session_id == "a":
            raise RuntimeError("the analyst's interrupt failed")

    runtime.on_interrupt = failing_for_the_analyst

    # Do
    response = await _subagents(runtime).interrupt("stop")

    # Assert
    analyst, builder = response.results
    assert analyst.outcome is SubagentInterruptOutcome.FAILED
    assert analyst.error == "RuntimeError: the analyst's interrupt failed"
    assert builder.outcome is SubagentInterruptOutcome.INTERRUPTED


def _unreadable(runtime: _Runtime, session_id: str) -> None:
    """Make ``session/read`` of ``session_id`` raise until the test removes it."""
    request = runtime.request

    async def failing(method: str, params: Any, result_type: Any) -> Any:
        if method == "app_server/session/read" and params.session_id == session_id:
            raise RuntimeError("unreadable")
        return await request(method, params, result_type)

    runtime.request = failing  # type: ignore[method-assign]


@pytest.mark.asyncio
async def test_interrupt_reports_a_subagent_it_cannot_read_as_failed() -> None:
    """*Prepare*: Two running subagents; reading the first one fails.
    *Do*: Interrupt the subagents.
    *Assert*: The first is reported failed with the read's error, as it may
        still run; the second is interrupted.
    """
    # Prepare
    runtime = _Runtime()
    runtime.spawn("a", "analyst", "a:turn:1")
    runtime.spawn("b", "builder", "b:turn:1")
    _unreadable(runtime, "a")

    # Do
    response = await _subagents(runtime).interrupt("stop")

    # Assert
    analyst, builder = response.results
    assert (analyst.outcome, analyst.error) == (
        SubagentInterruptOutcome.FAILED,
        "RuntimeError: unreadable",
    )
    assert builder.outcome is SubagentInterruptOutcome.INTERRUPTED


@pytest.mark.asyncio
async def test_wait_counts_a_subagent_it_cannot_read_as_running() -> None:
    """*Prepare*: An idle subagent whose Session cannot be read.
    *Do*: Wait briefly; then make it readable and wait again.
    *Assert*: The first wait does not settle and names it; the second settles.
    """
    # Prepare
    runtime = _Runtime()
    runtime.spawn("a", "analyst", None)
    request = runtime.request
    reads = 0

    async def counted_failing_reads(method: str, params: Any, result_type: Any) -> Any:
        nonlocal reads
        if method == "app_server/session/read":
            reads += 1
            raise RuntimeError("unreadable")
        return await request(method, params, result_type)

    runtime.request = counted_failing_reads  # type: ignore[method-assign]

    # Do
    timed_out = await _subagents(runtime).wait(300)
    runtime.request = request  # type: ignore[method-assign]
    settled = await _subagents(runtime).wait(5_000)

    # Assert
    assert timed_out.settled is False
    assert [ref.name for ref in timed_out.running] == ["analyst"]
    # It pauses between reads instead of reading in a tight loop.
    assert 1 <= reads <= 4
    assert settled.settled is True


@pytest.mark.asyncio
async def test_wait_backs_off_an_unreadable_subagent_without_reopening_running_streams(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """*Prepare*: One running subagent and one whose Session always fails to
        read.
    *Do*: Wait 600 ms while the unreadable subagent keeps failing.
    *Assert*: The running subagent's event stream stays open instead of being
        reopened every 100 ms, the failing subagent's reads back off, and its
        failure is logged once instead of on every retry.
    """
    # Prepare
    runtime = _Runtime()
    runtime.spawn("run", "running", "run:turn:1")
    runtime.spawn("bad", "broken", None)
    request = runtime.request
    read_events = runtime.read_events
    reads: dict[str, int] = {"run": 0, "bad": 0}
    streams_opened: dict[str, int] = {"run": 0}

    async def counted_requests(method: str, params: Any, result_type: Any) -> Any:
        if method == "app_server/session/read":
            reads[params.session_id] += 1
            if params.session_id == "bad":
                raise RuntimeError("unreadable")
        return await request(method, params, result_type)

    async def counted_streams(params: EventsReadParams) -> AsyncIterator[Any]:
        streams_opened[params.session_id] += 1
        async for item in read_events(params):
            yield item

    runtime.request = counted_requests  # type: ignore[method-assign]
    runtime.read_events = counted_streams  # type: ignore[method-assign]

    # Do
    with caplog.at_level("WARNING", logger="vibe.app_server._session_api_subagents"):
        timed_out = await _subagents(runtime).wait(600)

    # Assert
    assert timed_out.settled is False
    assert [ref.name for ref in timed_out.running] == ["broken", "running"]
    # The running subagent's stream was opened once, not torn down every 100 ms.
    assert streams_opened["run"] == 1
    assert reads["run"] == 1
    # Initial read plus backed-off retries (0.1 s, 0.2 s, 0.4 s) within 600 ms.
    assert 2 <= reads["bad"] <= 4
    warnings = [
        record
        for record in caplog.records
        if "Could not read subagent Session bad" in record.getMessage()
    ]
    assert len(warnings) == 1


@pytest.mark.asyncio
async def test_wait_settles_once_an_unreadable_subagent_recovers_while_running_finishes() -> (
    None
):
    """*Prepare*: One running subagent and one unreadable subagent.
    *Do*: Wait; end the running subagent's Turn and make the unreadable
        subagent readable and idle.
    *Assert*: The wait settles promptly once both are clear.
    """
    # Prepare
    runtime = _Runtime()
    runtime.spawn("run", "running", "run:turn:1")
    runtime.spawn("bad", "broken", None)
    request = runtime.request
    fail_bad = True

    async def sometimes_failing(method: str, params: Any, result_type: Any) -> Any:
        if (
            method == "app_server/session/read"
            and params.session_id == "bad"
            and fail_bad
        ):
            raise RuntimeError("transient read error")
        return await request(method, params, result_type)

    runtime.request = sometimes_failing  # type: ignore[method-assign]
    waiting = asyncio.create_task(_subagents(runtime).wait(10_000))
    await asyncio.sleep(0.05)

    # Do
    fail_bad = False
    runtime.end_turn("run", CompletedTermination())
    settled = await asyncio.wait_for(waiting, timeout=2)

    # Assert
    assert settled.settled is True


@pytest.mark.asyncio
async def test_wait_logs_again_when_an_unreadable_subagents_error_changes(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """*Prepare*: One subagent whose read fails with error A, then error B, then
        error B again.
    *Do*: Wait across the retries.
    *Assert*: Logged once for error A and once for error B, not twice for B.
    """
    # Prepare
    runtime = _Runtime()
    runtime.spawn("bad", "broken", None)
    request = runtime.request
    attempts = 0

    async def changing_errors(method: str, params: Any, result_type: Any) -> Any:
        nonlocal attempts
        if method == "app_server/session/read" and params.session_id == "bad":
            attempts += 1
            if attempts == 1:
                raise RuntimeError("error A")
            raise RuntimeError("error B")
        return await request(method, params, result_type)

    runtime.request = changing_errors  # type: ignore[method-assign]

    # Do
    with caplog.at_level("WARNING", logger="vibe.app_server._session_api_subagents"):
        timed_out = await _subagents(runtime).wait(450)

    # Assert
    assert timed_out.settled is False
    assert attempts >= 3
    warnings = [
        record
        for record in caplog.records
        if "Could not read subagent Session bad" in record.getMessage()
    ]
    assert len(warnings) == 2


@pytest.mark.asyncio
async def test_wait_retries_a_failed_subagents_list_with_backoff_until_settled(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """*Prepare*: ``subagents/list`` fails transiently, then succeeds with an
        idle subagent.
    *Do*: Wait while ``subagents/list`` fails twice, then succeeds; also wait
        when ``subagents/list`` keeps failing past the timeout.
    *Assert*: The first wait settles without raising and warns once for the
        repeated error; the second wait returns ``settled=False`` with backoff
        and one warning instead of raising.
    """
    # Prepare
    runtime = _Runtime()
    runtime.spawn("a", "analyst", None)
    request = runtime.request
    list_calls = 0
    fail_until = 2

    async def flaky_list(method: str, params: Any, result_type: Any) -> Any:
        nonlocal list_calls
        if method == "app_server/subagents/list":
            list_calls += 1
            if list_calls <= fail_until:
                raise RuntimeError("list unavailable")
        return await request(method, params, result_type)

    runtime.request = flaky_list  # type: ignore[method-assign]

    # Do
    with caplog.at_level("WARNING", logger="vibe.app_server._session_api_subagents"):
        settled = await asyncio.wait_for(_subagents(runtime).wait(2_000), timeout=2)

    # Assert
    assert settled.settled is True
    assert list_calls == 3
    first_warnings = [
        r for r in caplog.records if "Could not list subagents" in r.getMessage()
    ]
    assert len(first_warnings) == 1

    # Persistent list failure times out with settled=False, backoff, and 1 warning.
    caplog.clear()
    list_calls = 0
    fail_until = 100
    with caplog.at_level("WARNING", logger="vibe.app_server._session_api_subagents"):
        timed_out = await _subagents(runtime).wait(450)

    assert timed_out.settled is False
    assert 2 <= list_calls <= 4
    second_warnings = [
        r for r in caplog.records if "Could not list subagents" in r.getMessage()
    ]
    assert len(second_warnings) == 1


@pytest.mark.asyncio
async def test_a_subagent_that_is_no_longer_loaded_is_not_waited_for() -> None:
    """*Prepare*: A listed subagent whose read is refused as not loaded.
    *Do*: Wait, and interrupt the subagents.
    *Assert*: The wait settles and the interrupt reports nothing.
    """
    # Prepare
    runtime = _Runtime()
    runtime.spawn("a", "analyst", "a:turn:1")
    request = runtime.request

    async def not_loaded(method: str, params: Any, result_type: Any) -> Any:
        if method == "app_server/session/read":
            raise UnsupportedSessionProcedureError(
                method=method, backend="test", reason="not loaded"
            )
        return await request(method, params, result_type)

    runtime.request = not_loaded  # type: ignore[method-assign]

    # Do
    settled = await asyncio.wait_for(_subagents(runtime).wait(5_000), timeout=1)
    interrupted = await _subagents(runtime).interrupt("stop")

    # Assert
    assert settled.settled is True
    assert interrupted.results == []


@pytest.mark.asyncio
async def test_wait_answers_at_its_timeout_without_reading_again() -> None:
    """*Prepare*: A running subagent; every read after the first hangs.
    *Do*: Wait 100 ms.
    *Assert*: The wait answers within a second, naming the subagent.
    """
    # Prepare
    runtime = _Runtime()
    runtime.spawn("a", "analyst", "a:turn:1")
    request = runtime.request
    reads = 0

    async def later_reads_hang(method: str, params: Any, result_type: Any) -> Any:
        nonlocal reads
        if method == "app_server/session/read":
            reads += 1
            if reads > 1:
                await asyncio.Event().wait()
        return await request(method, params, result_type)

    runtime.request = later_reads_hang  # type: ignore[method-assign]

    # Do
    timed_out = await asyncio.wait_for(_subagents(runtime).wait(100), timeout=1)

    # Assert
    assert timed_out.settled is False
    assert [ref.name for ref in timed_out.running] == ["analyst"]


@pytest.mark.asyncio
async def test_statuses_come_from_each_subagents_session() -> None:
    """*Prepare*: Subagents running, idle, interrupted, failed, closed, and one
        that ran no Turn yet.
    *Do*: Read their statuses.
    *Assert*: Each status is the one its Session reads; the one with no Turn
        is left out.
    """
    # Prepare
    runtime = _Runtime()
    runtime.spawn("run", "running", "run:turn:1")
    for session_id, termination in (
        ("idle", CompletedTermination()),
        ("stop", CancelledTermination(reason="stop")),
        ("fail", FailedTermination(error=ProtocolError(message="boom"))),
    ):
        runtime.spawn(session_id, session_id, f"{session_id}:turn:1")
        runtime.end_turn(session_id, termination)
    runtime.spawn("gone", "gone", None)
    runtime.subagents["gone"].terminated = True
    runtime.spawn("new", "new", None)

    # Do
    statuses = await _subagents(runtime).statuses()

    # Assert
    assert statuses == {
        "run": SubagentRunStatus.RUNNING,
        "idle": SubagentRunStatus.IDLE,
        "stop": SubagentRunStatus.INTERRUPTED,
        "fail": SubagentRunStatus.FAILED,
        "gone": SubagentRunStatus.CLOSED,
    }


def _spawn(index: int, name: str, *, at: int) -> ToolCallHistoryEntry:
    return ToolCallHistoryEntry(
        id=f"spawn-{index}",
        index=index,
        generation_status="complete",
        created_at=at,
        updated_at=at,
        tool_call_id=f"typescript:{index}",
        tool_kind="builtin",
        name="agents.spawn",
        arguments={"name": name, "message": "go"},
    )


def _failed(call: ToolCallHistoryEntry, *, at: int) -> ToolResultHistoryEntry:
    return ToolResultHistoryEntry(
        id=f"{call.id}-result",
        index=call.index + 1,
        generation_status="complete",
        created_at=at,
        updated_at=at,
        tool_call_id=call.tool_call_id,
        name="agents.spawn",
        error=ProtocolError(message="refused"),
    )


@pytest.mark.asyncio
async def test_readings_list_each_subagent_in_spawn_order_with_its_spawn() -> None:
    """*Prepare*: Four subagents, listed newest first. The root's history holds
        the spawn that started the first, then a failed spawn of its name
        before it started, then a later one; the second's spawn; the third's,
        whose Session ended; and only a failed spawn of the fourth, which ran
        no Turn. The second cannot be read.
    *Do*: Read them.
    *Assert*: Spawn order; each one's spawn is the latest call of its name
        that did not fail before it started; the second is listed with an
        unknown status and no usage, the third closed, the fourth failed.
    """
    # Prepare
    runtime = _Runtime()
    for session_id, name, created_at in (
        ("fourth", "late", 60),
        ("third", "critic", 50),
        ("second", "builder", 30),
        ("first", "analyst", 20),
    ):
        runtime.spawn(session_id, name, f"{session_id}:turn:1")
        runtime.subagents[session_id].created_at = created_at
    runtime.subagents["second"].unreadable = True
    runtime.subagents["first"].usage = SessionTokenUsage(
        input_tokens=10, output_tokens=5, cached_input_tokens=2
    )
    runtime.end_turn("first", CompletedTermination())
    runtime.end_turn("third", CompletedTermination())
    runtime.subagents["third"].terminated = True
    runtime.subagents["fourth"].turn_id = None
    refused, late = _spawn(1, "analyst", at=15), _spawn(6, "late", at=55)
    runtime.root_history = [
        _spawn(0, "analyst", at=10),
        refused,
        _failed(refused, at=16),
        _spawn(3, "builder", at=25),
        _spawn(4, "analyst", at=40),
        _spawn(5, "critic", at=45),
        late,
        _failed(late, at=56),
    ]

    # Do
    readings = await _subagents(runtime).readings(asyncio.get_running_loop().time() + 5)

    # Assert
    assert [
        (r.session_id, r.name, r.status, r.spawn_entry_id, r.spawn_call_id)
        for r in readings
    ] == [
        ("first", "analyst", SubagentRunStatus.IDLE, "spawn-0", "typescript:0"),
        ("second", "builder", SubagentRunStatus.UNKNOWN, "spawn-3", "typescript:3"),
        ("third", "critic", SubagentRunStatus.CLOSED, "spawn-5", "typescript:5"),
        ("fourth", "late", SubagentRunStatus.FAILED, None, None),
    ]
    assert readings[0].usage == SubagentUsage(
        input_tokens=10, output_tokens=5, cached_input_tokens=2, total_tokens=15
    )
    assert readings[0].agent_type == "researcher"
    assert readings[1].usage is None


@pytest.mark.asyncio
async def test_readings_without_the_roots_history_keep_a_new_subagent_running() -> None:
    """*Prepare*: A subagent with no Turn yet; the root cannot be read.
    *Do*: Read the subagents.
    *Assert*: It is listed running, with no spawn: nothing says its spawn failed.
    """
    # Prepare
    runtime = _Runtime()
    runtime.spawn("new", "analyst", None)
    runtime.root_unreadable = True

    # Do
    [reading] = await _subagents(runtime).readings(
        asyncio.get_running_loop().time() + 5
    )

    # Assert
    assert (reading.status, reading.spawn_entry_id) == (SubagentRunStatus.RUNNING, None)
