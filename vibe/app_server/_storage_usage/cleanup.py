"""``storage/leftovers/clean``: remove leftover worktrees and unknown folders.

What the scan offers (``StorageLeftoverCleanup``) is only a list of ids; every
check that decides a removal runs again here, at removal time:

- A worktree is kept while an active or unreadable session folder its claim
  names is still on disk, and while its claim names no session at all and was
  written less than ``RESERVATION_GRACE_S`` ago (a session may be about to
  join it). Otherwise:
  - A healthy unclaimed worktree goes through ``ManagedWorktree.release``,
    the plain ``workspace/git/worktrees/remove`` path: kept while a live
    process holds it or it is still being created. When it has uncommitted
    changes, untracked files or commits since it was created, they are saved
    before the folder goes as one commit on top of its HEAD, at
    ``refs/vibe/reaped/<name>-<sha>`` (the commit's first 12 hex digits), so
    commits not pushed stay reachable there; ignored files, and commits no
    longer reachable from HEAD, are not. The branch goes with the folder when
    Vibe created it. A later removal of a worktree of the same name gets a
    ref of its own. No recovery record is written: the ref and a log line are
    the only trace of the removal. A healthy worktree whose claim still names
    an archived session on disk is kept as ``claimed`` so background reap can
    snapshot and keep a recovery record for it.
  - A broken managed checkout (failing Git inspection with
    ``BrokenCheckoutError``) whose claiming sessions are all deleted or
    archived goes through ``ManagedWorktree.remove_broken``: moved to
    ``.trash`` under the prune lock (without following symlinks or junctions),
    its claim (``record.json`` and ``unremovable.json``) deleted, no snapshot
    taken and its branch preserved, only its own admin folder under
    ``<common_dir>/worktrees/`` removed when ``repo_root`` is trusted, and
    ``.trash`` emptied once the lock is released.
- An unknown folder (no claim, no ``.git``, not named like Vibe's own
  ``.claims``, ``.trash`` or ``.templates``) must sit directly in a worktree
  bucket, strictly inside the worktrees root, be a real folder (never a
  symlink), have no claim, holder or recovery record, hold no saved
  session's working directory or listed worktree (``claimed``; an open
  session's is ``in_use``), and have nothing in it, folder or file, at any depth,
  changed in the last ``RESERVATION_GRACE_S``: a build adding, removing or
  rewriting files shows. The walk runs to completion with no time or entry cap
  (in chunks on the background worker process when driven by the service, so it
  does not hold the app server's GIL), reporting progress and stopping promptly
  if cancelled. When a walk takes longer than ``FRESHNESS_RECHECK_AFTER_S``, a
  second warm-cache walk runs before the move with the first walk's cutoff so
  writes that landed in already-visited subtrees during a slow walk are caught;
  the remaining blind window is the duration of the final walk (for a short
  walk, the single walk; for a long walk, the warm-cache re-walk). Still unseen:
  writes through a memory mapping that have not updated the file's time yet, and
  any write after the final walk passes that subtree. Otherwise it moves to the
  trash under the prune lock and is deleted once the lock is released, without
  following symlinks.

Creating a worktree does not take the prune lock: a new worktree's empty
folder, and its claim before any session joins it, are protected by the
grace period alone.
"""

from __future__ import annotations

import bisect
from collections import OrderedDict
from collections.abc import Callable, Collection, Iterable
from dataclasses import dataclass, field
from enum import Enum, auto
import math
import os
from pathlib import Path
import shutil
import stat
import threading
import time
from typing import Any
from uuid import uuid4

from vibe.app_server._storage_usage import live
from vibe.app_server._storage_usage.attribution import (
    Layout,
    read_session,
    read_sessions,
    session_places,
)
from vibe.app_server._storage_usage.files import touch_stale_marker
from vibe.app_server._storage_usage.rules import (
    BUCKET_PATTERN,
    RESERVATION_GRACE_S,
    UNIFIED_DIR,
    LinkedWorktreeInfo,
    inspect_linked_worktree,
    persisted_trust,
    points_into,
    unattached_and_young,
    worktree_locked,
)
from vibe.app_server._worktree_finished import session_finished
from vibe.app_server.protocol import (
    StorageCleanupPhase,
    StorageLeftoverKept,
    StorageLeftoverKeptReason,
    StorageLeftoversCleanResponse,
)
from vibe.core.git.errors import GitError
from vibe.core.git.worktree import (
    ManagedWorktree,
    PreparedWorktree,
    WorktreeError,
    WorktreeReleaseOutcome,
)
from vibe.core.git.worktree.naming import worktree_name_from_text
from vibe.core.git.worktree.record import (
    CLAIMS_DIR_NAME,
    TEMPLATES_DIR_NAME,
    TRASH_DIR_NAME,
    WorktreeClaim,
    WorktreeRecordError,
    worktree_prune_lock,
)
from vibe.core.trusted_folders import TrustedFoldersManager
from vibe.observability.logging import logger

_RESERVED = frozenset({CLAIMS_DIR_NAME, TEMPLATES_DIR_NAME, TRASH_DIR_NAME})
# In an id, a Windows separator or a NUL could name another path or none.
_FORBIDDEN = frozenset({"\\", "\x00"})
# Chunk size for background-worker freshness walks (~0.5s at ~100k entries/s).
FRESHNESS_CHUNK_JOB = "storage.freshness_chunk"
FRESHNESS_CHUNK_ENTRIES = 10_000
FRESHNESS_CHUNK_MAX_S = 0.25
# Maximum idle worker-side DFS walk handles kept before LRU eviction.
FRESHNESS_MAX_WALKS = 16
# A walk longer than this triggers a warm-cache verification pass before move.
FRESHNESS_RECHECK_AFTER_S = 2.0
_ID_PARTS = 2

type FreshnessChunkRunner = Callable[[dict[str, Any]], dict[str, Any]]


@dataclass(frozen=True, slots=True)
class CleanRequest:
    worktrees_root: Path
    session_roots: tuple[Path, ...]
    worktree_ids: tuple[str, ...]
    folder_ids: tuple[str, ...]
    broken_worktree_ids: tuple[str, ...] = ()
    trust_store: TrustedFoldersManager | None = None


@dataclass(frozen=True, slots=True)
class CleanProgressEvent:
    phase: StorageCleanupPhase
    item_index: int
    item_count: int
    item_id: str | None
    entries_checked: int
    removed_count: int
    kept_count: int


@dataclass(slots=True)
class CleanProgress:
    """What ``clean`` decided so far, read by a caller whose ``clean``
    raised: an id in ``removed`` is gone even if the call did not finish.
    """

    removed: list[str] = field(default_factory=list)
    kept: list[StorageLeftoverKept] = field(default_factory=list)
    cancelled: bool = False


class FreshnessCancelledError(Exception):
    """Raised by a ``FreshnessChunkRunner`` when cancelled mid-chunk."""


class _CancelledError(Exception):
    """Internal sentinel raised inside ``clean`` when cancelled mid-item."""


def clean(
    request: CleanRequest,
    progress: CleanProgress | None = None,
    *,
    cancel: threading.Event | None = None,
    on_progress: Callable[[CleanProgressEvent], None] | None = None,
    chunk_runner: FreshnessChunkRunner | None = None,
) -> StorageLeftoversCleanResponse:
    """Each id removed or kept with its reason; never raises for one item."""
    root = request.worktrees_root.resolve()
    progress = CleanProgress() if progress is None else progress
    removed = progress.removed
    kept = progress.kept
    initial_opened: list[Path] | None = None

    def opening_places() -> list[Path]:
        nonlocal initial_opened
        if initial_opened is None:
            initial_opened, _ = _saved_session_places(
                request.session_roots, live.open_sessions(request.session_roots)
            )
        return initial_opened

    worktree_items = list(dict.fromkeys(request.worktree_ids))
    seen_worktrees = set(worktree_items)
    broken_items = [
        item
        for item in dict.fromkeys(request.broken_worktree_ids)
        if item not in seen_worktrees
    ]
    folder_items = list(dict.fromkeys(request.folder_ids))
    item_count = len(worktree_items) + len(broken_items) + len(folder_items)

    def emit(
        phase: StorageCleanupPhase,
        item_index: int,
        item_id: str | None,
        entries_checked: int = 0,
    ) -> None:
        if on_progress is None:
            return
        on_progress(
            CleanProgressEvent(
                phase=phase,
                item_index=item_index,
                item_count=item_count,
                item_id=item_id,
                entries_checked=entries_checked,
                removed_count=len(removed),
                kept_count=len(kept),
            )
        )

    item_index = _clean_worktrees(
        request,
        root,
        worktree_items,
        opening_places,
        progress,
        cancel=cancel,
        emit=emit,
        chunk_runner=chunk_runner,
    )
    if not progress.cancelled:
        item_index = _clean_broken_worktrees(
            request,
            root,
            broken_items,
            progress,
            start_index=item_index,
            cancel=cancel,
            emit=emit,
        )
    if not progress.cancelled and folder_items:
        _clean_folders(
            request,
            root,
            folder_items,
            initial_opened or [],
            progress,
            start_index=item_index,
            cancel=cancel,
            emit=emit,
            chunk_runner=chunk_runner,
        )

    if removed:
        emit("finishing", 0, None, 0)
        touch_stale_marker()
        # Outside the prune lock: deleting a large folder takes long, and
        # ``rmtree`` never follows a symlink inside it. What stays in the
        # trash is deleted by the next removal or sweep.
        try:
            ManagedWorktree.empty_trash()
        except OSError:
            logger.warning("Failed to empty the worktree trash", exc_info=True)
    return StorageLeftoversCleanResponse(
        removed=list(removed), kept=list(kept), cancelled=progress.cancelled
    )


def _clean_worktrees(
    request: CleanRequest,
    root: Path,
    worktree_items: list[str],
    opening_places: Callable[[], list[Path]],
    progress: CleanProgress,
    *,
    cancel: threading.Event | None,
    emit: Callable[[StorageCleanupPhase, int, str | None, int], None],
    chunk_runner: FreshnessChunkRunner | None = None,
) -> int:
    item_index = 0
    for item in worktree_items:
        if cancel is not None and cancel.is_set():
            progress.cancelled = True
            return item_index
        item_index += 1
        emit("checking", item_index, item, 0)
        try:
            reason = _clean_worktree_safely(
                request,
                root,
                item,
                opening_places,
                progress,
                cancel=cancel,
                on_entries=lambda entries, idx=item_index, current=item: emit(
                    "checking", idx, current, entries
                ),
                on_removing=lambda entries=0, idx=item_index, current=item: emit(
                    "removing", idx, current, entries
                ),
                chunk_runner=chunk_runner,
            )
        except _CancelledError:
            progress.cancelled = True
            return item_index
        if reason is None:
            progress.removed.append(item)
        else:
            progress.kept.append(StorageLeftoverKept(id=item, reason=reason))
    return item_index


def _clean_broken_worktrees(
    request: CleanRequest,
    root: Path,
    broken_items: list[str],
    progress: CleanProgress,
    *,
    start_index: int,
    cancel: threading.Event | None,
    emit: Callable[[StorageCleanupPhase, int, str | None, int], None],
) -> int:
    item_index = start_index
    for item in broken_items:
        if cancel is not None and cancel.is_set():
            progress.cancelled = True
            return item_index
        item_index += 1
        emit("removing", item_index, item, 0)
        reason = remove_broken_worktree_safely(root, item, request.trust_store)
        if reason is None:
            progress.removed.append(item)
        else:
            progress.kept.append(StorageLeftoverKept(id=item, reason=reason))
    return item_index


def _clean_folders(
    request: CleanRequest,
    root: Path,
    folder_items: list[str],
    prior_opened: list[Path],
    progress: CleanProgress,
    *,
    start_index: int = 0,
    cancel: threading.Event | None = None,
    emit: Callable[[StorageCleanupPhase, int, str | None, int], None] | None = None,
    chunk_runner: FreshnessChunkRunner | None = None,
) -> None:
    def keep(item: str, reason: StorageLeftoverKeptReason) -> None:
        progress.kept.append(StorageLeftoverKept(id=item, reason=reason))

    # Read once at the start of the folder pass (merged with any sessions open
    # when the request started), so a session closing mid-cleanup or one opened
    # while earlier worktrees were snapshotted still protects its folder.
    now_opened, closed = _saved_session_places(
        request.session_roots, live.open_sessions(request.session_roots)
    )
    opened = [*prior_opened, *now_opened]
    # One folder at a time: its deep walk, then right away the quick checks
    # and the move, so a walk is never a whole request old when its folder
    # moves. The walk runs before the prune lock, which attaching a session to
    # a worktree waits on; the lock covers the quick checks and the move.
    item_index = start_index
    for item in folder_items:
        if cancel is not None and cancel.is_set():
            progress.cancelled = True
            return
        item_index += 1
        if emit is not None:
            emit("checking", item_index, item, 0)
        path = _inside(root, item)
        if not isinstance(path, Path):
            keep(item, path)
            continue
        if points_into(path, opened):
            keep(item, "in_use")
            continue
        if points_into(path, closed):
            keep(item, "claimed")
            continue
        last_entries = 0

        def _report_entries(
            entries: int, idx: int = item_index, current: str = item
        ) -> None:
            nonlocal last_entries
            last_entries = entries
            if emit is not None:
                emit("checking", idx, current, entries)

        match _freshness_safely(
            path,
            time.time(),
            cancel=cancel,
            on_progress=_report_entries,
            chunk_runner=chunk_runner,
        ):
            case Freshness.CHANGED:
                keep(item, "in_use")
                continue
            case Freshness.CANCELLED:
                progress.cancelled = True
                return
            case Freshness.UNCHANGED:
                pass
        if cancel is not None and cancel.is_set():
            progress.cancelled = True
            return
        if emit is not None:
            emit("removing", item_index, item, last_entries)
        reason = _move_folder(request, root, item)
        if reason is None:
            progress.removed.append(item)
        else:
            keep(item, reason)


def _move_folder(
    request: CleanRequest, root: Path, item: str
) -> StorageLeftoverKeptReason | None:
    """The quick checks and the move of one folder, under the prune lock;
    never raises.
    """
    try:
        open_cwds = _open_session_cwds(request.session_roots)
        with worktree_prune_lock():
            return _remove_folder(root, item, open_cwds)
    # Broad: one folder failing, or the lock, must not keep the others.
    except Exception:
        logger.warning("Failed to clean up folder %s", item, exc_info=True)
        return "error"


def _inside(root: Path, item: str) -> Path | StorageLeftoverKeptReason:  # noqa: PLR0911 - one return per refusal
    """The folder ``item`` names, directly in a bucket of ``root``; else why
    not: ``unsafe`` when the id or what is on disk could lead anywhere else.
    """
    parts = item.split("/")
    if len(parts) != _ID_PARTS:
        return "unsafe"
    bucket, name = parts
    if (
        not BUCKET_PATTERN.match(bucket)
        or bucket in _RESERVED
        or name in _RESERVED
        or name in {"", ".", ".."}
        or not _FORBIDDEN.isdisjoint(item)
    ):
        return "unsafe"
    bucket_path = root / bucket
    path = bucket_path / name
    try:
        bucket_mode = os.lstat(bucket_path).st_mode
        mode = os.lstat(path).st_mode
    except FileNotFoundError:
        return "not_found"
    # ValueError: a name no path may hold.
    except ValueError:
        return "unsafe"
    except OSError:
        return "error"
    if not stat.S_ISDIR(bucket_mode) or not stat.S_ISDIR(mode):
        return "unsafe"
    if path.resolve().parent != bucket_path or bucket_path.resolve().parent != root:
        return "unsafe"
    return path


def _clean_worktree_safely(
    request: CleanRequest,
    root: Path,
    item: str,
    opening_places: Callable[[], list[Path]],
    progress: CleanProgress,
    *,
    cancel: threading.Event | None = None,
    on_entries: Callable[[int], None] | None = None,
    on_removing: Callable[[int], None] | None = None,
    chunk_runner: FreshnessChunkRunner | None = None,
) -> StorageLeftoverKeptReason | None:
    try:
        path = _inside(root, item)
        if not isinstance(path, Path):
            return path
        claim = WorktreeClaim(bucket=path.parent.name, name=path.name)
        if claim.read() is not None:
            if on_removing is not None:
                on_removing(0)
            return remove_worktree(root, item, request.trust_store)
        prior_opened = opening_places()
        now_opened, closed = _saved_session_places(
            request.session_roots, live.open_sessions(request.session_roots)
        )
        return _remove_unmanaged_worktree(
            request,
            root,
            item,
            path,
            [*prior_opened, *now_opened],
            closed,
            cancel=cancel,
            on_entries=on_entries,
            on_removing=on_removing,
            chunk_runner=chunk_runner,
        )
    except _CancelledError:
        raise
    # Broad: one worktree failing must not keep the others.
    except Exception:
        logger.warning("Failed to clean up worktree %s", item, exc_info=True)
        return "error"


def _claim_dir_block_reason(claim: WorktreeClaim) -> StorageLeftoverKeptReason | None:
    if claim.is_starting() or claim.is_removing() or claim.holders():
        return "in_use"
    if claim.has_recovery():
        return "claimed"
    if claim.directory.exists():
        return "unsafe"
    return None


def _admin_recently_changed(admin_dir: Path, now_s: float) -> bool:
    for filename in ("index", "HEAD"):
        try:
            info = os.lstat(admin_dir / filename)
        except FileNotFoundError:
            continue
        except OSError:
            return True
        if now_s - info.st_mtime < RESERVATION_GRACE_S:
            return True
    return False


def _remove_unmanaged_worktree(  # noqa: PLR0911 - one return per kept reason
    request: CleanRequest,
    root: Path,
    item: str,
    path: Path,
    opened: list[Path],
    closed: list[Path],
    *,
    cancel: threading.Event | None = None,
    on_entries: Callable[[int], None] | None = None,
    on_removing: Callable[[int], None] | None = None,
    chunk_runner: FreshnessChunkRunner | None = None,
) -> StorageLeftoverKeptReason | None:
    claim = WorktreeClaim(bucket=path.parent.name, name=path.name)
    if (blocked := _claim_dir_block_reason(claim)) is not None:
        return blocked
    if points_into(path, opened):
        return "in_use"
    if points_into(path, closed):
        return "claimed"
    linked = inspect_linked_worktree(path)
    if linked is None:
        return "unsafe"
    if worktree_locked(linked.admin_dir):
        return "in_use"
    trust_store = request.trust_store or persisted_trust()
    if trust_store.is_trusted(linked.repo_root) is not True:
        logger.warning(
            "Keeping unmanaged worktree %s: %s is not trusted. "
            "Trust %s to let Vibe clean it up.",
            path,
            linked.repo_root,
            linked.repo_root,
        )
        return "kept_dirty"
    now_s = time.time()
    if _admin_recently_changed(linked.admin_dir, now_s):
        return "in_use"
    last_entries = 0

    def _report_entries(entries: int) -> None:
        nonlocal last_entries
        last_entries = entries
        if on_entries is not None:
            on_entries(entries)

    match _freshness_safely(
        path,
        now_s,
        cancel=cancel,
        on_progress=_report_entries,
        chunk_runner=chunk_runner,
    ):
        case Freshness.CHANGED:
            return "in_use"
        case Freshness.CANCELLED:
            raise _CancelledError
        case Freshness.UNCHANGED:
            pass
    if cancel is not None and cancel.is_set():
        raise _CancelledError
    if on_removing is not None:
        on_removing(last_entries)
    linked_now = inspect_linked_worktree(path)
    if (
        linked_now is None
        or linked_now.admin_dir != linked.admin_dir
        or linked_now.repo_root != linked.repo_root
    ):
        return "unsafe"
    snapshot_name = worktree_name_from_text(path.name) or "worktree"
    prepared = PreparedWorktree(
        name=snapshot_name,
        branch=linked.branch or "",
        root=path,
        path=path,
        repo_root=linked.repo_root,
        base_commit="",
        created=True,
        branch_created=False,
        trust_store=trust_store,
    )
    try:
        snapshot = prepared.snapshot(admin_dir=linked.admin_dir)
    except (WorktreeError, GitError, OSError) as exc:
        logger.warning(
            "Keeping unmanaged worktree %s: state could not be saved (%s)", path, exc
        )
        return "kept_dirty"
    live_opened, live_closed = _saved_session_places(
        request.session_roots, live.open_sessions(request.session_roots)
    )
    with worktree_prune_lock():
        reason = _move_unmanaged_worktree(root, item, linked, live_opened, live_closed)
    if reason is not None:
        return reason
    logger.info(
        "Removed unmanaged worktree %s after saving its state. "
        "Recover it with: git -C %s switch -c %s %s; then, to uncommit the "
        "snapshot: git -C %s update-ref refs/heads/%s %s~1 %s",
        path,
        linked.repo_root,
        snapshot_name,
        snapshot,
        linked.repo_root,
        snapshot_name,
        snapshot,
        snapshot,
    )
    return None


def _move_unmanaged_worktree(  # noqa: PLR0911 - one return per kept reason
    root: Path,
    item: str,
    expected: LinkedWorktreeInfo,
    live_opened: list[Path],
    live_closed: list[Path],
) -> StorageLeftoverKeptReason | None:
    path = _inside(root, item)
    if not isinstance(path, Path):
        return path
    claim = WorktreeClaim(bucket=path.parent.name, name=path.name)
    if claim.read() is not None:
        return "claimed"
    if (blocked := _claim_dir_block_reason(claim)) is not None:
        return blocked
    linked = inspect_linked_worktree(path)
    if (
        linked is None
        or linked.admin_dir != expected.admin_dir
        or linked.repo_root != expected.repo_root
    ):
        return "unsafe"
    if worktree_locked(linked.admin_dir):
        return "in_use"
    if points_into(path, live_opened):
        return "in_use"
    if points_into(path, live_closed):
        return "claimed"
    now_s = time.time()
    try:
        if now_s - os.lstat(path).st_mtime < RESERVATION_GRACE_S:
            return "in_use"
    except OSError:
        return "not_found"
    if _admin_recently_changed(linked.admin_dir, now_s):
        return "in_use"
    trash = WorktreeClaim.trash_root()
    target = trash / f"unmanaged-{path.parent.name}-{path.name}-{uuid4().hex}"
    try:
        trash.mkdir(parents=True, exist_ok=True)
        path.rename(target)
    except OSError as exc:
        logger.warning("Failed to clean up unmanaged worktree %s: %s", item, exc)
        return "error"
    try:
        shutil.rmtree(linked.admin_dir)
    except FileNotFoundError:
        pass
    except OSError as exc:
        logger.warning(
            "Failed to remove worktree admin directory %s: %s", linked.admin_dir, exc
        )
    return None


def remove_broken_worktree_safely(
    root: Path, item: str, trust_store: TrustedFoldersManager | None
) -> StorageLeftoverKeptReason | None:
    try:
        return remove_broken_worktree(root, item, trust_store)
    # Broad: one worktree failing must not keep the others.
    except Exception:
        logger.warning("Failed to clean up broken worktree %s", item, exc_info=True)
        return "error"


def _freshness_safely(
    path: Path,
    now_s: float,
    *,
    cancel: threading.Event | None = None,
    on_progress: Callable[[int], None] | None = None,
    chunk_runner: FreshnessChunkRunner | None = None,
) -> Freshness:
    try:
        return freshness(
            path,
            now_s,
            cancel=cancel,
            on_progress=on_progress,
            chunk_runner=chunk_runner,
        )
    except FreshnessCancelledError:
        return Freshness.CANCELLED
    # Broad: a check that failed counts as a recent change, which keeps it.
    except Exception:
        logger.warning("Failed to check folder %s", path, exc_info=True)
        return Freshness.CHANGED


def _claimed_worktree(
    root: Path, item: str, *, allow_finished_sessions: bool
) -> tuple[ManagedWorktree, bool] | StorageLeftoverKeptReason:
    path = _inside(root, item)
    if not isinstance(path, Path):
        return path
    claim = WorktreeClaim(bucket=path.parent.name, name=path.name)
    record = claim.read()
    if record is None:
        return "unsafe"
    has_existing_session = any(folder.exists() for folder in record.session_dirs)
    if has_existing_session and (
        not allow_finished_sessions
        or not all(session_finished(folder) for folder in record.session_dirs)
    ):
        return "claimed"
    if unattached_and_young(claim, record, time.time(), RESERVATION_GRACE_S):
        return "in_use"
    managed = ManagedWorktree(claim=claim)
    if managed.root != path:
        return "unsafe"
    return managed, has_existing_session


def remove_worktree(
    root: Path, item: str, trust_store: TrustedFoldersManager | None
) -> StorageLeftoverKeptReason | None:
    resolved = _claimed_worktree(root, item, allow_finished_sessions=False)
    if not isinstance(resolved, tuple):
        return resolved
    managed, _ = resolved
    try:
        release = managed.release(trust_store=trust_store)
    # WorktreeRecordError: a claim the release refuses, such as a holder
    # file that is a symlink. BrokenCheckoutError is a GitError and stays
    # kept as error here so healthy-worktree cleanup never deletes without a
    # snapshot.
    except (GitError, OSError, WorktreeRecordError) as exc:
        logger.warning("Failed to clean up worktree %s: %s", item, exc)
        return "error"
    return _worktree_kept_reason(release.outcome)


def remove_broken_worktree(
    root: Path, item: str, trust_store: TrustedFoldersManager | None
) -> StorageLeftoverKeptReason | None:
    resolved = _claimed_worktree(root, item, allow_finished_sessions=True)
    if not isinstance(resolved, tuple):
        return resolved
    managed, _ = resolved
    return _remove_broken_worktree(managed, item, trust_store)


def _remove_broken_worktree(
    managed: ManagedWorktree, item: str, trust_store: TrustedFoldersManager | None
) -> StorageLeftoverKeptReason | None:
    try:
        release = managed.remove_broken(
            session_finished=session_finished,
            trust_store=trust_store,
            delete_trash=False,
        )
    except (GitError, OSError, WorktreeRecordError) as exc:
        logger.warning("Failed to clean up worktree %s: %s", item, exc)
        return "error"
    if release.outcome is WorktreeReleaseOutcome.KEPT_CANCELLED:
        current = managed.claim.read()
        if current is None:
            return None
        if any(folder.exists() for folder in current.session_dirs):
            return "claimed"
        try:
            release = managed.release(trust_store=trust_store)
        except (GitError, OSError, WorktreeRecordError) as exc:
            logger.warning("Failed to clean up worktree %s: %s", item, exc)
            return "error"
    return _worktree_kept_reason(release.outcome)


def _worktree_kept_reason(
    outcome: WorktreeReleaseOutcome,
) -> StorageLeftoverKeptReason | None:
    match outcome:
        case WorktreeReleaseOutcome.REMOVED | WorktreeReleaseOutcome.NOT_FOUND:
            return None
        case WorktreeReleaseOutcome.KEPT_IN_USE:
            return "in_use"
        case WorktreeReleaseOutcome.KEPT_DIRTY:
            return "kept_dirty"
        case _:
            return "unsafe"


def _remove_folder(  # noqa: PLR0911 - one return per kept reason
    root: Path, item: str, open_cwds: list[Path]
) -> StorageLeftoverKeptReason | None:
    path = _inside(root, item)
    if not isinstance(path, Path):
        return path
    claim = WorktreeClaim(bucket=path.parent.name, name=path.name)
    if claim.read() is not None or claim.has_recovery() or claim.directory.exists():
        return "claimed"
    if os.path.lexists(path / ".git"):
        return "unsafe"
    try:
        if time.time() - os.lstat(path).st_mtime < RESERVATION_GRACE_S:
            return "in_use"
    except OSError:
        return "not_found"
    if any(cwd == path or path in cwd.parents for cwd in open_cwds):
        return "in_use"
    # The deep walk ran before the lock; only the top folder is read again.
    trash = WorktreeClaim.trash_root()
    target = trash / f"unknown-{path.parent.name}-{path.name}-{uuid4().hex}"
    try:
        trash.mkdir(parents=True, exist_ok=True)
        path.rename(target)
    except OSError as exc:
        logger.warning("Failed to clean up folder %s: %s", item, exc)
        return "error"
    # Only the rename runs under the prune lock: ``clean`` empties the trash
    # once it is released.
    return None


class Freshness(Enum):
    UNCHANGED = auto()
    CHANGED = auto()
    # The walk was cancelled before it could finish.
    CANCELLED = auto()


def freshness(
    path: Path,
    now_s: float,
    *,
    cancel: threading.Event | None = None,
    on_progress: Callable[[int], None] | None = None,
    chunk_runner: FreshnessChunkRunner | None = None,
    recheck_after_s: float | None = None,
) -> Freshness:
    """Whether ``path``, or a folder or file in it at any depth, changed less
    than ``RESERVATION_GRACE_S`` before ``now_s``. A folder that cannot be
    read counts as changed. Never follows a symlink or leaves ``path``'s
    device; stops at the first recent change or if ``cancel`` is set.

    Every walk goes through ``freshness_chunk``: in-process when
    ``chunk_runner`` is ``None``, or via ``chunk_runner`` when the service
    offloads chunks to the background worker process without holding the
    app-server GIL. When the first walk takes at least
    ``FRESHNESS_RECHECK_AFTER_S``, a warm-cache verification walk runs before
    returning ``UNCHANGED`` using the first walk's cutoff so writes into
    already-visited subtrees during a slow walk are caught.
    """
    if cancel is not None and cancel.is_set():
        return Freshness.CANCELLED
    cutoff = now_s - RESERVATION_GRACE_S
    runner = freshness_chunk if chunk_runner is None else chunk_runner
    recheck_threshold = (
        FRESHNESS_RECHECK_AFTER_S if recheck_after_s is None else recheck_after_s
    )
    started = time.monotonic()
    first, total = _walk_chunks(
        path, cutoff, chunk_runner=runner, cancel=cancel, on_progress=on_progress
    )
    if first is not Freshness.UNCHANGED:
        return first
    if time.monotonic() - started < recheck_threshold:
        return Freshness.UNCHANGED
    if cancel is not None and cancel.is_set():
        return Freshness.CANCELLED
    second, _ = _walk_chunks(
        path,
        cutoff,
        chunk_runner=runner,
        cancel=cancel,
        on_progress=on_progress,
        entries_offset=total,
    )
    return second


@dataclass(slots=True)
class _PendingDir:
    directory: str
    after: str | None = None
    names: list[str] | None = None
    stat_key: tuple[int, int, int] | None = None


@dataclass(slots=True)
class _WalkState:
    cutoff: float
    device: int
    stack: list[str]
    pending: _PendingDir | None = None
    closed: bool = False


_WALK_LOCK = threading.Lock()
_WALK_STATES: OrderedDict[str, _WalkState] = OrderedDict()
_WALK_ACTIVE: dict[str, _WalkState] = {}


def _store_walk_locked(walk_id: str, state: _WalkState) -> bool:
    if FRESHNESS_MAX_WALKS <= 0:
        return False
    _WALK_STATES[walk_id] = state
    _WALK_STATES.move_to_end(walk_id)
    while len(_WALK_STATES) > FRESHNESS_MAX_WALKS:
        _WALK_STATES.popitem(last=False)
    return True


def _store_walk(walk_id: str, state: _WalkState) -> bool:
    with _WALK_LOCK:
        return _store_walk_locked(walk_id, state)


def _checkout_walk(walk_id: str) -> _WalkState | None:
    with _WALK_LOCK:
        state = _WALK_STATES.pop(walk_id, None)
        if state is not None:
            _WALK_ACTIVE[walk_id] = state
        return state


def _checkin_walk(walk_id: str, state: _WalkState, *, keep: bool) -> bool:
    with _WALK_LOCK:
        _WALK_ACTIVE.pop(walk_id, None)
        if keep and not state.closed:
            return _store_walk_locked(walk_id, state)
        return False


def _close_walk(walk_id: str) -> None:
    with _WALK_LOCK:
        _WALK_STATES.pop(walk_id, None)
        active = _WALK_ACTIVE.get(walk_id)
        if active is not None:
            active.closed = True


def _chunk_result(
    status: str, entries: int, walk_id: str | None = None
) -> dict[str, Any]:
    result: dict[str, Any] = {"status": status, "entries": entries}
    if walk_id is not None:
        result["walkId"] = walk_id
    return result


def _entry_is_same_device_dir(
    entry: os.DirEntry[str], info: os.stat_result, device: int
) -> bool:
    if not entry.is_dir(follow_symlinks=False) or entry.is_junction():
        return False
    # Python's DirEntry.stat() leaves st_dev == 0 on Windows; fall back to lstat.
    entry_dev = info.st_dev or os.lstat(entry.path).st_dev
    return entry_dev == device


def _is_unchanged_dir_on_device(
    current: str, cutoff: float, device: int
) -> os.stat_result | None:
    dir_info = os.lstat(current)
    if (
        dir_info.st_mtime >= cutoff
        or not stat.S_ISDIR(dir_info.st_mode)
        or os.path.isjunction(current)
        or dir_info.st_dev != device
    ):
        return None
    return dir_info


def _scan_pending_dir(
    pending: _PendingDir,
    cutoff: float,
    device: int,
    stack: list[str],
    entries: int,
    max_entries: int,
    deadline: float,
) -> tuple[str, int, _PendingDir | None]:
    current = pending.directory
    try:
        # Re-verify type, junction, device, and mtime between chunks.
        dir_info = _is_unchanged_dir_on_device(current, cutoff, device)
        if dir_info is None:
            return "changed", entries, None
        stat_key = (dir_info.st_dev, dir_info.st_ino, dir_info.st_mtime_ns)
        if pending.names is not None and pending.stat_key == stat_key:
            names = pending.names
        else:
            names = sorted(os.listdir(current))
            pending.names = names
            pending.stat_key = stat_key
        start = (
            0 if pending.after is None else bisect.bisect_right(names, pending.after)
        )
        for idx in range(start, len(names)):
            name = names[idx]
            entry_path = os.path.join(current, name)
            # lstat: a symlink's own time, never its target's.
            info = os.lstat(entry_path)
            entries += 1
            if info.st_mtime >= cutoff:
                return "changed", entries, None
            if (
                stat.S_ISDIR(info.st_mode)
                and not os.path.isjunction(entry_path)
                and info.st_dev == device
            ):
                stack.append(entry_path)
            if entries >= max_entries or time.monotonic() >= deadline:
                if idx + 1 < len(names):
                    pending.after = name
                    return "more", entries, pending
                return "done", entries, None
    except OSError:
        return "changed", entries, None
    return "done", entries, None


def _scan_dir_bounded(
    current: str,
    cutoff: float,
    device: int,
    stack: list[str],
    entries: int,
    max_entries: int,
    deadline: float,
) -> tuple[str, int, _PendingDir | None]:
    entries_before = entries
    subdirs: list[str] = []
    try:
        if _is_unchanged_dir_on_device(current, cutoff, device) is None:
            return "changed", entries, None
        with os.scandir(current) as listing:
            iterator = iter(listing)
            for entry in iterator:
                entries += 1
                # lstat: a symlink's own time, never its target's.
                info = entry.stat(follow_symlinks=False)
                if info.st_mtime >= cutoff:
                    return "changed", entries, None
                if _entry_is_same_device_dir(entry, info, device):
                    subdirs.append(entry.path)
                if entries >= max_entries or time.monotonic() >= deadline:
                    if next(iterator, None) is None:
                        break
                    if entries_before > 0:
                        # Revisit ``current`` on the next chunk with a full budget.
                        stack.append(current)
                        return "more", entries_before, None
                    # A single directory exceeded the chunk budget: resume it
                    # in bounded sorted slices without double-counting progress.
                    return "more", 0, _PendingDir(directory=current)
    except OSError:
        return "changed", entries, None
    stack.extend(subdirs)
    return "done", entries, None


def _advance_walk(
    state: _WalkState, max_entries: int, deadline: float
) -> tuple[str, int]:
    entries = 0
    if state.pending is not None:
        step, entries, state.pending = _scan_pending_dir(
            state.pending,
            state.cutoff,
            state.device,
            state.stack,
            entries,
            max_entries,
            deadline,
        )
        if step == "changed":
            return "changed", entries
        if step == "more":
            return "more", entries

    dirs_visited = 0
    while state.stack and entries < max_entries and dirs_visited < max_entries:
        if (entries > 0 or dirs_visited > 0) and time.monotonic() >= deadline:
            break
        current = state.stack.pop()
        dirs_visited += 1
        step, entries, state.pending = _scan_dir_bounded(
            current,
            state.cutoff,
            state.device,
            state.stack,
            entries,
            max_entries,
            deadline,
        )
        if step == "changed":
            return "changed", entries
        if step == "more":
            return "more", entries
    has_more = bool(state.stack) or state.pending is not None
    return ("more" if has_more else "unchanged"), entries


def _start_freshness_walk(
    args: dict[str, Any], max_entries: int, deadline: float
) -> dict[str, Any]:
    raw_path = args.get("path")
    raw_cutoff = args.get("cutoff")
    if (
        not isinstance(raw_path, str)
        or not raw_path
        or not isinstance(raw_cutoff, (int, float))
        or isinstance(raw_cutoff, bool)
        or not math.isfinite(raw_cutoff)
    ):
        return _chunk_result("changed", 0)
    cutoff = float(raw_cutoff)
    try:
        top = os.lstat(raw_path)
    except OSError:
        return _chunk_result("unchanged", 0)
    if top.st_mtime >= cutoff:
        return _chunk_result("changed", 0)
    state = _WalkState(cutoff=cutoff, device=top.st_dev, stack=[raw_path])
    status, entries = _advance_walk(state, max_entries, deadline)
    if status != "more":
        return _chunk_result(status, entries)
    walk_id = uuid4().hex
    if not _store_walk(walk_id, state):
        return _chunk_result("changed", entries)
    return _chunk_result("more", entries, walk_id=walk_id)


def _next_freshness_walk(
    args: dict[str, Any], max_entries: int, deadline: float
) -> dict[str, Any]:
    raw_walk_id = args.get("walkId")
    if not isinstance(raw_walk_id, str) or not raw_walk_id:
        return _chunk_result("changed", 0)
    state = _checkout_walk(raw_walk_id)
    if state is None:
        # Unknown, evicted, closed, or concurrently checked-out handle: fail closed.
        return _chunk_result("changed", 0)
    keep = False
    try:
        status, entries = _advance_walk(state, max_entries, deadline)
        keep = status == "more"
    finally:
        stored = _checkin_walk(raw_walk_id, state, keep=keep)
    if status == "more":
        if not stored:
            return _chunk_result("changed", entries)
        return _chunk_result("more", entries, walk_id=raw_walk_id)
    return _chunk_result(status, entries)


def freshness_chunk(args: dict[str, Any]) -> dict[str, Any]:
    """One bounded DFS chunk of a freshness walk, safe to run in the
    background worker process.

    Keeps the DFS stack, root device, and mid-directory cursor inside the
    worker process behind an opaque ``walkId`` handle (bounded LRU table),
    avoiding JSON round-trips of the DFS stack on every chunk.

    Actions in ``args["action"]``:
    - ``"start"``: begins a walk for ``path`` and ``cutoff`` (optional
      ``maxEntries`` / ``maxSeconds``). Returns ``status`` (``"changed"`` |
      ``"unchanged"`` | ``"more"``), ``entries``, and ``walkId`` when
      ``status == "more"``.
    - ``"next"``: advances the stored walk named by ``walkId``. Fails closed
      as ``"changed"`` if ``walkId`` is unknown, evicted, or closed.
    - ``"close"``: releases ``walkId`` if still held (idempotent).
    """
    action = args.get("action")
    if action == "close":
        walk_id = args.get("walkId")
        if isinstance(walk_id, str) and walk_id:
            _close_walk(walk_id)
        return {"status": "closed"}
    if action not in {"start", "next"}:
        return _chunk_result("changed", 0)
    max_entries = max(1, int(args.get("maxEntries", FRESHNESS_CHUNK_ENTRIES)))
    max_seconds = float(args.get("maxSeconds", FRESHNESS_CHUNK_MAX_S))
    if not math.isfinite(max_seconds):
        return _chunk_result("changed", 0)
    deadline = time.monotonic() + max_seconds
    if action == "start":
        return _start_freshness_walk(args, max_entries, deadline)
    return _next_freshness_walk(args, max_entries, deadline)


def _chunk_request(path: Path, cutoff: float, walk_id: str | None) -> dict[str, Any]:
    if walk_id is None:
        return {
            "action": "start",
            "path": os.fspath(path),
            "cutoff": cutoff,
            "maxEntries": FRESHNESS_CHUNK_ENTRIES,
        }
    return {"action": "next", "walkId": walk_id, "maxEntries": FRESHNESS_CHUNK_ENTRIES}


def _close_walk_safely(chunk_runner: FreshnessChunkRunner, walk_id: str | None) -> None:
    if walk_id is None:
        return
    try:
        chunk_runner({"action": "close", "walkId": walk_id})
    except Exception:
        logger.debug("Failed to close freshness walk handle %s", walk_id, exc_info=True)


def _walk_chunks(
    path: Path,
    cutoff: float,
    *,
    chunk_runner: FreshnessChunkRunner,
    cancel: threading.Event | None,
    on_progress: Callable[[int], None] | None,
    entries_offset: int = 0,
) -> tuple[Freshness, int]:
    total = entries_offset
    walk_id: str | None = None
    try:
        while True:
            if cancel is not None and cancel.is_set():
                return Freshness.CANCELLED, total
            result = chunk_runner(_chunk_request(path, cutoff, walk_id))
            status = result.get("status")
            if status in {"changed", "unchanged"}:
                walk_id = None
            elif status == "more":
                next_walk_id = result.get("walkId")
                if not isinstance(next_walk_id, str) or not next_walk_id:
                    return Freshness.CHANGED, total
                walk_id = next_walk_id
            if cancel is not None and cancel.is_set():
                return Freshness.CANCELLED, total
            chunk_entries = int(result.get("entries", 0))
            total += chunk_entries
            if on_progress is not None and chunk_entries > 0:
                on_progress(total)
            if status == "unchanged":
                return Freshness.UNCHANGED, total
            if status != "more":
                return Freshness.CHANGED, total
    finally:
        _close_walk_safely(chunk_runner, walk_id)


def _saved_session_places(
    session_roots: Iterable[Path], open_ids: Collection[str]
) -> tuple[list[Path], list[Path]]:
    """Where every saved session, active or archived, works (its cwd and the
    worktrees its ``meta.json`` lists, resolved): those of ``open_ids``, then
    those of the others.
    """
    layout = Layout()
    read_sessions(list(session_roots), {}, layout)
    opened: list[Path] = []
    closed: list[Path] = []
    for session_id, session in layout.sessions.items():
        places = session_places(session)
        (opened if session_id in open_ids else closed).extend(places)
    return opened, closed


def _open_session_cwds(session_roots: Iterable[Path]) -> list[Path]:
    """Where every session a live process holds works: its cwd and the
    worktrees its ``meta.json`` lists, resolved.
    """
    roots = tuple(session_roots)
    places: list[Path] = []
    for session_id in live.open_sessions(roots):
        for root in roots:
            session = read_session(session_id, root / UNIFIED_DIR / session_id)
            if not session.has_meta:
                continue
            places.extend(session_places(session))
            break
    return places


__all__ = [
    "FRESHNESS_CHUNK_ENTRIES",
    "FRESHNESS_CHUNK_JOB",
    "FRESHNESS_MAX_WALKS",
    "FRESHNESS_RECHECK_AFTER_S",
    "RESERVATION_GRACE_S",
    "CleanProgress",
    "CleanProgressEvent",
    "CleanRequest",
    "Freshness",
    "FreshnessCancelledError",
    "FreshnessChunkRunner",
    "clean",
    "freshness",
    "freshness_chunk",
    "remove_worktree",
]
