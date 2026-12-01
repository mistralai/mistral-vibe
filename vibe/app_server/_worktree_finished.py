"""When a session no longer needs its worktree: the one rule the worktree
reaper (``_worktree_cleanup``) and the storage refresh's removal wait
(``_storage_usage.removal``) both apply.

A leaf: it imports nothing from the app server, so either can use it
without the import cycle through ``_storage_usage``.

The rule parses the whole session record (``SessionLoader.load_metadata``),
not just its ``archived_at`` key as the storage scan does
(``attribution.read_session``). Finished means the reaper may snapshot and
delete the worktree, so it fails closed: a record that does not validate,
whether corrupt, half written or from a format this version does not know,
keeps the worktree.

Known gap: a session whose ``meta.json`` reads as archived but fails the
model counts as freeing its worktree in the storage estimates, yet the
reaper keeps that worktree. None was seen on real data (0 of 420 sessions).
"""

from __future__ import annotations

from pathlib import Path

from vibe.core.session.session_loader import SessionLoader


def session_finished(session_dir: Path) -> bool:
    """Deleted (no folder) or archived. A session whose metadata cannot be
    read is not finished, so it keeps its worktree.
    """
    if not session_dir.exists():
        return True
    try:
        return SessionLoader.load_metadata(session_dir).archived_at is not None
    except ValueError:
        return False


__all__ = ["session_finished"]
