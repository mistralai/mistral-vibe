"""The cap on resident sessions: the least recently used idle ones beyond it go."""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable

import pytest

from vibe.app_server import _idle_release, _resident_sessions
from vibe.app_server._idle_release import IdleSessionRelease
from vibe.app_server._resident_sessions import ResidentSessions

_MIN_IDLE_S = 60.0
_AGED = [("a", 500), ("b", 400), ("c", 300), ("d", 200), ("e", 100)]


class _Resident:
    def __init__(
        self,
        name: str,
        *,
        age_s: float,
        idle: bool = True,
        viewing: bool = False,
        cap: int | None = None,
    ) -> None:
        self.name = name
        self.last_used = asyncio.get_running_loop().time() - age_s
        self.idle = idle
        self.shown = viewing
        self.cap = cap
        self.released = False
        self.releases = 0

    def resident_cap(self) -> Callable[[], Awaitable[int]] | None:
        return None if self.cap is None else _cap(self.cap)

    def used_within_minimum_idle(self) -> bool:
        return (
            asyncio.get_running_loop().time() - self.last_used
            < _resident_sessions.RESIDENT_MIN_IDLE_S
        )

    async def release_if_idle(self) -> bool:
        if self.shown or not self.idle:
            return False
        self.released = True
        self.releases += 1
        return True


def _cap(value: int) -> Callable[[], Awaitable[int]]:
    async def read() -> int:
        return value

    return read


async def _settled(residents: ResidentSessions) -> None:
    task = residents._task
    if task is not None:
        await asyncio.wait_for(task, 1)


@pytest.fixture(autouse=True)
def fast_recheck(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(_resident_sessions, "RESIDENT_RECHECK_S", 0.01)
    monkeypatch.setattr(_resident_sessions, "RESIDENT_MIN_IDLE_S", _MIN_IDLE_S)


@pytest.mark.asyncio
async def test_the_least_recently_used_idle_sessions_beyond_the_cap_are_released() -> (
    None
):
    residents = ResidentSessions()
    oldest = _Resident("oldest", age_s=500, cap=2)
    middle = _Resident("middle", age_s=300, cap=2)
    newest = _Resident("newest", age_s=100, cap=2)
    for session in (middle, newest, oldest):
        residents.add(session)

    residents.enforce()
    await _settled(residents)

    assert [oldest.released, middle.released, newest.released] == [True, False, False]


@pytest.mark.asyncio
async def test_a_viewed_or_busy_session_is_skipped_for_the_next_oldest() -> None:
    residents = ResidentSessions()
    viewed = _Resident("viewed", age_s=900, viewing=True, cap=3)
    busy = _Resident("busy", age_s=800, idle=False, cap=3)
    older = _Resident("older", age_s=700, cap=3)
    newer = _Resident("newer", age_s=200, cap=3)
    for session in (viewed, busy, older, newer):
        residents.add(session)

    residents.enforce()
    await _settled(residents)

    assert (viewed.released, busy.released, older.released, newer.released) == (
        False,
        False,
        True,
        False,
    )


@pytest.mark.asyncio
async def test_a_session_used_within_the_minimum_idle_time_is_kept() -> None:
    residents = ResidentSessions()
    recent = _Resident("recent", age_s=_MIN_IDLE_S / 2, cap=1)
    other = _Resident("other", age_s=_MIN_IDLE_S / 4, cap=1)
    residents.add(recent)
    residents.add(other)

    residents.enforce()
    await asyncio.sleep(0.05)

    assert not recent.released
    assert not other.released
    residents.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("cap", [0, 2, 5])
async def test_no_session_is_released_at_or_under_the_cap_or_when_it_is_off(
    cap: int,
) -> None:
    residents = ResidentSessions()
    sessions = [_Resident(str(n), age_s=500 + n, cap=cap) for n in range(2)]
    for session in sessions:
        residents.add(session)

    residents.enforce()
    await _settled(residents)

    assert [s.released for s in sessions] == [False, False]


@pytest.mark.asyncio
async def test_a_released_session_neither_counts_toward_the_cap_nor_goes_twice() -> (
    None
):
    residents = ResidentSessions()
    oldest = _Resident("oldest", age_s=500, cap=2)
    middle = _Resident("middle", age_s=400, cap=2)
    newest = _Resident("newest", age_s=300, cap=2)
    for session in (oldest, middle, newest):
        residents.add(session)
    residents.enforce()
    await _settled(residents)
    assert oldest.released

    residents.enforce()
    await _settled(residents)

    assert oldest.releases == 1
    assert not middle.released
    assert not newest.released


@pytest.mark.asyncio
async def test_a_busy_session_is_released_once_it_settles() -> None:
    residents = ResidentSessions()
    busy = _Resident("busy", age_s=500, idle=False, cap=1)
    other = _Resident("other", age_s=100, idle=False, cap=1)
    residents.add(busy)
    residents.add(other)

    residents.enforce()
    await asyncio.sleep(0.05)
    assert not busy.released

    busy.idle = True
    await _settled(residents)

    assert busy.released
    assert not other.released


@pytest.mark.asyncio
async def test_a_session_that_leaves_ends_the_check() -> None:
    residents = ResidentSessions()
    busy = _Resident("busy", age_s=500, idle=False, cap=1)
    other = _Resident("other", age_s=100, idle=False, cap=1)
    residents.add(busy)
    residents.add(other)
    residents.enforce()
    await asyncio.sleep(0.05)

    residents.discard(busy)
    await _settled(residents)

    assert not busy.released
    assert not other.released


@pytest.mark.asyncio
async def test_a_cap_that_cannot_be_read_releases_nothing() -> None:
    residents = ResidentSessions()
    sessions = [_Resident(str(n), age_s=500 + n) for n in range(3)]
    for session in sessions:
        residents.add(session)

    async def failing() -> int:
        raise OSError("no config")

    sessions[-1].resident_cap = lambda: failing  # type: ignore[method-assign]
    residents.enforce()
    await _settled(residents)

    assert not any(s.released for s in sessions)


@pytest.mark.asyncio
async def test_a_check_in_progress_is_not_started_twice() -> None:
    residents = ResidentSessions()
    reads = 0

    async def read() -> int:
        nonlocal reads
        reads += 1
        await asyncio.sleep(0.02)
        return 5

    session = _Resident("session", age_s=500)
    session.resident_cap = lambda: read  # type: ignore[method-assign]
    residents.add(session)

    residents.enforce()
    residents.enforce()
    await _settled(residents)

    assert reads == 1


@pytest.mark.asyncio
async def test_the_cap_is_read_from_the_most_recently_used_resident_session() -> None:
    residents = ResidentSessions()
    oldest = _Resident("oldest", age_s=500, cap=5)
    middle = _Resident("middle", age_s=400, cap=5)
    newest = _Resident("newest", age_s=300, cap=1)
    for session in (oldest, middle, newest):
        residents.add(session)

    residents.enforce()
    await _settled(residents)

    assert [oldest.released, middle.released, newest.released] == [True, True, False]


@pytest.mark.asyncio
async def test_the_next_pass_reads_the_cap_through_a_session_still_resident() -> None:
    residents = ResidentSessions()
    older = _Resident("older", age_s=500, idle=False)
    middle = _Resident("middle", age_s=400, idle=False, cap=1)
    leaver = _Resident("leaver", age_s=100, idle=False)
    left = False

    async def leaver_cap() -> int:
        if left:
            raise OSError("channel closed")
        return 1

    leaver.resident_cap = lambda: leaver_cap  # type: ignore[method-assign]
    for session in (older, middle, leaver):
        residents.add(session)
    residents.enforce()
    await asyncio.sleep(0.05)
    assert not any(s.released for s in (older, middle, leaver))

    residents.discard(leaver)
    left = True
    older.idle = True
    await _settled(residents)

    assert [older.released, middle.released] == [True, False]


@pytest.mark.asyncio
async def test_sessions_that_leave_during_the_cap_read_stop_counting() -> None:
    residents = ResidentSessions()
    sessions = [_Resident(name, age_s=age_s) for name, age_s in _AGED]
    newest = sessions[-1]

    async def newest_cap() -> int:
        for leaver in sessions[-3:-1]:
            residents.discard(leaver)
        return 2

    newest.resident_cap = lambda: newest_cap  # type: ignore[method-assign]
    for session in sessions:
        residents.add(session)
    residents.enforce()
    await _settled(residents)

    assert [s.released for s in sessions] == [True, False, False, False, False]


@pytest.mark.asyncio
async def test_no_resident_session_able_to_read_the_cap_ends_the_check() -> None:
    residents = ResidentSessions()
    sessions = [_Resident(str(n), age_s=500 + n) for n in range(2)]
    for session in sessions:
        residents.add(session)

    residents.enforce()
    await _settled(residents)

    assert not any(s.released for s in sessions)


def _tracker(
    residents: ResidentSessions, *, idle: bool = True, released: list[str] | None = None
) -> IdleSessionRelease:
    async def is_idle() -> bool:
        return idle

    async def release(reason: str) -> None:
        if released is not None:
            released.append(reason)

    async def cap() -> int:
        return 0

    return IdleSessionRelease(
        idle=is_idle,
        release=release,
        received=lambda: None,
        residents=residents,
        resident_cap=cap,
    )


@pytest.mark.asyncio
async def test_a_session_is_resident_while_open_for_a_client_that_can_reopen_it() -> (
    None
):
    residents = ResidentSessions()
    capable = _tracker(residents)
    incapable = _tracker(residents)

    capable.opened(viewing=False, idle_enabled=True)
    incapable.opened(viewing=False, idle_enabled=False)
    assert residents._sessions == {capable}

    capable.stop()
    assert residents._sessions == set()


@pytest.mark.asyncio
async def test_a_session_released_for_the_cap_is_resident_again_once_used() -> None:
    residents = ResidentSessions()
    sent: list[str] = []
    tracker = _tracker(residents, released=sent)
    tracker.opened(viewing=False, idle_enabled=True)
    timer = tracker._timer
    assert timer is not None
    tracker.last_used -= _resident_sessions.RESIDENT_MIN_IDLE_S * 2

    assert await tracker.release_if_idle()
    assert sent == ["idle"]
    assert tracker.released
    await asyncio.sleep(0)
    assert timer.cancelled()
    assert tracker._timer is not None
    assert tracker._timer is not timer

    tracker.requested("turn/start")
    assert not tracker.released
    tracker.stop()


@pytest.mark.asyncio
async def test_a_viewed_or_busy_session_is_not_released_for_the_cap() -> None:
    residents = ResidentSessions()
    sent: list[str] = []
    viewed = _tracker(residents, released=sent)
    viewed.opened(viewing=True, idle_enabled=True)
    busy = _tracker(residents, idle=False, released=sent)
    busy.opened(viewing=False, idle_enabled=True)

    assert not await viewed.release_if_idle()
    assert not await busy.release_if_idle()
    assert sent == []
    assert not viewed.released
    assert not busy.released
    viewed.stop()
    busy.stop()


@pytest.mark.parametrize(
    "use",
    [
        pytest.param(lambda tracker: tracker.activity(), id="turn-completed"),
        pytest.param(lambda tracker: tracker.archived(True), id="archived"),
        pytest.param(lambda tracker: tracker.requested("turn/start"), id="request"),
    ],
)
@pytest.mark.asyncio
async def test_a_session_used_during_the_cap_check_is_kept_for_the_minimum_idle_time(
    use: Callable[[IdleSessionRelease], object],
) -> None:
    residents = ResidentSessions()
    sent: list[str] = []

    async def is_idle() -> bool:
        use(tracker)
        return True

    async def release(reason: str) -> None:
        sent.append(reason)

    tracker = IdleSessionRelease(
        idle=is_idle,
        release=release,
        received=lambda: None,
        residents=residents,
        resident_cap=_cap(0),
    )
    tracker.opened(viewing=False, idle_enabled=True)
    tracker.last_used -= _resident_sessions.RESIDENT_MIN_IDLE_S * 2

    assert not await tracker.release_if_idle()

    assert sent == []
    assert not tracker.released
    assert (
        asyncio.get_running_loop().time() - tracker.last_used
        < _resident_sessions.RESIDENT_MIN_IDLE_S
    )
    tracker.stop()


@pytest.mark.asyncio
async def test_a_session_opened_to_view_it_is_left_to_its_own_timer_once_unviewed() -> (
    None
):
    residents = ResidentSessions()
    sent: list[str] = []
    previewed = _tracker(residents, released=sent)
    previewed.opened(viewing=True, idle_enabled=True)
    previewed.viewing(False)
    previewed.last_used -= _resident_sessions.RESIDENT_MIN_IDLE_S * 2

    assert not await previewed.release_if_idle()
    assert sent == []
    assert not previewed.released
    previewed.stop()


@pytest.mark.asyncio
async def test_a_session_the_idle_timer_released_stops_counting_and_is_not_released_twice(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(_idle_release, "IDLE_SESSION_RELEASE_GRACE_S", 0.05)
    monkeypatch.setattr(_idle_release, "BUSY_RECHECK_S", 0.05)
    sent: list[str] = []
    released = asyncio.Event()

    async def is_idle() -> bool:
        return True

    async def release(reason: str) -> None:
        sent.append(reason)
        monkeypatch.setattr(_idle_release, "IDLE_SESSION_RELEASE_GRACE_S", 1000.0)
        released.set()

    tracker = IdleSessionRelease(
        idle=is_idle,
        release=release,
        received=lambda: None,
        residents=ResidentSessions(),
    )
    tracker.opened(viewing=False, idle_enabled=True)
    await asyncio.wait_for(released.wait(), 1)

    assert tracker.released
    assert not await tracker.release_if_idle()
    assert sent == ["idle"]
    tracker.requested("turn/start")
    assert not tracker.released
    tracker.stop()


@pytest.mark.asyncio
async def test_a_session_that_fails_to_release_does_not_stop_the_others() -> None:
    residents = ResidentSessions()
    failing = _Resident("failing", age_s=500, cap=2)
    other = _Resident("other", age_s=400, cap=2)
    keeper = _Resident("keeper", age_s=100, cap=2)

    async def explode() -> bool:
        raise RuntimeError("channel closing")

    failing.release_if_idle = explode  # type: ignore[method-assign]
    for session in (failing, other, keeper):
        residents.add(session)

    residents.enforce()
    await _settled(residents)

    assert other.released
    assert not keeper.released


@pytest.mark.asyncio
async def test_a_timer_release_during_the_cap_check_is_not_released_again(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    sent: list[str] = []
    timer_released = asyncio.Event()
    calls = 0

    async def is_idle() -> bool:
        nonlocal calls
        calls += 1
        if calls == 1:
            await timer_released.wait()
        return True

    async def release(reason: str) -> None:
        sent.append(reason)
        monkeypatch.setattr(_idle_release, "IDLE_SESSION_RELEASE_GRACE_S", 1000.0)
        timer_released.set()

    monkeypatch.setattr(_idle_release, "IDLE_SESSION_RELEASE_GRACE_S", 0.05)
    monkeypatch.setattr(_idle_release, "BUSY_RECHECK_S", 0.05)
    tracker = IdleSessionRelease(
        idle=is_idle,
        release=release,
        received=lambda: None,
        residents=ResidentSessions(),
    )
    tracker.opened(viewing=False, idle_enabled=True)

    assert not await tracker.release_if_idle()

    assert sent == ["idle"]
    tracker.stop()


@pytest.mark.asyncio
async def test_sessions_that_start_counting_during_a_release_are_released_too() -> None:
    residents = ResidentSessions()
    first = _Resident("first", age_s=500, cap=2)
    second = _Resident("second", age_s=400, cap=2)
    third = _Resident("third", age_s=300, cap=2)
    latecomers = [_Resident(f"late{n}", age_s=200 - n, cap=2) for n in range(2)]

    async def release_while_others_open() -> bool:
        for latecomer in latecomers:
            residents.add(latecomer)
        first.released = True
        return True

    first.release_if_idle = release_while_others_open  # type: ignore[method-assign]
    for session in (first, second, third):
        residents.add(session)

    residents.enforce()
    await _settled(residents)

    assert [s.released for s in (first, second, third, *latecomers)] == [
        True,
        True,
        True,
        False,
        False,
    ]
