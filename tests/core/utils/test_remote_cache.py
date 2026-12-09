from __future__ import annotations

import asyncio
from collections.abc import Callable
import contextlib
from dataclasses import dataclass, field
import gc
import os
import weakref

import pytest

from vibe.core.utils.remote_cache import (
    Cached,
    RefreshPolicy,
    RemoteCache,
    RemoteFetchFailedError,
    copy_error,
)

_POLICY = RefreshPolicy(
    refresh_after_s=600,
    max_age_s=7 * 24 * 3600,
    retry_after_s=30,
    max_retry_after_s=600,
    fetch_timeout_s=5,
)


class _Clock:
    def __init__(self) -> None:
        self.now = 1_000_000.0

    def __call__(self) -> float:
        return self.now


@dataclass
class _Fetch:
    values: list[object] = field(default_factory=lambda: ["v1"])
    calls: int = 0
    release: asyncio.Event | None = None

    async def __call__(self, _key: str) -> object:
        self.calls += 1
        if self.release is not None:
            await self.release.wait()
        value = self.values[min(self.calls, len(self.values)) - 1]
        if isinstance(value, Exception):
            raise value
        return value


@dataclass
class _Store:
    entries: dict[str, Cached[object]] = field(default_factory=dict)

    def load(self, key: str) -> Cached[object] | None:
        return self.entries.get(key)

    def save(self, key: str, entry: Cached[object]) -> None:
        self.entries[key] = entry


def _cache(
    fetch: _Fetch, clock: _Clock, store: _Store | None = None
) -> RemoteCache[str, object]:
    return RemoteCache("Test", _POLICY, fetch, store=store or _Store(), clock=clock)


async def _get(cache: RemoteCache[str, object], key: str) -> Cached[object] | None:
    """What a session open does: read the cached value, and check its age."""
    entry = await cache.load(key)
    cache.check(key)
    return entry


async def _first(cache: RemoteCache[str, object], key: str) -> Cached[object] | None:
    return await cache.first(key, timeout_s=5)


async def _settle() -> None:
    """Let every refresh started so far finish, or reach a fetch held open."""
    for _ in range(20):
        await asyncio.sleep(0)
    refreshes = [
        task
        for task in asyncio.all_tasks()
        if task.get_name().startswith("vibe-refresh-")
    ]
    if refreshes:
        await asyncio.wait(refreshes, timeout=0.05)


@pytest.mark.asyncio
async def test_a_cached_value_is_served_at_once_without_a_fetch() -> None:
    clock, fetch = _Clock(), _Fetch()
    store = _Store({"k": Cached("disk", stored_at=clock.now - 60)})
    cache = _cache(fetch, clock, store)

    entry = await _get(cache, "k")
    await _settle()

    assert entry is not None and entry.value == "disk"
    assert fetch.calls == 0


@pytest.mark.asyncio
async def test_a_stale_value_is_served_and_refreshed_once_in_the_background() -> None:
    clock, fetch = _Clock(), _Fetch(values=["fresh"])
    fetch.release = asyncio.Event()
    store = _Store({"k": Cached("old", stored_at=clock.now - 601)})
    cache = _cache(fetch, clock, store)

    served = [await _get(cache, "k") for _ in range(3)]
    await _settle()
    fetch.release.set()
    await _settle()

    assert [entry.value for entry in served if entry is not None] == ["old"] * 3
    assert fetch.calls == 1
    assert cache.cached("k") == Cached("fresh", stored_at=clock.now)
    assert store.entries["k"].value == "fresh"


@pytest.mark.asyncio
async def test_concurrent_first_reads_share_one_fetch() -> None:
    clock, fetch = _Clock(), _Fetch()
    fetch.release = asyncio.Event()
    cache = _cache(fetch, clock)

    readers = [asyncio.create_task(_first(cache, "k")) for _ in range(4)]
    await _settle()
    fetch.release.set()
    results = await asyncio.gather(*readers)

    assert fetch.calls == 1
    assert {entry.value for entry in results if entry is not None} == {"v1"}


@pytest.mark.asyncio
async def test_a_first_read_stops_waiting_at_its_limit_and_the_fetch_carries_on() -> (
    None
):
    clock, fetch = _Clock(), _Fetch()
    fetch.release = asyncio.Event()
    cache = _cache(fetch, clock)

    assert await cache.first("k", timeout_s=0.01) is None
    fetch.release.set()
    await _settle()

    assert cache.cached("k") is not None


@pytest.mark.asyncio
async def test_a_reader_giving_up_does_not_cancel_the_shared_fetch() -> None:
    clock, fetch = _Clock(), _Fetch()
    fetch.release = asyncio.Event()
    cache = _cache(fetch, clock)

    reader = asyncio.create_task(_first(cache, "k"))
    await _settle()
    reader.cancel()
    await asyncio.gather(reader, return_exceptions=True)
    fetch.release.set()
    await _settle()

    assert cache.cached("k") == Cached("v1", stored_at=clock.now)


@pytest.mark.asyncio
async def test_a_settled_wait_timing_out_leaves_the_shared_refresh_to_finish_once() -> (
    None
):
    # Two sessions wait on a slow refresh: the first one's wait running out
    # must not cancel the fetch both share.
    clock, fetch = _Clock(), _Fetch(values=["fresh"])
    fetch.release = asyncio.Event()
    store = _Store({"k": Cached("old", stored_at=clock.now - 601)})
    cache = _cache(fetch, clock, store)
    await _get(cache, "k")

    await cache.settled("k", timeout_s=0.01)
    second = asyncio.create_task(cache.settled("k", timeout_s=5))
    await _settle()
    fetch.release.set()
    await second

    assert fetch.calls == 1
    assert cache.cached("k") == Cached("fresh", stored_at=clock.now)


@pytest.mark.asyncio
async def test_a_settled_wait_with_no_refresh_in_flight_returns_at_once() -> None:
    clock, fetch = _Clock(), _Fetch()
    store = _Store({"k": Cached("recent", stored_at=clock.now - 60)})
    cache = _cache(fetch, clock, store)
    await _get(cache, "k")

    await cache.settled("k", timeout_s=5)

    assert fetch.calls == 0


@pytest.mark.asyncio
async def test_a_check_with_a_shorter_age_refreshes_sooner_than_the_policy() -> None:
    clock, fetch = _Clock(), _Fetch(values=["fresh"])
    store = _Store({"k": Cached("recent", stored_at=clock.now - 60)})
    cache = _cache(fetch, clock, store)
    await cache.load("k")

    cache.check("k")
    await _settle()
    assert fetch.calls == 0

    cache.check("k", refresh_after_s=30)
    await _settle()
    assert fetch.calls == 1


@pytest.mark.asyncio
async def test_a_failure_backs_off_doubling_up_to_its_cap() -> None:
    clock = _Clock()
    fetch = _Fetch(values=[OSError("down")] * 10)
    cache = _cache(fetch, clock)

    delays = []
    for _ in range(7):
        with pytest.raises(RemoteFetchFailedError):
            await _first(cache, "k")
        with pytest.raises(RemoteFetchFailedError):
            await _first(cache, "k")
        retry_at = cache._states["k"].retry_at
        delays.append(retry_at - clock.now)
        clock.now = retry_at

    assert delays == [30, 60, 120, 240, 480, 600, 600]
    assert fetch.calls == 7


@pytest.mark.asyncio
async def test_a_stale_value_is_not_refreshed_during_the_backoff() -> None:
    clock = _Clock()
    fetch = _Fetch(values=[OSError("down"), "fresh"])
    store = _Store({"k": Cached("old", stored_at=clock.now - 601)})
    cache = _cache(fetch, clock, store)

    await _get(cache, "k")
    await _settle()
    await _get(cache, "k")
    await _settle()
    assert fetch.calls == 1

    clock.now += 30
    await _get(cache, "k")
    await _settle()

    assert fetch.calls == 2
    assert cache.cached("k") is not None
    assert cache.failure("k") is None


@pytest.mark.asyncio
async def test_an_explicit_refresh_ignores_the_age_and_the_backoff() -> None:
    clock = _Clock()
    fetch = _Fetch(values=[OSError("down"), "forced"])
    cache = _cache(fetch, clock)
    with pytest.raises(RemoteFetchFailedError):
        await _first(cache, "k")

    entry = await cache.refresh("k")

    assert entry.value == "forced"
    assert fetch.calls == 2


@pytest.mark.asyncio
async def test_a_follower_reads_the_value_a_refresh_brings() -> None:
    clock = _Clock()
    fetch = _Fetch(values=["v1", "v2"])
    cache = _cache(fetch, clock)
    followed = cache.followed("k")
    await _first(cache, "k")
    assert followed.held() == "v1"

    await cache.refresh("k")

    assert followed.held() == "v2"


@pytest.mark.asyncio
async def test_a_fresher_copy_written_by_another_process_saves_the_request() -> None:
    clock, fetch = _Clock(), _Fetch()
    store = _Store({"k": Cached("old", stored_at=clock.now - 601)})
    cache = _cache(fetch, clock, store)
    await _get(cache, "k")
    store.entries["k"] = Cached("theirs", stored_at=clock.now - 5)
    await _settle()

    assert fetch.calls == 0
    assert cache.cached("k") == Cached("theirs", stored_at=clock.now - 5)


@pytest.mark.asyncio
async def test_a_value_past_its_maximum_age_is_never_served() -> None:
    clock, fetch = _Clock(), _Fetch()
    fetch.release = asyncio.Event()
    store = _Store({"k": Cached("ancient", stored_at=clock.now - 8 * 24 * 3600)})
    cache = _cache(fetch, clock, store)

    assert await _get(cache, "k") is None
    assert await cache.first("k", timeout_s=0.01) is None
    fetch.release.set()
    await _settle()

    assert cache.cached("k") == Cached("v1", stored_at=clock.now)


@pytest.mark.asyncio
async def test_an_explicit_refresh_asks_the_server_even_after_a_background_one() -> (
    None
):
    clock, fetch = _Clock(), _Fetch(values=["forced"])
    store = _Store({"k": Cached("old", stored_at=clock.now - 601)})
    cache = _cache(fetch, clock, store)
    await _get(cache, "k")
    # Another process's copy lands while the background refresh reads it.
    store.entries["k"] = Cached("theirs", stored_at=clock.now - 5)

    entry = await cache.refresh("k")

    assert entry.value == "forced"
    assert fetch.calls == 1


@pytest.mark.asyncio
async def test_an_explicit_refresh_asks_the_server_after_back_to_back_background_ones() -> (
    None
):
    # Another session's check starts a second background refresh while the
    # explicit one waits for the first: it waits for that one too, then asks.
    clock, fetch = _Clock(), _Fetch(values=[RuntimeError("down"), "forced"])
    store = _Store({"k": Cached("old", stored_at=clock.now - 601)})
    cache = _cache(fetch, clock, store)
    fetch.release = asyncio.Event()
    await _get(cache, "k")
    await _settle()
    refreshing = asyncio.create_task(cache.refresh("k"))
    await asyncio.sleep(0)
    # The first background fetch fails; the backoff is over by the next check,
    # which another session runs before the explicit refresh resumes, and which
    # finds another process's fresh copy instead of asking the server.
    held = cache._state("k").flight
    assert held is not None

    def another_session_checks(_task: object) -> None:
        clock.now += 3600
        store.entries["k"] = Cached("theirs", stored_at=clock.now)
        cache.check("k")

    held.add_done_callback(another_session_checks)
    fetch.release.set()

    entry = await refreshing

    assert entry.value == "forced"
    assert fetch.calls == 2


@pytest.mark.asyncio
async def test_a_follower_reads_the_first_value_a_late_fetch_brings() -> None:
    # A session that opened before the first answer landed still finds it.
    clock, fetch = _Clock(), _Fetch()
    fetch.release = asyncio.Event()
    cache = _cache(fetch, clock)
    followed = cache.followed("k")
    assert await cache.first("k", timeout_s=0.01) is None
    assert followed.held() is None

    fetch.release.set()
    await _settle()

    assert followed.held() == "v1"


@pytest.mark.asyncio
async def test_a_failure_holds_no_frame_of_the_reader_it_failed() -> None:
    clock = _Clock()
    fetch = _Fetch(values=[TimeoutError("down")])
    cache = _cache(fetch, clock)

    class _Reader:
        async def read(self) -> None:
            with contextlib.suppress(RemoteFetchFailedError):
                await _first(cache, "k")

    reader = _Reader()
    alive = weakref.ref(reader)
    gc.collect()
    gc.disable()
    try:
        await reader.read()
        del reader
        assert alive() is None
    finally:
        gc.enable()
    stored = cache.failure("k")
    assert stored is not None and stored.__traceback__ is None


@pytest.mark.asyncio
async def test_an_error_built_from_more_than_its_args_still_backs_off() -> None:
    class _Strict(Exception):
        def __new__(cls, message: str, detail: str) -> _Strict:
            return super().__new__(cls, message, detail)

    clock = _Clock()
    fetch = _Fetch(values=[_Strict("bad", "detail")])
    cache = _cache(fetch, clock)

    with pytest.raises(RemoteFetchFailedError) as raised:
        await _first(cache, "k")

    assert "bad" in str(raised.value)
    assert cache.failure("k") is not None


def _raised(action: Callable[[], object]) -> Exception:
    try:
        action()
    except Exception as exc:
        return exc
    raise AssertionError("nothing raised")


@pytest.mark.parametrize(
    "action",
    [
        lambda: "clé".encode("ascii"),
        lambda: b"\xe9".decode("ascii"),
        lambda: open("/nonexistent/vibe-copy-error"),
        lambda: os.rename("/nonexistent/vibe-a", "/nonexistent/vibe-b"),
        lambda: {}["missing"],
    ],
)
def test_a_copied_error_keeps_its_type_and_message(
    action: Callable[[], object],
) -> None:
    exc = _raised(action)

    copy = copy_error(exc)

    assert copy is not exc
    assert type(copy) is type(exc)
    assert str(copy) == str(exc)


@pytest.mark.asyncio
async def test_closing_cancels_a_fetch_in_flight() -> None:
    clock, fetch = _Clock(), _Fetch()
    fetch.release = asyncio.Event()
    cache = _cache(fetch, clock)
    assert await cache.first("k", timeout_s=0.01) is None

    await cache.close()

    assert not [
        task
        for task in asyncio.all_tasks()
        if task.get_name().startswith("vibe-refresh-")
    ]
    assert cache.cached("k") is None


@pytest.mark.asyncio
async def test_concurrent_first_reads_all_find_the_copy_on_disk() -> None:
    clock, fetch = _Clock(), _Fetch()
    store = _Store({"k": Cached("disk", stored_at=clock.now - 60)})
    cache = _cache(fetch, clock, store)

    entries = await asyncio.gather(cache.load("k"), cache.load("k"))

    assert [entry.value if entry else None for entry in entries] == ["disk", "disk"]


@pytest.mark.asyncio
async def test_a_disk_read_holds_nothing_of_the_reader_that_started_it() -> None:
    # The first session to read a key must not stay reachable through the
    # cache, which lives as long as the process.
    import contextvars

    clock, fetch = _Clock(), _Fetch()
    store = _Store({"k": Cached("disk", stored_at=clock.now - 60)})
    cache = _cache(fetch, clock, store)
    session: contextvars.ContextVar[object] = contextvars.ContextVar("session")

    class _Session:
        pass

    opened = _Session()
    alive = weakref.ref(opened)
    session.set(opened)
    entry = await cache.load("k")
    session.set(None)
    del opened
    gc.collect()

    assert entry is not None and entry.value == "disk"
    assert alive() is None


@pytest.mark.asyncio
async def test_an_explicit_refresh_does_not_take_an_answer_asked_before_it() -> None:
    # A forced fetch in flight may have asked the server before the change the
    # caller reports: the refresh waits it out and asks again, once for every
    # caller that came in meanwhile.
    clock, fetch = _Clock(), _Fetch(values=["before", "after"])
    fetch.release = asyncio.Event()
    cache = _cache(fetch, clock)
    warming = asyncio.create_task(cache.refresh("k"))
    await asyncio.sleep(0)

    reported = [asyncio.create_task(cache.refresh("k")) for _ in range(2)]
    await asyncio.sleep(0)
    fetch.release.set()
    entries = await asyncio.gather(*reported)

    assert (await warming).value == "before"
    assert [entry.value for entry in entries] == ["after", "after"]
    assert fetch.calls == 2


@pytest.mark.asyncio
async def test_a_refresh_without_backoff_leaves_the_next_read_free_to_fetch() -> None:
    clock, fetch = _Clock(), _Fetch(values=[OSError("down"), "v"])
    cache = _cache(fetch, clock)
    with pytest.raises(RemoteFetchFailedError):
        await cache.refresh("k", backoff=False)

    entry = await _first(cache, "k")

    assert entry is not None and entry.value == "v"
    assert cache.failure("k") is None


@pytest.mark.parametrize("warm_up_first", [True, False])
@pytest.mark.asyncio
async def test_a_queued_refresh_backs_off_when_any_caller_sharing_it_asked(
    warm_up_first: bool,
) -> None:
    clock, fetch = _Clock(), _Fetch(values=["v1", OSError("down")])
    fetch.release = asyncio.Event()
    cache = _cache(fetch, clock)
    running = asyncio.create_task(cache.refresh("k"))
    await asyncio.sleep(0)
    flags = [False, True] if warm_up_first else [True, False]
    queued = []
    for backoff in flags:
        queued.append(asyncio.create_task(cache.refresh("k", backoff=backoff)))
        await asyncio.sleep(0)

    fetch.release.set()
    await running
    results = await asyncio.gather(*queued, return_exceptions=True)

    assert all(isinstance(result, RemoteFetchFailedError) for result in results)
    assert fetch.calls == 2
    assert cache.failure("k") is not None


@pytest.mark.parametrize("backoff", [False, True])
@pytest.mark.asyncio
async def test_a_failed_explicit_refresh_has_the_next_check_fetch_a_recent_copy(
    backoff: bool,
) -> None:
    # The caller forced it because the copy may be outdated: a recent copy is
    # not trusted again until a fetch answers, within the usual backoff.
    clock, fetch = _Clock(), _Fetch(values=[OSError("down"), "fresh"])
    store = _Store({"k": Cached("disk", stored_at=clock.now - 60)})
    cache = _cache(fetch, clock, store)
    await cache.load("k")
    with pytest.raises(RemoteFetchFailedError):
        await cache.refresh("k", backoff=backoff)
    if backoff:
        cache.check("k")
        await _settle()
        assert fetch.calls == 1
        clock.now += 31

    cache.check("k")
    await _settle()

    assert fetch.calls == 2
    assert cache.cached("k") == Cached("fresh", stored_at=clock.now)


@pytest.mark.asyncio
async def test_a_changed_refreshed_value_tells_the_change_listener_once() -> None:
    clock, fetch = _Clock(), _Fetch(values=["fresh"])
    store = _Store({"k": Cached("old", stored_at=clock.now - 601)})
    cache = _cache(fetch, clock, store)
    changed: list[str] = []
    cache.on_changed(changed.append)

    await _get(cache, "k")  # serves "old", starts the background refresh
    await _settle()

    assert changed == ["k"]
    assert cache.cached("k") == Cached("fresh", stored_at=clock.now)

    # An unchanged re-save never tells again; the value is already held.
    await cache.refresh("k")
    await _settle()
    assert changed == ["k"]


@pytest.mark.asyncio
async def test_the_first_value_held_tells_nothing() -> None:
    clock, fetch = _Clock(), _Fetch()
    cache = _cache(fetch, clock)
    changed: list[str] = []
    cache.on_changed(changed.append)

    await _first(cache, "k")
    await _settle()

    assert changed == []


@pytest.mark.asyncio
async def test_a_first_value_landing_after_its_reader_gave_up_tells_the_listener() -> (
    None
):
    # The session opened without it, so it is a change to that session.
    clock, fetch = _Clock(), _Fetch()
    fetch.release = asyncio.Event()
    cache = _cache(fetch, clock)
    changed: list[str] = []
    cache.on_changed(changed.append)
    assert await cache.first("k", timeout_s=0.01) is None

    fetch.release.set()
    await _settle()
    clock.now += _POLICY.refresh_after_s + 1
    await cache.refresh("k")

    assert changed == ["k"]


@pytest.mark.asyncio
async def test_a_first_value_after_a_failed_first_read_tells_the_listener() -> None:
    clock, fetch = _Clock(), _Fetch([RuntimeError("offline"), "v1"])
    cache = _cache(fetch, clock)
    changed: list[str] = []
    cache.on_changed(changed.append)
    with pytest.raises(RemoteFetchFailedError):
        await _first(cache, "k")

    await cache.refresh("k")

    assert changed == ["k"]


@pytest.mark.asyncio
async def test_an_expired_copy_fetched_again_unchanged_tells_the_listener() -> None:
    # The reader went on without the expired copy: the same value is new to it.
    clock, fetch = _Clock(), _Fetch(["ancient"])
    fetch.release = asyncio.Event()
    store = _Store({"k": Cached("ancient", stored_at=clock.now - 8 * 24 * 3600)})
    cache = _cache(fetch, clock, store)
    changed: list[str] = []
    cache.on_changed(changed.append)
    assert await cache.first("k", timeout_s=0.01) is None

    fetch.release.set()
    await _settle()

    assert changed == ["k"]


@pytest.mark.asyncio
async def test_another_process_newer_copy_tells_the_listener() -> None:
    clock, fetch = _Clock(), _Fetch()
    store = _Store({"k": Cached("disk", stored_at=clock.now - 601)})
    cache = _cache(fetch, clock, store)
    await cache.load("k")
    changed: list[str] = []
    cache.on_changed(changed.append)

    # Another process's copy is newer than the one held, but not stale: the
    # next refresh adopts it and saves the request.
    store.entries["k"] = Cached("newer", stored_at=clock.now - 60)
    cache.check("k")
    await _settle()

    assert changed == ["k"]
    assert cache.cached("k") == Cached("newer", stored_at=clock.now - 60)
    assert fetch.calls == 0


@pytest.mark.asyncio
async def test_a_failing_listener_does_not_break_the_refresh() -> None:
    clock, fetch = _Clock(), _Fetch(values=["fresh"])
    store = _Store({"k": Cached("old", stored_at=clock.now - 601)})
    cache = _cache(fetch, clock, store)

    def refuse(_key: str) -> None:
        raise RuntimeError("listener broken")

    cache.on_changed(refuse)

    await _get(cache, "k")
    await _settle()

    assert cache.cached("k") == Cached("fresh", stored_at=clock.now)


@pytest.mark.asyncio
async def test_every_change_listener_is_told_until_it_unsubscribes() -> None:
    clock, fetch = _Clock(), _Fetch(values=["fresh", "fresher"])
    store = _Store({"k": Cached("old", stored_at=clock.now - 601)})
    cache = _cache(fetch, clock, store)
    await cache.load("k")
    first: list[str] = []
    second: list[str] = []
    cache.on_changed(first.append)
    stop_second = cache.on_changed(second.append)

    await cache.refresh("k")
    await _settle()
    stop_second()
    await cache.refresh("k")
    await _settle()

    assert first == ["k", "k"]
    assert second == ["k"]
