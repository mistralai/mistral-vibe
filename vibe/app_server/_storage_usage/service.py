"""Storage usage for every channel of the process: ``storage/usage/*``.

The cache file is the truth all Vibe processes share (``files.py``). This
service holds the last one it read, reloads it when another process wrote a
newer one, and runs a scan when asked: one at a time here, one at a time
across processes through the lock. The walk itself is a job of the
background worker process (``scan.py``), so it never holds this process's
GIL while sessions stream.
"""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from concurrent.futures import Future
from contextlib import suppress
from dataclasses import dataclass, field
from pathlib import Path
import threading
import time
from typing import Any
import uuid

from vibe.app_server._background_worker import (
    BackgroundWorker,
    BackgroundWorkerClosedError,
    BackgroundWorkerDiedError,
    BackgroundWorkerError,
    BackgroundWorkerOutdatedError,
)
from vibe.app_server._model import ProtocolModel
from vibe.app_server._storage_usage import cleanup, deletion, files, live
from vibe.app_server._storage_usage.compat import parse_snapshot
from vibe.app_server._storage_usage.removal import finished_worktrees, wait_until_gone
from vibe.app_server._storage_usage.rules import persisted_trust
from vibe.app_server._storage_usage.scan import (
    CACHE_VERSION,
    SCAN_JOB,
    Previous,
    ScanRequest,
    storage_jobs,
)
from vibe.app_server._storage_usage.telemetry import (
    ScanOutcome,
    ScanTelemetry,
    TelemetryFactory,
)
from vibe.app_server._time import now_ms
from vibe.app_server._worktree_deletion import DeletedSessionsWorktrees
from vibe.app_server.protocol import (
    STORAGE_LEFTOVERS_CLEAN_PROGRESS,
    STORAGE_USAGE_UPDATED,
    StorageLeftoverKept,
    StorageLeftoversCleanCancelParams,
    StorageLeftoversCleanCancelResponse,
    StorageLeftoversCleanParams,
    StorageLeftoversCleanProgressParams,
    StorageLeftoversCleanResponse,
    StorageUsageReadResponse,
    StorageUsageRefreshParams,
    StorageUsageRefreshResponse,
    StorageUsageSnapshot,
    StorageUsageStatus,
    StorageUsageUpdatedParams,
)
from vibe.core.paths import SESSION_LOG_DIR, VIBE_HOME, WORKTREES_DIR
from vibe.core.trusted_folders import TrustedFoldersManager
from vibe.observability.logging import logger

# Imported, not only named, so a frozen build bundles the module the worker loads.
_JOBS = f"{storage_jobs.__module__}:{storage_jobs.__name__}"
TIME_LIMIT_S = 600.0
REMOVAL_WAIT_S = 60.0
# Past the time limit, counted from the submit, for the folder the walk is in
# when the limit passes; then the scan is given up and the lock released.
SCAN_MARGIN_S = 60.0
# One removal wait and one scan's longest hold: another process's scan is
# over by then.
LOCK_WAIT_S = REMOVAL_WAIT_S + TIME_LIMIT_S + SCAN_MARGIN_S
# Long enough for a momentary holder to let go, short enough to answer at once.
_LOCK_SETTLE_S = 1.0
_FOLLOW_POLL_S = 0.5

type Notify = Callable[[str, ProtocolModel], Awaitable[None]]


@dataclass(frozen=True, slots=True)
class _Ask:
    full: bool = False
    wait_for: frozenset[str] = frozenset()

    @property
    def waits(self) -> bool:
        """``full`` and ``waitForSessionIds`` wait for another process's scan."""
        return self.full or bool(self.wait_for)

    def merge(self, other: _Ask) -> _Ask:
        return _Ask(self.full or other.full, self.wait_for | other.wait_for)


@dataclass(frozen=True, slots=True)
class _Finished:
    response: StorageUsageReadResponse
    complete: bool
    scan: ScanOutcome


@dataclass(slots=True)
class _Cached:
    document: dict[str, Any]
    # None: adopted without knowing which write it was, so the next read
    # loads the file.
    version: files.CacheVersion | None
    snapshot: StorageUsageSnapshot
    never_suggested: set[str] = field(default_factory=set)


class DuplicateCleanOperationError(Exception):
    """Raised when a connection reuses an already-active cleanup operationId."""


class StorageUsageService:
    def __init__(
        self,
        worker: BackgroundWorker,
        *,
        home: Callable[[], Path] = lambda: VIBE_HOME.path,
        worktrees_root: Callable[[], Path] = lambda: WORKTREES_DIR.path,
        default_session_root: Callable[[], Path] = lambda: SESSION_LOG_DIR.path,
        trust_store: Callable[[], TrustedFoldersManager] = persisted_trust,
        clock_ms: Callable[[], int] = now_ms,
        time_limit_s: float = TIME_LIMIT_S,
        scan_margin_s: float = SCAN_MARGIN_S,
        removal_wait_s: float = REMOVAL_WAIT_S,
        lock_wait_s: float = LOCK_WAIT_S,
    ) -> None:
        self._worker = worker
        self._home = home
        self._worktrees_root = worktrees_root
        self._default_session_root = default_session_root
        self._trust_store = trust_store
        self._clock_ms = clock_ms
        self._time_limit_s = time_limit_s
        self._scan_margin_s = scan_margin_s
        self._removal_wait_s = removal_wait_s
        self._lock_wait_s = lock_wait_s
        # Replaced whole, never mutated: reads iterate it from worker threads.
        self._extra_roots: frozenset[Path] = frozenset()
        self._cached: _Cached | None = None
        # Reads reload from threads while the loop adopts a finished scan.
        self._cache_lock = threading.Lock()
        self._failed = False
        self._event_id = 0
        self._listeners: dict[int, Notify] = {}
        self._next_listener = 0
        self._telemetry = ScanTelemetry()
        self._task: asyncio.Task[None] | None = None
        self._queued: _Ask | None = None
        # The id the queued scan will run under, given out before it starts.
        self._queued_scan_id: int | None = None
        self._asked_while_running = False
        self._last_scan_id = 0
        self._running_scan_id: int | None = None
        # Every scan id the running follower answers, in the order given out.
        self._follower_scan_ids: list[int] = []
        self._follower: asyncio.Task[None] | None = None
        # Deciding to scan awaits file reads: one decision at a time, so two
        # refreshes arriving together cannot both start a scan.
        self._refresh_lock = asyncio.Lock()
        self._clean_lock = asyncio.Lock()
        self._clean_runs: dict[tuple[int, str], _CleanRun] = {}
        self._inflight_chunk: Future[Any] | None = None
        self._closed = False
        # Names this service's scans in the shared scanning marker.
        self._owner = uuid.uuid4().hex
        worker.add_jobs(_JOBS)

    # -- wiring ---------------------------------------------------------------

    def add_session_root(self, root: Path) -> None:
        """A session store open in this process besides the default one."""
        if root not in self._extra_roots:
            self._extra_roots |= {root}

    def listen(
        self, notify: Notify, telemetry: TelemetryFactory | None = None
    ) -> Callable[[], None]:
        """One channel's ``storage/usage/updated``; call the result when it closes.

        ``telemetry`` builds a client with that channel's credentials. The scan
        event uses the newest open channel's, and none once all are closed.
        """
        key = self._next_listener
        self._next_listener += 1
        self._listeners[key] = notify
        if telemetry is not None:
            self._telemetry.offer(key, telemetry)

        def stop() -> None:
            self._listeners.pop(key, None)
            self._telemetry.withdraw(key)

        return stop

    async def close(self) -> None:
        self._closed = True
        for run in tuple(self._clean_runs.values()):
            run.mark_cancelled()
        tasks = [task for task in (self._task, self._follower) if task is not None]
        for task in tasks:
            task.cancel()
        for task in tasks:
            with suppress(asyncio.CancelledError, Exception):
                await task
        await self._telemetry.close()

    # -- storage/usage/read ---------------------------------------------------

    async def read(self) -> StorageUsageReadResponse:
        return await asyncio.to_thread(self._read_now)

    def _read_now(self) -> StorageUsageReadResponse:
        home = self._paths().home
        self._reload_if_newer(home)
        cached = self._cached
        now = self._clock_ms()
        disk = live.disk_space(home, now)
        if cached is None:
            return StorageUsageReadResponse(
                status=self._status(home, None), snapshot=None, disk=disk
            )
        open_ids = live.open_sessions(self._paths().session_roots)
        sessions = []
        for row in cached.snapshot.sessions:
            freed, at_least = live.delete_bytes(cached.snapshot, row.session_id)
            sessions.append(
                row.model_copy(
                    update={
                        "open": row.session_id in open_ids,
                        "delete_bytes": freed,
                        "delete_bytes_at_least": at_least,
                    }
                )
            )
        snapshot = cached.snapshot.model_copy(
            update={
                "sessions": sessions,
                "archive_suggestion": live.archive_suggestion(
                    cached.snapshot, open_ids, cached.never_suggested, now
                ),
                "delete_suggestion": live.delete_suggestion(
                    cached.snapshot, open_ids, cached.never_suggested, now
                ),
            }
        )
        return StorageUsageReadResponse(
            status=self._status(home, cached),
            snapshot=snapshot,
            disk=disk,
            stale=files.stale_marker_ms(home) > snapshot.scan_started_at,
        )

    def _status(self, home: Path, cached: _Cached | None) -> StorageUsageStatus:
        if self._running() or files.scanning_elsewhere(home, self._owner):
            return "refreshing"
        return self._settled_status(cached)

    def _settled_status(self, cached: _Cached | None) -> StorageUsageStatus:
        """The status of the numbers held, whatever scan runs meanwhile: what
        the event ending a scan id says, so it is never ``refreshing``.
        """
        if self._failed:
            return "failed"
        if cached is None:
            return "up_to_date"
        status = cached.document.get("status")
        return "partial" if status == "partial" else "up_to_date"

    def _reload_if_newer(self, home: Path) -> None:
        """Reload the cache when another write replaced the one held: a
        different stat, or the same stat but different content while that
        stat is too recent to tell writes apart. A cache proven unchanged by
        its stat alone is not read.
        """
        with self._cache_lock:
            seen_at = time.time_ns()
            fingerprint = files.cache_fingerprint(home)
            if fingerprint is None:
                return
            cached = self._cached
            held = None if cached is None else cached.version
            if (
                held is not None
                and held.fingerprint == fingerprint
                and not held.ambiguous()
            ):
                return
            data = files.read_cache_bytes(home)
            if data is None:
                return
            version = files.CacheVersion(fingerprint, files.cache_digest(data), seen_at)
            if held is not None and held.digest == version.digest:
                if cached is not None:
                    # Same write: remember when it was seen, which ends the
                    # ambiguity once far enough from its modification time.
                    cached.version = version
                return
            document = files.parse_cache(data, CACHE_VERSION)
            if document is not None and self._adopt_locked(document, version):
                # A scan finished after the one that failed here.
                self._failed = False

    def _adopt(
        self, document: dict[str, Any], version: files.CacheVersion | None
    ) -> None:
        with self._cache_lock:
            self._adopt_locked(document, version)

    def _adopt_locked(
        self, document: dict[str, Any], version: files.CacheVersion | None
    ) -> bool:
        try:
            snapshot = parse_snapshot(document.get("snapshot"))
        except ValueError:
            logger.warning("Ignoring an unreadable storage usage cache")
            return False
        never = document.get("neverSuggested")
        self._cached = _Cached(
            document,
            version,
            snapshot,
            {item for item in never if isinstance(item, str)}
            if isinstance(never, list)
            else set(),
        )
        return True

    # -- storage/leftovers/clean ----------------------------------------------

    async def clean_leftovers(
        self,
        params: StorageLeftoversCleanParams,
        trust_store: TrustedFoldersManager | None = None,
        *,
        owner: object,
        notify: Notify,
    ) -> StorageLeftoversCleanResponse:
        """Every check runs again in ``cleanup.clean``; then a refresh, so
        the numbers show the space freed.

        Runs serialize behind ``_clean_lock`` and are keyed by ``(owner,
        operation_id)``. Cancelling a queued run marks it cancelled immediately
        so it returns without starting.
        """
        if self._closed:
            return StorageLeftoversCleanResponse(cancelled=True)
        operation_id = params.operation_id
        run_key = (id(owner), operation_id)
        if run_key in self._clean_runs:
            raise DuplicateCleanOperationError(
                f"Cleanup operationId {operation_id!r} is already active"
            )
        run = _CleanRun(operation_id=operation_id, owner=owner)
        self._clean_runs[run_key] = run
        try:
            acquired = await self._acquire_clean_lock(run)
            if not acquired:
                return StorageLeftoversCleanResponse(cancelled=True)
            return await self._clean_leftovers_locked(
                params, run, trust_store, notify=notify
            )
        finally:
            run.mark_cancelled()
            self._clean_runs.pop(run_key, None)

    def _release_lock_if_acquired(self, task: asyncio.Task[bool]) -> None:
        if not task.cancelled() and task.exception() is None and task.result():
            self._clean_lock.release()

    async def _acquire_clean_lock(self, run: _CleanRun) -> bool:
        if self._closed or run.cancel.is_set():
            return False
        acquire_task = asyncio.create_task(self._clean_lock.acquire())
        cancel_task = asyncio.create_task(run.cancel_async.wait())
        acquired = False
        try:
            done, _ = await asyncio.wait(
                {acquire_task, cancel_task}, return_when=asyncio.FIRST_COMPLETED
            )
            if acquire_task in done and not acquire_task.cancelled():
                acquire_task.result()
                if self._closed or run.cancel.is_set():
                    self._clean_lock.release()
                    return False
                acquired = True
                return True
            return False
        finally:
            if not cancel_task.done():
                cancel_task.cancel()
            if not acquired:
                if acquire_task.done():
                    self._release_lock_if_acquired(acquire_task)
                else:
                    acquire_task.cancel()
                    acquire_task.add_done_callback(self._release_lock_if_acquired)

    def _make_chunk_runner(
        self, run: _CleanRun
    ) -> Callable[[dict[str, Any]], dict[str, Any]]:
        skip_close_walk_id: str | None = None

        def run_chunk(args: dict[str, Any]) -> dict[str, Any]:
            nonlocal skip_close_walk_id
            if args.get("action") == "close":
                walk_id = args.get("walkId")
                if not isinstance(walk_id, str) or not walk_id:
                    return {"status": "closed"}
                if walk_id == skip_close_walk_id:
                    return {"status": "closed"}
                self._close_walk_handle(walk_id)
                return {"status": "closed"}
            if run.cancel.is_set():
                raise cleanup.FreshnessCancelledError
            prev = self._inflight_chunk
            if prev is not None and not prev.done():
                if not run.wait_done(prev):
                    raise cleanup.FreshnessCancelledError
                if self._inflight_chunk is prev and prev.done():
                    self._inflight_chunk = None
            raw_walk_id = args.get("walkId")
            sent_walk_id = (
                raw_walk_id if isinstance(raw_walk_id, str) and raw_walk_id else None
            )
            future = self._worker.submit(cleanup.FRESHNESS_CHUNK_JOB, args)
            self._inflight_chunk = future
            if not run.wait_done(future):
                if sent_walk_id is not None:
                    skip_close_walk_id = sent_walk_id
                self._close_walk_after(future, sent_walk_id)
                raise cleanup.FreshnessCancelledError
            if self._inflight_chunk is future and future.done():
                self._inflight_chunk = None
            try:
                return future.result()
            except _WORKER_GONE_ERRORS:
                # The worker process (and its in-memory handles) is already gone;
                # skip closing so we do not respawn a worker for a dead handle.
                if sent_walk_id is not None:
                    skip_close_walk_id = sent_walk_id
                raise

        return run_chunk

    def _close_walk_after(
        self, future: Future[dict[str, Any]], sent_walk_id: str | None
    ) -> None:
        """Close any handle left open once an abandoned in-flight chunk ends."""
        done: Future[None] = Future()
        self._inflight_chunk = done

        def _finish(fut: Future[Any]) -> None:
            with suppress(BaseException):
                fut.exception()
            if not done.done():
                done.set_result(None)
            if self._inflight_chunk is done:
                self._inflight_chunk = None

        def _on_chunk_done(chunk_future: Future[dict[str, Any]]) -> None:
            walk_id = _walk_id_to_close(chunk_future, sent_walk_id)
            if walk_id is None:
                _finish(chunk_future)
                return
            try:
                close_fut = self._worker.submit(
                    cleanup.FRESHNESS_CHUNK_JOB, {"action": "close", "walkId": walk_id}
                )
            except Exception:
                logger.debug("Failed to submit freshness walk close", exc_info=True)
                _finish(chunk_future)
                return
            close_fut.add_done_callback(_finish)

        future.add_done_callback(_on_chunk_done)

    def _close_walk_handle(self, walk_id: str) -> None:
        """Best-effort close when no chunk is blocked in flight."""
        try:
            close_fut = self._worker.submit(
                cleanup.FRESHNESS_CHUNK_JOB, {"action": "close", "walkId": walk_id}
            )
        except Exception:
            logger.debug("Failed to submit freshness walk close", exc_info=True)
            return
        self._inflight_chunk = close_fut

        def _clear(fut: Future[Any]) -> None:
            with suppress(BaseException):
                fut.exception()
            if self._inflight_chunk is fut:
                self._inflight_chunk = None

        close_fut.add_done_callback(_clear)
        with suppress(Exception):
            close_fut.result(timeout=1.0)

    def _release_or_handoff_clean_lock(
        self,
        thread_task: asyncio.Task[StorageLeftoversCleanResponse] | None,
        progress: cleanup.CleanProgress,
        home: Path,
    ) -> None:
        if thread_task is None or thread_task.done():
            self._clean_lock.release()
            return

        def _on_thread_done(
            done_task: asyncio.Task[StorageLeftoversCleanResponse],
        ) -> None:
            with suppress(BaseException):
                done_task.exception()
            if progress.removed:
                with suppress(Exception):
                    files.touch_stale_marker(home)
            self._clean_lock.release()

        thread_task.add_done_callback(_on_thread_done)

    async def _clean_leftovers_locked(
        self,
        params: StorageLeftoversCleanParams,
        run: _CleanRun,
        trust_store: TrustedFoldersManager | None = None,
        *,
        notify: Notify,
    ) -> StorageLeftoversCleanResponse:
        thread_task: asyncio.Task[StorageLeftoversCleanResponse] | None = None
        paths = self._paths()
        progress = cleanup.CleanProgress()
        try:
            if self._closed or run.cancel.is_set():
                return StorageLeftoversCleanResponse(cancelled=True)
            relay = _CleanProgressRelay(
                operation_id=run.operation_id,
                loop=asyncio.get_running_loop(),
                publish=self._publish_clean_progress_to(notify),
            )
            had_error = False
            cancelled_task = False
            try:
                effective_trust = (
                    trust_store
                    if trust_store is not None
                    else await asyncio.to_thread(self._trust_store)
                )
                thread_task = asyncio.create_task(
                    asyncio.to_thread(
                        cleanup.clean,
                        cleanup.CleanRequest(
                            worktrees_root=paths.worktrees_root,
                            session_roots=paths.session_roots,
                            worktree_ids=tuple(params.worktree_ids),
                            broken_worktree_ids=tuple(params.broken_worktree_ids),
                            folder_ids=tuple(params.folder_ids),
                            trust_store=effective_trust,
                        ),
                        progress,
                        cancel=run.cancel,
                        on_progress=relay.emit,
                        chunk_runner=self._make_chunk_runner(run),
                    )
                )
                response = await asyncio.shield(thread_task)
            except asyncio.CancelledError:
                cancelled_task = True
                raise
            # Broad: ``clean`` keeps a failing item as ``error``; this is the net
            # for a failure outside one item, such as emptying the trash. What it
            # decided before stands; every other id is kept with ``error``.
            except Exception:
                had_error = True
                logger.warning("Failed to clean up storage leftovers", exc_info=True)
                # Built first: a failing refresh must not lose what went.
                response = _partial_clean(params, progress)
            finally:
                run.mark_cancelled()
                if cancelled_task:
                    relay.abort()
                else:
                    await relay.finish()
        finally:
            self._release_or_handoff_clean_lock(thread_task, progress, paths.home)
        # Refresh on any removal or failure: a failure part way may have changed
        # the disk.
        if had_error or response.removed:
            await self._refresh_after_change()
        return response

    def cancel_clean_leftovers(
        self, params: StorageLeftoversCleanCancelParams, *, owner: object
    ) -> StorageLeftoversCleanCancelResponse:
        """Signal the matching active or queued leftover cleanup to stop."""
        run = self._clean_runs.get((id(owner), params.operation_id))
        if run is None:
            return StorageLeftoversCleanCancelResponse(cancelled=False)
        run.mark_cancelled()
        return StorageLeftoversCleanCancelResponse(cancelled=True)

    def cancel_owner_cleans(self, owner: object) -> None:
        """Cancel every active or queued cleanup started by ``owner``."""
        for run in tuple(self._clean_runs.values()):
            if run.owner is owner:
                run.mark_cancelled()

    def _publish_clean_progress_to(
        self, notify: Notify
    ) -> Callable[[StorageLeftoversCleanProgressParams], Awaitable[None]]:
        async def deliver(params: StorageLeftoversCleanProgressParams) -> None:
            try:
                await notify(STORAGE_LEFTOVERS_CLEAN_PROGRESS, params)
            # Broad: a closed caller channel must not crash the cleanup relay.
            except Exception:
                logger.debug(
                    "Could not deliver storage/leftovers/clean/progress", exc_info=True
                )

        return deliver

    async def _refresh_after_change(self) -> None:
        """A refresh after removals, whose failure never fails the call: the
        items are gone, and the next refresh shows the numbers.
        """
        try:
            await self.refresh(StorageUsageRefreshParams())
        # Broad: the answer must still say what went.
        except Exception:
            logger.warning("Failed to refresh after a storage change", exc_info=True)

    # -- storage/sessions/delete ----------------------------------------------

    def open_session_ids(self, only: set[str] | None = None) -> set[str]:
        """Sessions a live process holds, by their lease, read now; with
        ``only``, just those of them.
        """
        return live.open_sessions(self._paths().session_roots, only=only)

    async def finish_deletes(
        self, deleted: list[str], worktrees: DeletedSessionsWorktrees
    ) -> deletion.Freed:
        """Sizes the worktrees the deletes removed from the last measurement,
        then refreshes.
        """
        snapshot = None if self._cached is None else self._cached.snapshot
        freed = deletion.size_freed(worktrees, snapshot)
        if deleted:
            await self._refresh_after_change()
        return freed

    # -- storage/usage/refresh ------------------------------------------------

    async def refresh(
        self, params: StorageUsageRefreshParams
    ) -> StorageUsageRefreshResponse:
        async with self._refresh_lock:
            return await self._refresh_locked(params)

    async def _refresh_locked(
        self, params: StorageUsageRefreshParams
    ) -> StorageUsageRefreshResponse:
        ask = _Ask(params.full, frozenset(params.wait_for_session_ids))
        home = self._paths().home
        if self._running():
            if ask.waits:
                self._queued = ask if self._queued is None else self._queued.merge(ask)
                if self._queued_scan_id is None:
                    self._queued_scan_id = self._new_scan_id()
                scan_id = self._queued_scan_id
            else:
                # Answered by the scan under way; one more runs if it goes stale.
                self._asked_while_running = True
                scan_id = self._running_scan_id
            return StorageUsageRefreshResponse(
                started=False, reason="already_running", scan_id=scan_id
            )
        if not ask.waits and await asyncio.to_thread(self._fresh, home, params):
            return StorageUsageRefreshResponse(started=False, reason="fresh")
        if not ask.waits:
            # Read before the marker: a result landing after it is the other scan's.
            cache_before = await asyncio.to_thread(files.cache_fingerprint, home)
            if await asyncio.to_thread(self._scan_runs_elsewhere, home):
                return StorageUsageRefreshResponse(
                    started=False,
                    reason="running_elsewhere",
                    scan_id=self._follow_elsewhere(cache_before),
                )
        return StorageUsageRefreshResponse(started=True, scan_id=self._start(ask))

    def _new_scan_id(self) -> int:
        self._last_scan_id += 1
        return self._last_scan_id

    def _scan_runs_elsewhere(self, home: Path) -> bool:
        """The scanning marker, checked against the lock when it claims a scan:
        a crashed scanner's marker, its pid since reused, must not keep every
        later refresh following a scan that is not there.
        """
        if not files.scanning_elsewhere(home, self._owner):
            return False
        lock = files.ScanLock(home, self._owner)
        if not lock.acquire(time.monotonic() + _LOCK_SETTLE_S):
            return True
        files.clear_scanning_marker(home)
        lock.release()
        return False

    def _fresh(self, home: Path, params: StorageUsageRefreshParams) -> bool:
        if params.max_age_ms is None:
            return False
        self._reload_if_newer(home)
        cached = self._cached
        if cached is None:
            return False
        snapshot = cached.snapshot
        if files.stale_marker_ms(home) > snapshot.scan_started_at:
            return False
        return self._clock_ms() - snapshot.measured_at < params.max_age_ms

    def _running(self) -> bool:
        return self._task is not None and not self._task.done()

    def _start(self, ask: _Ask) -> int:
        """The id of the scan started; called under ``_refresh_lock`` only."""
        self._asked_while_running = False
        scan_id = self._new_scan_id()
        self._running_scan_id = scan_id
        self._task = asyncio.create_task(
            self._run_chain(ask, scan_id), name="vibe-storage-scan"
        )
        return scan_id

    async def _run_chain(self, ask: _Ask, scan_id: int) -> None:
        """One scan, then each follow-up asked for while it ran, in this task:
        the task stays running until none is due, so a refresh never sees an
        idle service between a scan and its follow-up and starts another.
        """
        only_if_stale = False
        while True:
            await self._run(ask, scan_id, only_if_stale=only_if_stale)
            # No await from here to the next scan or the end of the task.
            if self._closed:
                return
            queued, self._queued = self._queued, None
            queued_scan_id, self._queued_scan_id = self._queued_scan_id, None
            if queued is not None:
                ask, only_if_stale = queued, False
                scan_id = (
                    queued_scan_id
                    if queued_scan_id is not None
                    else self._new_scan_id()
                )
            elif self._asked_while_running:
                ask, only_if_stale = _Ask(), True
                scan_id = self._new_scan_id()
            else:
                return
            self._asked_while_running = False
            self._running_scan_id = scan_id

    def _stale_now(self) -> bool:
        cached = self._cached
        return cached is not None and (
            files.stale_marker_ms(self._paths().home) > cached.snapshot.scan_started_at
        )

    async def _run(
        self, ask: _Ask, scan_id: int, *, only_if_stale: bool = False
    ) -> None:
        if only_if_stale and not await asyncio.to_thread(self._stale_now):
            # Nothing changed since the scan a refresh joined: its numbers
            # answer this id too, so a caller holding it is not left waiting.
            await self._publish(await self._settled_read(), scan_id=scan_id)
            return
        try:
            await self._run_scan(ask, scan_id)
        except asyncio.CancelledError:
            raise
        # Broad: whatever failed, clients waiting on "refreshing" must hear the end.
        except Exception as exc:
            logger.warning("Storage usage scan failed", exc_info=exc)
            await self._fail("error", scan_id)

    async def _run_scan(self, ask: _Ask, scan_id: int) -> None:
        home = self._paths().home
        await self._publish(await self.read(), scan_id=scan_id)
        cache_before = await asyncio.to_thread(files.cache_fingerprint, home)
        lock = files.ScanLock(home, self._owner)
        # A plain refresh still rides out a momentary holder (a refresh
        # checking a stale marker) before following a scan elsewhere.
        wait = self._lock_wait_s if ask.waits else _LOCK_SETTLE_S
        deadline = time.monotonic() + wait
        held = await asyncio.to_thread(
            lock.acquire, deadline, cancelled=lambda: self._closed
        )
        if not held:
            if ask.waits:
                await self._fail("lock_timeout", scan_id)
            else:
                # The other process's result answers this scan's callers.
                self._follow_elsewhere(cache_before, scan_id)
            return
        try:
            await asyncio.to_thread(lock.mark_scanning)
            finished = await self._scan_holding_lock(home, ask, scan_id)
        finally:
            await asyncio.to_thread(lock.release)
        # After the release: a client acting on the result finds no scan running.
        if finished is not None:
            await self._publish(
                finished.response, complete=finished.complete, scan_id=scan_id
            )
            self._telemetry.scan_finished(finished.response, finished.scan)

    async def _scan_holding_lock(
        self, home: Path, ask: _Ask, scan_id: int
    ) -> _Finished | None:
        complete = True
        if ask.wait_for:
            folders = await asyncio.to_thread(
                finished_worktrees, ask.wait_for, self._paths().worktrees_root
            )
            complete = await asyncio.to_thread(
                wait_until_gone, folders, self._removal_wait_s, lambda: self._closed
            )
        await asyncio.to_thread(self._reload_if_newer, home)
        previous = Previous.from_cache(
            None if self._cached is None else self._cached.document
        )
        paths = self._paths()
        trusted_folders = await asyncio.to_thread(
            lambda: self._trust_store().persisted_decisions()
        )
        request = ScanRequest(
            home=paths.home,
            worktrees_root=paths.worktrees_root,
            session_roots=paths.session_roots,
            now_ms=self._clock_ms(),
            time_limit_s=self._time_limit_s,
            full=ask.full,
            allow_daily_full=not ask.wait_for,
            previous=previous,
            submitted_at=time.time(),
            trusted_folders=trusted_folders,
        )
        try:
            # Bounds the lock's hold: the budget starts when the worker picks
            # the job up and is checked between folders only. The worker's
            # walk may go on; its result is dropped.
            async with asyncio.timeout(self._time_limit_s + self._scan_margin_s):
                document = await self._worker.run(SCAN_JOB, request.to_args())
        except TimeoutError:
            await self._fail("timeout", scan_id)
            return None
        except BackgroundWorkerError as exc:
            logger.warning("Storage usage scan failed", exc_info=exc)
            await self._fail("error", scan_id)
            return None
        try:
            written = await asyncio.to_thread(files.write_cache, home, document)
        except OSError as exc:
            logger.warning("Storage usage scan failed", exc_info=exc)
            await self._fail("error", scan_id)
            return None
        self._failed = False
        self._adopt(document, written)
        response = await self.read()
        if response.status == "refreshing":
            response = response.model_copy(update={"status": document["status"]})
        return _Finished(response, complete, ScanOutcome.from_document(document))

    async def _settled_read(self) -> StorageUsageReadResponse:
        response = await self.read()
        if response.status != "refreshing":
            return response
        return response.model_copy(
            update={"status": self._settled_status(self._cached)}
        )

    async def _fail(self, reason: str, scan_id: int) -> None:
        self._failed = True
        logger.info("Storage usage scan did not run: %s", reason)
        response = await self.read()
        await self._publish(
            response.model_copy(update={"status": "failed"}), scan_id=scan_id
        )
        self._telemetry.scan_failed(response)

    def _follow_elsewhere(
        self, cache_before: files.CacheFingerprint | None, scan_id: int | None = None
    ) -> int:
        """Forward the other process's result once its lock is released; the
        id that result carries. One follower at a time: a caller arriving
        while one runs gets its id, and a scan of ours that found the lock
        held (``scan_id``) gets the result under its own id as well.

        The result is ``failed`` when no cache other than ``cache_before``
        (the one there before following) landed: the other scan failed,
        outlasted the wait, or never started.
        """
        if self._follower is not None and not self._follower.done():
            if scan_id is None:
                return self._follower_scan_ids[0]
            self._follower_scan_ids.append(scan_id)
            return scan_id
        follower_scan_id = self._new_scan_id() if scan_id is None else scan_id
        self._follower_scan_ids = [follower_scan_id]

        async def follow() -> None:
            home = self._paths().home
            response = await self.read()
            await self._publish(
                response.model_copy(update={"status": "refreshing"}),
                scan_id=follower_scan_id,
            )
            # Watches the marker, never the lock: only a process about to
            # scan takes it, so following cannot block a scan from starting.
            started = time.monotonic()
            deadline = started + self._lock_wait_s
            while not self._closed and time.monotonic() < deadline:
                if not await asyncio.to_thread(
                    files.scanning_elsewhere, home, self._owner
                ) and (
                    # A holder writes its marker just after taking the lock.
                    time.monotonic() - started >= _LOCK_SETTLE_S
                    or await asyncio.to_thread(_cache_landed, home, cache_before)
                ):
                    break
                await asyncio.sleep(_FOLLOW_POLL_S)
            # Settled: a scan of ours started meanwhile has its own id.
            result = await self._settled_read()
            if not await asyncio.to_thread(_cache_landed, home, cache_before):
                result = result.model_copy(update={"status": "failed"})
            # Until none is left: an id handed out while the result is read or
            # published still gets it, since this follower is still running.
            answered = 0
            while answered < len(self._follower_scan_ids):
                scan = self._follower_scan_ids[answered]
                answered += 1
                await self._publish(result, scan_id=scan)

        self._follower = asyncio.create_task(follow(), name="vibe-storage-follow")
        return follower_scan_id

    async def _publish(
        self,
        response: StorageUsageReadResponse,
        *,
        complete: bool = True,
        scan_id: int | None = None,
    ) -> None:
        self._event_id += 1
        params = StorageUsageUpdatedParams(
            **{name: getattr(response, name) for name in type(response).model_fields},
            event_id=self._event_id,
            complete=complete,
            scan_id=scan_id,
        )
        for notify in tuple(self._listeners.values()):
            try:
                await notify(STORAGE_USAGE_UPDATED, params)
            # Broad: one closed channel must not keep the others from the result.
            except Exception:
                logger.debug("Could not deliver storage/usage/updated", exc_info=True)

    def _paths(self) -> _Paths:
        """Resolved alike, so a folder under a symlinked home matches its owner."""
        roots = [self._default_session_root(), *sorted(self._extra_roots)]
        unique: dict[Path, None] = {}
        for root in roots:
            unique.setdefault(root.resolve(), None)
        return _Paths(
            home=self._home().resolve(),
            worktrees_root=self._worktrees_root().resolve(),
            session_roots=tuple(unique),
        )


@dataclass(slots=True)
class _CleanRun:
    operation_id: str
    owner: object
    cancel: threading.Event = field(default_factory=threading.Event)
    cancel_async: asyncio.Event = field(default_factory=asyncio.Event)
    _wait_cond: threading.Condition = field(default_factory=threading.Condition)

    def mark_cancelled(self) -> None:
        self.cancel.set()
        self.cancel_async.set()
        with self._wait_cond:
            self._wait_cond.notify_all()

    def wait_done(self, future: Future[Any]) -> bool:
        """Wait for ``future`` to finish or cancellation, ignoring its outcome."""
        if self.cancel.is_set():
            return False
        done = False

        def _wake(_fut: Future[Any]) -> None:
            nonlocal done
            with self._wait_cond:
                done = True
                self._wait_cond.notify_all()

        future.add_done_callback(_wake)
        with self._wait_cond:
            while not done and not self.cancel.is_set():
                self._wait_cond.wait()
        return not self.cancel.is_set()


_WORKER_GONE_ERRORS = (
    BackgroundWorkerDiedError,
    BackgroundWorkerClosedError,
    BackgroundWorkerOutdatedError,
)


def _walk_id_to_close(
    chunk_future: Future[dict[str, Any]], sent_walk_id: str | None
) -> str | None:
    if chunk_future.cancelled():
        return sent_walk_id
    exc = chunk_future.exception()
    if exc is not None:
        return None if isinstance(exc, _WORKER_GONE_ERRORS) else sent_walk_id
    result = chunk_future.result()
    if isinstance(result, dict):
        status = result.get("status")
        if status == "more":
            returned = result.get("walkId")
            if isinstance(returned, str) and returned:
                return returned
            return sent_walk_id
        if status in {"changed", "unchanged"}:
            return None
    return sent_walk_id


class _CleanProgressRelay:
    """Coalesces thread-emitted cleanup progress onto the event loop."""

    def __init__(
        self,
        *,
        operation_id: str,
        loop: asyncio.AbstractEventLoop,
        publish: Callable[[StorageLeftoversCleanProgressParams], Awaitable[None]],
    ) -> None:
        self._operation_id = operation_id
        self._loop = loop
        self._publish = publish
        self._pending: StorageLeftoversCleanProgressParams | None = None
        self._task: asyncio.Task[None] | None = None
        self._closed = False

    def emit(self, event: cleanup.CleanProgressEvent) -> None:
        with suppress(RuntimeError):
            self._loop.call_soon_threadsafe(self._schedule, event)

    def _schedule(self, event: cleanup.CleanProgressEvent) -> None:
        if self._closed:
            return
        self._pending = StorageLeftoversCleanProgressParams(
            operation_id=self._operation_id,
            phase=event.phase,
            item_index=event.item_index,
            item_count=event.item_count,
            item_id=event.item_id,
            entries_checked=event.entries_checked,
            removed_count=event.removed_count,
            kept_count=event.kept_count,
        )
        if self._task is None:
            self._task = asyncio.create_task(
                self._flush(), name="vibe-storage-clean-progress"
            )

    async def _flush(self) -> None:
        try:
            while self._pending is not None:
                current = self._pending
                self._pending = None
                await self._publish(current)
        finally:
            self._task = None

    def abort(self) -> None:
        self._closed = True
        self._pending = None
        if self._task is not None:
            self._task.cancel()

    async def finish(self) -> None:
        await asyncio.sleep(0)
        self._closed = True
        if self._task is not None:
            await self._task


def _partial_clean(
    params: StorageLeftoversCleanParams, progress: cleanup.CleanProgress
) -> StorageLeftoversCleanResponse:
    removed = list(dict.fromkeys(progress.removed))
    kept = list(progress.kept)
    if not progress.cancelled:
        decided = set(removed) | {item.id for item in kept}
        for item in dict.fromkeys([
            *params.worktree_ids,
            *params.broken_worktree_ids,
            *params.folder_ids,
        ]):
            if item not in decided:
                kept.append(StorageLeftoverKept(id=item, reason="error"))
    return StorageLeftoversCleanResponse(
        removed=removed, kept=kept, cancelled=progress.cancelled
    )


def _cache_landed(home: Path, before: files.CacheFingerprint | None) -> bool:
    """Whether a cache other than ``before`` is there."""
    fingerprint = files.cache_fingerprint(home)
    return fingerprint is not None and fingerprint != before


@dataclass(frozen=True, slots=True)
class _Paths:
    home: Path
    worktrees_root: Path
    session_roots: tuple[Path, ...]


__all__ = [
    "LOCK_WAIT_S",
    "REMOVAL_WAIT_S",
    "SCAN_MARGIN_S",
    "TIME_LIMIT_S",
    "StorageUsageService",
]
