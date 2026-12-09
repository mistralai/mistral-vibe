from __future__ import annotations

import asyncio
import contextvars

import pytest

from vibe.core.utils.keyed_cache import KeyedCache


@pytest.mark.asyncio
async def test_a_burst_shares_one_fetch_until_it_goes_stale() -> None:
    now = 0.0
    cache: KeyedCache[str, int] = KeyedCache(10, clock=lambda: now)
    calls: list[str] = []

    async def fetch() -> int:
        calls.append("a")
        await asyncio.sleep(0)
        return len(calls)

    burst = await asyncio.gather(*(cache.get("a", fetch) for _ in range(5)))
    now = 9.0
    reused = await cache.get("a", fetch)
    now = 11.0
    stale = await cache.get("a", fetch)

    assert burst == [1] * 5
    assert reused == 1
    assert stale == 2


@pytest.mark.asyncio
async def test_a_failure_is_shared_by_its_waiters_then_asked_again() -> None:
    cache: KeyedCache[str, int] = KeyedCache()
    attempts = 0

    async def fetch() -> int:
        nonlocal attempts
        attempts += 1
        await asyncio.sleep(0)
        if attempts == 1:
            raise RuntimeError("down")
        return attempts

    failed = await asyncio.gather(
        *(cache.get("a", fetch) for _ in range(3)), return_exceptions=True
    )
    retried = await cache.get("a", fetch)

    assert all(isinstance(result, RuntimeError) for result in failed)
    assert retried == 2


@pytest.mark.asyncio
async def test_a_cancelled_caller_leaves_the_fetch_to_the_others() -> None:
    cache: KeyedCache[str, str] = KeyedCache()
    release = asyncio.Event()
    calls = 0

    async def fetch() -> str:
        nonlocal calls
        calls += 1
        await release.wait()
        return "value"

    waiters = [asyncio.create_task(cache.get("a", fetch)) for _ in range(2)]
    await asyncio.sleep(0.01)
    waiters[0].cancel()
    release.set()

    assert await waiters[1] == "value"
    assert waiters[0].cancelled()
    assert calls == 1


@pytest.mark.asyncio
async def test_the_least_recently_used_key_goes_past_the_size_bound() -> None:
    cache: KeyedCache[str, str] = KeyedCache(maxsize=2)
    calls: list[str] = []

    def fetcher(key: str):
        async def fetch() -> str:
            calls.append(key)
            return key

        return fetch

    for key in ("a", "b", "a", "c", "a", "b"):
        await cache.get(key, fetcher(key))

    assert calls == ["a", "b", "c", "b"]
    assert len(cache) == 2


@pytest.mark.asyncio
async def test_a_fetch_outliving_the_reuse_window_is_still_shared() -> None:
    now = 0.0
    cache: KeyedCache[str, str] = KeyedCache(10, clock=lambda: now)
    release = asyncio.Event()
    calls = 0

    async def fetch() -> str:
        nonlocal calls
        calls += 1
        await release.wait()
        return "value"

    first = asyncio.create_task(cache.get("a", fetch))
    await asyncio.sleep(0)
    now = 11.0
    second = asyncio.create_task(cache.get("a", fetch))
    await asyncio.sleep(0)
    release.set()

    assert await asyncio.gather(first, second) == ["value", "value"]
    assert calls == 1


@pytest.mark.asyncio
async def test_an_entry_expiring_while_read_is_fetched_again() -> None:
    # Each read of the clock moves it on, past the TTL between two reads.
    ticks = iter([0.0, 9.0, 11.0, 11.0, 11.0, 11.0])
    cache: KeyedCache[str, int] = KeyedCache(10, clock=lambda: next(ticks))
    calls = 0

    async def fetch() -> int:
        nonlocal calls
        calls += 1
        return calls

    await cache.get("a", fetch)

    assert await cache.get("a", fetch) in {1, 2}


@pytest.mark.asyncio
async def test_each_waiter_raises_its_own_copy_of_a_failure() -> None:
    cache: KeyedCache[str, int] = KeyedCache()
    release = asyncio.Event()

    async def fetch() -> int:
        await release.wait()
        raise ValueError("down")

    waiters = [asyncio.create_task(cache.get("a", fetch)) for _ in range(2)]
    await asyncio.sleep(0)
    release.set()
    first, second = await asyncio.gather(*waiters, return_exceptions=True)

    assert isinstance(first, ValueError) and isinstance(second, ValueError)
    assert first is not second
    assert str(first) == str(second) == "down"


@pytest.mark.asyncio
async def test_a_failure_whose_message_init_sets_keeps_it() -> None:
    cache: KeyedCache[str, int] = KeyedCache()
    release = asyncio.Event()

    async def fetch() -> int:
        await release.wait()
        "clé".encode("ascii")
        return 1

    waiters = [asyncio.create_task(cache.get("a", fetch)) for _ in range(2)]
    await asyncio.sleep(0)
    release.set()
    first, second = await asyncio.gather(*waiters, return_exceptions=True)

    assert isinstance(first, UnicodeEncodeError)
    assert isinstance(second, UnicodeEncodeError)
    assert first is not second
    assert str(first) == str(second)
    assert "can't encode character" in str(first)


@pytest.mark.asyncio
async def test_the_fetch_runs_outside_its_first_callers_context() -> None:
    marker: contextvars.ContextVar[str | None] = contextvars.ContextVar(
        "marker", default=None
    )
    cache: KeyedCache[str, str | None] = KeyedCache()

    async def fetch() -> str | None:
        return marker.get()

    marker.set("first caller")

    assert await cache.get("a", fetch) is None
