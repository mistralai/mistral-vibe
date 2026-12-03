from __future__ import annotations

import asyncio
from types import SimpleNamespace
from typing import Any

import pytest

from vibe.app_server._open_sessions import OpenSessions


@pytest.mark.asyncio
async def test_a_request_about_a_session_being_opened_waits_for_the_open() -> None:
    sessions = OpenSessions()
    claim = await sessions.begin_resume("target")

    asking = asyncio.create_task(sessions.answer_held("target", "session/read", {}))
    await asyncio.sleep(0.05)
    waited = not asking.done()
    sessions.end_resume("target", claim)

    assert waited
    assert await asking is None


@pytest.mark.asyncio
async def test_the_open_itself_asks_without_waiting_for_its_own_claim() -> None:
    sessions = OpenSessions()
    claim = await sessions.begin_resume("target")

    async with asyncio.timeout(1):
        answered = await sessions.answer_held(
            "target", "session/read", {}, claimed=claim
        )

    sessions.end_resume("target", claim)
    assert answered is None


class _Parked:
    """A parked session whose turn ended; the request it answers starts the
    next one only after a while, as a turn start under load does.
    """

    def __init__(self) -> None:
        self.running = False
        self.stopped = False

    def keeps_running(self) -> bool:
        return self.running

    def runs_turn(self) -> bool:
        return self.running

    async def stop(self) -> None:
        self.stopped = True

    def owner(self) -> None:
        return None

    def root(self) -> None:
        return None

    async def answer_held(
        self,
        session_id: str,
        method: str,
        params: dict[str, object],
        *,
        owner: Any = None,
    ) -> dict[str, object] | None:
        await asyncio.sleep(0.3)
        self.running = not self.stopped
        return {"queueItemId": "q-1"}


@pytest.mark.asyncio
async def test_a_parked_session_is_not_stopped_while_it_answers_a_request(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from vibe.app_server import _open_sessions

    monkeypatch.setattr(_open_sessions, "_PARK_POLL_S", 0.05)
    sessions = OpenSessions()
    parked = _Parked()
    parked.running = True
    sessions.park("target", parked)

    # Do: its turn ends just as a message comes in.
    parked.running = False
    answered = await sessions.answer_held("target", "session/turn/enqueue", {})
    await asyncio.sleep(0.2)

    # Assert: the turn the message started keeps it open.
    assert answered == {"queueItemId": "q-1"}
    assert not parked.stopped
    assert sessions.parked("target") is parked
    parked.running = False


class _ParkedUnderEarlierId(_Parked):
    """Parked as ``before``; a compaction since gave its root the id ``after``."""

    def root(self) -> Any:
        return SimpleNamespace(session_id="after")

    async def answer_held(
        self,
        session_id: str,
        method: str,
        params: dict[str, object],
        *,
        owner: Any = None,
    ) -> dict[str, object] | None:
        if session_id != "after":
            return None
        return await super().answer_held(session_id, method, params, owner=owner)


@pytest.mark.asyncio
async def test_a_parked_session_is_reached_by_the_id_it_has_now(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from vibe.app_server import _open_sessions

    monkeypatch.setattr(_open_sessions, "_PARK_POLL_S", 0.05)
    sessions = OpenSessions()
    parked = _ParkedUnderEarlierId()
    parked.running = True
    sessions.park("before", parked)

    # Do: its turn ends just as a message comes in under its new id.
    parked.running = False
    answered = await sessions.answer_held("after", "session/turn/enqueue", {})
    await asyncio.sleep(0.2)

    # Assert: it answers, and is not stopped under the request.
    assert answered == {"queueItemId": "q-1"}
    assert not parked.stopped
    parked.running = False


@pytest.mark.asyncio
async def test_a_request_waits_for_a_channel_closing_the_session() -> None:
    sessions = OpenSessions()
    with sessions.closing("target"):
        asking = asyncio.create_task(
            sessions.answer_held(
                "target", "session/rename", {}, owner=("desktop", "o", "w", "u")
            )
        )
        await asyncio.sleep(0.05)
        waited = not asking.done()

    assert waited
    assert await asking is None
