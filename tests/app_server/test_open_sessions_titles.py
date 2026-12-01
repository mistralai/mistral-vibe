"""The process's title locks and title owners, shared by every channel."""

from __future__ import annotations

import asyncio
from typing import Literal

import pytest

from vibe.app_server._open_sessions import OpenSessions


class _Owner:
    def stop_titler(self) -> None:
        pass

    async def record_title_source(self, source: Literal["auto", "manual"]) -> None:
        pass


@pytest.mark.asyncio
async def test_the_title_lock_serializes_writers_of_one_session() -> None:
    # Prepare
    sessions = OpenSessions()
    order: list[str] = []
    first_in = asyncio.Event()
    release_first = asyncio.Event()

    async def first() -> None:
        async with sessions.title_lock("s1"):
            first_in.set()
            await release_first.wait()
            order.append("first")

    async def second() -> None:
        await first_in.wait()
        async with sessions.title_lock("s1"):
            order.append("second")

    # Do
    tasks = [asyncio.create_task(first()), asyncio.create_task(second())]
    await first_in.wait()
    await asyncio.sleep(0)
    release_first.set()
    await asyncio.gather(*tasks)

    # Assert
    assert order == ["first", "second"]


@pytest.mark.asyncio
async def test_a_title_lock_is_dropped_once_no_one_uses_it() -> None:
    # Prepare
    sessions = OpenSessions()
    release = sessions.own_titles("s1", _Owner())

    # Do
    async with sessions.title_lock("s1"):
        pass
    kept_while_owned = "s1" in sessions._title_locks
    release()
    async with sessions.title_lock("s2"):
        pass

    # Assert
    assert kept_while_owned
    assert sessions._title_locks == {}
    assert sessions.title_owner("s1") is None
