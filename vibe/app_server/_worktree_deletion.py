"""The worktrees of deleted sessions: the app server's one rule on delete.

After ``session/delete`` (and each session ``storage/sessions/delete``
deletes), every worktree whose claim names a deleted session goes through
the same reap as an archive and the startup sweep
(``ManagedWorktree.reap_if_finished`` with ``session_finished``): it is
removed once every session the claim names is deleted or archived, and
none holds it. Its state is snapshotted to
``refs/vibe/reaped/<name>-<sha>`` first (``<sha>`` the commit's first 12
hex digits, so a later worktree of the same name never overwrites it);
while an archived session is left to come back to it, a recovery record
lets that session restore it. An active co-claimant keeps it, which is
expected and not reported.

A worktree removed earlier while an archived session was left has no claim
record any more, only that recovery record; once the last session it names
is deleted, the record goes too, freeing the name. The snapshot ref stays.
A recovery record written before it named its sessions is left alone.

Best effort: a worktree that cannot be removed is reported kept with a
reason, never an error for the delete itself.
"""

from __future__ import annotations

from collections.abc import Callable, Collection
from dataclasses import dataclass, field
from pathlib import Path

from vibe.app_server._storage_usage.files import touch_stale_marker
from vibe.app_server._worktree_finished import session_finished
from vibe.app_server.protocol import StorageLeftoverKeptReason
from vibe.core.git.worktree import (
    BrokenCheckoutError,
    ManagedWorktree,
    WorktreeReleaseOutcome,
)
from vibe.core.git.worktree.record import WorktreeClaim
from vibe.core.trusted_folders import TrustedFoldersManager
from vibe.observability.logging import logger


@dataclass(frozen=True, slots=True)
class KeptWorktree:
    id: str
    reason: StorageLeftoverKeptReason


@dataclass(slots=True)
class DeletedSessionsWorktrees:
    """By ``<bucket>/<name>``: the worktrees removed, and those kept with why."""

    removed: list[str] = field(default_factory=list)
    kept: list[KeptWorktree] = field(default_factory=list)


def remove_deleted_sessions_worktrees(
    deleted_ids: Collection[str],
    trust_store: TrustedFoldersManager | None = None,
    *,
    finished: Callable[[Path], bool] = session_finished,
) -> DeletedSessionsWorktrees:
    """Reap each worktree whose claim names one of ``deleted_ids``, by
    session folder name. Blocking: call it in a thread from async code.
    Never raises for one worktree.
    """
    result = DeletedSessionsWorktrees()
    wanted = set(deleted_ids)
    if not wanted:
        return result
    for claim in WorktreeClaim.all():
        item = f"{claim.bucket}/{claim.name}"
        try:
            record = claim.read()
            recovery = claim.read_recovery() if record is None else None
        # Broad: one claim failing to read must not keep the others.
        except Exception:
            logger.warning("Failed to read worktree claim %s", item, exc_info=True)
            continue
        managed = ManagedWorktree(claim=claim)
        if record is None:
            if recovery is not None and _names(recovery.session_dirs, wanted):
                _forget_recovery(managed, item)
            continue
        if not _names(record.session_dirs, wanted):
            continue
        reason = _reap(managed, item, trust_store, finished)
        if reason is None:
            result.removed.append(item)
        elif reason != "claimed":
            # "claimed": another session, still active, uses it; expected.
            result.kept.append(KeptWorktree(item, reason))
    if result.removed:
        touch_stale_marker()
        # Broad: the worktrees are already gone; the answer must say so.
        try:
            ManagedWorktree.empty_trash()
        except Exception:
            logger.warning("Failed to empty the worktree trash", exc_info=True)
    return result


def _names(session_dirs: Collection[Path], wanted: set[str]) -> bool:
    return any(folder.name in wanted for folder in session_dirs)


def _forget_recovery(managed: ManagedWorktree, item: str) -> None:
    """Drop a removed worktree's recovery record if no session it names is
    left; never raises.
    """
    try:
        managed.forget_orphaned_recovery()
    # Broad: one record failing must not keep the others.
    except Exception:
        logger.warning("Failed to forget recovery of %s", item, exc_info=True)


def _reap(  # noqa: PLR0911 - one return per kept reason
    managed: ManagedWorktree,
    item: str,
    trust_store: TrustedFoldersManager | None,
    finished: Callable[[Path], bool],
) -> StorageLeftoverKeptReason | None:
    """None once the worktree is gone; else why it stays."""
    try:
        release = managed.reap_if_finished(finished, trust_store=trust_store)
    except BrokenCheckoutError as exc:
        logger.warning("Keeping worktree %s: broken checkout (%s)", item, exc)
        return "error"
    # Broad: one worktree failing must not keep the others.
    except Exception:
        logger.warning("Failed to remove worktree %s", item, exc_info=True)
        return "error"
    if release is None:
        # A session the claim names is neither deleted nor archived.
        return "claimed"
    match release.outcome:
        case WorktreeReleaseOutcome.REMOVED | WorktreeReleaseOutcome.NOT_FOUND:
            return None
        case WorktreeReleaseOutcome.KEPT_IN_USE | WorktreeReleaseOutcome.KEPT_CANCELLED:
            return "in_use"
        case WorktreeReleaseOutcome.KEPT_DIRTY:
            return "kept_dirty"
        case _:
            # The claim may be gone all the same, removed by another process.
            return None if managed.claim.read() is None else "unsafe"


__all__ = [
    "DeletedSessionsWorktrees",
    "KeptWorktree",
    "remove_deleted_sessions_worktrees",
]
