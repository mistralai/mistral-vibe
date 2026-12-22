from __future__ import annotations

import asyncio
import builtins
from collections.abc import AsyncIterator, Callable
import io
import json
import os
import shutil
import threading
import time
from typing import Any

import pytest
import pytest_asyncio

from tests.app_server.storage_usage._tree import Tree, write
from tests.stubs.background_worker import FakeBackgroundWorker
from vibe.app_server._background_worker_process import Job
from vibe.app_server._model import ProtocolModel
from vibe.app_server._storage_usage import cleanup, files
from vibe.app_server._storage_usage.scan import SCAN_JOB, ScanRequest, scan
from vibe.app_server._storage_usage.service import StorageUsageService
from vibe.app_server._time import now_ms
from vibe.app_server.protocol import (
    STORAGE_LEFTOVERS_CLEAN_PROGRESS,
    StorageLeftoversCleanCancelParams,
    StorageLeftoversCleanParams,
    StorageLeftoversCleanProgressParams,
    StorageUsageRefreshParams,
    StorageUsageUpdatedParams,
)

_JOBS = "vibe.app_server._storage_usage.scan:storage_jobs"


class _Gate:
    """Holds every scan job until opened, and counts the scans."""

    def __init__(self) -> None:
        self.open = threading.Event()
        self.open.set()
        self.started = threading.Event()
        self.requests: list[ScanRequest] = []

    def job(self, args: dict[str, Any]) -> dict[str, Any]:
        request = ScanRequest.from_args(args)
        self.requests.append(request)
        self.started.set()
        assert self.open.wait(30)
        return scan(request)


class _Updates:
    def __init__(self) -> None:
        self.items: list[StorageUsageUpdatedParams] = []
        self._changed = asyncio.Event()

    async def __call__(self, method: str, params: ProtocolModel) -> None:
        assert method == "storage/usage/updated"
        assert isinstance(params, StorageUsageUpdatedParams)
        self.items.append(params)
        self._changed.set()

    async def wait_for(
        self, predicate: Callable[[StorageUsageUpdatedParams], bool]
    ) -> StorageUsageUpdatedParams:
        async with asyncio.timeout(30):
            while True:
                for item in self.items:
                    if predicate(item):
                        return item
                self._changed.clear()
                await self._changed.wait()


def _done(item: StorageUsageUpdatedParams) -> bool:
    return item.status != "refreshing"


class _Clock:
    """Real time, moved forward by ``skip``: the stale marker has a real file time."""

    def __init__(self) -> None:
        self.offset = 0

    def skip(self, milliseconds: int) -> None:
        self.offset += milliseconds

    def __call__(self) -> int:
        return now_ms() + self.offset


@pytest.fixture
def clock() -> _Clock:
    return _Clock()


def _service(
    tree: Tree, gate: _Gate, clock: _Clock, **overrides: Any
) -> StorageUsageService:
    worker = FakeBackgroundWorker(**{
        _JOBS: {
            SCAN_JOB: Job(gate.job),
            cleanup.FRESHNESS_CHUNK_JOB: Job(cleanup.freshness_chunk),
        }
    })
    kwargs: dict[str, Any] = {"lock_wait_s": 30.0, "removal_wait_s": 30.0, **overrides}
    return StorageUsageService(
        worker,
        home=lambda: tree.home,
        worktrees_root=lambda: tree.worktrees_root,
        default_session_root=lambda: tree.sessions_root,
        clock_ms=clock,
        **kwargs,
    )


@pytest_asyncio.fixture
async def services(
    tree: Tree, clock: _Clock
) -> AsyncIterator[Callable[..., StorageUsageService]]:
    built: list[StorageUsageService] = []

    def build(gate: _Gate | None = None, **overrides: Any) -> StorageUsageService:
        service = _service(tree, gate or _Gate(), clock, **overrides)
        built.append(service)
        return service

    yield build
    for service in built:
        await service.close()


async def _refreshed(
    service: StorageUsageService, updates: _Updates, **params: Any
) -> StorageUsageUpdatedParams:
    start = len(updates.items)
    response = await service.refresh(StorageUsageRefreshParams(**params))
    assert response.started, response
    return await updates.wait_for(
        lambda item: _done(item) and updates.items.index(item) >= start
    )


@pytest.mark.asyncio
async def test_no_numbers_before_the_first_scan(
    tree: Tree, services: Callable[..., StorageUsageService]
) -> None:
    """*Prepare*: A home with no cache.
    *Do*: Read.
    *Assert*: No snapshot, and the live disk figures.
    """
    # Prepare
    service = services()

    # Do
    response = await service.read()

    # Assert
    assert response.snapshot is None
    assert response.disk.total_bytes > 0
    assert response.disk.low_threshold_bytes > 0


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "content", ["{not json", json.dumps({"version": 99, "snapshot": {}})]
)
async def test_a_corrupt_or_unknown_version_cache_gives_no_numbers(
    tree: Tree, services: Callable[..., StorageUsageService], content: str
) -> None:
    """*Prepare*: A cache file that is not JSON, or of another version.
    *Do*: Read.
    *Assert*: No snapshot, as before the first scan.
    """
    # Prepare
    (tree.home / files.CACHE_FILENAME).write_text(content)
    service = services()

    # Do
    response = await service.read()

    # Assert
    assert response.snapshot is None


@pytest.mark.asyncio
async def test_a_refresh_scans_writes_the_cache_and_notifies(
    tree: Tree, services: Callable[..., StorageUsageService]
) -> None:
    """*Prepare*: One session, a listener.
    *Do*: Refresh.
    *Assert*: "refreshing" first, then the result with increasing event ids,
    and the cache file holds it.
    """
    # Prepare
    tree.session("s", size=5000)
    service = services()
    updates = _Updates()
    service.listen(updates)

    # Do
    result = await _refreshed(service, updates)

    # Assert
    assert updates.items[0].status == "refreshing"
    assert result.snapshot is not None
    assert [row.session_id for row in result.snapshot.sessions] == ["s"]
    assert [item.event_id for item in updates.items] == sorted({
        item.event_id for item in updates.items
    })
    assert files.read_cache(tree.home, 1) is not None


@pytest.mark.asyncio
async def test_a_fresh_snapshot_is_not_scanned_again_unless_stale(
    tree: Tree, services: Callable[..., StorageUsageService], clock: _Clock
) -> None:
    """*Prepare*: A scan just finished.
    *Do*: Refresh with a 10-minute max age, then touch the stale marker and
    refresh again.
    *Assert*: The first is "fresh"; once stale, a scan starts.
    """
    # Prepare
    tree.session("s")
    service = services()
    updates = _Updates()
    service.listen(updates)
    await _refreshed(service, updates)
    clock.skip(60_000)

    # Do
    fresh = await service.refresh(StorageUsageRefreshParams(max_age_ms=600_000))
    time.sleep(0.01)
    files.touch_stale_marker(tree.home)
    read = await service.read()
    stale = await service.refresh(StorageUsageRefreshParams(max_age_ms=600_000))

    # Assert
    assert not fresh.started and fresh.reason == "fresh"
    assert read.stale
    assert stale.started


@pytest.mark.asyncio
async def test_two_processes_share_one_scan_and_the_newest_cache(
    tree: Tree, services: Callable[..., StorageUsageService]
) -> None:
    """*Prepare*: Two services on one home, as two app-server processes are;
    A's scan held in its worker.
    *Do*: Refresh on A, then a plain refresh on B while A scans; let A finish.
    *Assert*: B answers "running_elsewhere" and forwards A's result; one scan
    ran; B reads the cache A wrote.
    """
    # Prepare
    tree.session("s", size=5000)
    gate = _Gate()
    gate.open.clear()
    first, second = services(gate), services(_Gate())
    first_updates, second_updates = _Updates(), _Updates()
    first.listen(first_updates)
    second.listen(second_updates)

    # Do
    started = await first.refresh(StorageUsageRefreshParams())
    await asyncio.to_thread(gate.started.wait, 30)
    elsewhere = await second.refresh(StorageUsageRefreshParams())
    refreshing = await second.read()
    gate.open.set()
    forwarded = await second_updates.wait_for(
        lambda item: _done(item) and item.snapshot is not None
    )

    # Assert
    assert started.started
    assert not elsewhere.started and elsewhere.reason == "running_elsewhere"
    assert refreshing.status == "refreshing"
    assert len(gate.requests) == 1
    assert forwarded.snapshot is not None
    assert [row.session_id for row in forwarded.snapshot.sessions] == ["s"]


@pytest.mark.asyncio
@pytest.mark.parametrize("ask", [{"full": True}, {"wait_for_session_ids": ["s"]}])
async def test_full_and_wait_refreshes_wait_for_the_other_scan_then_run_their_own(
    tree: Tree, services: Callable[..., StorageUsageService], ask: dict[str, Any]
) -> None:
    """*Prepare*: A's scan held; an archive touches the stale marker meanwhile.
    *Do*: Ask B for a ``full`` or ``waitForSessionIds`` refresh, let A finish.
    *Assert*: B starts, waits for the lock, then runs its own scan, started
    after the archive, so its result is not stale.
    """
    # Prepare
    tree.session("s", size=5000)
    held = _Gate()
    held.open.clear()
    first = services(held)
    second_gate = _Gate()
    second = services(second_gate)
    second_updates = _Updates()
    second.listen(second_updates)
    await first.refresh(StorageUsageRefreshParams())
    await asyncio.to_thread(held.started.wait, 30)
    files.touch_stale_marker(tree.home)
    marker = files.stale_marker_ms(tree.home)

    # Do
    response = await second.refresh(StorageUsageRefreshParams(**ask))
    await asyncio.sleep(0.3)
    waited = not second_gate.requests
    held.open.set()
    result = await second_updates.wait_for(
        lambda item: _done(item) and item.snapshot is not None and not item.stale
    )

    # Assert
    assert response.started
    assert waited
    assert len(second_gate.requests) == 1
    assert second_gate.requests[0].full is bool(ask.get("full"))
    assert second_gate.requests[0].allow_daily_full is not bool(
        ask.get("wait_for_session_ids")
    )
    assert result.snapshot is not None
    assert result.snapshot.scan_started_at >= 0
    assert files.stale_marker_ms(tree.home) == marker


@pytest.mark.asyncio
async def test_a_waiting_refresh_fails_past_the_lock_wait(
    tree: Tree, services: Callable[..., StorageUsageService]
) -> None:
    """*Prepare*: A scan holding the lock longer than B may wait.
    *Do*: Ask B for a full refresh.
    *Assert*: B reports "failed".
    """
    # Prepare
    held = _Gate()
    held.open.clear()
    first = services(held)
    second = services(_Gate(), lock_wait_s=0.3)
    updates = _Updates()
    second.listen(updates)
    await first.refresh(StorageUsageRefreshParams())
    await asyncio.to_thread(held.started.wait, 30)

    # Do
    await second.refresh(StorageUsageRefreshParams(full=True))
    failed = await updates.wait_for(lambda item: item.status == "failed")
    held.open.set()

    # Assert
    assert failed.status == "failed"


@pytest.mark.asyncio
async def test_a_newer_cache_from_another_process_is_reloaded(
    tree: Tree, services: Callable[..., StorageUsageService]
) -> None:
    """*Prepare*: B read A's first result; then A scans again with a new session.
    *Do*: B reads.
    *Assert*: B sees the new session without scanning.
    """
    # Prepare
    tree.session("first")
    first_gate = _Gate()
    first, second = services(first_gate), services(_Gate())
    updates = _Updates()
    first.listen(updates)
    await _refreshed(first, updates)
    before = await second.read()
    tree.session("second")
    time.sleep(0.01)
    await _refreshed(first, updates)

    # Do
    after = await second.read()

    # Assert
    assert before.snapshot is not None and after.snapshot is not None
    assert {row.session_id for row in before.snapshot.sessions} == {"first"}
    assert {row.session_id for row in after.snapshot.sessions} == {"first", "second"}


@pytest.mark.asyncio
async def test_a_refresh_waits_for_the_archived_sessions_worktree_to_go(
    tree: Tree, services: Callable[..., StorageUsageService]
) -> None:
    """*Prepare*: An archived session whose worktree another thread removes
    after a moment, as the reaper of another process does.
    *Do*: Refresh with ``waitForSessionIds``.
    *Assert*: The scan ran after the folder was gone, ``complete`` is true.
    """
    # Prepare
    tree.session("s", archived=True)
    folder = tree.worktree("w", sessions=["s"], size=100_000)
    service = services()
    updates = _Updates()
    service.listen(updates)
    remover = threading.Timer(0.5, shutil.rmtree, args=(folder,))
    remover.start()

    # Do
    result = await _refreshed(service, updates, wait_for_session_ids=["s"])

    # Assert
    remover.join()
    assert result.complete
    assert result.snapshot is not None
    assert result.snapshot.worktrees == []


@pytest.mark.asyncio
async def test_past_the_removal_wait_the_scan_runs_anyway_incomplete(
    tree: Tree, services: Callable[..., StorageUsageService]
) -> None:
    """*Prepare*: An archived session whose worktree stays.
    *Do*: Refresh with ``waitForSessionIds`` and a short removal wait.
    *Assert*: The scan runs, still counting the folder, with ``complete`` false.
    """
    # Prepare
    tree.session("s", archived=True)
    tree.worktree("w", sessions=["s"])
    service = services(removal_wait_s=0.3)
    updates = _Updates()
    service.listen(updates)

    # Do
    result = await _refreshed(service, updates, wait_for_session_ids=["s"])

    # Assert
    assert not result.complete
    assert result.snapshot is not None and len(result.snapshot.worktrees) == 1


@pytest.mark.asyncio
async def test_a_removal_after_the_scan_started_reads_stale(
    tree: Tree, services: Callable[..., StorageUsageService]
) -> None:
    """*Prepare*: A scan that counted a worktree.
    *Do*: The worktree's removal finishes and touches the marker.
    *Assert*: The next read is stale.
    """
    # Prepare
    tree.session("s")
    tree.worktree("w", sessions=["s"])
    service = services()
    updates = _Updates()
    service.listen(updates)
    await _refreshed(service, updates)
    time.sleep(0.01)

    # Do
    files.touch_stale_marker(tree.home)
    response = await service.read()

    # Assert
    assert response.stale


@pytest.mark.asyncio
async def test_read_answers_in_under_50_ms_with_300_sessions(
    tree: Tree, services: Callable[..., StorageUsageService]
) -> None:
    """*Prepare*: 300 sessions, 30 worktrees and their lease files, scanned.
    *Do*: Read ten times, warm.
    *Assert*: A read takes under 50 ms.
    """
    # Prepare
    for index in range(300):
        tree.session(f"s{index:03d}", size=100, idle_days=index % 60)
        write(tree.sessions_root / "active" / f"s{index:03d}.lock", 1)
    for index in range(30):
        tree.worktree(f"w{index}", sessions=[f"s{index:03d}"], size=100)
    service = services()
    updates = _Updates()
    service.listen(updates)
    await _refreshed(service, updates)
    await service.read()

    # Do
    timings: list[float] = []
    responses = []
    for _ in range(10):
        started = time.perf_counter()
        responses.append(await service.read())
        timings.append(time.perf_counter() - started)
    response = responses[-1]

    # Assert
    assert response.snapshot is not None and len(response.snapshot.sessions) == 300
    # The fastest warm read: what a read costs, not how long a host running
    # the whole suite in parallel kept it waiting. Measured alone, the median
    # read takes about 15 ms on an M-series laptop.
    fastest = min(timings)
    assert fastest < 0.05, f"{fastest * 1000:.1f} ms"


@pytest.mark.asyncio
async def test_a_refresh_during_a_scan_that_becomes_stale_queues_one_more(
    tree: Tree, services: Callable[..., StorageUsageService]
) -> None:
    """*Prepare*: A scan held in the worker.
    *Do*: An archive touches the marker, two plain refreshes arrive, the scan ends.
    *Assert*: Exactly one more scan runs.
    """
    # Prepare
    tree.session("s")
    gate = _Gate()
    gate.open.clear()
    service = services(gate)
    updates = _Updates()
    service.listen(updates)
    await service.refresh(StorageUsageRefreshParams())
    await asyncio.to_thread(gate.started.wait, 30)

    # Do
    time.sleep(0.01)
    files.touch_stale_marker(tree.home)
    busy = [await service.refresh(StorageUsageRefreshParams()) for _ in range(2)]
    gate.open.set()
    await updates.wait_for(lambda item: _done(item) and not item.stale)

    # Assert
    assert all(item.reason == "already_running" for item in busy)
    assert len(gate.requests) == 2


@pytest.mark.asyncio
async def test_a_home_behind_a_symlink_counts_each_history_once(
    tree: Tree, clock: _Clock, tmp_path_factory: pytest.TempPathFactory
) -> None:
    """*Prepare*: One session, and a service that reaches the home through a symlink.
    *Do*: Refresh.
    *Assert*: The history is in Active sessions only, not again in Other.
    """
    # Prepare
    tree.session("s", size=500_000)
    link = tmp_path_factory.mktemp("link") / "home"
    link.symlink_to(tree.home)
    gate = _Gate()
    worker = FakeBackgroundWorker(**{
        _JOBS: {
            SCAN_JOB: Job(gate.job),
            cleanup.FRESHNESS_CHUNK_JOB: Job(cleanup.freshness_chunk),
        }
    })
    service = StorageUsageService(
        worker,
        home=lambda: link,
        worktrees_root=lambda: link / "worktrees",
        default_session_root=lambda: link / "logs" / "session",
        clock_ms=clock,
    )
    updates = _Updates()
    service.listen(updates)
    try:
        # Do
        result = await _refreshed(service, updates)
    finally:
        await service.close()

    # Assert
    assert result.snapshot is not None
    totals = result.snapshot.totals
    assert totals.active_sessions_bytes >= 500_000
    assert totals.other_vibe_data_bytes < 500_000


@pytest.mark.asyncio
async def test_reading_never_makes_a_starting_scan_think_another_runs(
    tree: Tree, services: Callable[..., StorageUsageService]
) -> None:
    """*Prepare*: A service with no scan running anywhere.
    *Do*: Read many times while refreshing from another service.
    *Assert*: The refresh starts and runs its own scan.
    """
    # Prepare
    tree.session("s")
    reader = services()
    gate = _Gate()
    refresher = services(gate)
    updates = _Updates()
    refresher.listen(updates)

    # Do
    reads = asyncio.gather(*(reader.read() for _ in range(20)))
    response = await refresher.refresh(StorageUsageRefreshParams())
    await reads
    await updates.wait_for(lambda item: _done(item) and item.snapshot is not None)

    # Assert
    assert response.started
    assert len(gate.requests) == 1
    assert not (tree.home / files.SCANNING_FILENAME).exists()


@pytest.mark.asyncio
async def test_a_scan_that_raises_reports_failed(
    tree: Tree, services: Callable[..., StorageUsageService]
) -> None:
    """*Prepare*: A scan job that raises something unexpected.
    *Do*: Refresh.
    *Assert*: "failed" follows "refreshing", and the next read says failed.
    """
    # Prepare
    gate = _Gate()

    def broken(_args: dict[str, Any]) -> dict[str, Any]:
        return {"version": 1, "snapshot": None}

    gate.job = broken  # type: ignore[method-assign]
    service = services(gate)
    updates = _Updates()
    service.listen(updates)

    # Do
    await service.refresh(StorageUsageRefreshParams())
    failed = await updates.wait_for(lambda item: item.status == "failed")
    read = await service.read()

    # Assert
    assert failed.status == "failed"
    assert read.status == "failed"


@pytest.mark.asyncio
async def test_a_marker_left_by_a_crashed_scanner_does_not_block_refreshes(
    tree: Tree, services: Callable[..., StorageUsageService]
) -> None:
    """*Prepare*: A scanning marker naming a live process (this one, as a pid
    reused after the scanner crashed) with nobody holding the lock.
    *Do*: Read, then refresh.
    *Assert*: The refresh starts its own scan and the result is not "refreshing".
    """
    # Prepare
    tree.session("s")
    (tree.home / files.SCANNING_FILENAME).write_text(f"{os.getpid()} crashed-owner")
    gate = _Gate()
    service = services(gate)
    updates = _Updates()
    service.listen(updates)

    # Do
    response = await service.refresh(StorageUsageRefreshParams())
    result = await updates.wait_for(
        lambda item: _done(item) and item.snapshot is not None
    )

    # Assert
    assert response.started
    assert len(gate.requests) == 1
    assert result.status == "up_to_date"
    assert not files.scanning_elsewhere(tree.home, "someone-else")


def test_scanning_elsewhere_ignores_dead_and_own_scanners(tree: Tree) -> None:
    """*Prepare*: Markers for a dead pid, this service, and a live other owner.
    *Do*: Ask whether a scan runs elsewhere.
    *Assert*: Only the live other owner counts.
    """
    marker = tree.home / files.SCANNING_FILENAME
    results = []
    for content in ("999999999 other", f"{os.getpid()} me", f"{os.getpid()} other"):
        marker.write_text(content)
        results.append(files.scanning_elsewhere(tree.home, "me"))

    assert results == [False, False, True]


@pytest.mark.asyncio
async def test_a_cache_from_a_newer_version_keeps_the_rows_it_can_read(
    tree: Tree, services: Callable[..., StorageUsageService]
) -> None:
    """*Prepare*: A scanned cache, then rows and values only a newer Vibe knows.
    *Do*: Read it from this version.
    *Assert*: The snapshot is kept, minus the unknown rows; the unknown size
    kind reads as allocated.
    """
    # Prepare
    tree.session("s", size=5000)
    service = services()
    updates = _Updates()
    service.listen(updates)
    await _refreshed(service, updates)
    path = tree.home / files.CACHE_FILENAME
    document = json.loads(path.read_text())
    document["snapshot"]["other"].append({"kind": "new_kind", "path": "/x", "bytes": 1})
    document["snapshot"]["sizeKind"] = "compressed"
    document["snapshot"]["newField"] = {"nested": True}
    document["snapshot"]["sessions"][0]["newRowField"] = 1
    document["snapshot"]["totals"]["newTotal"] = 1
    time.sleep(0.01)
    path.write_text(json.dumps(document))

    # Do
    response = await service.read()

    # Assert
    assert response.snapshot is not None
    assert [row.session_id for row in response.snapshot.sessions] == ["s"]
    assert all(row.kind != "new_kind" for row in response.snapshot.other)
    assert response.snapshot.size_kind == "allocated"


@pytest.mark.asyncio
async def test_refreshes_arriving_together_start_one_scan(
    tree: Tree, services: Callable[..., StorageUsageService]
) -> None:
    """*Prepare*: One service, its scan held in the worker.
    *Do*: Two connections refresh at the same moment.
    *Assert*: One starts, the other is told a scan is already running.
    """
    # Prepare
    tree.session("s")
    gate = _Gate()
    gate.open.clear()
    service = services(gate)

    # Do
    responses = await asyncio.gather(
        service.refresh(StorageUsageRefreshParams()),
        service.refresh(StorageUsageRefreshParams()),
    )
    await asyncio.to_thread(gate.started.wait, 30)
    gate.open.set()

    # Assert
    assert sorted(item.started for item in responses) == [False, True]
    assert [item.reason for item in responses if not item.started] == [
        "already_running"
    ]


@pytest.mark.asyncio
async def test_a_newer_good_cache_clears_a_failed_status(
    tree: Tree, services: Callable[..., StorageUsageService]
) -> None:
    """*Prepare*: A's scan failed; then B scans successfully.
    *Do*: A reads.
    *Assert*: A reports B's result, not "failed".
    """
    # Prepare
    tree.session("s")
    broken = _Gate()

    def fail(_args: dict[str, Any]) -> dict[str, Any]:
        raise OSError("disk went away")

    broken.job = fail  # type: ignore[method-assign]
    first, second = services(broken), services(_Gate())
    first_updates, second_updates = _Updates(), _Updates()
    first.listen(first_updates)
    second.listen(second_updates)
    await first.refresh(StorageUsageRefreshParams())
    await first_updates.wait_for(lambda item: item.status == "failed")
    await _refreshed(second, second_updates)

    # Do
    read = await first.read()

    # Assert
    assert read.status == "up_to_date"
    assert read.snapshot is not None


@pytest.mark.asyncio
async def test_a_started_scan_names_the_events_that_belong_to_it(
    tree: Tree, services: Callable[..., StorageUsageService]
) -> None:
    """*Prepare*: One session, a listener.
    *Do*: Refresh twice in a row.
    *Assert*: Each refresh returns a new scan id, and the scan's "refreshing"
    and result events carry exactly that id.
    """
    # Prepare
    tree.session("s")
    service = services()
    updates = _Updates()
    service.listen(updates)

    # Do
    first = await service.refresh(StorageUsageRefreshParams())
    await updates.wait_for(lambda item: _done(item) and item.scan_id == first.scan_id)
    second = await service.refresh(StorageUsageRefreshParams(full=True))
    await updates.wait_for(lambda item: _done(item) and item.scan_id == second.scan_id)

    # Assert
    assert first.started and second.started
    assert first.scan_id is not None and second.scan_id is not None
    assert second.scan_id > first.scan_id
    by_scan = {
        scan_id: [item.status for item in updates.items if item.scan_id == scan_id]
        for scan_id in (first.scan_id, second.scan_id)
    }
    assert by_scan == {
        first.scan_id: ["refreshing", "up_to_date"],
        second.scan_id: ["refreshing", "up_to_date"],
    }


@pytest.mark.asyncio
async def test_a_failure_carries_the_id_of_the_scan_that_failed(
    tree: Tree, services: Callable[..., StorageUsageService]
) -> None:
    """*Prepare*: A first scan that fails late, while a second waits behind it.
    *Do*: Start the first, ask for a full refresh meanwhile, let the first fail.
    *Assert*: The failure carries the first scan's id, and the full refresh's
    own id gets its own result, so a client waiting for it never takes the
    old failure for its answer.
    """
    # Prepare
    tree.session("s")
    gate = _Gate()
    gate.open.clear()
    calls: list[int] = []

    def fail_first(args: dict[str, Any]) -> dict[str, Any]:
        calls.append(1)
        if len(calls) == 1:
            assert gate.open.wait(30)
            raise OSError("disk went away")
        return scan(ScanRequest.from_args(args))

    gate.job = fail_first  # type: ignore[method-assign]
    service = services(gate)
    updates = _Updates()
    service.listen(updates)
    first = await service.refresh(StorageUsageRefreshParams())

    # Do
    measuring = await service.refresh(StorageUsageRefreshParams(full=True))
    gate.open.set()
    answer = await updates.wait_for(
        lambda item: _done(item) and item.scan_id == measuring.scan_id
    )

    # Assert
    assert first.started and first.scan_id is not None
    assert not measuring.started and measuring.reason == "already_running"
    assert measuring.scan_id is not None and measuring.scan_id != first.scan_id
    failures = [item for item in updates.items if item.status == "failed"]
    assert [item.scan_id for item in failures] == [first.scan_id]
    assert answer.status == "up_to_date"


@pytest.mark.asyncio
async def test_a_plain_refresh_during_a_scan_gets_that_scans_id(
    tree: Tree, services: Callable[..., StorageUsageService]
) -> None:
    """*Prepare*: A scan held in the worker.
    *Do*: A plain refresh arrives.
    *Assert*: It is answered by the scan under way: same id.
    """
    # Prepare
    tree.session("s")
    gate = _Gate()
    gate.open.clear()
    service = services(gate)
    updates = _Updates()
    service.listen(updates)
    running = await service.refresh(StorageUsageRefreshParams())
    await asyncio.to_thread(gate.started.wait, 30)

    # Do
    joined = await service.refresh(StorageUsageRefreshParams())
    gate.open.set()
    await updates.wait_for(lambda item: _done(item) and item.scan_id == running.scan_id)

    # Assert
    assert joined.reason == "already_running"
    assert joined.scan_id == running.scan_id


@pytest.mark.asyncio
async def test_a_scan_followed_in_another_process_is_named_by_the_follower(
    tree: Tree, services: Callable[..., StorageUsageService]
) -> None:
    """*Prepare*: Another process's scan held in its worker.
    *Do*: A plain refresh here.
    *Assert*: "running_elsewhere" with an id, and the forwarded result carries it.
    """
    # Prepare
    tree.session("s")
    held = _Gate()
    held.open.clear()
    other, here = services(held), services(_Gate())
    updates = _Updates()
    here.listen(updates)
    await other.refresh(StorageUsageRefreshParams())
    await asyncio.to_thread(held.started.wait, 30)

    # Do
    response = await here.refresh(StorageUsageRefreshParams())
    held.open.set()
    forwarded = await updates.wait_for(
        lambda item: _done(item) and item.scan_id == response.scan_id
    )

    # Assert
    assert response.reason == "running_elsewhere"
    assert response.scan_id is not None
    assert forwarded.snapshot is not None


@pytest.mark.asyncio
async def test_a_fresh_answer_names_no_scan(
    tree: Tree, services: Callable[..., StorageUsageService]
) -> None:
    """*Prepare*: A scan just finished.
    *Do*: Refresh with a 10-minute max age.
    *Assert*: "fresh", and no scan id: no event will answer it.
    """
    # Prepare
    tree.session("s")
    service = services()
    updates = _Updates()
    service.listen(updates)
    await _refreshed(service, updates)

    # Do
    response = await service.refresh(StorageUsageRefreshParams(max_age_ms=600_000))

    # Assert
    assert response.reason == "fresh"
    assert response.scan_id is None
    assert "scanId" not in response.model_dump(by_alias=True)


@pytest.mark.asyncio
@pytest.mark.parametrize("ask", [{"wait_for_session_ids": ["s"]}, {"full": True}])
async def test_a_refresh_after_an_archive_names_a_scan_started_after_it(
    tree: Tree,
    services: Callable[..., StorageUsageService],
    clock: _Clock,
    ask: dict[str, Any],
) -> None:
    """*Prepare*: A scan under way that started before an archive.
    *Do*: The archive's ``waitForSessionIds`` (or ``full``) refresh arrives.
    *Assert*: It names another scan, which starts after the call: its
    snapshot's scan start is later than the call.
    """
    # Prepare
    tree.session("s")
    gate = _Gate()
    gate.open.clear()
    service = services(gate)
    updates = _Updates()
    service.listen(updates)
    before = await service.refresh(StorageUsageRefreshParams())
    await asyncio.to_thread(gate.started.wait, 30)
    called_at = clock()

    # Do
    after = await service.refresh(StorageUsageRefreshParams(**ask))
    gate.open.set()
    answer = await updates.wait_for(
        lambda item: _done(item) and item.scan_id == after.scan_id
    )

    # Assert
    assert after.reason == "already_running"
    assert after.scan_id not in {None, before.scan_id}
    assert answer.snapshot is not None
    assert answer.snapshot.scan_started_at >= called_at


@pytest.mark.asyncio
async def test_a_followed_result_ends_its_scan_id_while_a_local_scan_runs(
    tree: Tree, services: Callable[..., StorageUsageService]
) -> None:
    """*Prepare*: Another process scans; this one follows it and starts a
    full scan of its own, held in its worker once the other lock is free.
    *Do*: The other scan ends while this process's own scan still runs.
    *Assert*: The followed id gets a settled result, not "refreshing"; the
    own scan's id gets its own result later.
    """
    # Prepare
    tree.session("s")
    held = _Gate()
    held.open.clear()
    own_gate = _Gate()
    own_gate.open.clear()
    other, here = services(held), services(own_gate)
    updates = _Updates()
    here.listen(updates)
    await other.refresh(StorageUsageRefreshParams())
    await asyncio.to_thread(held.started.wait, 30)
    followed = await here.refresh(StorageUsageRefreshParams())
    own = await here.refresh(StorageUsageRefreshParams(full=True))

    # Do
    held.open.set()
    answer = await updates.wait_for(
        lambda item: _done(item) and item.scan_id == followed.scan_id
    )
    still_scanning = not own_gate.open.is_set()
    own_gate.open.set()
    own_answer = await updates.wait_for(
        lambda item: _done(item) and item.scan_id == own.scan_id
    )

    # Assert
    assert followed.reason == "running_elsewhere"
    assert own.started and own.scan_id != followed.scan_id
    assert still_scanning
    assert answer.status == "up_to_date"
    assert own_answer.status == "up_to_date"


@pytest.mark.asyncio
async def test_a_scan_id_handed_to_the_follower_while_it_publishes_still_settles(
    tree: Tree, services: Callable[..., StorageUsageService]
) -> None:
    """*Prepare*: Another process scans; this one follows it.
    *Do*: While the follower publishes its settled result, another scan of
    this process finds the lock held and hands the follower its id.
    *Assert*: That id gets a settled result too.
    """
    # Prepare
    tree.session("s")
    held = _Gate()
    held.open.clear()
    other, here = services(held), services(_Gate())
    updates = _Updates()
    here.listen(updates)
    await other.refresh(StorageUsageRefreshParams())
    await asyncio.to_thread(held.started.wait, 30)
    followed = await here.refresh(StorageUsageRefreshParams())
    assert followed.scan_id is not None
    late: list[int] = []

    async def hand_over_while_publishing(method: str, params: ProtocolModel) -> None:
        assert isinstance(params, StorageUsageUpdatedParams)
        if params.scan_id == followed.scan_id and _done(params) and not late:
            # As a scan of ours that found the lock held, mid-publish.
            late.append(here._follow_elsewhere(None, here._new_scan_id()))
            await asyncio.sleep(0)

    here.listen(hand_over_while_publishing)

    # Do
    held.open.set()
    await updates.wait_for(
        lambda item: _done(item) and item.scan_id == followed.scan_id
    )

    # Assert
    answer = await updates.wait_for(
        lambda item: bool(late) and _done(item) and item.scan_id == late[0]
    )
    assert answer.status == "up_to_date"


@pytest.mark.asyncio
async def test_a_follow_up_scan_that_finds_nothing_stale_still_answers_its_id(
    tree: Tree, services: Callable[..., StorageUsageService]
) -> None:
    """*Prepare*: A scan held in the worker; a plain refresh joins it.
    *Do*: Let the scan end, nothing stale meanwhile.
    *Assert*: The follow-up the joined refresh left settles under a new id
    without a second walk, and the service is idle only after it.
    """
    # Prepare
    tree.session("s")
    gate = _Gate()
    gate.open.clear()
    service = services(gate)
    updates = _Updates()
    service.listen(updates)
    started = await service.refresh(StorageUsageRefreshParams())
    await asyncio.to_thread(gate.started.wait, 30)
    await service.refresh(StorageUsageRefreshParams())

    # Do
    gate.open.set()
    answer = await updates.wait_for(
        lambda item: (
            _done(item)
            and item.scan_id is not None
            and started.scan_id is not None
            and item.scan_id > started.scan_id
        )
    )
    await asyncio.wait_for(_idle(service), 30)

    # Assert
    assert answer.status == "up_to_date"
    assert len(gate.requests) == 1


async def _idle(service: StorageUsageService) -> None:
    while service._running():
        await asyncio.sleep(0.01)


@pytest.mark.asyncio
async def test_a_refresh_between_a_scan_and_its_follow_up_joins_the_follow_up(
    tree: Tree, services: Callable[..., StorageUsageService]
) -> None:
    """*Prepare*: A scan held in the worker; a waiting refresh queues a
    follow-up behind it.
    *Do*: Let the scan end, then refresh as the follow-up starts.
    *Assert*: The refresh is told a scan is already running (the follow-up),
    and no third scan starts.
    """
    # Prepare
    tree.session("s")
    gate = _Gate()
    gate.open.clear()
    service = services(gate)
    updates = _Updates()
    service.listen(updates)
    first = await service.refresh(StorageUsageRefreshParams())
    await asyncio.to_thread(gate.started.wait, 30)
    queued = await service.refresh(StorageUsageRefreshParams(full=True))
    gate.started.clear()

    # Do
    gate.open.set()
    await updates.wait_for(lambda item: _done(item) and item.scan_id == first.scan_id)
    later = await service.refresh(StorageUsageRefreshParams())
    await updates.wait_for(lambda item: _done(item) and item.scan_id == queued.scan_id)
    await asyncio.wait_for(_idle(service), 30)

    # Assert
    assert queued.reason == "already_running"
    assert later.reason == "already_running"
    assert later.scan_id == queued.scan_id
    assert len(gate.requests) == 2


@pytest.mark.asyncio
async def test_a_scan_past_its_time_limit_and_margin_fails_and_frees_the_lock(
    tree: Tree, services: Callable[..., StorageUsageService]
) -> None:
    """*Prepare*: A scan job that never answers, as a walk stuck in one folder.
    *Do*: Refresh with a short time limit and margin.
    *Assert*: The scan's id ends "failed" and the scan lock is free again,
    while the job still runs.
    """
    # Prepare
    tree.session("s")
    gate = _Gate()
    gate.open.clear()
    service = services(gate, time_limit_s=0.2, scan_margin_s=0.2)
    updates = _Updates()
    service.listen(updates)

    # Do
    response = await service.refresh(StorageUsageRefreshParams())
    failed = await updates.wait_for(
        lambda item: _done(item) and item.scan_id == response.scan_id
    )
    lock = files.ScanLock(tree.home, "test")
    free = await asyncio.to_thread(lock.acquire, time.monotonic() + 5)
    lock.release()
    still_running = not gate.open.is_set()
    gate.open.set()

    # Assert
    assert failed.status == "failed"
    assert free
    assert still_running
    assert gate.requests[0].submitted_at is not None


@pytest.mark.asyncio
async def test_a_followed_scan_that_writes_no_cache_is_reported_failed(
    tree: Tree, services: Callable[..., StorageUsageService]
) -> None:
    """*Prepare*: A cache from an earlier scan; another process's next scan
    held in its worker, then failing.
    *Do*: A plain refresh here follows it; the other scan fails.
    *Assert*: The followed id ends "failed", not the old snapshot as
    "up_to_date".
    """
    # Prepare
    tree.session("s")
    gate = _Gate()
    real_job = gate.job

    def first_succeeds(args: dict[str, Any]) -> dict[str, Any]:
        document = real_job(args)
        if len(gate.requests) > 1:
            raise RuntimeError("scan failed")
        return document

    gate.job = first_succeeds  # type: ignore[method-assign]
    other = services(gate)
    other_updates = _Updates()
    other.listen(other_updates)
    await _refreshed(other, other_updates)
    gate.open.clear()
    gate.started.clear()
    here = services(_Gate())
    updates = _Updates()
    here.listen(updates)
    await other.refresh(StorageUsageRefreshParams())
    await asyncio.to_thread(gate.started.wait, 30)

    # Do
    response = await here.refresh(StorageUsageRefreshParams())
    gate.open.set()
    answer = await updates.wait_for(
        lambda item: _done(item) and item.scan_id == response.scan_id
    )

    # Assert
    assert response.reason == "running_elsewhere"
    assert answer.status == "failed"
    assert answer.snapshot is not None


@pytest.mark.asyncio
async def test_a_read_sizes_each_delete_and_flags_unmeasured_worktrees(
    tree: Tree, services: Callable[..., StorageUsageService]
) -> None:
    """*Prepare*: A scanned cache with a session alone in a measured worktree
    and one alone in a worktree the cache says is not measured yet, written
    by a server before ``deleteBytes``.
    *Do*: Read.
    *Assert*: Each row's ``deleteBytes`` is set from the snapshot, and only
    the unmeasured one is flagged as a lower bound, as is the delete
    suggestion that frees it.
    """
    # Prepare
    tree.session("measured", size=1_000, idle_days=40, archived=True)
    tree.session("unmeasured", size=1_000, idle_days=40, archived=True)
    tree.worktree("m", sessions=["measured"])
    tree.worktree("u", sessions=["unmeasured"])
    service = services()
    updates = _Updates()
    service.listen(updates)
    await _refreshed(service, updates)
    path = tree.home / files.CACHE_FILENAME
    document = json.loads(path.read_text())
    for row in document["snapshot"]["worktrees"]:
        if row["id"].endswith("/u"):
            row["bytes"] = None
    for row in document["snapshot"]["sessions"]:
        row.pop("deleteBytes", None)
    time.sleep(0.01)
    path.write_text(json.dumps(document))

    # Do
    response = await service.read()

    # Assert
    assert response.snapshot is not None
    rows = {row.session_id: row for row in response.snapshot.sessions}
    worktrees = {row.id.split("/")[1]: row for row in response.snapshot.worktrees}
    assert worktrees["m"].bytes is not None
    assert rows["measured"].delete_bytes == (
        rows["measured"].history_bytes + worktrees["m"].bytes
    )
    assert rows["measured"].delete_bytes_at_least is False
    assert rows["unmeasured"].delete_bytes == rows["unmeasured"].history_bytes
    assert rows["unmeasured"].delete_bytes_at_least is True
    assert response.snapshot.delete_suggestion.reclaimable_at_least is True


async def _noop_notify(_method: str, _params: Any) -> None:
    return None


@pytest.mark.asyncio
async def test_a_cleanup_failing_as_a_whole_still_answers_and_refreshes(
    tree: Tree,
    services: Callable[..., StorageUsageService],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """*Prepare*: The leftover cleanup failing as a whole (the prune lock
    unreadable, say).
    *Do*: Clean a worktree and a folder.
    *Assert*: An answer comes, both items kept with ``error``, and a refresh
    starts.
    """
    # Prepare
    tree.session("s")
    service = services()
    refreshes: list[StorageUsageRefreshParams] = []
    real_refresh = service.refresh

    async def refresh(params: StorageUsageRefreshParams) -> Any:
        refreshes.append(params)
        return await real_refresh(params)

    def broken(*_args: object) -> None:
        raise OSError("the prune lock is unreadable")

    monkeypatch.setattr(service, "refresh", refresh)
    monkeypatch.setattr(cleanup, "clean", broken)

    # Do
    response = await service.clean_leftovers(
        StorageLeftoversCleanParams(
            operation_id="op-fail", worktree_ids=["b/w"], folder_ids=["b/f"]
        ),
        owner=object(),
        notify=_noop_notify,
    )

    # Assert
    assert [(item.id, item.reason) for item in response.kept] == [
        ("b/w", "error"),
        ("b/f", "error"),
    ]
    assert refreshes


@pytest.mark.asyncio
async def test_a_cleanup_failing_after_a_removal_never_reports_it_kept(
    tree: Tree,
    services: Callable[..., StorageUsageService],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """*Prepare*: Two unknown folders; emptying the trash, after both moved
    there, fails with an unexpected error.
    *Do*: Clean both and a worktree that does not exist.
    *Assert*: The two moved folders are answered as removed, the missing
    worktree keeps the reason decided before the failure; nothing removed is
    reported kept.
    """
    # Prepare
    monkeypatch.setattr(cleanup, "RESERVATION_GRACE_S", 0)
    for name in ("a", "b"):
        write(tree.worktrees_root / "repo-0123456789ab" / name / "lib", 10)
    service = services()

    def broken() -> None:
        raise RuntimeError("the trash is unreadable")

    monkeypatch.setattr(cleanup.ManagedWorktree, "empty_trash", broken)
    ids = ["repo-0123456789ab/a", "repo-0123456789ab/b"]

    # Do
    response = await service.clean_leftovers(
        StorageLeftoversCleanParams(
            operation_id="op-partial",
            worktree_ids=["repo-0123456789ab/w"],
            folder_ids=ids,
        ),
        owner=object(),
        notify=_noop_notify,
    )

    # Assert
    assert response.removed == ids
    assert [(item.id, item.reason) for item in response.kept] == [
        ("repo-0123456789ab/w", "not_found")
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize("failing", ["after_success", "after_failure"])
async def test_a_failing_refresh_never_loses_what_a_cleanup_removed(
    tree: Tree,
    services: Callable[..., StorageUsageService],
    monkeypatch: pytest.MonkeyPatch,
    failing: str,
) -> None:
    """*Prepare*: An unknown folder; the refresh after the cleanup raises,
    after a cleanup that finished or one that failed past the move.
    *Do*: Clean the folder.
    *Assert*: The call answers, with the folder removed.
    """
    # Prepare
    monkeypatch.setattr(cleanup, "RESERVATION_GRACE_S", 0)
    write(tree.worktrees_root / "repo-0123456789ab" / "a" / "lib", 10)
    service = services()

    async def broken_refresh(*_args: object) -> None:
        raise OSError("disk full")

    monkeypatch.setattr(service, "refresh", broken_refresh)
    if failing == "after_failure":

        def broken() -> None:
            raise RuntimeError("the trash is unreadable")

        monkeypatch.setattr(cleanup.ManagedWorktree, "empty_trash", broken)

    # Do
    response = await service.clean_leftovers(
        StorageLeftoversCleanParams(
            operation_id="op-refresh-fail", folder_ids=["repo-0123456789ab/a"]
        ),
        owner=object(),
        notify=_noop_notify,
    )

    # Assert
    assert response.removed == ["repo-0123456789ab/a"]


@pytest.mark.asyncio
async def test_clean_leftovers_emits_progress_and_cancel_stops_it(
    tree: Tree,
    services: Callable[..., StorageUsageService],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """*Prepare*: An old unknown folder and a freshness check paused until
    cancellation arrives.
    *Do*: Start ``clean_leftovers``, observe ``storage/leftovers/clean/progress``,
    call ``cancel_clean_leftovers``, and await the clean result.
    *Assert*: Cancel returns True, progress reached the listener, clean returns
    ``cancelled=True``, the folder stays intact, and cancelling while idle
    returns False.
    """
    # Prepare
    import threading

    folder = tree.worktrees_root / "repo-0123456789ab" / ".cargo-target"
    write(folder / "lib", 10)
    _age_tree(folder, 3600)
    item = "repo-0123456789ab/.cargo-target"
    started = threading.Event()
    progress_events: list[StorageLeftoversCleanProgressParams] = []
    progress_seen = asyncio.Event()

    def paused_freshness(
        path: Any,
        now_s: float,
        *,
        cancel: threading.Event | None = None,
        on_progress: Any = None,
        **_kwargs: object,
    ) -> cleanup.Freshness:
        del path, now_s
        if on_progress is not None:
            on_progress(1234)
        started.set()
        assert cancel is not None
        assert cancel.wait(timeout=5.0)
        return cleanup.Freshness.CANCELLED

    monkeypatch.setattr(cleanup, "freshness", paused_freshness)
    service = services()

    async def listener(method: str, params: Any) -> None:
        if method == STORAGE_LEFTOVERS_CLEAN_PROGRESS:
            assert isinstance(params, StorageLeftoversCleanProgressParams)
            progress_events.append(params)
            if params.entries_checked == 1234:
                progress_seen.set()

    owner = object()

    # Do
    assert (
        service.cancel_clean_leftovers(
            StorageLeftoversCleanCancelParams(operation_id="op-idle"), owner=owner
        ).cancelled
        is False
    )
    task = asyncio.create_task(
        service.clean_leftovers(
            StorageLeftoversCleanParams(operation_id="op-1", folder_ids=[item]),
            owner=owner,
            notify=listener,
        )
    )
    await asyncio.to_thread(started.wait, 5.0)
    await asyncio.wait_for(progress_seen.wait(), timeout=5.0)
    assert progress_events[-1].operation_id == "op-1"
    cancel_answer = service.cancel_clean_leftovers(
        StorageLeftoversCleanCancelParams(operation_id="op-1"), owner=owner
    )
    response = await task

    # Assert
    assert cancel_answer.cancelled is True
    assert response.cancelled is True
    assert response.removed == []
    assert response.kept == []
    assert folder.is_dir()
    assert any(
        e.operation_id == "op-1"
        and e.phase == "checking"
        and e.item_id == item
        and e.entries_checked == 1234
        for e in progress_events
    )
    assert (
        service.cancel_clean_leftovers(
            StorageLeftoversCleanCancelParams(operation_id="op-1"), owner=owner
        ).cancelled
        is False
    )


@pytest.mark.asyncio
async def test_cancelling_the_cleanup_task_signals_worker_and_stops_progress(
    tree: Tree,
    services: Callable[..., StorageUsageService],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """*Prepare*: A cleanup running in a worker thread when its asyncio task
    is cancelled (as on client disconnect).
    *Do*: Cancel the task and let the worker finish.
    *Assert*: The worker's cancel event is set, late progress is dropped, and
    a closed service returns cancelled immediately without starting work.
    """
    folder = tree.worktrees_root / "repo-0123456789ab" / ".cargo-target"
    write(folder / "lib", 10)
    _age_tree(folder, 3600)
    item = "repo-0123456789ab/.cargo-target"
    started = threading.Event()
    worker_cancelled = threading.Event()
    late_progress: list[StorageLeftoversCleanProgressParams] = []
    task_cancelled = False

    def blocked_clean(
        request: Any,
        progress: Any = None,
        *,
        cancel: threading.Event | None = None,
        on_progress: Any = None,
        **_kwargs: object,
    ) -> Any:
        del request, progress
        started.set()
        assert cancel is not None
        if cancel.wait(timeout=5.0):
            worker_cancelled.set()
        if on_progress is not None:
            on_progress(
                cleanup.CleanProgressEvent(
                    phase="checking",
                    item_index=1,
                    item_count=1,
                    item_id=item,
                    entries_checked=999,
                    removed_count=0,
                    kept_count=0,
                )
            )
        return cleanup.StorageLeftoversCleanResponse(cancelled=True)

    monkeypatch.setattr(cleanup, "clean", blocked_clean)
    service = services()

    async def listener(method: str, params: Any) -> None:
        if (
            method == STORAGE_LEFTOVERS_CLEAN_PROGRESS
            and task_cancelled
            and isinstance(params, StorageLeftoversCleanProgressParams)
        ):
            late_progress.append(params)

    owner = object()
    task = asyncio.create_task(
        service.clean_leftovers(
            StorageLeftoversCleanParams(
                operation_id="op-cancel-task", folder_ids=[item]
            ),
            owner=owner,
            notify=listener,
        )
    )
    await asyncio.to_thread(started.wait, 5.0)
    task.cancel()
    task_cancelled = True
    with pytest.raises(asyncio.CancelledError):
        await task
    assert await asyncio.to_thread(worker_cancelled.wait, 5.0)
    await asyncio.sleep(0.05)
    assert late_progress == []

    await service.close()
    after_close = await service.clean_leftovers(
        StorageLeftoversCleanParams(operation_id="op-after-close", folder_ids=[item]),
        owner=owner,
        notify=listener,
    )
    assert after_close.cancelled is True


@pytest.mark.asyncio
async def test_a_post_cancel_error_preserves_cancelled_without_marking_skipped_items_as_errors(
    tree: Tree,
    services: Callable[..., StorageUsageService],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """*Prepare*: Cleanup removes item 1, gets cancelled before item 2, and
    then raises an OSError (e.g. touching stale marker).
    *Do*: Call ``clean_leftovers``.
    *Assert*: Response reports ``cancelled=True``, keeps item 1 in ``removed``,
    and does not report skipped item 2 as an ``error``.
    """
    tree.session("s")
    service = services()

    def failing_after_cancel(
        request: Any, progress: cleanup.CleanProgress, **_kwargs: object
    ) -> Any:
        del request
        progress.removed.append("b/f1")
        progress.cancelled = True
        raise OSError("post-cancel disk error")

    monkeypatch.setattr(cleanup, "clean", failing_after_cancel)

    response = await service.clean_leftovers(
        StorageLeftoversCleanParams(
            operation_id="op-post-cancel", folder_ids=["b/f1", "b/f2"]
        ),
        owner=object(),
        notify=_noop_notify,
    )

    assert response.cancelled is True
    assert response.removed == ["b/f1"]
    assert response.kept == []


def _offered(snapshot: Any) -> list[str]:
    return [row.id for row in snapshot.leftover_cleanup.unknown_folders]


def _age_tree(root: Any, seconds: float) -> None:
    when = time.time() - seconds
    for folder, dirs, names in os.walk(root, topdown=False):
        for name in [*dirs, *names]:
            os.utime(os.path.join(folder, name), (when, when))
    os.utime(root, (when, when))


def _cache_path(tree: Tree) -> Any:
    return tree.home / files.CACHE_FILENAME


def _rewrite_in_place(path: Any, old: bytes, new: bytes, mtime_ns: int) -> None:
    """Same file, same size, other content, then the old modification time:
    what a write within one tick of a coarse clock looks like.
    """
    assert len(old) == len(new)
    data = path.read_bytes()
    assert old in data
    with open(path, "r+b") as handle:
        handle.write(data.replace(old, new))
    os.utime(path, ns=(mtime_ns, mtime_ns))


@pytest.mark.asyncio
async def test_a_rescan_with_the_same_cache_time_is_still_reloaded(
    tree: Tree, services: Callable[..., StorageUsageService]
) -> None:
    """*Prepare*: B read A's first result; A scans again with a new session,
    and the new cache gets the first one's modification time, as on a disk
    whose clock ticks coarsely.
    *Do*: B reads.
    *Assert*: B sees both sessions.
    """
    # Prepare
    tree.session("first")
    first, second = services(_Gate()), services(_Gate())
    updates = _Updates()
    first.listen(updates)
    await _refreshed(first, updates)
    first_mtime = _cache_path(tree).stat().st_mtime_ns
    before = await second.read()
    tree.session("second")
    await _refreshed(first, updates)
    os.utime(_cache_path(tree), ns=(first_mtime, first_mtime))

    # Do
    after = await second.read()

    # Assert
    assert before.snapshot is not None and after.snapshot is not None
    assert {row.session_id for row in before.snapshot.sessions} == {"first"}
    assert {row.session_id for row in after.snapshot.sessions} == {"first", "second"}


@pytest.mark.asyncio
async def test_a_same_looking_cache_written_too_recently_is_compared_by_content(
    tree: Tree, services: Callable[..., StorageUsageService]
) -> None:
    """*Prepare*: B read a cache whose modification time is too close to when
    B looked at it to rule out a later write in the same tick (here in the
    future); then the cache is rewritten in place, same size, same time.
    *Do*: B reads.
    *Assert*: B sees the new content.
    """
    # Prepare
    tree.session("first")
    first, second = services(_Gate()), services(_Gate())
    updates = _Updates()
    first.listen(updates)
    await _refreshed(first, updates)
    path = _cache_path(tree)
    ahead = time.time_ns() + 3_600 * 10**9
    os.utime(path, ns=(ahead, ahead))
    before = await second.read()
    _rewrite_in_place(path, b'"first"', b'"fir5t"', ahead)

    # Do
    after = await second.read()

    # Assert
    assert before.snapshot is not None and after.snapshot is not None
    assert {row.session_id for row in before.snapshot.sessions} == {"first"}
    assert {row.session_id for row in after.snapshot.sessions} == {"fir5t"}


@pytest.mark.asyncio
async def test_an_unchanged_cache_seen_well_after_it_was_written_is_not_read_again(
    tree: Tree,
    services: Callable[..., StorageUsageService],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """*Prepare*: A cache last written an hour ago; opens of it counted.
    *Do*: B reads three times.
    *Assert*: The cache file is opened once, by the first read: later reads
    see from its stat alone that it is unchanged.
    """
    # Prepare
    tree.session("first")
    first, second = services(_Gate()), services(_Gate())
    updates = _Updates()
    first.listen(updates)
    await _refreshed(first, updates)
    path = _cache_path(tree)
    old = time.time_ns() - 3_600 * 10**9
    os.utime(path, ns=(old, old))
    opened: list[str] = []
    real_open = io.open

    def counted_open(file: Any, *args: Any, **kwargs: Any) -> Any:
        if isinstance(file, (str, os.PathLike)) and os.fspath(file) == str(path):
            opened.append(os.fspath(file))
        return real_open(file, *args, **kwargs)

    monkeypatch.setattr(io, "open", counted_open)
    monkeypatch.setattr(builtins, "open", counted_open)

    # Do
    await second.read()
    await second.read()
    after = await second.read()

    # Assert
    assert after.snapshot is not None
    assert len(opened) == 1


@pytest.mark.asyncio
async def test_a_large_folder_is_cleaned_in_worker_chunks_without_limits(
    tree: Tree,
    services: Callable[..., StorageUsageService],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """*Prepare*: An old unknown folder with many entries and a small chunk
    size so the real background worker executes multiple ``storage.freshness_chunk``
    jobs.
    *Do*: Clean it through the service.
    *Assert*: Progress streams across chunks, the folder is removed cleanly,
    and it is no longer listed in the follow-up scan.
    """
    # Prepare
    folder = tree.worktrees_root / "repo-0123456789ab" / ".cargo-target"
    for index in range(30):
        write(folder / f"d{index}" / "lib", 10)
    _age_tree(folder, 3600)
    item = "repo-0123456789ab/.cargo-target"
    monkeypatch.setattr(cleanup, "FRESHNESS_CHUNK_ENTRIES", 10)
    service = services()
    updates = _Updates()
    progress_events: list[StorageLeftoversCleanProgressParams] = []

    async def listener(method: str, params: Any) -> None:
        if method == STORAGE_LEFTOVERS_CLEAN_PROGRESS:
            assert isinstance(params, StorageLeftoversCleanProgressParams)
            progress_events.append(params)

    service.listen(updates)
    first = await _refreshed(service, updates)
    assert first.snapshot is not None
    assert _offered(first.snapshot) == [item]

    # Do
    before_updates = len(updates.items)
    response = await service.clean_leftovers(
        StorageLeftoversCleanParams(operation_id="op-chunked", folder_ids=[item]),
        owner=object(),
        notify=listener,
    )
    after = await updates.wait_for(
        lambda u: _done(u) and updates.items.index(u) >= before_updates
    )

    # Assert
    assert response.removed == [item]
    assert response.kept == []
    assert response.cancelled is False
    assert not folder.exists()
    assert after.snapshot is not None
    assert after.snapshot.leftover_cleanup.unknown_folders == []
    checking_counts = [
        e.entries_checked
        for e in progress_events
        if e.operation_id == "op-chunked"
        and e.phase == "checking"
        and e.entries_checked > 0
    ]
    assert len(checking_counts) >= 2
    assert checking_counts == sorted(checking_counts)


@pytest.mark.asyncio
async def test_cancelling_a_queued_cleanup_prevents_it_from_starting(
    tree: Tree,
    services: Callable[..., StorageUsageService],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """*Prepare*: Cleanup A paused in freshness while cleanup B is queued
    behind ``_clean_lock`` with its own ``operation_id``.
    *Do*: Cancel B while queued, then release A.
    *Assert*: B returns ``cancelled=True`` immediately without starting or
    removing its folder, and A completes normally.
    """
    folder_a = tree.worktrees_root / "repo-0123456789ab" / ".a"
    folder_b = tree.worktrees_root / "repo-0123456789ab" / ".b"
    write(folder_a / "f", 10)
    write(folder_b / "f", 10)
    _age_tree(folder_a, 3600)
    _age_tree(folder_b, 3600)
    item_a = "repo-0123456789ab/.a"
    item_b = "repo-0123456789ab/.b"

    a_started = threading.Event()
    release_a = threading.Event()
    freshness_calls: list[str] = []

    def gated_freshness(
        path: Any, now_s: float, *, cancel: threading.Event | None = None, **_kw: object
    ) -> cleanup.Freshness:
        del now_s, cancel
        freshness_calls.append(path.name)
        if path.name == ".a":
            a_started.set()
            assert release_a.wait(timeout=5.0)
        return cleanup.Freshness.UNCHANGED

    monkeypatch.setattr(cleanup, "freshness", gated_freshness)
    service = services()
    owner_a = object()
    owner_b = object()

    task_a = asyncio.create_task(
        service.clean_leftovers(
            StorageLeftoversCleanParams(operation_id="op-a", folder_ids=[item_a]),
            owner=owner_a,
            notify=_noop_notify,
        )
    )
    await asyncio.to_thread(a_started.wait, 5.0)

    task_b = asyncio.create_task(
        service.clean_leftovers(
            StorageLeftoversCleanParams(operation_id="op-b", folder_ids=[item_b]),
            owner=owner_b,
            notify=_noop_notify,
        )
    )
    await asyncio.sleep(0.02)

    # Owner B cannot cancel Owner A's run.
    assert (
        service.cancel_clean_leftovers(
            StorageLeftoversCleanCancelParams(operation_id="op-a"), owner=owner_b
        ).cancelled
        is False
    )
    # Owner B cancels its own queued run and gets cancelled=True immediately.
    assert (
        service.cancel_clean_leftovers(
            StorageLeftoversCleanCancelParams(operation_id="op-b"), owner=owner_b
        ).cancelled
        is True
    )
    response_b = await asyncio.wait_for(task_b, timeout=5.0)
    assert response_b.cancelled is True
    assert response_b.removed == []
    assert response_b.kept == []
    assert folder_b.is_dir()

    # Release A and verify A completes cleanly and B never ran.
    release_a.set()
    response_a = await asyncio.wait_for(task_a, timeout=5.0)
    assert response_a.cancelled is False
    assert response_a.removed == [item_a]
    assert not folder_a.exists()
    assert freshness_calls == [".a"]


@pytest.mark.asyncio
async def test_cancel_owner_cleans_cancels_mid_walk_and_unblocks_queued_run(
    tree: Tree,
    services: Callable[..., StorageUsageService],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """*Prepare*: Owner A is paused mid-walk while Owner B is queued behind it.
    *Do*: Call ``cancel_owner_cleans(owner_a)`` (as on connection detach).
    *Assert*: A stops as cancelled, its folder stays intact, and B acquires
    the lock and cleans its folder.
    """
    folder_a = tree.worktrees_root / "repo-0123456789ab" / ".detach-a"
    folder_b = tree.worktrees_root / "repo-0123456789ab" / ".detach-b"
    write(folder_a / "f", 10)
    write(folder_b / "f", 10)
    _age_tree(folder_a, 3600)
    _age_tree(folder_b, 3600)
    item_a = "repo-0123456789ab/.detach-a"
    item_b = "repo-0123456789ab/.detach-b"

    a_started = threading.Event()

    def gated_freshness(
        path: Any, now_s: float, *, cancel: threading.Event | None = None, **_kw: object
    ) -> cleanup.Freshness:
        del now_s
        if path.name == ".detach-a":
            a_started.set()
            assert cancel is not None
            assert cancel.wait(timeout=5.0)
            return cleanup.Freshness.CANCELLED
        return cleanup.Freshness.UNCHANGED

    monkeypatch.setattr(cleanup, "freshness", gated_freshness)
    service = services()
    owner_a = object()
    owner_b = object()

    task_a = asyncio.create_task(
        service.clean_leftovers(
            StorageLeftoversCleanParams(operation_id="op-da", folder_ids=[item_a]),
            owner=owner_a,
            notify=_noop_notify,
        )
    )
    await asyncio.to_thread(a_started.wait, 5.0)
    task_b = asyncio.create_task(
        service.clean_leftovers(
            StorageLeftoversCleanParams(operation_id="op-db", folder_ids=[item_b]),
            owner=owner_b,
            notify=_noop_notify,
        )
    )
    await asyncio.sleep(0.02)

    service.cancel_owner_cleans(owner_a)
    response_a = await asyncio.wait_for(task_a, timeout=5.0)
    response_b = await asyncio.wait_for(task_b, timeout=5.0)

    assert response_a.cancelled is True
    assert response_a.removed == []
    assert folder_a.is_dir()
    assert response_b.cancelled is False
    assert response_b.removed == [item_b]
    assert not folder_b.exists()


@pytest.mark.asyncio
async def test_cancel_during_real_freshness_chunk_interrupts_walk_and_serializes_inflight_chunk(
    tree: Tree, clock: _Clock, monkeypatch: pytest.MonkeyPatch
) -> None:
    """*Prepare*: Two old unknown folders and a ``StorageUsageService`` wired to
    ``FakeBackgroundWorker`` running the real ``cleanup.freshness_chunk``, with
    the second chunk of folder A paused on a gate.
    *Do*: Start cleaning folder A, wait until chunk 2 is in flight, cancel A,
    start cleaning folder B while chunk 2 is still running, then release chunk 2.
    *Assert*: A exits immediately via ``run_chunk`` -> ``FreshnessCancelledError``
    -> ``CANCELLED`` leaving A intact, B waits for A's in-flight chunk before
    submitting its own chunk, and B then cleans folder B once chunk 2 finishes.
    """
    monkeypatch.setattr(cleanup, "RESERVATION_GRACE_S", 600)
    monkeypatch.setattr(cleanup, "FRESHNESS_CHUNK_ENTRIES", 5)

    folder_a = tree.worktrees_root / "repo-0123456789ab" / ".chunk-a"
    folder_b = tree.worktrees_root / "repo-0123456789ab" / ".chunk-b"
    for i in range(25):
        write(folder_a / f"f{i:02d}.txt", 10)
    for i in range(2):
        write(folder_b / f"b{i}.txt", 10)
    _age_tree(folder_a, 3600)
    _age_tree(folder_b, 3600)
    item_a = "repo-0123456789ab/.chunk-a"
    item_b = "repo-0123456789ab/.chunk-b"

    chunk_a_walk_id: str | None = None
    started_paths: list[str] = []
    closed_walk_ids: list[str] = []
    chunk2_entered = threading.Event()
    release_chunk2 = threading.Event()
    b_waiting_on_prev = threading.Event()

    def gated_freshness_chunk(args: dict[str, Any]) -> dict[str, Any]:
        nonlocal chunk_a_walk_id
        action = args.get("action")
        if action == "start":
            path = str(args["path"])
            started_paths.append(path)
            res = cleanup.freshness_chunk(args)
            if path == str(folder_a) and isinstance(res.get("walkId"), str):
                chunk_a_walk_id = res["walkId"]
            return res
        if action == "next" and args.get("walkId") == chunk_a_walk_id:
            chunk2_entered.set()
            assert release_chunk2.wait(timeout=5.0)
            raise RuntimeError("cancelled chunk failed on worker")
        if action == "close" and isinstance(args.get("walkId"), str):
            closed_walk_ids.append(args["walkId"])
        return cleanup.freshness_chunk(args)

    gate = _Gate()
    worker = FakeBackgroundWorker(**{
        _JOBS: {
            SCAN_JOB: Job(gate.job),
            cleanup.FRESHNESS_CHUNK_JOB: Job(gated_freshness_chunk),
        }
    })
    service = StorageUsageService(
        worker,
        home=lambda: tree.home,
        worktrees_root=lambda: tree.worktrees_root,
        default_session_root=lambda: tree.sessions_root,
        clock_ms=clock,
        lock_wait_s=30.0,
        removal_wait_s=30.0,
    )
    from vibe.app_server._storage_usage.service import _CleanRun

    real_wait_done = _CleanRun.wait_done

    def observed_wait_done(self: _CleanRun, future: Any) -> bool:
        if self.operation_id == "op-chunk-b" and future is service._inflight_chunk:
            b_waiting_on_prev.set()
        return real_wait_done(self, future)

    monkeypatch.setattr(_CleanRun, "wait_done", observed_wait_done)
    progress_a: list[StorageLeftoversCleanProgressParams] = []

    async def notify_a(method: str, params: Any) -> None:
        if method == STORAGE_LEFTOVERS_CLEAN_PROGRESS:
            progress_a.append(params)

    owner_a = object()
    owner_b = object()
    try:
        task_a = asyncio.create_task(
            service.clean_leftovers(
                StorageLeftoversCleanParams(
                    operation_id="op-chunk-a", folder_ids=[item_a]
                ),
                notify=notify_a,
                owner=owner_a,
            )
        )
        assert await asyncio.to_thread(chunk2_entered.wait, 5.0)

        cancel_res = service.cancel_clean_leftovers(
            StorageLeftoversCleanCancelParams(operation_id="op-chunk-a"), owner=owner_a
        )
        assert cancel_res.cancelled is True

        response_a = await asyncio.wait_for(task_a, timeout=5.0)
        assert response_a.cancelled is True
        assert response_a.removed == []
        assert folder_a.is_dir()
        assert any(
            p.operation_id == "op-chunk-a" and p.phase == "checking" for p in progress_a
        )

        # Start B while A's cancelled chunk 2 is still running on the worker:
        # B must block in `wait_done` on `_inflight_chunk` rather than submitting
        # a second chunk, and A's post-cancel chunk failure must not poison B.
        task_b = asyncio.create_task(
            service.clean_leftovers(
                StorageLeftoversCleanParams(
                    operation_id="op-chunk-b", folder_ids=[item_b]
                ),
                notify=_noop_notify,
                owner=owner_b,
            )
        )
        assert await asyncio.to_thread(b_waiting_on_prev.wait, 5.0)
        assert str(folder_b) not in started_paths

        release_chunk2.set()
        response_b = await asyncio.wait_for(task_b, timeout=5.0)
        assert response_b.cancelled is False
        assert response_b.removed == [item_b]
        assert not folder_b.exists()
        assert str(folder_b) in started_paths
        assert chunk_a_walk_id is not None
        assert chunk_a_walk_id in closed_walk_ids
        assert not cleanup._WALK_STATES
        assert not cleanup._WALK_ACTIVE
    finally:
        release_chunk2.set()
        await service.close()


@pytest.mark.asyncio
async def test_cancel_during_first_freshness_chunk_closes_handle_once_chunk_finishes(
    tree: Tree, clock: _Clock, monkeypatch: pytest.MonkeyPatch
) -> None:
    """*Prepare*: An old unknown folder whose very first ``start`` chunk pauses
    on a gate before returning ``status: "more"`` with a newly created
    ``walkId``, plus a second small folder.
    *Do*: Start cleaning folder A, cancel while chunk 1 is still in flight,
    release chunk 1 so it returns its new ``walkId``, then clean folder B.
    *Assert*: Folder A cancels immediately without waiting, once chunk 1
    completes the service closes the newly allocated ``walkId`` on the worker,
    and folder B cleans cleanly with no leaked walk handles.
    """
    monkeypatch.setattr(cleanup, "RESERVATION_GRACE_S", 600)
    monkeypatch.setattr(cleanup, "FRESHNESS_CHUNK_ENTRIES", 5)

    folder_a = tree.worktrees_root / "repo-0123456789ab" / ".first-chunk-a"
    folder_b = tree.worktrees_root / "repo-0123456789ab" / ".first-chunk-b"
    for i in range(25):
        write(folder_a / f"f{i:02d}.txt", 10)
    write(folder_b / "b.txt", 10)
    _age_tree(folder_a, 3600)
    _age_tree(folder_b, 3600)
    item_a = "repo-0123456789ab/.first-chunk-a"
    item_b = "repo-0123456789ab/.first-chunk-b"

    chunk1_entered = threading.Event()
    release_chunk1 = threading.Event()
    allocated_walk_id: str | None = None
    closed_walk_ids: list[str] = []

    def gated_start(args: dict[str, Any]) -> dict[str, Any]:
        nonlocal allocated_walk_id
        if args.get("action") == "start" and args.get("path") == str(folder_a):
            chunk1_entered.set()
            assert release_chunk1.wait(timeout=5.0)
            res = cleanup.freshness_chunk(args)
            if isinstance(res.get("walkId"), str):
                allocated_walk_id = res["walkId"]
            return res
        if args.get("action") == "close" and isinstance(args.get("walkId"), str):
            closed_walk_ids.append(args["walkId"])
        return cleanup.freshness_chunk(args)

    gate = _Gate()
    worker = FakeBackgroundWorker(**{
        _JOBS: {SCAN_JOB: Job(gate.job), cleanup.FRESHNESS_CHUNK_JOB: Job(gated_start)}
    })
    service = StorageUsageService(
        worker,
        home=lambda: tree.home,
        worktrees_root=lambda: tree.worktrees_root,
        default_session_root=lambda: tree.sessions_root,
        clock_ms=clock,
        lock_wait_s=30.0,
        removal_wait_s=30.0,
    )
    owner = object()
    try:
        task_a = asyncio.create_task(
            service.clean_leftovers(
                StorageLeftoversCleanParams(
                    operation_id="op-first-a", folder_ids=[item_a]
                ),
                notify=_noop_notify,
                owner=owner,
            )
        )
        assert await asyncio.to_thread(chunk1_entered.wait, 5.0)
        assert (
            service.cancel_clean_leftovers(
                StorageLeftoversCleanCancelParams(operation_id="op-first-a"),
                owner=owner,
            ).cancelled
            is True
        )

        response_a = await asyncio.wait_for(task_a, timeout=5.0)
        assert response_a.cancelled is True
        assert folder_a.is_dir()

        release_chunk1.set()
        response_b = await asyncio.wait_for(
            service.clean_leftovers(
                StorageLeftoversCleanParams(
                    operation_id="op-first-b", folder_ids=[item_b]
                ),
                notify=_noop_notify,
                owner=owner,
            ),
            timeout=5.0,
        )
        assert response_b.cancelled is False
        assert response_b.removed == [item_b]
        assert allocated_walk_id is not None
        assert allocated_walk_id in closed_walk_ids
        assert not cleanup._WALK_STATES
        assert not cleanup._WALK_ACTIVE
    finally:
        release_chunk1.set()
        await service.close()


@pytest.mark.asyncio
async def test_worker_death_mid_walk_fails_closed_without_submitting_close(
    tree: Tree, clock: _Clock, monkeypatch: pytest.MonkeyPatch
) -> None:
    """*Prepare*: An old unknown folder needing multiple chunks and a worker
    whose second chunk fails with ``BackgroundWorkerDiedError`` (both on an
    active walk and on a walk cancelled mid-chunk).
    *Do*: Run cleanups hitting ``BackgroundWorkerDiedError`` on chunk 2.
    *Assert*: The active walk fails closed (kept as ``in_use``), the cancelled
    walk returns ``cancelled=True``, and neither path submits a ``close`` job
    that would respawn the dead worker process.
    """
    from concurrent.futures import Future

    from vibe.app_server._background_worker import BackgroundWorkerDiedError

    monkeypatch.setattr(cleanup, "RESERVATION_GRACE_S", 600)
    monkeypatch.setattr(cleanup, "FRESHNESS_CHUNK_ENTRIES", 5)

    folder = tree.worktrees_root / "repo-0123456789ab" / ".worker-died"
    for i in range(25):
        write(folder / f"f{i:02d}.txt", 10)
    _age_tree(folder, 3600)
    item = "repo-0123456789ab/.worker-died"

    submitted_actions: list[str] = []
    chunk2_future: Future[dict[str, Any]] | None = None
    chunk2_entered = threading.Event()
    mode = "immediate_death"

    class _DyingWorker(FakeBackgroundWorker):
        def submit(self, job: str, args: Any = None) -> Future[Any]:
            if job == cleanup.FRESHNESS_CHUNK_JOB and isinstance(args, dict):
                action = str(args.get("action"))
                submitted_actions.append(action)
                if action == "next":
                    if mode == "immediate_death":
                        fut: Future[dict[str, Any]] = Future()
                        fut.set_exception(BackgroundWorkerDiedError(1))
                        return fut
                    nonlocal chunk2_future
                    chunk2_future = Future()
                    chunk2_entered.set()
                    return chunk2_future
            return super().submit(job, args)

    gate = _Gate()
    worker = _DyingWorker(**{
        _JOBS: {
            SCAN_JOB: Job(gate.job),
            cleanup.FRESHNESS_CHUNK_JOB: Job(cleanup.freshness_chunk),
        }
    })
    service = StorageUsageService(
        worker,
        home=lambda: tree.home,
        worktrees_root=lambda: tree.worktrees_root,
        default_session_root=lambda: tree.sessions_root,
        clock_ms=clock,
        lock_wait_s=30.0,
        removal_wait_s=30.0,
    )
    owner = object()
    try:
        # 1. Worker dies synchronously on chunk 2: fail closed, no close submitted.
        res1 = await service.clean_leftovers(
            StorageLeftoversCleanParams(operation_id="op-die-1", folder_ids=[item]),
            notify=_noop_notify,
            owner=owner,
        )
        assert res1.removed == []
        assert [k.reason for k in res1.kept] == ["in_use"]
        assert "close" not in submitted_actions

        # Clean up the simulated worker's in-process table before case 2.
        cleanup._WALK_STATES.clear()
        submitted_actions.clear()
        mode = "death_after_cancel"

        # 2. Walk cancelled while chunk 2 is in flight, then worker dies: no close submitted.
        task2 = asyncio.create_task(
            service.clean_leftovers(
                StorageLeftoversCleanParams(operation_id="op-die-2", folder_ids=[item]),
                notify=_noop_notify,
                owner=owner,
            )
        )
        assert await asyncio.to_thread(chunk2_entered.wait, 5.0)
        assert (
            service.cancel_clean_leftovers(
                StorageLeftoversCleanCancelParams(operation_id="op-die-2"), owner=owner
            ).cancelled
            is True
        )
        res2 = await asyncio.wait_for(task2, timeout=5.0)
        assert res2.cancelled is True
        assert chunk2_future is not None
        chunk2_future.set_exception(BackgroundWorkerDiedError(1))
        assert "close" not in submitted_actions
    finally:
        cleanup._WALK_STATES.clear()
        await service.close()


@pytest.mark.asyncio
async def test_trust_file_updates_take_effect_on_next_refresh_without_restart(
    tree: Tree,
    services: Callable[..., StorageUsageService],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """*Prepare*: An old unclaimed linked worktree whose repo is not yet trusted,
    and a running ``StorageUsageService`` using the default persisted trust file.
    *Do*: Refresh, write the repo into ``trusted_folders.toml`` on disk, and
    refresh again.
    *Assert*: The first refresh does not offer the worktree; the second does,
    without restarting the service.
    """
    # Prepare
    from vibe.core.trusted_folders import TrustedFoldersManager

    wt = tree.worktree("newly-trusted", claim=False, size=10_000)
    _age_tree(wt, 3600)
    _age_tree(tree.index_of("newly-trusted").parent, 3600)
    item = "repo-0123456789ab/newly-trusted"
    service = services()
    updates = _Updates()
    service.listen(updates)

    # Do
    before = await _refreshed(service, updates)
    store = TrustedFoldersManager.read_file()
    store.add_trusted(tree.home / "repo")
    after = await _refreshed(service, updates, full=True)

    # Assert
    assert before.snapshot is not None and after.snapshot is not None
    assert before.snapshot.leftover_cleanup.worktree_ids == []
    assert after.snapshot.leftover_cleanup.worktree_ids == [item]
