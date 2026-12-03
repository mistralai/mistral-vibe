"""Worktree housekeeping, run in the background worker process.

``worktree_jobs`` is the job set the app server's ``WorktreeHousekeeping``
registers: reaps of finished or stale unattached worktrees, the sweep of
every reap candidate and of the trash, and retention pruning.
"""

from __future__ import annotations

from collections.abc import Callable, Iterable
from pathlib import Path
import threading
from typing import Any

from vibe.app_server._background_worker_process import Job, JobSet
from vibe.app_server._storage_usage.files import touch_stale_marker
from vibe.app_server._worktree_finished import (
    active_session_places,
    session_finished,
    unattached_worktree_finished,
    worktree_referenced_by_places,
)
from vibe.core.git.worktree import (
    BrokenCheckoutError,
    ManagedWorktree,
    WorktreeReleaseOutcome,
)
from vibe.core.trusted_folders import TrustedFoldersManager, trusted_folders_manager
from vibe.observability.logging import logger

# None: every reap candidate (joined, reap_requested, or stale unattached).
type _Work = Path | None
type _PendingItem = tuple[TrustedFoldersManager, tuple[Path, ...] | None]

_RETRY_DELAYS = (5.0, 30.0, 120.0)


class WorktreeCleanup:
    def __init__(
        self,
        session_finished: Callable[[Path], bool] = session_finished,
        retry_delays: tuple[float, ...] = _RETRY_DELAYS,
        *,
        trust_store: TrustedFoldersManager | None = None,
    ) -> None:
        self._trust_store = trust_store or trusted_folders_manager
        self._session_finished = session_finished
        self._retry_delays = retry_delays
        self._condition = threading.Condition()
        self._pending: dict[_Work, _PendingItem] = {}
        self._busy = False
        self._worker: threading.Thread | None = None
        self._failures: dict[Path, int] = {}
        self._retries: dict[Path, threading.Timer] = {}

    def schedule(
        self,
        cwd: Path,
        *,
        trust_store: TrustedFoldersManager | None = None,
        session_roots: Iterable[Path] | None = None,
    ) -> None:
        managed = ManagedWorktree.at(cwd)
        if managed is None:
            return
        record = managed.claim.read()
        if record is None or not managed.is_reap_candidate(record):
            return
        self._enqueue(managed.root, trust_store, session_roots)

    def sweep(
        self,
        *,
        trust_store: TrustedFoldersManager | None = None,
        session_roots: Iterable[Path] | None = None,
    ) -> None:
        self._enqueue(None, trust_store, session_roots)

    def prune(
        self,
        limit: int,
        *,
        trust_store: TrustedFoldersManager | None = None,
        session_roots: Iterable[Path] | None = None,
    ) -> int:
        roots = None if session_roots is None else tuple(session_roots)
        # Scan saved sessions once outside worktree_prune_lock().
        places = active_session_places(roots)
        removed = ManagedWorktree.prune(
            limit,
            self._session_finished,
            trust_store=(trust_store or self._trust_store).for_session(),
            unattached_finished=lambda root: (
                not worktree_referenced_by_places(root, places)
            ),
        )
        if removed:
            # A scan that still counted the folders now reads stale.
            touch_stale_marker()
        return removed

    def wait_idle(self, timeout: float) -> bool:
        with self._condition:
            return self._condition.wait_for(
                lambda: not self._pending and not self._busy and not self._retries,
                timeout,
            )

    def _enqueue(
        self,
        work: _Work,
        trust_store: TrustedFoldersManager | None = None,
        session_roots: Iterable[Path] | None = None,
    ) -> None:
        with self._condition:
            # Every queued/background operation drops temporary grants, even
            # when scheduled by a live session or an injected host manager.
            self._pending[work] = (
                (trust_store or self._trust_store).for_session(),
                None if session_roots is None else tuple(session_roots),
            )
            if self._worker is not None:
                return
            self._worker = threading.Thread(
                target=self._run, name="vibe-worktree-cleanup", daemon=True
            )
            self._worker.start()

    def _run(self) -> None:
        while True:
            with self._condition:
                if not self._pending:
                    self._worker = None
                    self._condition.notify_all()
                    return
                work = next(iter(self._pending))
                trust_store, session_roots = self._pending.pop(work)
                self._busy = True
            try:
                if work is None:
                    ManagedWorktree.empty_trash()
                for managed in self._targets(work):
                    if not self._complete(
                        managed, trust_store=trust_store, session_roots=session_roots
                    ):
                        self._retry_later(managed.root, trust_store, session_roots)
                        continue
                    with self._condition:
                        self._failures.pop(managed.root, None)
            # Broad: an escaping error would end the worker with work queued.
            except Exception as exc:
                logger.warning("Worktree cleanup failed", exc_info=exc)
            finally:
                with self._condition:
                    self._busy = False
                    self._condition.notify_all()

    @staticmethod
    def _targets(work: _Work) -> tuple[ManagedWorktree, ...]:
        if work is None:
            return ManagedWorktree.reap_candidates()
        managed = ManagedWorktree.at(work)
        return () if managed is None else (managed,)

    def _complete(
        self,
        managed: ManagedWorktree,
        *,
        trust_store: TrustedFoldersManager,
        session_roots: tuple[Path, ...] | None = None,
    ) -> bool:
        if managed.marked_unremovable(trust_store, allow_empty_broken=True):
            return True
        # Broad: an escaping error would end the worker with work queued.
        try:
            release = managed.reap_if_finished(
                self._session_finished,
                trust_store=trust_store,
                unattached_finished=lambda root: unattached_worktree_finished(
                    root, session_roots
                ),
            )
        except BrokenCheckoutError as exc:
            managed.mark_broken(exc)
            return True
        except Exception as exc:
            logger.warning(
                "Keeping worktree %s for now: its reap failed",
                managed.root,
                exc_info=exc,
            )
            return False
        if release is None:
            return True
        logger.info("Reap of worktree %s finished: %s", managed.root, release.outcome)
        if release.outcome is WorktreeReleaseOutcome.REMOVED:
            # A scan that still counted the folder now reads stale.
            touch_stale_marker()
        if release.untrusted_repo_root is not None:
            managed.mark_untrusted(release.untrusted_repo_root)
            return True
        # Only a failed snapshot can succeed on retry.
        return release.outcome is not WorktreeReleaseOutcome.KEPT_DIRTY

    def _retry_later(
        self,
        root: Path,
        trust_store: TrustedFoldersManager,
        session_roots: tuple[Path, ...] | None,
    ) -> None:
        with self._condition:
            if root in self._retries:
                return
            attempt = self._failures.get(root, 0)
            if attempt >= len(self._retry_delays):
                self._failures.pop(root, None)
                logger.warning(
                    "Giving up on worktree %s until its next release or startup", root
                )
                return
            self._failures[root] = attempt + 1
            timer = threading.Timer(
                self._retry_delays[attempt],
                self._retry,
                args=(root, trust_store, session_roots),
            )
            timer.daemon = True
            self._retries[root] = timer
            timer.start()

    def _retry(
        self,
        root: Path,
        trust_store: TrustedFoldersManager,
        session_roots: tuple[Path, ...] | None,
    ) -> None:
        with self._condition:
            self._retries.pop(root, None)
            self._enqueue(root, trust_store, session_roots)


def worktree_jobs(cleanup: WorktreeCleanup | None = None) -> JobSet:
    cleanup = cleanup or WorktreeCleanup()

    def trust(args: dict[str, Any]) -> TrustedFoldersManager:
        return TrustedFoldersManager.from_decisions(args["trust"])

    def roots(args: dict[str, Any]) -> tuple[Path, ...] | None:
        raw = args.get("session_roots")
        return tuple(Path(item) for item in raw) if raw else None

    def reap(args: dict[str, Any]) -> None:
        cleanup.schedule(
            Path(args["cwd"]), trust_store=trust(args), session_roots=roots(args)
        )

    def sweep(args: dict[str, Any]) -> None:
        cleanup.sweep(trust_store=trust(args), session_roots=roots(args))

    def prune(args: dict[str, Any]) -> int:
        return cleanup.prune(
            args["limit"], trust_store=trust(args), session_roots=roots(args)
        )

    def wait_idle(args: dict[str, Any]) -> bool:
        return cleanup.wait_idle(args["timeout"])

    return {
        # Reap and sweep only queue: inline, so a later prune or wait sees them.
        "worktrees.reap": Job(reap, inline=True),
        "worktrees.sweep": Job(sweep, inline=True),
        "worktrees.prune": Job(prune),
        "worktrees.wait_idle": Job(wait_idle),
    }


__all__ = ["WorktreeCleanup", "worktree_jobs"]
