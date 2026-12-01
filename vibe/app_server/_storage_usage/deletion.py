"""What ``storage/sessions/delete`` reports of the worktrees its deletes freed.

Each session goes through the plain ``session/delete`` first (the server's
own path, in ``server.py``). Its worktrees are then removed by the app
server's one rule on delete, in ``_worktree_deletion``, the same for
``session/delete``; this module only sizes what went from the last scan, so
the answer says what went, what stayed and how much was freed.
"""

from __future__ import annotations

from dataclasses import dataclass, field

from vibe.app_server._worktree_deletion import DeletedSessionsWorktrees
from vibe.app_server.protocol import StorageLeftoverKept, StorageUsageSnapshot


@dataclass(slots=True)
class Freed:
    removed_worktree_ids: list[str] = field(default_factory=list)
    kept_worktrees: list[StorageLeftoverKept] = field(default_factory=list)
    worktree_bytes: int = 0
    # A removed worktree was not measured yet: ``worktree_bytes`` is a floor.
    at_least: bool = False


def size_freed(
    worktrees: DeletedSessionsWorktrees, snapshot: StorageUsageSnapshot | None
) -> Freed:
    """``worktrees`` with the bytes the last scan measured for the removed
    ones; a removed worktree it never measured makes the total a floor.
    """
    sizes = (
        {} if snapshot is None else {row.id: row.bytes for row in snapshot.worktrees}
    )
    freed = Freed(
        removed_worktree_ids=list(worktrees.removed),
        kept_worktrees=[
            StorageLeftoverKept(id=item.id, reason=item.reason)
            for item in worktrees.kept
        ],
    )
    for item in worktrees.removed:
        measured = sizes.get(item)
        if measured is None:
            freed.at_least = True
        else:
            freed.worktree_bytes += measured
    return freed


__all__ = ["Freed", "size_freed"]
