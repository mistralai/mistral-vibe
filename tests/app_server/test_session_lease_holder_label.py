"""The lease watch names the client holding a session on the shared app server
(``leaseHolder.client``), for the CLI's Sessions page (ADR 0023).
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncGenerator, AsyncIterator, Callable
import os
from pathlib import Path
from typing import Any

import pytest

from tests.app_server.test_session_ownership import _Client, _shared_host
from vibe.app_server._session_lease_subscription import SessionLeaseSubscription
from vibe.app_server._session_ownership import HolderLabel
from vibe.app_server.protocol import (
    ProtocolModel,
    SessionLeaseHolder,
    SessionLeaseSubscribeResponse,
)

_WAIT_S = 10
_SERVER_PID = 900
_LABEL = HolderLabel(41234, executable="vibe-rs", terminal="ttys003")
_CLIENT = {"clientPid": 41234, "executable": "vibe-rs", "terminal": "ttys003"}


async def _lease_update(
    incoming: AsyncIterator[Any], session_id: str, done: Callable[[Any], bool]
) -> dict[str, Any]:
    async def wait() -> dict[str, Any]:
        async for message in incoming:
            if getattr(message, "method", None) != "session/lease/updated":
                continue
            params = message.params
            if params["sessionId"] == session_id and done(params["leaseHolder"]):
                return params
        raise AssertionError("the lease watch ended")

    return await asyncio.wait_for(wait(), _WAIT_S)


@pytest.mark.asyncio
@pytest.mark.usefixtures("fake_model_config")
async def test_the_watch_names_the_client_of_another_connection(tmp_path: Path) -> None:
    async with _shared_host() as (_services, host):
        holder = _Client(host, "1", os.getpid())
        watcher = _Client(host, "2", os.getpid())
        await holder.initialize()
        await watcher.initialize()
        theirs = watcher.client.incoming()
        mine = holder.client.incoming()
        try:
            await watcher.client.request("session/lease/subscribe", {})
            await holder.client.request("session/lease/subscribe", {})
            session_id = await holder.start(cwd=str(tmp_path))

            seen = await _lease_update(
                theirs, session_id, lambda lease: lease and "client" in lease
            )
            client = seen["leaseHolder"]["client"]
            assert client["clientPid"] == os.getpid()
            assert set(client) == {"clientPid", "executable", "terminal"}

            # Its holder sees its own lease with no label.
            own = await _lease_update(mine, session_id, lambda lease: lease)
            assert "client" not in own["leaseHolder"]

            # A later subscriber gets it in its snapshot too.
            snapshot = await watcher.client.request("session/lease/subscribe", {})
            held = {item["sessionId"]: item["leaseHolder"] for item in snapshot["held"]}
            assert held[session_id]["client"] == client
        finally:
            await theirs.aclose()
            await mine.aclose()
            await holder.client.close()
            await watcher.client.close()


@pytest.mark.asyncio
@pytest.mark.usefixtures("fake_model_config")
async def test_a_private_server_sends_the_lease_as_before(tmp_path: Path) -> None:
    async with _shared_host(enforced=False) as (_services, host):
        holder = _Client(host, "1", os.getpid())
        watcher = _Client(host, "2", os.getpid())
        await holder.initialize()
        await watcher.initialize()
        theirs = watcher.client.incoming()
        try:
            await watcher.client.request("session/lease/subscribe", {})
            session_id = await holder.start(cwd=str(tmp_path))

            seen = await _lease_update(theirs, session_id, lambda lease: lease)
            assert seen == {
                "sessionId": session_id,
                "leaseHolder": {"processId": os.getpid()},
            }
        finally:
            await theirs.aclose()
            await holder.client.close()
            await watcher.client.close()


@pytest.mark.asyncio
@pytest.mark.usefixtures("fake_model_config")
async def test_a_connection_taking_or_leaving_a_session_tells_the_watches(
    tmp_path: Path,
) -> None:
    async with _shared_host() as (services, host):
        changes: list[str] = []
        stop = services.open_sessions.on_hold_changed(changes.append)
        holder = _Client(host, "1", os.getpid())
        await holder.initialize()
        try:
            session_id = await holder.start(cwd=str(tmp_path))
            assert changes == [session_id]
            await holder.client.request("session/stop", {"sessionId": session_id})
            assert changes == [session_id, session_id]
        finally:
            stop()
            await holder.client.close()


class _Leases:
    """A lease watch that holds one session, then whatever ``changes`` brings."""

    def __init__(self, held: dict[str, SessionLeaseHolder | None]) -> None:
        self._held = held
        self.changes: asyncio.Queue[dict[str, SessionLeaseHolder | None]] = (
            asyncio.Queue()
        )

    async def watch_leases(
        self,
    ) -> AsyncGenerator[dict[str, SessionLeaseHolder | None]]:
        yield self._held
        while True:
            yield await self.changes.get()


class _Holds:
    """The process's holds: ``label`` names the client holding each session."""

    def __init__(self) -> None:
        self.label: dict[str, HolderLabel] = {}
        self._listeners: list[Callable[[str], None]] = []

    async def holder_label(
        self, session_id: str, *, asker: object
    ) -> HolderLabel | None:
        return self.label.get(session_id)

    def on_hold_changed(self, listener: Callable[[str], None]) -> Callable[[], None]:
        self._listeners.append(listener)
        return lambda: self._listeners.remove(listener)

    def changed(self, session_id: str) -> None:
        for listener in tuple(self._listeners):
            listener(session_id)


async def _subscribed(
    leases: _Leases, holds: _Holds | None
) -> tuple[
    SessionLeaseSubscription,
    SessionLeaseSubscribeResponse,
    asyncio.Queue[dict[str, Any]],
]:
    sent: asyncio.Queue[dict[str, Any]] = asyncio.Queue()

    async def send(method: str, params: ProtocolModel) -> None:
        sent.put_nowait({
            "method": method,
            **params.model_dump(mode="json", by_alias=True),
        })

    subscription = SessionLeaseSubscription(send)
    result = await subscription.subscribe(leases, holds, asker=object())
    assert result.after_response is not None
    result.after_response()
    assert isinstance(result.response, SessionLeaseSubscribeResponse)
    return subscription, result.response, sent


@pytest.mark.asyncio
async def test_a_connection_taking_a_session_relabels_it_without_a_lease_change() -> (
    None
):
    leases = _Leases({"s": SessionLeaseHolder(process_id=_SERVER_PID)})
    holds = _Holds()
    subscription, response, sent = await _subscribed(leases, holds)
    try:
        held = response.model_dump(mode="json", by_alias=True)["held"]
        assert held == [{"sessionId": "s", "leaseHolder": {"processId": _SERVER_PID}}]

        holds.label["s"] = _LABEL
        holds.changed("s")
        update = await asyncio.wait_for(sent.get(), _WAIT_S)
        assert update == {
            "method": "session/lease/updated",
            "sessionId": "s",
            "leaseHolder": {"processId": _SERVER_PID, "client": _CLIENT},
        }

        # A change that leaves the label as it was sends nothing; one for a
        # session with no lease waits for the lease.
        holds.changed("s")
        holds.label["unleased"] = _LABEL
        holds.changed("unleased")
        holds.label.pop("s")
        holds.changed("s")
        update = await asyncio.wait_for(sent.get(), _WAIT_S)
        assert update["sessionId"] == "s"
        assert update["leaseHolder"] == {"processId": _SERVER_PID}
        assert sent.empty()

        # A lease change carries the label of the session's holder then.
        leases.changes.put_nowait({
            "unleased": SessionLeaseHolder(process_id=_SERVER_PID)
        })
        update = await asyncio.wait_for(sent.get(), _WAIT_S)
        assert update["leaseHolder"] == {"processId": _SERVER_PID, "client": _CLIENT}
    finally:
        for task in subscription.take():
            task.cancel()


@pytest.mark.asyncio
async def test_without_holds_the_watch_sends_the_leases_alone() -> None:
    leases = _Leases({"s": SessionLeaseHolder(process_id=_SERVER_PID)})
    subscription, response, sent = await _subscribed(leases, None)
    try:
        leases.changes.put_nowait({"s": None})
        update = await asyncio.wait_for(sent.get(), _WAIT_S)
        assert update == {
            "method": "session/lease/updated",
            "sessionId": "s",
            "leaseHolder": None,
        }
        held = response.model_dump(mode="json", by_alias=True)["held"]
        assert held == [{"sessionId": "s", "leaseHolder": {"processId": _SERVER_PID}}]
    finally:
        for task in subscription.take():
            task.cancel()


@pytest.mark.asyncio
@pytest.mark.parametrize("started", [True, False])
async def test_a_cancelled_watch_lets_go_of_the_holds(started: bool) -> None:
    leases = _Leases({})
    holds = _Holds()
    subscription, _response, _sent = await _subscribed(leases, holds)
    (task,) = subscription.take()
    if started:
        await asyncio.sleep(0)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert holds._listeners == []
