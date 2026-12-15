from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime
import hashlib
import os
from pathlib import Path
import tempfile
from threading import Lock
from typing import BinaryIO

from pydantic import BaseModel, ConfigDict, Field

from vibe.core.paths import WORKTREES_DIR
from vibe.core.session.session_lease import lease_directory_lock
from vibe.core.utils.file_lock import acquire_file_lock, release_file_lock
from vibe.core.utils.time import utc_now
from vibe.observability.logging import logger

# Claims live beside the repo buckets rather than inside them for two reasons.
# A file inside the worktree would show up in `git status --untracked-files=all`
# and permanently fail the cleanup check, and a file inside the bucket
# directory would make `git worktree add` reject the directory the atomic mkdir
# claim just reserved. A bucket is always "<name>-<12 hex>", so this leading-dot
# name cannot collide with one.
CLAIMS_DIR_NAME = ".claims"
# Removed worktrees are renamed here, which is atomic, then deleted at leisure.
TRASH_DIR_NAME = ".trash"
# Copy-on-write templates (see copy_on_write/): checkouts, but nobody's.
TEMPLATES_DIR_NAME = ".templates"
RECORD_FILENAME = "record.json"
RECOVERY_FILENAME = "recovery.json"
UNREMOVABLE_FILENAME = "unremovable.json"
HOLDERS_DIR_NAME = "holders"
_BUCKET_AND_NAME_PARTS = 2
_STARTING_HOLDER = ".starting"
REMOVING_HOLDER = ".removing"
_PRUNE_LOCK_FILENAME = ".prune"
# A new worktree's folder exists, empty and unclaimed, until its claim is
# written, and its claim names no session until the session starting in it
# joins: either, younger than this, may be about to be used.
RESERVATION_GRACE_S = 10 * 60
_HELD_FILES: dict[Path, tuple[BinaryIO, int]] = {}
_HELD_FILES_LOCK = Lock()


class WorktreeRecordError(Exception): ...


class WorktreeRemovalRunningError(WorktreeRecordError): ...


class WorktreeRecord(BaseModel):
    model_config = ConfigDict(extra="ignore")

    version: int = 1
    name: str
    branch: str
    repo_root: Path
    # None between the mkdir claim and a completed `git worktree add`. Such a
    # record describes a reservation, not yet a worktree.
    base_commit: str | None = None
    branch_created: bool
    claimed_at: datetime
    # Every session that worked here. The worktree is reaped once all of them
    # are archived or deleted, read from their own saved state.
    session_dirs: set[Path] = Field(default_factory=set)
    # Set once any session holds the worktree, so a no-logging session
    # (empty session_dirs) is kept until prune() rather than auto-reaped.
    ever_held: bool = False
    # A removal an older Vibe requested and had not finished. Honoured, never
    # set, and withdrawn when a session joins.
    reap_requested: bool = False
    # Git's record of a checkout already moved to the trash, for a retry to
    # finish removing when the removal stopped right after the move.
    moved_checkout_admin: Path | None = None

    @classmethod
    def new(
        cls, *, name: str, branch: str, repo_root: Path, branch_created: bool
    ) -> WorktreeRecord:
        return cls(
            name=name,
            branch=branch,
            repo_root=repo_root,
            branch_created=branch_created,
            claimed_at=utc_now(),
        )


class WorktreeRecoveryRecord(BaseModel):
    model_config = ConfigDict(extra="ignore")

    version: int = 1
    name: str
    branch: str
    repo_root: Path
    base_commit: str
    snapshot_ref: str
    removed_at: datetime
    # The sessions the claim named when the worktree was removed: once every
    # one of their folders is gone, no session can restore it. Empty in a
    # record written before this field, which nothing can then tell apart
    # from a claim no session joined: such a record is kept.
    session_dirs: set[Path] = Field(default_factory=set)

    @classmethod
    def new(
        cls, record: WorktreeRecord, *, snapshot_ref: str
    ) -> WorktreeRecoveryRecord:
        if record.base_commit is None:
            raise WorktreeRecordError("Cannot recover an incomplete worktree claim.")
        return cls(
            name=record.name,
            branch=record.branch,
            repo_root=record.repo_root,
            base_commit=record.base_commit,
            snapshot_ref=snapshot_ref,
            removed_at=utc_now(),
            session_dirs=set(record.session_dirs),
        )

    def orphaned(self) -> bool:
        """Whether no session it names is left to restore the worktree: it
        names some, and none of their folders exists.
        """
        return bool(self.session_dirs) and not any(
            folder.exists() for folder in self.session_dirs
        )


class UnremovableMark(BaseModel):
    """A worktree cleanup could not remove and must not retry: every process
    reads it, so none of them retries or logs it again.
    """

    model_config = ConfigDict(extra="ignore")

    # The checkout as it was when marked: any change clears the mark.
    signature: tuple[tuple[int, int, int] | None, ...]
    # Set when the work cannot be saved until this repository is trusted.
    untrusted_repo_root: Path | None = None


def managed_bucket_name(repo_root: Path, common_git_dir: Path) -> str:
    repo_hash = hashlib.sha256(str(common_git_dir).encode()).hexdigest()[:12]
    return f"{repo_root.name}-{repo_hash}"


def unattached_and_young(
    claim: WorktreeClaim,
    record: WorktreeRecord,
    now_s: float,
    grace_s: float = RESERVATION_GRACE_S,
) -> bool:
    """A claim no session ever joined, made or rewritten less than
    ``grace_s`` ago: the session it was made for may not have joined yet.
    The newer of ``claimed_at`` and the record's file time counts, so a
    checkout that took long, or a skewed clock, still gets the grace.
    A checkout already moved to trash is never a young reservation.
    """
    if record.session_dirs or record.moved_checkout_admin is not None:
        return False
    newest = record.claimed_at.timestamp()
    try:
        newest = max(newest, os.stat(claim.directory / RECORD_FILENAME).st_mtime)
    except OSError:
        pass
    return now_s - newest < grace_s


def _claims_root() -> Path:
    return WORKTREES_DIR.path.resolve() / CLAIMS_DIR_NAME


@contextmanager
def worktree_prune_lock() -> Iterator[None]:
    root = _claims_root()
    root.mkdir(parents=True, exist_ok=True)
    with (root / _PRUNE_LOCK_FILENAME).open("a+b") as file:
        acquire_file_lock(file, blocking=True)
        try:
            yield
        finally:
            release_file_lock(file)


# Identifies one managed worktree. Bucket and name are a pair that is meaningless
# apart and indistinguishable as bare strings, so they travel as one value: a
# transposed argument would otherwise read and delete a plausible wrong path
# without any type error.
@dataclass(frozen=True, kw_only=True)
class WorktreeClaim:
    bucket: str
    name: str

    @classmethod
    def locate(cls, path: Path) -> WorktreeClaim | None:
        managed_root = WORKTREES_DIR.path.resolve()
        try:
            relative = path.resolve().relative_to(managed_root)
        except (OSError, ValueError):
            return None
        parts = relative.parts
        if len(parts) < _BUCKET_AND_NAME_PARTS or parts[0] in {
            CLAIMS_DIR_NAME,
            TRASH_DIR_NAME,
            TEMPLATES_DIR_NAME,
        }:
            return None
        return cls(bucket=parts[0], name=parts[1])

    @staticmethod
    def trash_root() -> Path:
        return WORKTREES_DIR.path.resolve() / TRASH_DIR_NAME

    # Only claimed names, never a listing of the bucket itself: a directory there
    # with no claim is either a live mkdir reservation or something the user
    # made, and neither belongs to automatic cleanup.
    @classmethod
    def in_bucket(cls, bucket: str) -> tuple[WorktreeClaim, ...]:
        # iterdir() is lazy, so the tuple must be built inside the try: a missing
        # bucket raises on first iteration, not on the call.
        try:
            return tuple(
                cls(bucket=bucket, name=entry.name)
                for entry in (_claims_root() / bucket).iterdir()
            )
        except OSError:
            return ()

    @classmethod
    def all(cls) -> tuple[WorktreeClaim, ...]:
        try:
            buckets = tuple(_claims_root().iterdir())
        except OSError:
            return ()
        return tuple(
            claim
            for bucket in buckets
            if bucket.is_dir()
            for claim in cls.in_bucket(bucket.name)
        )

    @property
    def directory(self) -> Path:
        return _claims_root() / self.bucket / self.name

    @contextmanager
    def locked(self) -> Iterator[None]:
        root = _claims_root()
        root.mkdir(parents=True, exist_ok=True)
        with lease_directory_lock(root):
            yield

    def write(self, record: WorktreeRecord) -> None:
        self._write_json(RECORD_FILENAME, record)

    def read(self) -> WorktreeRecord | None:
        target = self.directory / RECORD_FILENAME
        try:
            raw = target.read_text(encoding="utf-8")
        except OSError:
            return None
        try:
            return WorktreeRecord.model_validate_json(raw)
        except ValueError:
            # Fail closed: an unreadable record means the worktree is not treated
            # as Vibe-owned, so nothing is ever deleted on the strength of one.
            # The file stays put because it may be the only remaining breadcrumb.
            logger.warning("Ignoring unreadable worktree record at %s", target)
            return None

    def has_recovery(self) -> bool:
        return (self.directory / RECOVERY_FILENAME).exists()

    def write_recovery(self, recovery: WorktreeRecoveryRecord) -> None:
        self._write_json(RECOVERY_FILENAME, recovery)

    def read_recovery(self) -> WorktreeRecoveryRecord | None:
        target = self.directory / RECOVERY_FILENAME
        try:
            raw = target.read_text(encoding="utf-8")
        except OSError:
            return None
        try:
            return WorktreeRecoveryRecord.model_validate_json(raw)
        except ValueError:
            logger.warning("Ignoring unreadable worktree recovery at %s", target)
            return None

    def read_unremovable(self) -> UnremovableMark | None:
        try:
            raw = (self.directory / UNREMOVABLE_FILENAME).read_text(encoding="utf-8")
            return UnremovableMark.model_validate_json(raw)
        except (OSError, ValueError):
            return None

    def write_unremovable(self, mark: UnremovableMark) -> None:
        self._write_json(UNREMOVABLE_FILENAME, mark)
        # delete() unlinks the record before the mark, so a delete that ran
        # meanwhile shows here, and the mark must not keep its directory.
        if not (self.directory / RECORD_FILENAME).exists():
            (self.directory / UNREMOVABLE_FILENAME).unlink(missing_ok=True)
            self._discard_empty_directories()

    def clear_unremovable(self) -> None:
        try:
            (self.directory / UNREMOVABLE_FILENAME).unlink(missing_ok=True)
        except OSError:
            return
        self._discard_empty_directories()

    def delete_recovery(self) -> None:
        (self.directory / RECOVERY_FILENAME).unlink(missing_ok=True)
        self._discard_empty_directories()

    def delete(self) -> None:
        self.finish_starting()
        (self.directory / RECORD_FILENAME).unlink(missing_ok=True)
        (self.directory / UNREMOVABLE_FILENAME).unlink(missing_ok=True)
        self._discard_empty_directories()

    def _discard_empty_directories(self) -> None:
        directory = self.directory
        # rmdir, never rmtree: a surviving holder means a live session, and losing
        # its marker would let the next release delete the worktree underneath it.
        for parent in (directory / HOLDERS_DIR_NAME, directory, directory.parent):
            try:
                parent.rmdir()
            except FileNotFoundError:
                continue
            except OSError:
                return

    # A holder is an empty file named for a session that is currently working in
    # the worktree. Sessions run in separate app-server processes with nothing
    # shared between them, so presence of the marker is the only liveness signal
    # available without a lock. A hard-killed process leaves its marker behind
    # and the worktree is kept forever, which is the safe direction to fail in.
    def _holder_path(self, session_id: str) -> Path:
        holders = self.directory / HOLDERS_DIR_NAME
        # A session id names a file, so anything that could climb out of the
        # holders directory is rejected outright rather than sanitised into
        # something that still unlinks the wrong path.
        candidate = (holders / session_id).resolve()
        if candidate.parent != holders.resolve() or not session_id:
            raise WorktreeRecordError(f"Unusable worktree holder id {session_id!r}.")
        return candidate

    def add_holder(self, session_id: str) -> None:
        if session_id in {_STARTING_HOLDER, REMOVING_HOLDER}:
            raise WorktreeRecordError(f"Reserved worktree holder id {session_id!r}.")
        self._acquire_holder(self._holder_path(session_id), require_record=True)

    def remove_holder(self, session_id: str) -> None:
        if session_id in {_STARTING_HOLDER, REMOVING_HOLDER}:
            raise WorktreeRecordError(f"Reserved worktree holder id {session_id!r}.")
        self._release_holder(self._holder_path(session_id))
        # A delete that ran while this holder was still up could not rmdir past
        # it, and nothing revisits the leftovers - pruning skips a claim whose
        # record is gone. So the last holder out of a deleted claim takes the
        # empty skeleton with it. Guarded on the record: a live claim keeps its
        # directory even with no one in it.
        if not (self.directory / RECORD_FILENAME).exists():
            self._discard_empty_directories()

    def holders(self) -> frozenset[str]:
        return self._live_holders(exclude={_STARTING_HOLDER, REMOVING_HOLDER})

    def holders_excluding(self, session_id: str | None) -> frozenset[str]:
        """The live holders minus the asking session, which never counts."""
        held_by = self.holders()
        if session_id is not None:
            held_by -= {session_id}
        return held_by

    def mark_starting(self) -> None:
        self._acquire_holder(
            self._holder_path(_STARTING_HOLDER), reference_counted=False
        )

    def finish_starting(self) -> None:
        self._release_holder(self._holder_path(_STARTING_HOLDER))
        self._discard_empty_directories()

    def is_starting(self) -> bool:
        return bool(self._live_holders(include={_STARTING_HOLDER}))

    def is_removing(self) -> bool:
        return bool(self._live_holders(include={REMOVING_HOLDER}))

    @contextmanager
    def removing(self, *, excluding: str | None = None) -> Iterator[bool]:
        marker = self._holder_path(REMOVING_HOLDER)
        with _holder_registry_lock():
            live = self._live_holders_locked()
            if excluding not in {None, _STARTING_HOLDER, REMOVING_HOLDER}:
                live -= {excluding}
            acquired = not live
            if acquired:
                self._acquire_holder_locked(marker, reference_counted=False)
        try:
            yield acquired
        finally:
            if acquired:
                self._release_holder(marker)
                if not (self.directory / RECORD_FILENAME).exists():
                    self._discard_empty_directories()

    def _acquire_holder(
        self,
        holder: Path,
        *,
        reference_counted: bool = True,
        require_record: bool = False,
    ) -> None:
        with _holder_registry_lock():
            if require_record and self.read() is None:
                raise WorktreeRecordError("Worktree claim is no longer available.")
            if self._live_holders_locked(include={REMOVING_HOLDER}):
                raise WorktreeRemovalRunningError("Worktree is being removed.")
            self._acquire_holder_locked(holder, reference_counted=reference_counted)

    def _acquire_holder_locked(self, holder: Path, *, reference_counted: bool) -> None:
        holder.parent.mkdir(parents=True, exist_ok=True)
        with _HELD_FILES_LOCK:
            if held := _HELD_FILES.get(holder):
                if not reference_counted:
                    raise WorktreeRecordError(
                        f"Worktree holder {holder.name!r} is already active."
                    )
                _HELD_FILES[holder] = (held[0], held[1] + 1)
                return
            file = holder.open("a+b")
            try:
                acquire_file_lock(file)
            except BlockingIOError as exc:
                file.close()
                raise WorktreeRecordError(
                    f"Worktree holder {holder.name!r} is already active."
                ) from exc
            _HELD_FILES[holder] = (file, 1)

    def _release_holder(self, holder: Path) -> None:
        if not holder.exists() and not _holder_is_owned(holder):
            return
        with _holder_registry_lock():
            with _HELD_FILES_LOCK:
                held = _HELD_FILES.get(holder)
                if held is not None:
                    file, count = held
                    if count > 1:
                        _HELD_FILES[holder] = (file, count - 1)
                        return
                    del _HELD_FILES[holder]
                    try:
                        release_file_lock(file)
                    finally:
                        file.close()
                    holder.unlink(missing_ok=True)
                    return
            _discard_stale_holder(holder)

    def _live_holders(
        self, *, include: set[str] | None = None, exclude: set[str] | None = None
    ) -> frozenset[str]:
        with _holder_registry_lock():
            return frozenset(
                self._live_holders_locked(include=include, exclude=exclude)
            )

    def _live_holders_locked(
        self, *, include: set[str] | None = None, exclude: set[str] | None = None
    ) -> set[str]:
        directory = self.directory / HOLDERS_DIR_NAME
        live: set[str] = set()
        try:
            entries = tuple(directory.iterdir())
        except FileNotFoundError:
            return live
        for entry in entries:
            if include is not None and entry.name not in include:
                continue
            if exclude is not None and entry.name in exclude:
                continue
            if _holder_is_live(entry):
                live.add(entry.name)
        return live

    def _write_json(self, filename: str, model: BaseModel) -> None:
        directory = self.directory
        directory.mkdir(parents=True, exist_ok=True)
        target = directory / filename
        temporary: Path | None = None
        try:
            with tempfile.NamedTemporaryFile(
                mode="w",
                suffix=".json.tmp",
                dir=str(directory),
                delete=False,
                encoding="utf-8",
            ) as handle:
                temporary = Path(handle.name)
                handle.write(model.model_dump_json(indent=2))
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(temporary, target)
            temporary = None
        finally:
            if temporary is not None:
                temporary.unlink(missing_ok=True)


@contextmanager
def _holder_registry_lock() -> Iterator[None]:
    root = _claims_root()
    root.mkdir(parents=True, exist_ok=True)
    with lease_directory_lock(root):
        yield


def _holder_is_owned(holder: Path) -> bool:
    with _HELD_FILES_LOCK:
        return holder in _HELD_FILES


def _holder_is_live(holder: Path) -> bool:
    if _holder_is_owned(holder):
        return True
    return not _discard_stale_holder(holder)


def _discard_stale_holder(holder: Path) -> bool:
    try:
        file = holder.open("a+b")
    except OSError:
        return False
    try:
        acquire_file_lock(file)
    except BlockingIOError:
        file.close()
        return False
    try:
        release_file_lock(file)
    finally:
        file.close()
    try:
        holder.unlink(missing_ok=True)
    except OSError:
        return False
    return True
