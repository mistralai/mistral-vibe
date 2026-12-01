from __future__ import annotations

import asyncio
from pathlib import Path
import time
from typing import Any

import pytest

from vibe.app_server import _session_peer_routing
from vibe.app_server._open_sessions import OpenSessions
from vibe.app_server._served_session_peers import PeerHeldElsewhere
from vibe.app_server._session_peer_routing import ChannelPeerRouting
from vibe.app_server._session_peers import SessionPeerError


async def _never(*_args: Any) -> Any:
    await asyncio.Event().wait()


@pytest.mark.asyncio
async def test_a_session_that_never_opens_fails_the_request_in_time(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Prepare: opening the target never answers.
    monkeypatch.setattr(_session_peer_routing, "_OPEN_TIMEOUT_S", 0.05)
    sessions = OpenSessions()
    routing = ChannelPeerRouting(
        caller_session_id="me",
        owner=None,
        list_sessions=_never,
        held_by_caller=_never,
        stored_request=_never,
        storage_root=None,
        open_sessions=sessions,
        open_request=_never,
        process_peers=None,
    )

    # Do
    async with asyncio.timeout(5):
        with pytest.raises(SessionPeerError, match="did not open in time"):
            await routing.open_and_request("target", "session/turn/enqueue", {})

    # Assert: the open's claim is let go, so a later request can open it.
    assert not sessions.resuming("target")


def _routing(tmp_path: Path) -> ChannelPeerRouting:
    async def storage_root() -> Path:
        await asyncio.sleep(0)
        return tmp_path

    async def not_held(*_args: Any) -> None:
        return None

    return ChannelPeerRouting(
        caller_session_id="me",
        owner=None,
        list_sessions=_never,
        held_by_caller=not_held,
        stored_request=_never,
        storage_root=storage_root,
        open_sessions=None,
        open_request=None,
        process_peers=None,
    )


def _slow_sweep(
    monkeypatch: pytest.MonkeyPatch, *, fail_first: bool = False
) -> list[Path]:
    sweeps: list[Path] = []

    def sweep(root: Path) -> dict[str, int | None]:
        sweeps.append(root)
        time.sleep(0.05)
        if fail_first and len(sweeps) == 1:
            raise OSError("lease folder busy")
        return {"held-elsewhere": 4242}

    monkeypatch.setattr(_session_peer_routing, "sweep_session_leases", sweep)
    return sweeps


@pytest.mark.asyncio
async def test_a_listing_s_concurrent_checks_share_one_lease_sweep(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Prepare
    sweeps = _slow_sweep(monkeypatch)
    routing = _routing(tmp_path)

    # Do: a listing checks its 50 sessions at once.
    held = await asyncio.gather(
        *(routing.held(f"session-{i}", "session/read", {}) for i in range(50))
    )

    # Assert
    assert held == [None] * 50
    assert len(sweeps) == 1


@pytest.mark.asyncio
async def test_a_cancelled_check_leaves_the_shared_sweep_to_the_others(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Prepare
    sweeps = _slow_sweep(monkeypatch)
    routing = _routing(tmp_path)
    first = asyncio.ensure_future(routing.held("a", "session/read", {}))
    others = asyncio.ensure_future(
        asyncio.gather(*(routing.held(f"b-{i}", "session/read", {}) for i in range(3)))
    )
    await asyncio.sleep(0.01)

    # Do
    first.cancel()

    # Assert: the others still get the one sweep's answer.
    assert await others == [None] * 3
    assert len(sweeps) == 1


@pytest.mark.asyncio
async def test_a_failed_sweep_is_tried_again_by_the_next_check(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Prepare
    sweeps = _slow_sweep(monkeypatch, fail_first=True)
    routing = _routing(tmp_path)
    with pytest.raises(OSError):
        await routing.held("a", "session/read", {})

    # Do
    with pytest.raises(PeerHeldElsewhere):
        await routing.held("held-elsewhere", "session/read", {})

    # Assert
    assert len(sweeps) == 2


def test_the_tool_s_own_wait_ends_before_the_open_s() -> None:
    # The tool remembers a send it gave up on, so a resend is taken as the
    # retry; an open given up on first would let the resend go out twice.
    from vibe.app_server import _session_peers

    assert (
        _session_peers.PEER_TARGET_TIMEOUT_SECONDS
        < _session_peer_routing._OPEN_TIMEOUT_S  # pyright: ignore[reportPrivateUsage]
    )


def test_a_peer_open_holds_the_claim_no_longer_than_a_resume_waits_for_it() -> None:
    # A client or loop resume waiting behind a peer open's claim must not give
    # up ("already open") while that open may still finish.
    from vibe.app_server import _left_turns

    assert (
        _session_peer_routing._OPEN_TIMEOUT_S  # pyright: ignore[reportPrivateUsage]
        <= _left_turns.RESUME_TIMEOUT_S
    )


@pytest.mark.asyncio
async def test_a_change_is_announced_even_when_its_earlier_ids_cannot_be_read() -> None:
    # Prepare: the store cannot be reached once the change is made.
    async def no_storage() -> Path:
        raise OSError("disk gone")

    sessions = OpenSessions()
    announced: list[tuple[str, list[str]]] = []
    sessions.stored_changes.subscribe(
        lambda session_id, earlier: announced.append((session_id, list(earlier)))
    )
    routing = ChannelPeerRouting(
        caller_session_id="me",
        owner=None,
        list_sessions=_never,
        held_by_caller=_never,
        stored_request=_never,
        storage_root=no_storage,
        open_sessions=sessions,
        open_request=_never,
        process_peers=None,
    )

    # Do
    await routing.changed("target")

    # Assert: the write it follows still succeeded, so the tool must not fail.
    assert announced == [("target", [])]
