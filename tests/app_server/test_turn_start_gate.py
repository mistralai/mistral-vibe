from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
import contextlib

import pytest

from vibe.app_server._turn_start_gate import TurnStartGate


async def _settled() -> None:
    for _ in range(5):
        await asyncio.sleep(0)


@pytest.mark.asyncio
async def test_a_turn_start_waits_for_a_hold_to_end() -> None:
    """*Prepare*: A gate held by a fork or a move.
    *Do*: Admit a Turn start, then end the hold.
    *Assert*: The start gets in only once the hold ends.
    """
    # Prepare
    gate = TurnStartGate()
    admitted = asyncio.Event()

    async def start() -> None:
        async with gate.admit():
            admitted.set()

    # Do
    async with gate.hold():
        starting = asyncio.create_task(start())
        await _settled()
        admitted_during_hold = admitted.is_set()
    await asyncio.wait_for(starting, timeout=1)

    # Assert
    assert not admitted_during_hold
    assert admitted.is_set()


@pytest.mark.asyncio
async def test_a_hold_waits_for_a_turn_start_already_admitted() -> None:
    """*Prepare*: A Turn start inside the gate, still waiting on the runtime.
    *Do*: Hold the gate, then let the start reach the runtime.
    *Assert*: The hold begins only once the start is out of the gate, so the
    fork or move then reads a state that includes the Turn.
    """
    # Prepare
    gate = TurnStartGate()
    accepted = asyncio.Event()
    held = asyncio.Event()

    async def start() -> None:
        async with gate.admit():
            await accepted.wait()

    async def fork() -> None:
        async with gate.hold():
            held.set()

    starting = asyncio.create_task(start())
    await _settled()

    # Do
    forking = asyncio.create_task(fork())
    await _settled()
    held_before_accepted = held.is_set()
    accepted.set()
    await asyncio.wait_for(asyncio.gather(starting, forking), timeout=1)

    # Assert
    assert not held_before_accepted
    assert held.is_set()


@pytest.mark.asyncio
async def test_a_turn_the_runtime_opens_itself_waits_for_a_hold_to_end() -> None:
    """*Prepare*: A gate held by a fork or a move.
    *Do*: Wait for the gate to open, as the settle callback does before the
    local runtime opens a queued prompt, then end the hold.
    *Assert*: The wait returns only once the hold ends, and right away when
    nothing holds the gate.
    """
    # Prepare
    gate = TurnStartGate()

    # Do
    async with gate.hold():
        waiting = asyncio.create_task(gate.wait_open())
        await _settled()
        open_during_hold = waiting.done()
    await asyncio.wait_for(waiting, timeout=1)

    # Assert
    assert not open_during_hold
    await asyncio.wait_for(gate.wait_open(), timeout=1)


@pytest.mark.asyncio
async def test_a_failed_hold_lets_turns_start_again() -> None:
    """*Prepare*: A fork or a move that fails while it holds the gate.
    *Do*: Admit a Turn start afterwards.
    *Assert*: It gets in, and a Turn the runtime opens itself is not held.
    """
    # Prepare
    gate = TurnStartGate()
    with pytest.raises(RuntimeError):
        async with gate.hold():
            raise RuntimeError("the move failed")

    # Do
    async with asyncio.timeout(1):
        async with gate.admit():
            pass
        await gate.wait_open()


@pytest.mark.asyncio
async def test_a_hold_waits_for_a_turn_the_runtime_is_still_opening() -> None:
    """*Prepare*: A Turn the runtime opens itself, past ``wait_open`` but not
    open yet: the runtime still holds its own boundary.
    *Do*: Hold the gate, then let the runtime finish opening the Turn.
    *Assert*: The hold begins only once the Turn is open, and does not keep the
    runtime's boundary, so a later Turn the runtime opens is not held up by it.
    """
    # Prepare
    runtime_lock = asyncio.Lock()

    @contextlib.asynccontextmanager
    async def runtime_boundary() -> AsyncIterator[None]:
        async with runtime_lock:
            yield

    gate = TurnStartGate(runtime_boundary=runtime_boundary)
    await runtime_lock.acquire()
    await gate.wait_open()
    held = asyncio.Event()
    finish = asyncio.Event()

    async def fork() -> None:
        async with gate.hold():
            held.set()
            await finish.wait()

    # Do
    forking = asyncio.create_task(fork())
    await _settled()
    held_while_opening = held.is_set()
    runtime_lock.release()
    await asyncio.wait_for(held.wait(), timeout=1)
    boundary_free_during_hold = not runtime_lock.locked()
    finish.set()
    await asyncio.wait_for(forking, timeout=1)

    # Assert
    assert not held_while_opening
    assert boundary_free_during_hold


@pytest.mark.asyncio
async def test_admit_now_admits_only_while_nothing_holds_the_gate() -> None:
    gate = TurnStartGate()
    holding = asyncio.Event()
    release = asyncio.Event()

    async def fork() -> None:
        async with gate.hold():
            holding.set()
            await release.wait()

    async with gate.admit_now() as admitted_while_free:
        pass
    forking = asyncio.create_task(fork())
    await holding.wait()
    async with gate.admit_now() as admitted_during_hold:
        pass
    release.set()
    await asyncio.wait_for(forking, timeout=1)
    async with gate.admit_now() as admitted_after:
        pass

    assert (admitted_while_free, admitted_during_hold, admitted_after) == (
        True,
        False,
        True,
    )


@pytest.mark.asyncio
async def test_admit_now_admits_nothing_while_a_fork_waits_for_the_gate() -> None:
    gate = TurnStartGate()
    forked = asyncio.Event()

    async def fork() -> None:
        async with gate.hold():
            forked.set()

    async with gate.admit():
        forking = asyncio.create_task(fork())
        await _settled()
    # Released, and the fork is woken but has not run yet: the lock is free
    # with a waiter still to take it.
    async with gate.admit_now() as admitted_while_the_fork_waits:
        pass
    await asyncio.wait_for(forking, timeout=1)

    assert admitted_while_the_fork_waits is False
    assert forked.is_set()
