from __future__ import annotations

import asyncio

import pytest

from tests.app_server._hop_time import FakeHopTime
from vibe.app_server._session_spawn import HOP_PACE_SECONDS, MAX_SESSION_HOPS, HopPacer


@pytest.mark.asyncio
async def test_a_second_capped_message_joining_the_turn_keeps_the_first_deadline() -> (
    None
):
    """A worker report joining the saturated turn at second 29 does not move
    the pace: a send waits one second more, not thirty.
    """
    time = FakeHopTime()
    pacer = time.pacer()
    pacer.arrived(MAX_SESSION_HOPS)
    time.now += 29

    pacer.joined(MAX_SESSION_HOPS)
    await pacer.wait()

    assert time.sleeps == [HOP_PACE_SECONDS - 29]


@pytest.mark.asyncio
async def test_a_capped_message_joining_an_unsaturated_turn_starts_the_pace() -> None:
    time = FakeHopTime()
    pacer = time.pacer()
    pacer.arrived(3)

    pacer.joined(MAX_SESSION_HOPS)
    await pacer.wait()

    assert time.sleeps == [HOP_PACE_SECONDS]


@pytest.mark.asyncio
async def test_a_turn_started_by_a_capped_message_restarts_the_pace() -> None:
    time = FakeHopTime()
    pacer = time.pacer()
    pacer.arrived(MAX_SESSION_HOPS)
    time.now += 29

    pacer.arrived(MAX_SESSION_HOPS)
    await pacer.wait()

    assert time.sleeps == [HOP_PACE_SECONDS]


@pytest.mark.asyncio
async def test_a_user_turn_releases_the_waiters_and_clears_the_pace() -> None:
    forever = asyncio.Event()
    slept: list[float] = []

    async def sleep(seconds: float) -> None:
        slept.append(seconds)
        await forever.wait()

    time = FakeHopTime()
    pacer = HopPacer(clock=time.clock, sleep=sleep)
    pacer.arrived(MAX_SESSION_HOPS)
    waiters = [asyncio.ensure_future(pacer.wait()) for _ in range(3)]
    await asyncio.sleep(0.01)
    assert not any(waiter.done() for waiter in waiters)

    pacer.arrived(0)
    await asyncio.wait_for(asyncio.gather(*waiters), timeout=1)
    await pacer.wait()

    assert slept == [HOP_PACE_SECONDS] * 3


@pytest.mark.asyncio
async def test_a_capped_turn_replacing_the_running_one_extends_the_waiters() -> None:
    wake = asyncio.Event()
    slept: list[float] = []
    time = FakeHopTime()

    async def sleep(seconds: float) -> None:
        slept.append(seconds)
        if len(slept) == 1:
            await wake.wait()
        else:
            await time.sleep(seconds)

    pacer = HopPacer(clock=time.clock, sleep=sleep)
    pacer.arrived(MAX_SESSION_HOPS)
    waiter = asyncio.ensure_future(pacer.wait())
    await asyncio.sleep(0.01)
    time.now += 20

    pacer.arrived(MAX_SESSION_HOPS)
    time.now += 15
    wake.set()
    await asyncio.wait_for(waiter, timeout=1)

    assert slept == [HOP_PACE_SECONDS, HOP_PACE_SECONDS - 15]
