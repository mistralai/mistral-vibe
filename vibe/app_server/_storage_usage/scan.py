"""The storage scan, a job of the background worker process.

It measures the session histories, then the data no session owns, then the
worktrees. A history is re-measured only when its file times moved
(``histories.py``), a worktree only when a change signal says it may have
changed (``signals.py``); the daily full scan and Refresh re-measure every one.
Past the time limit a worktree keeps its last size, or none ("not measured
yet").

Read only: the app server passes what it remembered from the last scan and
gets the next cache document back, which it writes itself. Besides the request
and the disk, it reads the wall clock once: a history signature compares file
times with it to tell a time that has settled from one a write in this very
tick may not have moved yet (``histories.py``).
"""

from __future__ import annotations

from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
import os
from pathlib import Path
import stat
import time
from typing import Any, TypeGuard

from vibe.app_server._background_worker_process import Job, JobSet
from vibe.app_server._storage_usage.attribution import (
    Layout,
    SessionFolder,
    WorktreeFolder,
    read_sessions,
    read_worktrees,
    session_places,
)
from vibe.app_server._storage_usage.cleanup import FRESHNESS_CHUNK_JOB, freshness_chunk
from vibe.app_server._storage_usage.histories import history_signature
from vibe.app_server._storage_usage.rules import (
    RESERVATION_GRACE_S,
    persisted_trust,
    points_into,
)
from vibe.app_server._storage_usage.signals import (
    Signals,
    git_admin_dir,
    is_copy_on_write,
    worktree_signals,
)
from vibe.app_server._storage_usage.sizes import (
    Budget,
    Measured,
    SeenFiles,
    measure,
    measure_excluding,
    reads_private_sizes,
)
from vibe.app_server.protocol import (
    StorageLeftoverCleanup,
    StorageLeftoverFolder,
    StorageOtherKind,
    StorageOtherUsage,
    StorageSessionUsage,
    StorageSizeKind,
    StorageUsageSnapshot,
    StorageUsageTotals,
    StorageWorktreeUsage,
)
from vibe.core.trusted_folders import TrustedFoldersManager

CACHE_VERSION = 1
SCAN_JOB = "storage.scan"
DAILY_FULL_SCAN_MS = 24 * 60 * 60 * 1000
_SCRATCHPAD = "scratchpad"


@dataclass(frozen=True, slots=True)
class WorktreeMeasure:
    bytes: int | None
    measured_at: int | None
    signals: Signals | None
    # Read as private sizes; kept so a later scan reusing it reports it right.
    private: bool = False
    newest_mtime_ms: int | None = None

    def to_json(self) -> dict[str, Any]:
        return {
            "bytes": self.bytes,
            "measuredAt": self.measured_at,
            "signals": None if self.signals is None else self.signals.to_json(),
            "private": self.private,
            "newestMtime": self.newest_mtime_ms,
        }

    @classmethod
    def from_json(cls, value: object) -> WorktreeMeasure | None:
        if not isinstance(value, dict):
            return None
        size, measured_at = value.get("bytes"), value.get("measuredAt")
        newest = value.get("newestMtime")
        if not (size is None or _is_int(size)) or not (
            measured_at is None or _is_int(measured_at)
        ):
            return None
        return cls(
            size,
            measured_at,
            Signals.from_json(value.get("signals")),
            value.get("private") is True,
            newest if _is_int(newest) else None,
        )


@dataclass(frozen=True, slots=True)
class HistoryMeasure:
    bytes: int
    newest_mtime_ms: int
    signature: str

    def to_json(self) -> dict[str, Any]:
        return {
            "bytes": self.bytes,
            "newestMtime": self.newest_mtime_ms,
            "signature": self.signature,
        }

    @classmethod
    def from_json(cls, value: object) -> HistoryMeasure | None:
        if not isinstance(value, dict):
            return None
        size, newest = value.get("bytes"), value.get("newestMtime")
        signature = value.get("signature")
        if not (_is_int(size) and _is_int(newest) and isinstance(signature, str)):
            return None
        return cls(size, newest, signature)


@dataclass(frozen=True, slots=True)
class Previous:
    """What the last scan left in the cache."""

    worktrees: dict[str, WorktreeMeasure] = field(default_factory=dict)
    child_roots: dict[str, str] = field(default_factory=dict)
    last_full_scan_at: int | None = None
    histories: dict[str, HistoryMeasure] = field(default_factory=dict)

    @classmethod
    def from_cache(cls, document: dict[str, Any] | None) -> Previous:
        if document is None:
            return cls()
        raw_worktrees = document.get("worktrees")
        worktrees = (
            {
                key: measured
                for key, value in raw_worktrees.items()
                if isinstance(key, str)
                and (measured := WorktreeMeasure.from_json(value)) is not None
            }
            if isinstance(raw_worktrees, dict)
            else {}
        )
        raw_roots = document.get("childRoots")
        child_roots = (
            {
                key: value
                for key, value in raw_roots.items()
                if isinstance(key, str) and isinstance(value, str)
            }
            if isinstance(raw_roots, dict)
            else {}
        )
        raw_histories = document.get("histories")
        histories = (
            {
                key: measured
                for key, value in raw_histories.items()
                if isinstance(key, str)
                and (measured := HistoryMeasure.from_json(value)) is not None
            }
            if isinstance(raw_histories, dict)
            else {}
        )
        last_full = document.get("lastFullScanAt")
        return cls(
            worktrees, child_roots, last_full if _is_int(last_full) else None, histories
        )

    def to_args(self) -> dict[str, Any]:
        return {
            "worktrees": {
                key: value.to_json() for key, value in self.worktrees.items()
            },
            "childRoots": self.child_roots,
            "lastFullScanAt": self.last_full_scan_at,
            "histories": {
                key: value.to_json() for key, value in self.histories.items()
            },
        }


@dataclass(frozen=True, slots=True)
class ScanRequest:
    home: Path
    worktrees_root: Path
    session_roots: tuple[Path, ...]
    now_ms: int
    time_limit_s: float
    # The Refresh button: re-measure every history and worktree.
    full: bool = False
    # False for a scan after an archive: it never becomes the daily full one.
    allow_daily_full: bool = True
    previous: Previous = field(default_factory=Previous)
    # ``time.time()`` at submit: the time limit counts the wait in the
    # worker's queue too.
    submitted_at: float | None = None
    trusted_folders: dict[str, list[str]] | None = None

    def to_args(self) -> dict[str, Any]:
        return {
            "home": str(self.home),
            "worktreesRoot": str(self.worktrees_root),
            "sessionRoots": [str(root) for root in self.session_roots],
            "now": self.now_ms,
            "timeLimitS": self.time_limit_s,
            "full": self.full,
            "allowDailyFull": self.allow_daily_full,
            "previous": self.previous.to_args(),
            "submittedAt": self.submitted_at,
            "trustedFolders": self.trusted_folders,
        }

    @classmethod
    def from_args(cls, args: dict[str, Any]) -> ScanRequest:
        raw_trust = args.get("trustedFolders")
        trusted_folders = (
            raw_trust
            if isinstance(raw_trust, dict)
            and isinstance(raw_trust.get("trusted"), list)
            and isinstance(raw_trust.get("untrusted"), list)
            else None
        )
        return cls(
            home=Path(args["home"]),
            worktrees_root=Path(args["worktreesRoot"]),
            session_roots=tuple(Path(root) for root in args["sessionRoots"]),
            now_ms=int(args["now"]),
            time_limit_s=float(args["timeLimitS"]),
            full=bool(args["full"]),
            allow_daily_full=bool(args["allowDailyFull"]),
            previous=Previous.from_cache(args.get("previous")),
            submitted_at=args.get("submittedAt"),
            trusted_folders=trusted_folders,
        )

    def is_full(self) -> bool:
        if self.full:
            return True
        last = self.previous.last_full_scan_at
        return self.allow_daily_full and (
            last is None or self.now_ms - last >= DAILY_FULL_SCAN_MS
        )

    def remaining_s(self) -> float:
        """The time limit less the wait since submit, within ``[0, limit]``."""
        if self.submitted_at is None:
            return self.time_limit_s
        waited = time.time() - self.submitted_at
        return min(max(self.time_limit_s - waited, 0.0), self.time_limit_s)


@dataclass(slots=True)
class _Progress:
    budget: Budget
    # The wall clock when the scan started, in nanoseconds.
    now_ns: int
    seen: SeenFiles = field(default_factory=SeenFiles)
    skipped: int = 0
    cut: bool = False
    remeasured: int = 0
    # The history sizes the next scan may reuse.
    histories: dict[str, HistoryMeasure] = field(default_factory=dict)

    def take(self, measured: Measured) -> Measured:
        self.skipped += measured.skipped
        self.cut = self.cut or not measured.complete
        return measured


def scan(
    request: ScanRequest,
    budget: Budget | None = None,
    wall_clock: Callable[[], int] = time.time_ns,
) -> dict[str, Any]:
    """The next cache document."""
    started = time.monotonic()
    progress = _Progress(
        budget or Budget(deadline=started + request.remaining_s()), wall_clock()
    )
    full = request.is_full()
    layout = Layout()
    read_sessions(list(request.session_roots), request.previous.child_roots, layout)
    read_worktrees(request.worktrees_root, layout)
    places = [
        place
        for session in layout.sessions.values()
        for place in session_places(session)
    ]
    histories = _measure_histories(request, layout, full, progress)
    unknown_folders: list[StorageLeftoverFolder] = []
    other = _measure_other(request, layout, progress, unknown_folders, places)
    worktree_rows, measures, all_measured, signals_by_id, broken = _measure_worktrees(
        request, layout, histories, full, progress
    )
    sessions = [
        _session_row(session, histories[session_id])
        for session_id, session in layout.sessions.items()
    ]
    _link_sessions(sessions, worktree_rows)
    snapshot = StorageUsageSnapshot(
        scan_started_at=request.now_ms,
        measured_at=request.now_ms + int((time.monotonic() - started) * 1000),
        duration_ms=int((time.monotonic() - started) * 1000),
        full=full and all_measured,
        size_kind=_size_kind(measures.values()),
        skipped_entry_count=progress.skipped,
        not_measured_count=sum(1 for row in worktree_rows if row.bytes is None),
        totals=_totals(sessions, worktree_rows, other),
        sessions=sorted(sessions, key=lambda row: row.history_bytes, reverse=True),
        worktrees=worktree_rows,
        other=other,
        leftover_cleanup=_leftover_cleanup(
            layout.worktrees,
            worktree_rows,
            measures,
            signals_by_id,
            unknown_folders,
            places,
            progress.now_ns / 1_000_000_000,
            _trust_store_for(request),
            broken,
        ),
    )
    return {
        "version": CACHE_VERSION,
        "status": "partial" if progress.skipped or progress.cut else "up_to_date",
        "snapshot": snapshot.model_dump(mode="json", by_alias=True),
        "lastFullScanAt": (
            request.now_ms if snapshot.full else request.previous.last_full_scan_at
        ),
        "worktrees": {key: value.to_json() for key, value in measures.items()},
        "childRoots": layout.child_roots,
        "histories": {
            key: value.to_json() for key, value in progress.histories.items()
        },
        "neverSuggested": sorted(
            session_id
            for session_id, session in layout.sessions.items()
            if not session.has_meta
        ),
        # For the scan event only: not part of the snapshot clients read.
        "remeasured": progress.remeasured,
        "cutByTimeLimit": progress.cut,
        # Asked to re-measure everything, even when the limit then cut it.
        "fullScan": full,
        "durationMs": int((time.monotonic() - started) * 1000),
    }


def storage_jobs() -> JobSet:
    def run(args: dict[str, Any]) -> dict[str, Any]:
        return scan(ScanRequest.from_args(args))

    return {SCAN_JOB: Job(run), FRESHNESS_CHUNK_JOB: Job(freshness_chunk)}


def _measure_histories(
    request: ScanRequest, layout: Layout, full: bool, progress: _Progress
) -> dict[str, Measured]:
    histories: dict[str, Measured] = {}
    for session_id, session in layout.sessions.items():
        previous = request.previous.histories.get(session_id)
        histories[session_id], measured = _measure_history(
            session, previous, full, progress
        )
        if measured is not None:
            progress.histories[session_id] = measured
    return histories


def _measure_history(
    session: SessionFolder,
    previous: HistoryMeasure | None,
    full: bool,
    progress: _Progress,
) -> tuple[Measured, HistoryMeasure | None]:
    """The history's size, reused from ``previous`` when its signature still
    holds and the scan is not full, and what to keep of it for the next scan.

    Kept only when no file had several hard links: such a file counts once
    per scan, in whichever folder ``progress.seen`` meets it first.
    """
    signature = history_signature(
        [session.path, *sorted(session.children)], progress.now_ns, progress.budget
    )
    if not full and previous is not None and signature == previous.signature:
        reused = Measured(previous.bytes, newest_mtime_ms=previous.newest_mtime_ms)
        return reused, previous
    measured = progress.take(measure(session.path, progress.budget, progress.seen))
    for child in session.children:
        measured.add(progress.take(measure(child, progress.budget, progress.seen)))
    if not measured.complete:
        # Cut by the time limit. A signature of None (budget spent or a folder
        # unreadable) is not evidence of a change, so keep previous: shown, as
        # a worktree keeps its size past the limit, and for the next scan,
        # which checks its signature before reusing it.
        if previous is not None and signature in {None, previous.signature}:
            kept = Measured(
                previous.bytes, newest_mtime_ms=previous.newest_mtime_ms, complete=False
            )
            return kept, previous
        return measured, None
    # No signature: a folder could not be read whole, or a write is too recent
    # to rule out one in the same tick. Either way, nothing to keep.
    if signature is None or measured.skipped or measured.hard_links:
        return measured, None
    return measured, HistoryMeasure(measured.bytes, measured.newest_mtime_ms, signature)


def _measure_other(
    request: ScanRequest,
    layout: Layout,
    progress: _Progress,
    folders: list[StorageLeftoverFolder],
    places: list[Path],
) -> list[StorageOtherUsage]:
    """Other Vibe data by kind; each unknown bucket folder measured whole is
    added to ``folders``, unless a saved session, active or archived, works
    in it (its cwd or a worktree its metadata lists): such a folder is that
    session's, never offered for cleanup.
    """
    sizes: dict[StorageOtherKind, int] = {}
    paths: dict[StorageOtherKind, Path] = {}

    def add(kind: StorageOtherKind, path: Path, measured: Measured) -> None:
        sizes[kind] = sizes.get(kind, 0) + progress.take(measured).bytes
        paths.setdefault(kind, path)

    budget, seen = progress.budget, progress.seen
    unknown = {path: item for item, path in layout.unknown_folders.items()}
    for child in layout.orphan_children:
        add("orphan_history", child.parent, measure(child, budget, seen))
    scratchpad = request.home / _SCRATCHPAD
    add("shared_scratchpad", scratchpad, measure(scratchpad, budget, seen))
    for kind, path in layout.worktree_other:
        allocated = kind == "worktree_template"
        measured = measure(path, budget, seen, allocated=allocated)
        if (
            path in unknown
            and measured.complete
            and not points_into(path.resolve(), places)
        ):
            folders.append(
                StorageLeftoverFolder(
                    id=unknown[path], path=str(path), bytes=measured.bytes
                )
            )
        add(kind, path, measured)
    owned = frozenset(
        path
        for session in layout.sessions.values()
        for path in (session.path, *session.children)
    ) | frozenset(layout.orphan_children)
    excluded = owned | {request.worktrees_root, scratchpad}
    add(
        "logs_and_caches",
        request.home,
        measure_excluding(request.home, excluded, budget, seen),
    )
    for root in request.session_roots:
        if request.home in root.parents or root == request.home:
            continue
        add(
            "logs_and_caches",
            request.home,
            measure_excluding(root, owned, budget, seen),
        )
    return [
        StorageOtherUsage(kind=kind, path=str(paths[kind]), bytes=size)
        for kind, size in sizes.items()
    ]


def _measure_worktrees(
    request: ScanRequest,
    layout: Layout,
    histories: dict[str, Measured],
    full: bool,
    progress: _Progress,
) -> tuple[
    list[StorageWorktreeUsage],
    dict[str, WorktreeMeasure],
    bool,
    dict[str, Signals],
    set[str],
]:
    by_dir = {session.path: session for session in layout.sessions.values()}
    rows: dict[str, StorageWorktreeUsage] = {}
    measures: dict[str, WorktreeMeasure] = {}
    signals_by_id: dict[str, Signals] = {}
    broken: set[str] = set()
    all_measured = True
    # Not measured yet first, then the oldest measurement: a scan the time
    # limit cuts leaves the next one the worktrees it did not reach.
    for worktree in sorted(
        layout.worktrees, key=lambda item: _measure_order(request.previous, item)
    ):
        session_ids = [
            by_dir[folder].session_id
            for folder in sorted(worktree.session_dirs)
            if folder in by_dir
        ]
        admin = (
            worktree.admin_dir
            if worktree.admin_dir is not None
            else git_admin_dir(worktree.path)
        )
        if _checkout_broken(worktree, admin):
            broken.add(worktree.id)
        signals = worktree_signals(
            worktree.path,
            max((histories[item].newest_mtime_ms for item in session_ids), default=0),
            admin,
        )
        signals_by_id[worktree.id] = signals
        previous = request.previous.worktrees.get(worktree.id)
        result = previous or WorktreeMeasure(None, None, None)
        if _needs_measure(
            previous, signals, full, require_newest_mtime=not worktree.managed
        ):
            measured = progress.take(
                measure(worktree.path, progress.budget, progress.seen)
            )
            if measured.complete:
                progress.remeasured += 1
                result = WorktreeMeasure(
                    measured.bytes,
                    request.now_ms,
                    signals,
                    measured.private,
                    measured.newest_mtime_ms,
                )
            else:
                all_measured = False
        measures[worktree.id] = result
        rows[worktree.id] = _worktree_row(worktree, result, session_ids, layout, admin)
    return (
        [rows[worktree.id] for worktree in layout.worktrees],
        {worktree.id: measures[worktree.id] for worktree in layout.worktrees},
        all_measured,
        signals_by_id,
        broken,
    )


def _checkout_broken(worktree: WorktreeFolder, admin: Path | None) -> bool:
    if not worktree.managed:
        return False
    if worktree.marked_broken:
        return True
    git_entry = worktree.path / ".git"
    try:
        mode = os.lstat(git_entry).st_mode
        if stat.S_ISDIR(mode):
            return not (git_entry / "HEAD").is_file()
        if not stat.S_ISREG(mode):
            return True
        return (
            admin is None
            or not (admin / "HEAD").is_file()
            or not (admin / "commondir").is_file()
        )
    except OSError:
        return True


def _measure_order(previous: Previous, worktree: WorktreeFolder) -> tuple[bool, int]:
    measured = previous.worktrees.get(worktree.id)
    if measured is None or measured.bytes is None or measured.measured_at is None:
        return (False, 0)
    return (True, measured.measured_at)


def _size_kind(measures: Iterable[WorktreeMeasure]) -> StorageSizeKind:
    """Private only when every worktree size shown was read as one: the
    archive estimate rests on them.
    """
    sized = [item for item in measures if item.bytes is not None]
    if not reads_private_sizes() or not all(item.private for item in sized):
        return "allocated"
    return "private"


def _needs_measure(
    previous: WorktreeMeasure | None,
    signals: Signals,
    full: bool,
    *,
    require_newest_mtime: bool = False,
) -> bool:
    if previous is None or previous.bytes is None or previous.signals is None:
        return True
    if require_newest_mtime and previous.newest_mtime_ms is None:
        return True
    return full or previous.signals != signals


def _worktree_row(
    worktree: WorktreeFolder,
    measured: WorktreeMeasure,
    session_ids: list[str],
    layout: Layout,
    admin: Path | None,
) -> StorageWorktreeUsage:
    active = any(not layout.sessions[item].archived for item in session_ids)
    return StorageWorktreeUsage(
        id=worktree.id,
        path=str(worktree.path),
        branch=worktree.branch,
        repo_name=worktree.repo_name,
        bytes=measured.bytes,
        measured_at=measured.measured_at,
        session_ids=session_ids,
        leftover=not active,
        managed=worktree.managed,
        is_copy_on_write=is_copy_on_write(admin),
    )


def _session_row(session: SessionFolder, history: Measured) -> StorageSessionUsage:
    return StorageSessionUsage(
        session_id=session.session_id,
        title=session.title,
        cwd=session.cwd,
        archived=session.archived,
        last_activity_at=(
            session.last_activity_at
            if session.last_activity_at is not None
            else history.newest_mtime_ms
        ),
        history_bytes=history.bytes,
        history_path=str(session.path),
    )


def _link_sessions(
    sessions: list[StorageSessionUsage], worktrees: list[StorageWorktreeUsage]
) -> None:
    """Each session lists every worktree it claims; the one its folder is in,
    else the first, is its ``worktree_id`` and comes first.
    """
    rows = {row.session_id: row for row in sessions}
    for worktree in worktrees:
        for session_id in worktree.session_ids:
            row = rows[session_id]
            inside = row.cwd is not None and Path(row.cwd).is_relative_to(worktree.path)
            if row.worktree_id is None or inside:
                row.worktree_id = worktree.id
            row.worktree_ids.append(worktree.id)
    for row in sessions:
        if row.worktree_id is not None:
            row.worktree_ids.remove(row.worktree_id)
            row.worktree_ids.insert(0, row.worktree_id)


def _totals(
    sessions: list[StorageSessionUsage],
    worktrees: list[StorageWorktreeUsage],
    other: list[StorageOtherUsage],
) -> StorageUsageTotals:
    active_histories = sum(row.history_bytes for row in sessions if not row.archived)
    archived = sum(row.history_bytes for row in sessions if row.archived)
    active_worktrees = sum(
        row.bytes for row in worktrees if row.bytes is not None and not row.leftover
    )
    leftover = sum(
        row.bytes for row in worktrees if row.bytes is not None and row.leftover
    )
    other_bytes = sum(row.bytes for row in other)
    active = active_histories + active_worktrees
    return StorageUsageTotals(
        active_sessions_bytes=active,
        archived_sessions_bytes=archived,
        leftover_worktrees_bytes=leftover,
        other_vibe_data_bytes=other_bytes,
        total_bytes=active + archived + leftover + other_bytes,
    )


def _trust_store_for(request: ScanRequest) -> TrustedFoldersManager:
    if request.trusted_folders is not None:
        return TrustedFoldersManager.from_decisions(request.trusted_folders)
    return persisted_trust()


def _leftover_cleanup(
    worktrees: list[WorktreeFolder],
    rows: list[StorageWorktreeUsage],
    measures: dict[str, WorktreeMeasure],
    signals_by_id: dict[str, Signals],
    folders: list[StorageLeftoverFolder],
    places: list[Path],
    now_s: float,
    trust_store: TrustedFoldersManager,
    broken: set[str],
) -> StorageLeftoverCleanup:
    """Managed worktrees no session claims any more, unclaimed linked worktrees
    in trusted repos that no session points to and untouched past
    ``RESERVATION_GRACE_S``, broken managed checkouts (deleted or archived
    sessions only, offered separately and left out of ``reclaimable_bytes``),
    and unknown folders.

    A folder with a claim directory but no readable record, a non-linked ``.git``
    folder, an untrusted repo, a locked worktree, an unmeasured unmanaged
    worktree, or a worktree in ``starting`` is never offered.
    """
    by_id = {worktree.id: worktree for worktree in worktrees}
    offered: list[StorageWorktreeUsage] = []
    broken_rows: list[StorageWorktreeUsage] = []
    for row in rows:
        if not row.leftover:
            continue
        wt = by_id[row.id]
        if row.managed:
            if wt.starting:
                continue
            if row.id in broken:
                broken_rows.append(row)
            elif not row.session_ids:
                offered.append(row)
            continue
        if not row.session_ids and _can_offer_unmanaged(
            wt, signals_by_id[row.id], measures[row.id], places, now_s, trust_store
        ):
            offered.append(row)
    return StorageLeftoverCleanup(
        worktree_ids=[row.id for row in offered],
        broken_worktree_ids=[row.id for row in broken_rows],
        unknown_folders=sorted(folders, key=lambda item: item.bytes, reverse=True),
        reclaimable_bytes=sum(row.bytes or 0 for row in offered)
        + sum(item.bytes for item in folders),
    )


def _can_offer_unmanaged(
    wt: WorktreeFolder,
    signals: Signals,
    measure_result: WorktreeMeasure,
    places: list[Path],
    now_s: float,
    trust_store: TrustedFoldersManager,
) -> bool:
    if wt.has_claim or not wt.linked or wt.locked or wt.repo_root is None:
        return False
    if trust_store.is_trusted(wt.repo_root) is not True:
        return False
    if points_into(wt.path.resolve(), places):
        return False
    return not _unmanaged_young(wt.path, wt.admin_dir, signals, measure_result, now_s)


def _unmanaged_young(
    path: Path,
    admin_dir: Path | None,
    signals: Signals,
    measure_result: WorktreeMeasure,
    now_s: float,
) -> bool:
    if measure_result.newest_mtime_ms is None:
        return True
    try:
        top_mtime = os.lstat(path).st_mtime
        git_mtime = os.lstat(path / ".git").st_mtime
    except OSError:
        return True
    head_mtime = 0.0
    if admin_dir is not None:
        try:
            head_mtime = os.lstat(admin_dir / "HEAD").st_mtime
        except FileNotFoundError:
            pass
        except OSError:
            return True
    newest = max(
        top_mtime,
        git_mtime,
        head_mtime,
        signals.index_mtime / 1000.0,
        signals.modules_mtime / 1000.0,
        measure_result.newest_mtime_ms / 1000.0,
    )
    return now_s - newest < RESERVATION_GRACE_S


def _is_int(value: object) -> TypeGuard[int]:
    return isinstance(value, int) and not isinstance(value, bool)


__all__ = [
    "CACHE_VERSION",
    "DAILY_FULL_SCAN_MS",
    "SCAN_JOB",
    "HistoryMeasure",
    "Previous",
    "ScanRequest",
    "WorktreeMeasure",
    "scan",
    "storage_jobs",
]
