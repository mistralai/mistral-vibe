from __future__ import annotations

from vibe.app_server._storage_usage.deletion import size_freed
from vibe.app_server._worktree_deletion import DeletedSessionsWorktrees, KeptWorktree
from vibe.app_server.protocol import StorageUsageSnapshot, StorageWorktreeUsage


def _snapshot(**sizes: int | None) -> StorageUsageSnapshot:
    return StorageUsageSnapshot(
        scan_started_at=0,
        measured_at=0,
        worktrees=[
            StorageWorktreeUsage(id=f"b/{name}", path=f"/w/{name}", bytes=size)
            for name, size in sizes.items()
        ],
    )


def test_the_freed_size_counts_the_removed_worktrees_as_last_measured() -> None:
    """*Prepare*: Two removed worktrees and a kept one, all measured.
    *Do*: Size what the delete freed.
    *Assert*: The removed ones' sizes, the kept one reported with its reason.
    """
    # Prepare
    worktrees = DeletedSessionsWorktrees(
        removed=["b/one", "b/two"], kept=[KeptWorktree("b/busy", "in_use")]
    )

    # Do
    freed = size_freed(worktrees, _snapshot(one=1_000, two=2_000, busy=4_000))

    # Assert
    assert freed.removed_worktree_ids == ["b/one", "b/two"]
    assert freed.worktree_bytes == 3_000
    assert freed.at_least is False
    assert [(item.id, item.reason) for item in freed.kept_worktrees] == [
        ("b/busy", "in_use")
    ]


def test_an_unmeasured_removed_worktree_makes_the_freed_size_a_lower_bound() -> None:
    """*Prepare*: A removed worktree the last scan did not measure, and one
    it never listed.
    *Do*: Size what the delete freed, with and without a scan.
    *Assert*: Nothing counted for either, and the size says it is a floor.
    """
    # Prepare
    worktrees = DeletedSessionsWorktrees(removed=["b/new", "b/unlisted"])

    # Do
    with_scan = size_freed(worktrees, _snapshot(new=None))
    without = size_freed(worktrees, None)

    # Assert
    assert (with_scan.worktree_bytes, with_scan.at_least) == (0, True)
    assert (without.worktree_bytes, without.at_least) == (0, True)
