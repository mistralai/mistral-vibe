"""What every read computes fresh: the disk, which sessions are open, and the
archive suggestion that follows from both.
"""

from __future__ import annotations

from collections.abc import Collection, Iterable
from pathlib import Path
import shutil

from vibe.app_server.protocol import (
    StorageDiskSpace,
    StorageSessionSuggestion,
    StorageUsageSnapshot,
    StorageWorktreeUsage,
)
from vibe.core.session.session_lease import held_session_ids

LOW_DISK_CAP_BYTES = 20 * 10**9
LOW_DISK_SHARE = 0.10
SUGGEST_AFTER_DAYS = 30
_DAY_MS = 24 * 60 * 60 * 1000


def low_disk_threshold(total_bytes: int) -> int:
    """The lower of 10% of the disk and 20 GB."""
    return min(int(total_bytes * LOW_DISK_SHARE), LOW_DISK_CAP_BYTES)


def disk_space(path: Path, now_ms: int) -> StorageDiskSpace:
    """The disk holding ``path``, or its nearest existing parent."""
    while not path.exists() and path.parent != path:
        path = path.parent
    try:
        usage = shutil.disk_usage(path)
    except OSError:
        return StorageDiskSpace(read_at=now_ms)
    threshold = low_disk_threshold(usage.total)
    return StorageDiskSpace(
        total_bytes=usage.total,
        free_bytes=usage.free,
        low_threshold_bytes=threshold,
        is_low=usage.free < threshold,
        read_at=now_ms,
    )


def open_sessions(
    roots: Iterable[Path], only: Collection[str] | None = None
) -> set[str]:
    """Sessions whose lease a live process holds, in any of the stores at
    ``roots``; with ``only``, just those of them, probing only their leases.
    ``held_session_ids`` fails toward held: such a session is never suggested
    for archiving or deleted as closed.
    """
    found: set[str] = set()
    for root in roots:
        found.update(held_session_ids(root, only=only))
    return found


def archive_suggestion(
    snapshot: StorageUsageSnapshot,
    open_ids: set[str],
    never_suggested: set[str],
    now_ms: int,
) -> StorageSessionSuggestion:
    """Sessions not archived, not open, idle for 30 days or more, and the space
    archiving them all would free: each worktree whose every session would then
    be archived. Histories stay, so they never count.
    """
    cutoff = now_ms - SUGGEST_AFTER_DAYS * _DAY_MS
    suggested = [
        row.session_id
        for row in snapshot.sessions
        if not row.archived
        and row.session_id not in open_ids
        and row.session_id not in never_suggested
        and row.last_activity_at <= cutoff
    ]
    chosen = set(suggested)
    archived = {row.session_id for row in snapshot.sessions if row.archived}
    freed = [
        worktree
        for worktree in snapshot.worktrees
        if not worktree.leftover
        and worktree.session_ids
        and all(item in chosen or item in archived for item in worktree.session_ids)
        and any(item in chosen for item in worktree.session_ids)
    ]
    reclaimable, at_least = _sum_sizes(freed)
    return StorageSessionSuggestion(
        inactive_days=SUGGEST_AFTER_DAYS,
        session_ids=suggested,
        reclaimable_bytes=reclaimable,
        reclaimable_at_least=at_least,
    )


def delete_suggestion(
    snapshot: StorageUsageSnapshot,
    open_ids: set[str],
    never_suggested: set[str],
    now_ms: int,
) -> StorageSessionSuggestion:
    """Archived sessions not open and idle for 30 days or more, and the space
    deleting them all would free: their histories, and each worktree whose
    every session is then deleted or archived, as a delete removes it.
    """
    cutoff = now_ms - SUGGEST_AFTER_DAYS * _DAY_MS
    rows = [
        row
        for row in snapshot.sessions
        if row.archived
        and row.session_id not in open_ids
        and row.session_id not in never_suggested
        and row.last_activity_at <= cutoff
    ]
    chosen = {row.session_id for row in rows}
    worktrees, at_least = _sum_sizes(_freed_worktrees(snapshot, chosen))
    return StorageSessionSuggestion(
        inactive_days=SUGGEST_AFTER_DAYS,
        session_ids=[row.session_id for row in rows],
        reclaimable_bytes=sum(row.history_bytes for row in rows) + worktrees,
        reclaimable_at_least=at_least,
    )


def delete_bytes(snapshot: StorageUsageSnapshot, session_id: str) -> tuple[int, bool]:
    """What deleting ``session_id`` alone frees: its history, and each
    worktree it claims whose other sessions are all archived, which the
    delete removes. The flag is true when one of those worktrees is not
    measured yet, so the number is a lower bound.
    """
    row = next(
        (item for item in snapshot.sessions if item.session_id == session_id), None
    )
    if row is None:
        return 0, False
    worktrees, at_least = _sum_sizes(_freed_worktrees(snapshot, {session_id}))
    return row.history_bytes + worktrees, at_least


def _freed_worktrees(
    snapshot: StorageUsageSnapshot, deleting: set[str]
) -> list[StorageWorktreeUsage]:
    """The worktrees a delete of ``deleting`` removes: one of them claims it,
    and every session claiming it is deleted or archived, the reaper's rule
    (``_worktree_deletion``) read from the scan.
    """
    archived = {row.session_id for row in snapshot.sessions if row.archived}
    return [
        worktree
        for worktree in snapshot.worktrees
        if any(item in deleting for item in worktree.session_ids)
        and all(item in deleting or item in archived for item in worktree.session_ids)
    ]


def _sum_sizes(worktrees: Iterable[StorageWorktreeUsage]) -> tuple[int, bool]:
    """The measured sizes, and whether one is not measured yet."""
    total = 0
    at_least = False
    for worktree in worktrees:
        if worktree.bytes is None:
            at_least = True
        else:
            total += worktree.bytes
    return total, at_least


__all__ = [
    "LOW_DISK_CAP_BYTES",
    "SUGGEST_AFTER_DAYS",
    "archive_suggestion",
    "delete_bytes",
    "delete_suggestion",
    "disk_space",
    "low_disk_threshold",
    "open_sessions",
]
