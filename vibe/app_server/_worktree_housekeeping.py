"""Worktree housekeeping as the app server asks for it, run by the worker.

Reaps, sweeps and retention pruning run in the housekeeping worker process
(``_worktree_cleanup.worktree_jobs``); this side only names the work. The
worker remembers queued reaps and their retries, so a worker that died is
swept once restarted.
"""

from __future__ import annotations

import asyncio
from concurrent.futures import Future, InvalidStateError
from contextlib import suppress
from dataclasses import dataclass, field
from pathlib import Path
import threading
from typing import Any

from vibe.app_server._background_worker import BackgroundWorker
from vibe.app_server._worktree_cleanup import worktree_jobs
from vibe.app_server._worktree_finished import configured_session_root
from vibe.core.git.worktree import ManagedWorktree
from vibe.core.git.worktree.record import CLAIMS_DIR_NAME, TRASH_DIR_NAME
from vibe.core.paths import SESSION_LOG_DIR, WORKTREES_DIR
from vibe.core.trusted_folders import TrustedFoldersManager, trusted_folders_manager
from vibe.observability.logging import logger

# Imported, not only named, so a frozen build bundles the module the worker loads.
_JOBS = f"{worktree_jobs.__module__}:{worktree_jobs.__name__}"
STARTUP_SWEEP_DELAY_S = 45.0


@dataclass(slots=True)
class _Prune:
    limit: int
    trust: dict[str, list[str]]
    session_roots: list[str]
    future: Future[int] = field(default_factory=Future)


class WorktreeHousekeeping:
    def __init__(
        self,
        worker: BackgroundWorker,
        *,
        trust_store: TrustedFoldersManager | None = None,
    ) -> None:
        self._worker = worker
        self._trust_store = trust_store or trusted_folders_manager
        self._lock = threading.Lock()
        self._extra_session_roots: set[Path] = set()
        self._running: _Prune | None = None
        self._next: _Prune | None = None
        self._used = False
        self._closed = False
        self._startup_sweep: (
            tuple[asyncio.AbstractEventLoop, asyncio.Task[None]] | None
        ) = None
        self._startup_sweep_cancelled = False
        worker.add_jobs(_JOBS, after_restart=self.sweep, is_idle=self._is_worker_idle)

    def add_session_root(self, root: Path) -> None:
        resolved = root.expanduser().resolve()
        with self._lock:
            self._extra_session_roots.add(resolved)

    def _is_worker_idle(self, _worker: BackgroundWorker) -> bool:
        with self._lock:
            if not self._used:
                return True
        return self.wait_idle(0.0)

    def schedule_startup_sweep(self, *, delay_s: float | None = None) -> None:
        delay = STARTUP_SWEEP_DELAY_S if delay_s is None else delay_s
        loop = asyncio.get_running_loop()
        with self._lock:
            if self._closed or (
                self._startup_sweep is not None and not self._startup_sweep[1].done()
            ):
                return
            self._startup_sweep_cancelled = False
            task = loop.create_task(self._run_startup_sweep(delay))
            self._startup_sweep = (loop, task)

    async def _run_startup_sweep(self, delay: float) -> None:
        current = asyncio.current_task()
        try:
            if delay > 0:
                await asyncio.sleep(delay)
            if not await asyncio.to_thread(has_managed_worktrees):
                return
            with self._lock:
                if (
                    self._closed
                    or self._startup_sweep_cancelled
                    or self._startup_sweep is None
                    or self._startup_sweep[1] is not current
                ):
                    return
                self._startup_sweep = None
            self.sweep()
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.warning("Deferred worktree startup sweep failed", exc_info=True)
        finally:
            with self._lock:
                if (
                    self._startup_sweep is not None
                    and self._startup_sweep[1] is current
                ):
                    self._startup_sweep = None

    def _cancel_startup_sweep(self) -> None:
        with self._lock:
            self._startup_sweep_cancelled = True
            pending = self._startup_sweep
        if pending is None:
            return
        loop, task = pending
        try:
            current = asyncio.get_running_loop()
        except RuntimeError:
            current = None
        if current is loop:
            task.cancel()
        elif not loop.is_closed():
            with suppress(RuntimeError):
                loop.call_soon_threadsafe(task.cancel)

    async def close(self) -> None:
        with self._lock:
            self._closed = True
            self._startup_sweep_cancelled = True
            pending = self._startup_sweep
        if pending is None:
            return
        _loop, task = pending
        task.cancel()
        with suppress(asyncio.CancelledError):
            await task

    def schedule_reap(
        self, cwd: Path, *, trust_store: TrustedFoldersManager | None = None
    ) -> None:
        if ManagedWorktree.at(cwd) is None:
            return
        self._post("worktrees.reap", {"cwd": str(cwd)}, trust_store)

    def sweep(self, *, trust_store: TrustedFoldersManager | None = None) -> None:
        self._cancel_startup_sweep()
        self._post("worktrees.sweep", {}, trust_store)

    async def prune(
        self, limit: int, *, trust_store: TrustedFoldersManager | None = None
    ) -> int:
        """Remove the oldest worktrees over ``limit``; how many it removed.

        A request made while a prune runs joins the one after it, which every
        request made meanwhile shares: it still sees what changed before it
        was made, and a burst of requests costs two prunes, not one each.
        """
        trust = self._trust(trust_store)
        roots = self._session_roots()
        with self._lock:
            self._used = True
            if self._next is None:
                self._next = _Prune(limit, trust, roots)
            else:
                self._next.limit, self._next.trust, self._next.session_roots = (
                    limit,
                    trust,
                    roots,
                )
            prune = self._next
            start = self._running is None
        if start:
            self._start_next()
        # Shielded: the prune is shared, so one caller giving up must not
        # cancel it for the others.
        return await asyncio.shield(asyncio.wrap_future(prune.future))

    def wait_idle(self, timeout: float) -> bool:
        with self._lock:
            if not self._used:
                return True
        idle: Future[Any] = self._worker.submit(
            "worktrees.wait_idle", {"timeout": timeout}
        )
        return bool(idle.result(timeout + 5))

    def _start_next(self) -> None:
        with self._lock:
            prune = self._next
            if prune is None or self._running is not None:
                return
            self._next = None
            self._running = prune
        job = self._worker.submit(
            "worktrees.prune",
            {
                "limit": prune.limit,
                "trust": prune.trust,
                "session_roots": prune.session_roots,
            },
        )

        def settle(done: Future[Any]) -> None:
            with self._lock:
                self._running = None
            try:
                error = done.exception()
                if error is not None:
                    prune.future.set_exception(error)
                else:
                    prune.future.set_result(done.result())
            except InvalidStateError:
                pass
            finally:
                self._start_next()

        job.add_done_callback(settle)

    def _post(
        self, job: str, args: dict[str, Any], trust_store: TrustedFoldersManager | None
    ) -> None:
        roots = self._session_roots()
        with self._lock:
            self._used = True
        self._worker.post(
            job, {**args, "trust": self._trust(trust_store), "session_roots": roots}
        )

    def _session_roots(self) -> list[str]:
        with self._lock:
            extra = sorted(self._extra_session_roots)
        unique: dict[Path, None] = {SESSION_LOG_DIR.path.resolve(): None}
        if configured := configured_session_root():
            unique.setdefault(configured, None)
        for root in extra:
            unique.setdefault(root, None)
        return [str(root) for root in unique]

    def _trust(self, trust_store: TrustedFoldersManager | None) -> dict[str, list[str]]:
        # Persisted decisions only: a session's temporary grant never
        # authorizes background work, as before the move.
        return (trust_store or self._trust_store).persisted_decisions()


def has_managed_worktrees() -> bool:
    """Whether there is anything a sweep could do: a process that never made
    a worktree starts no worker.
    """
    root = WORKTREES_DIR.path
    try:
        if any(entry.is_dir() for entry in (root / CLAIMS_DIR_NAME).iterdir()):
            return True
    except OSError:
        pass
    try:
        return any((root / TRASH_DIR_NAME).iterdir())
    except OSError:
        return False


__all__ = ["STARTUP_SWEEP_DELAY_S", "WorktreeHousekeeping", "has_managed_worktrees"]
