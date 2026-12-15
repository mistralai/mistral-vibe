"""Fake time for the hop pacing of session messages and starts."""

from __future__ import annotations

import asyncio

from vibe.app_server._session_spawn import HopPacer


class FakeHopTime:
    def __init__(self) -> None:
        self.now = 1000.0
        self.sleeps: list[float] = []

    def clock(self) -> float:
        return self.now

    async def sleep(self, seconds: float) -> None:
        self.sleeps.append(seconds)
        deadline = self.now + seconds
        await asyncio.sleep(0)
        self.now = max(self.now, deadline)

    def pacer(self) -> HopPacer:
        return HopPacer(clock=self.clock, sleep=self.sleep)
