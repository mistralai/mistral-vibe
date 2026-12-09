"""A process that answers its peers' reads only, as the shared app server
does: the loopback registry's token is a way around its access checks.
"""

from __future__ import annotations

from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any, get_args

import pytest
import pytest_asyncio

from vibe.app_server._turns_in_flight_peers import (
    PEER_READS,
    Method,
    TurnsInFlightPeers,
)
from vibe.app_server.protocol import (
    PendingCallbackAnswerParams,
    PendingCallbacksReadResponse,
    TurnsInFlightReadResponse,
    UnansweredProcess,
)

_OWNER = ("cli", "org", "ws", "alice")
_HOLDER_PID = 222


class _Holder:
    """What the refusing process answers when it does answer, and what it
    was asked.
    """

    def __init__(self) -> None:
        self.here: list[str] = []
        self.held: list[tuple[str, str]] = []

    async def answer_here(
        self, _owner: Any, _account: bool, method: str, *_: Any
    ) -> TurnsInFlightReadResponse:
        self.here.append(method)
        return TurnsInFlightReadResponse(status="listed")

    async def answer_held(
        self, session_id: str, method: str, params: dict[str, Any], *, owner: Any = None
    ) -> dict[str, Any] | None:
        self.held.append((session_id, method))
        return {"answered": method}


@pytest_asyncio.fixture
async def peers(tmp_path: Path) -> AsyncIterator[tuple[_Holder, TurnsInFlightPeers]]:
    holder = _Holder()
    refusing = TurnsInFlightPeers(
        holder.answer_here, tmp_path, holder.answer_held, process_id=_HOLDER_PID
    )
    refusing.refuse_writes()
    asker = TurnsInFlightPeers(holder.answer_here, tmp_path, process_id=111)
    await refusing.start()
    await asker.start()
    try:
        yield holder, asker
    finally:
        await asker.close()
        await refusing.close()


def test_a_peer_gets_answers_to_its_reads_only() -> None:
    """An allow-list: a method added later is refused until it is listed."""
    assert PEER_READS == {"read", "states_changed", "pending_callbacks"}
    assert set(get_args(Method.__value__)) - PEER_READS == {
        "interrupt",
        "pending_callback_answer",
    }


@pytest.mark.asyncio
async def test_held_requests_are_left_to_session_ownership(
    peers: tuple[_Holder, TurnsInFlightPeers],
) -> None:
    """``answer_held`` decides about a held session, not ``refuse_writes``:
    its session ownership refuses a write from a connection that does not
    hold it.
    """
    holder, asker = peers

    answered = await asker.answer_held(
        _HOLDER_PID, "held", "session/move", {"sessionId": "held"}, owner=_OWNER
    )

    assert answered == {"answered": "session/move"}
    assert holder.held == [("held", "session/move")]


@pytest.mark.asyncio
async def test_an_interrupt_or_a_callback_answer_goes_unanswered(
    peers: tuple[_Holder, TurnsInFlightPeers],
) -> None:
    holder, asker = peers
    answer = PendingCallbackAnswerParams.model_validate({
        "sessionId": "held",
        "callbackId": "c-1",
        "kind": "approval",
        "output": {"type": "approval", "decision": {"type": "approve"}},
    })

    interrupted, interrupt_unanswered = await asker.interrupt(_OWNER, True)
    answered, answer_unanswered = await asker.answer_pending_callback(
        _OWNER, True, answer
    )

    # Its turns may still run: the asker says so.
    assert interrupted == []
    assert answered == []
    refused = [UnansweredProcess(process_id=_HOLDER_PID, reason="failed")]
    assert interrupt_unanswered == refused
    assert answer_unanswered == refused
    assert holder.here == []


@pytest.mark.asyncio
async def test_a_peer_reads_turns_but_no_open_callbacks(
    peers: tuple[_Holder, TurnsInFlightPeers],
) -> None:
    holder, asker = peers

    turns, _ = await asker.read(_OWNER, True)
    callbacks, unanswered = await asker.read_pending_callbacks(_OWNER, True)

    assert turns == [TurnsInFlightReadResponse(status="listed")]
    assert callbacks == [PendingCallbacksReadResponse()]
    assert unanswered == []
    assert holder.here == ["read"]
